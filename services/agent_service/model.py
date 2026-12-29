"""Agent 模型桥（B-02-4，DD §10.1 / HANDOFF §6.2-6.3）：GatewayModel。

pydantic-ai 固定框架（pydantic-ai-slim，版本以 pyproject.toml 锁定值为准）与
ScenarioExecutor 聊天链的唯一桥接层（§2 扩展清单：模型桥唯一性）：

- **GatewayModel**（Model 子类）：``prepare_request`` / ``prepare_messages``
  沿 SDK 基类（超类钩子语义，不旁路）；SDK 消息 → core ``ChatTurnRequest``
  一次投影（§6.3 映射，未识别 part 经 ``ModelTurnProtocolError`` 明确拒绝，
  zero outbound，不裁剪 R21）；经 ``execute_chat_turn`` 执行完整模型回合；
  ``ChatTurnOutcome`` → ``ModelResponse`` 一次转出（拒绝保真、费用缺失保
  None、SDK 默认 usage=0 不倒灌账本——账本事实由 Recorder 经
  ``execute_chat_turn`` 承载，本层 usage 仅 SDK 记账语义）。
- **GatewayStreamedResponse**（StreamedResponse 子类）：``ChatStreamEvent`` →
  SDK 流事件经 ``_parts_manager`` 穷举分发（pydantic-ai 模型适配器规范：每个
  part 类型独立方法、一处穷举分发、未知类型显式报错）；有界通道（SQ-02
  「实际 delta 有界事件」——``asyncio.Queue(maxsize=...)``，生产侧 on_event
  await 即背压）；``close_stream`` 取消并 join 生产任务（§6.4-1 每回合一个
  生产任务拥有 ``execute_chat_turn`` 至结算；取消 join 后继续传播
  CancelledError，R2）。
- **身份与拒绝语义**：``model_call_id`` 经 ``provider_response_id`` 承载（SDK
  请求追踪字段）+ 账本 invocation（invocation_id=model_call_id）双通道稳定
  关联（HANDOFF §6.1 L197）；refused 完整回合以 ``ModelTurnRefusedError``
  （``UnexpectedModelBehavior`` 子类，携带 refusal 原文于 body）抛出——真实
  Executor 以 failed 终态承载拒绝，与 succeeded 形状统一在此识别；已公开分片
  后失败保 partial/unknown（§6.4-5，不拼不同 attempt）——拒绝不换候选规避由
  Executor 承载（DD §10.1）。
- **调用身份确定性（R2-I41）**：``model_call_id`` 不再是每回合随机值，而由
  **持久执行身份**（``call_identity``，装配侧传入，如叶 workflow 稳定 ID /
  计划身份）经 :func:`derive_model_call_id` + 本实例内回合序号确定性派生。
  DBOS 重放同一步骤时回合序号从 0 重新推进，复得同一身份：账本
  ``create_invocation`` 幂等复用原 operation（invocation 主键不变），恢复
  按 ``read_request_attempts(invocation_id=...)`` / ``claim_invocation`` 只核
  原操作，不新造调用号；步骤结果已落盘时 DBOS 直接还原原结果、不重发。
- **ResolveModelId 能力**（仅 ``qtrading:bound``）依赖 Harness
  ``ModelResolutionContext``，随 D-01 capabilities 接线（§2）；本模块只承载
  模型实例与映射契约。

model_name 固定 ``qtrading:bound``（选型别名事实，不伪装具体模型）；实际模型
经响应 ``actual_model`` → ``ModelResponse.model_name`` 承载。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, ClassVar, Final, Protocol, cast

from core.agent_types import stable_id
from core.model_management_types import (
    CHAT_OUTPUT_MODES,
    AssistantToolCall,
    ChatMessage,
    ChatOutputMode,
    ChatStreamEvent,
    ChatTurnOutcome,
    ChatTurnRequest,
    ChatTurnResponse,
    ContentPart,
    ExecutionSnapshot,
    FunctionToolSpec,
    FinishReason,
    IMAGE_MIME_TYPES,
    ImageContentPart,
    ModelTurnProtocolError,
    NormalizedLLMUsage,
    TextContentPart,
)
from pydantic_ai import UnexpectedModelBehavior
from pydantic_ai.exceptions import ModelAPIError, ModelContextWindowExceededError, ModelFeatureUnsupportedError
from pydantic_ai.messages import (
    BinaryContent,
    CompactionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelResponsePart,
    ModelResponseStreamEvent,
    RetryFeedbackPart,
    RetryPromptPart,
    SystemPromptPart,
    TextContent,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse, sendable_request_parts
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.settings import ModelSettings, ToolOrOutput
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RequestUsage

from services.ai_service.pricing import estimate_cost_usd

logger = logging.getLogger(__name__)

#: 选型别名（ResolveModelId 仅解析该别名，HANDOFF §6.2）
BOUND_MODEL_ALIAS: Final[str] = "qtrading:bound"

#: 上下文超窗稳定错误码（Executor / error_classifier 同源；桥层据此转译为原生
#: ``ModelContextWindowExceededError`` 触发单次压缩重试，§3.1-6）。
CONTEXT_WINDOW_EXCEEDED_CODE: Final[str] = "context_window_exceeded"

#: 供应商拒绝请求参数的稳定错误码（Executor / error_classifier 同源）。桥层据此把
#: 零公开分片的失败转译为原生 ``ModelFeatureUnsupportedError``，打通 leaf_agent 的
#: ``LEAF_MODEL_FEATURE_UNSUPPORTED`` 捕获（P0-4）；该值同时作为原生异常的 feature。
PROVIDER_PARAMS_REJECTED_CODE: Final[str] = "provider_params_rejected"

# 流通道有界深度（SQ-02「实际 delta 有界事件」）：生产侧 on_event await 受阻
# 即对适配器产生背压；消费侧 get 逐事件取出。有界值不承载语义，仅需有限。
_CHANNEL_MAXSIZE: Final[int] = 256

#: 已知但设计明示不进入公开桥的响应 part（R21 允许丢弃：设计 §10.1「Thinking
#: 不进入公开」）；其余未知 part 一律 ModelTurnProtocolError 明确拒绝。
_SKIPPED_RESPONSE_PART_KINDS: Final[tuple[str, ...]] = ("thinking",)

#: 流事件工具分片的 vendor id 前缀（_parts_manager 按 vendor id 聚合增量）
_TOOL_VENDOR_PREFIX: Final[str] = "tool"
#: 思考摘要分片的稳定 vendor id（单回合单 ThinkingPart，仅临时展示）。
_THINKING_VENDOR_PREFIX: Final[str] = "thinking"

#: 模型调用身份派生类型标签（``stable_id`` 的身份域，发布后不得改写）
_MODEL_CALL_ID_KIND: Final[str] = "chat_turn"

#: _TurnChannel 内部哨兵：仅表示「关闭唤醒」，不是队列项
_TURN_CLOSED: Final[object] = object()


class ChatTurnExecutor(Protocol):
    """Executor 最小结构协议（模型桥不感知 Executor 全貌，DI 可测）。"""

    async def execute_chat_turn(
        self,
        request: ChatTurnRequest,
        snapshot: ExecutionSnapshot,
        *,
        binding: Mapping[str, Any],
        on_event: Any = None,
    ) -> ChatTurnOutcome: ...


#: 拒绝回合的稳定异常文案（不含拒绝原文：原文只留在异常 body，R9）。
_REFUSED_MESSAGE: Final[str] = "chat turn refused by provider policy"


class ModelTurnRefusedError(UnexpectedModelBehavior, ModelAPIError):
    """提供方确定内容拒绝（完成的模型回合，非协议 / 传输失败）。

    真实 Executor 以 ``status="failed"`` + ``transport_state="ok"`` + 完整
    ``response``（``finish_reason="refused"``，``error_code`` ``CONTENT_REFUSED``）
    承载拒绝。桥层以本子类（``UnexpectedModelBehavior`` 子类，旧
    ``except UnexpectedModelBehavior`` 仍可捕获）让消费方把「确定拒绝」与普通
    模型 / 协议失败分类；拒绝原文只留在 ``body``（内部事实，调用方不得写入
    日志 / 用户可见字段，R9/R21），message 不含原文。

    ``2.77.0`` 起 ``UnexpectedModelBehavior`` 不再继承 ``ModelAPIError``（#11732
    谱系拆分）；同时继承两者，使既有按 ``ModelAPIError`` 分类的消费方仍能识别
    拒绝（否则会被当成未知异常）。两族 ``__init__`` 协作会菱形冲突，故显式
    初始化（字段取两族并集）；``UnexpectedModelBehavior.__reduce__`` 仍按
    ``(message, body)`` 重建，可被 DBOS 持久化重放。叶运行按本类最先捕获（B7）。
    """

    def __init__(self, message: str, body: str | None = None) -> None:
        RuntimeError.__init__(self, message)
        self.message = message
        self.body = body
        # ModelAPIError 一等字段：分类消费方可能读取（model_name 用绑定别名，
        # 真实模型身份由响应承载，不在此臆造具体模型，R21）。
        self.model_name = BOUND_MODEL_ALIAS
        self.provider_error_code: str | None = None
        self.provider_error_type: str | None = None
        self.retry_after: float | None = None
        self.in_stream = False


def _refused_response(outcome: ChatTurnOutcome) -> ChatTurnResponse | None:
    """拒绝回合识别：完整 response 且 ``finish_reason == "refused"``。

    真实 Executor 的拒绝是 failed 终态（成功形状分支只覆盖历史替身形状），
    两种形状统一在此识别；response 畸形（如缺 refusal）由 ``ensure_valid``
    抛出 ``ModelTurnProtocolError``，不伪装成拒绝（R21）。
    """

    response = outcome.response
    if response is not None and response.finish_reason == "refused":
        response.ensure_valid()
        return response
    return None


# ---------------------------------------------------------------------------
# 增量文本投影（W-13：流式呈现只消费受治理片段，合成片段显式标记）
# ---------------------------------------------------------------------------

#: 片段来源：真实模型输出。
STREAM_SOURCE_MODEL: Final[str] = "model"
#: 片段来源：本地合成/占位文本（如「正在生成…」），不得与模型输出混排。
STREAM_SOURCE_SYNTHETIC: Final[str] = "synthetic"


@dataclass(frozen=True, slots=True)
class StreamedTextFragment:
    """受治理的增量文本片段（``LeafStreamEvent`` / ``ChatStreamEvent`` 的公开投影）。

    ``sequence`` 为来源事件序号（缺失时由调用方给出）；``source`` 区分真实模型
    输出与本地合成/占位文本——合成片段可展示为「占位」，但不得混入可复制为
    结论的正文（R21）。
    """

    sequence: int
    text: str
    source: str = STREAM_SOURCE_MODEL

    @property
    def synthetic(self) -> bool:
        """是否为本地合成/占位片段（消费方必须显著标注）。"""

        return self.source == STREAM_SOURCE_SYNTHETIC


def project_stream_text_fragment(
    event: object,
    *,
    sequence: int | None = None,
    source: str = STREAM_SOURCE_MODEL,
) -> StreamedTextFragment | None:
    """受治理流事件 → 增量文本片段（非文本事件 / 空增量 → ``None``，不伪造）。

    支持两种既有形态，不新增旁路事件：
    - ``LeafStreamEvent(kind="text_delta", sequence=..., text_delta=...)``（叶 Agent）；
    - 带 ``kind="text"`` 与 ``text_delta`` 的流事件（``ChatStreamEvent`` 形态）。
    工具/终止事件不产生文本片段；空增量不产生空片段。
    """

    if getattr(event, "kind", None) not in ("text_delta", "text"):
        return None
    text = getattr(event, "text_delta", None)
    if not isinstance(text, str) or not text:
        return None
    resolved = sequence
    if resolved is None:
        raw_sequence = getattr(event, "sequence", None)
        resolved = raw_sequence if isinstance(raw_sequence, int) and not isinstance(raw_sequence, bool) else 0
    return StreamedTextFragment(sequence=resolved, text=text, source=source)


# ---------------------------------------------------------------------------
# SDK 消息 → core ChatTurnRequest 投影（§6.3，未识别 part 明确拒绝）
# ---------------------------------------------------------------------------


def _reject_part(part: Any, path: str) -> ModelTurnProtocolError:
    kind = getattr(part, "part_kind", type(part).__name__)
    return ModelTurnProtocolError("unknown_part", f"{path}.{kind}")


def _tool_args_to_json(args: str | Mapping[str, Any]) -> str:
    """ToolCallPart.args（str | dict）→ 闭合 JSON 对象字符串（§10.1）。

    str 原样承载（闭合校验由核心 ``ensure_valid`` / 适配器把关）；Mapping 经
    json 序列化（ensure_ascii=False 保中文、sort_keys 确定性）。
    """
    if isinstance(args, str):
        return args
    return json.dumps(args, ensure_ascii=False, sort_keys=True)


def _content_to_text(content: Any, path: str) -> str | None:
    """ToolReturnPart.content（str | 任意 JSON 值）→ 文本投影。

    str 原样；Mapping / Sequence（非 str/bytes）按 JSON 序列化；标量
    （bool/int/float）文本化；其余类型明确拒绝（不裁剪，R21）。``None`` →
    ``None``（工具执行成功**无返回**的合法形态——与空串 ``""``「返回了空文本」
    是不同事实，由 ``_tool_content_parts`` 分别承载）。
    """
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if isinstance(content, Mapping | Sequence) and not isinstance(content, (str, bytes)):
        return json.dumps(content, ensure_ascii=False, sort_keys=True)
    if isinstance(content, bool | int | float):
        return json.dumps(content)
    raise _reject_part(content, f"{path}.tool_return.content")


def _tool_content_parts(text: str | None) -> tuple[TextContentPart, ...]:
    """工具结果文本 → content_parts：``None``（无返回）→ 空 parts；``""`` → 空文本分型。

    两者分别可辨（无返回 vs 返回空文本），且均不经用户空正文校验规则——
    tool 消息的事实由 ``tool_call_id`` 关联，不因空值丢调用 ID。
    """
    if text is None:
        return ()
    return (TextContentPart(text=text),)


def _image_content_part(blob: BinaryContent, path: str) -> ImageContentPart:
    """``BinaryContent`` → 内联 data URL 图片分型（仅 PNG/JPEG，§10.1）。

    只接受白名单 MIME（``IMAGE_MIME_TYPES``）；其余分型显式拒绝零外发（不把
    WebP/GIF 静默转成 PNG）。二进制以 ``data:<mime>;base64,<...>`` 承载，
    出站适配器据此直接作为 ``image_url`` 外发（无二次解码/落盘）。
    """

    mime = blob.media_type
    if mime not in IMAGE_MIME_TYPES:
        raise ModelTurnProtocolError("unsupported_image_type", f"{path}.media_type")
    encoded = base64.b64encode(blob.data).decode("ascii")
    return ImageContentPart(mime=mime, binary_ref=f"data:{mime};base64,{encoded}")


def _user_prompt_content_parts(content: Any, part_path: str) -> tuple[ContentPart, ...]:
    """``UserPromptPart.content`` → 保序内容分型（文本与图片）。

    - 纯文本（str / ``TextContent`` / 混合序列中只有文本）沿用旧行为：按出现
      顺序以 ``\\n`` 合并为单个 ``TextContentPart``（空段保留，不归一不重排）；
    - 含 ``BinaryContent`` 时按原位置产出图片分型，相邻文本以 ``\\n`` 合并为一段
      （图片前后顺序即用户提交顺序）；
    - 未知分型显式拒绝（zero outbound，R21）。
    """

    items: Sequence[Any]
    if isinstance(content, str | TextContent | BinaryContent):
        items = (content,)
    elif isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray, str)):
        items = content
    else:
        raise ModelTurnProtocolError("unknown_part", f"{part_path}.user_prompt.content")

    entries: list[tuple[str, Any]] = []
    for sub_index, item in enumerate(items):
        sub_path = f"{part_path}.user_prompt.content[{sub_index}]"
        if isinstance(item, str):
            entries.append(("text", item))
        elif isinstance(item, TextContent):
            entries.append(("text", item.content))
        elif isinstance(item, BinaryContent):
            entries.append(("image", _image_content_part(item, sub_path)))
        else:
            kind = getattr(item, "part_kind", type(item).__name__)
            raise ModelTurnProtocolError("unknown_part", f"{sub_path}.{kind}")

    if not any(kind == "image" for kind, _ in entries):
        return (TextContentPart(text="\n".join(value for _, value in entries)),)

    parts: list[ContentPart] = []
    pending_text: list[str] = []

    def _flush_text() -> None:
        if pending_text:
            parts.append(TextContentPart(text="\n".join(pending_text)))
            pending_text.clear()

    for kind, value in entries:
        if kind == "text":
            pending_text.append(value)
        else:
            _flush_text()
            parts.append(value)
    _flush_text()
    return tuple(parts)


def _map_request_parts(message: ModelRequest, path: str) -> tuple[list[str], list[ChatMessage]]:
    """ModelRequest parts → (instructions 增量, 聊天消息增量)，保序。

    - SystemPromptPart → instructions（保序追加，§6.3「SystemPromptPart/
      instructions 保持顺序」）；
    - UserPromptPart：str 与 TextContent（含两者混合序列）按文本处理（不能
      非 str 一律当图片，§6.3）；序列内条目原样保序（中文/CRLF/空段 "" 不做
      归一或丢弃）；``BinaryContent``（PNG/JPEG）按位置映射为内联 data URL
      图片分型（:func:`_user_prompt_content_parts`），其余分型明确拒绝；
    - ToolReturnPart / RetryPromptPart：tool_call_id 严格配对映射为 tool 角色；
      RetryPromptPart 无 tool_call_id（输出校验重试反馈）映射为 user 文本；
    - 未知 part：ModelTurnProtocolError（zero outbound，不裁剪 R21）。

    ``ChatMessage.metadata`` 保留给**资料谱系**（执行器闭包校验按
    ``source_kind`` / ``source_id`` / ``source_version`` 三元组解析），工具协议
    字段（``tool_name`` 等）不得写入：工具结果的事实由 ``tool_call_id`` 配对承载，
    ``tool_name`` 冗余；写入即被闭包解析判为不合法来源，阻断正常工具后续轮
    （T-04）。
    """
    instructions: list[str] = []
    messages: list[ChatMessage] = []
    for index, part in enumerate(message.parts):
        part_path = f"{path}[{index}]"
        match part:
            case SystemPromptPart(content=content):
                instructions.append(content)
            case UserPromptPart(content=content):
                messages.append(ChatMessage(role="user", content_parts=_user_prompt_content_parts(content, part_path)))
            case ToolReturnPart(tool_call_id=call_id, content=content):
                if not call_id:
                    raise ModelTurnProtocolError("invalid_field", f"{part_path}.tool_return.tool_call_id")
                messages.append(
                    ChatMessage(
                        role="tool",
                        content_parts=_tool_content_parts(_content_to_text(content, part_path)),
                        tool_call_id=call_id,
                    )
                )
            case RetryPromptPart(content=content, tool_call_id=call_id):
                text = _content_to_text(content, part_path)
                if call_id:
                    messages.append(
                        ChatMessage(
                            role="tool",
                            content_parts=_tool_content_parts(text),
                            tool_call_id=call_id,
                        )
                    )
                else:
                    # 无 tool_call_id 的重试反馈映射为用户文本；空值不抬升为空 parts
                    # （用户空正文仍按原规则拒绝，不放宽）
                    messages.append(ChatMessage(role="user", content_parts=(TextContentPart(text=text or ""),)))
            case RetryFeedbackPart(content=content):
                # 2.77.0 起重试反馈由 RetryFeedbackPart 承载（RetryPromptPart 仅作
                # 历史重放兼容）：无 tool_call_id，映射为用户文本；框架外层标签
                # 保证来源可辨（不冒充用户原话）。
                text = _content_to_text(content, part_path)
                messages.append(ChatMessage(role="user", content_parts=(TextContentPart(text=text or ""),)))
            case CompactionPart(
                content=content,
                encrypted_content=encrypted_content,
                kind=kind,
                provider_name=provider_name,
                provider_details=provider_details,
            ):
                # 2.81.0（BRK-03）：不透明密文摘要升为顶层 ``encrypted_content``，并新增
                # ``kind: summary|truncation|opaque``；SlidingWindow/ClearToolResults/
                # Reset 还会产出 ``kind='truncation'``。请求侧仍只接受可移植的本地摘要
                # 与截断注记；任何供应商加密字段/来源即不可移植，明确拒绝而非静默丢弃
                # （R21）。ERR-09：渲染仍走公开 ``sendable_request_parts``。
                if (
                    provider_name is not None
                    or provider_details is not None
                    or encrypted_content is not None
                    or kind == "opaque"
                ):
                    raise ModelTurnProtocolError("unknown_part", f"{part_path}.compaction.provider_details")
                if kind not in ("summary", "truncation"):
                    raise ModelTurnProtocolError("unknown_part", f"{part_path}.compaction.kind")
                if not isinstance(content, str) or not content:
                    raise ModelTurnProtocolError("invalid_field", f"{part_path}.compaction.content")
                rendered = sendable_request_parts([part])
                if len(rendered) != 1 or not isinstance(rendered[0], UserPromptPart):
                    raise ModelTurnProtocolError("unknown_part", f"{part_path}.compaction.rendered")
                messages.append(
                    ChatMessage(
                        role="user",
                        content_parts=_user_prompt_content_parts(rendered[0].content, part_path),
                    )
                )
            case _:
                raise _reject_part(part, part_path)
    return instructions, messages


def _map_response_history(message: ModelResponse, path: str) -> ChatMessage:
    """ModelResponse（assistant 历史）→ ChatMessage(role="assistant")。

    - TextPart → TextContentPart；ToolCallPart → AssistantToolCall（严格配对
      tool_call_id）；ThinkingPart → 跳过（设计明示 Thinking 不进入公开桥，
      §10.1——已知丢弃语义，非未知字段静默丢失）；
    - 其余 part（NativeToolCallPart / CompactionPart 等）：明确拒绝；
    - tool-only assistant 消息（无 text）合法（§6.3 content=None 语义）：
      ``assistant_tool_calls`` 承载事实，content_parts 允许空。
    """
    content_parts: list[TextContentPart] = []
    tool_calls: list[AssistantToolCall] = []
    for index, part in enumerate(message.parts):
        part_path = f"{path}[{index}]"
        if part.part_kind in _SKIPPED_RESPONSE_PART_KINDS:
            continue
        match part:
            case TextPart(content=content):
                content_parts.append(TextContentPart(text=content))
            case ToolCallPart(tool_name=name, args=args, tool_call_id=call_id):
                if not call_id:
                    raise ModelTurnProtocolError("invalid_field", f"{part_path}.tool_call.tool_call_id")
                tool_calls.append(
                    AssistantToolCall(
                        call_id=call_id,
                        name=name,
                        arguments_json=_tool_args_to_json(cast("str | dict[str, Any]", args)),
                    )
                )
            case _:
                raise _reject_part(part, part_path)
    return ChatMessage(
        role="assistant",
        content_parts=tuple(content_parts),
        assistant_tool_calls=tuple(tool_calls),
    )


def _map_tool_spec(spec: ToolDefinition, *, output_tool: bool, schema_version: str) -> FunctionToolSpec:
    """ToolDefinition → FunctionToolSpec：完整 json_schema + 准确 schema 版本。

    ``outer_typed_dict_key`` / ``strict`` / ``metadata`` 等 SDK 侧控制字段不进
    公开桥（§6.3 工具白名单五元组：name/description/json_schema/schema_version/
    output_tool）。
    """
    return FunctionToolSpec(
        name=spec.name,
        description=spec.description or "",
        json_schema=spec.parameters_json_schema or {},
        schema_version=schema_version,
        output_tool=output_tool,
    )


def _deadline_from_settings(model_settings: Mapping[str, Any], *, default_timeout: float | None = None) -> float:
    """回合冻结绝对 deadline（单调时钟）：ModelSettings['timeout']（秒）投影。

    timeout / deadline 区分（§6.3）：SDK ``timeout`` 为回合预算来源，桥层换算
    为单调时钟绝对值；缺失 / 元组形态 / 非正数明确拒绝（zero outbound，
    不臆造默认预算，R21）。

    ``default_timeout`` 仅供**不带 settings 的内部子请求**（原生
    ``FileUnderstanding`` / ``Advisor`` / ``SummarizingCompaction`` 的摘要子
    ``Agent``）注入同一冻结绝对期限的剩余秒数；裸构造（``None``）保持
    fail-closed。显式 settings 优先，默认值不覆盖调用方给出的预算。
    """
    timeout = model_settings.get("timeout")
    if not isinstance(timeout, int | float) or isinstance(timeout, bool) or timeout <= 0:
        if default_timeout is None:
            raise ModelTurnProtocolError("invalid_field", "$.settings.timeout")
        timeout = default_timeout
        if not isinstance(timeout, int | float) or isinstance(timeout, bool) or timeout <= 0:
            raise ModelTurnProtocolError("invalid_field", "$.settings.timeout")
    return asyncio.get_running_loop().time() + float(timeout)


#: ``ModelSettings`` 中由一等字段承载、不得混入 ``frozen_params`` 的键（§3.1-2）。
_PROJECTED_SETTING_KEYS: Final[frozenset[str]] = frozenset({"tool_choice", "cache", "thinking", "thinking_summary"})


def _project_settings(
    model_settings: Mapping[str, Any],
) -> tuple[dict[str, Any], str | ToolOrOutput | list[str] | None, Mapping[str, Any] | None, Mapping[str, Any] | None]:
    """``ModelSettings`` → (frozen_params, tool_choice, cache_policy, thinking_policy)。

    ``tool_choice`` / ``cache`` / ``thinking`` / ``thinking_summary`` 是 SDK
    能力写入的**一等控制项**：原样混入 ``frozen_params`` 会在
    ``drop_params=False`` 下被供应商判为非法外参，因此在此投影为独立字段，
    由出站适配器按供应商能力转译或忽略（§3.1-2）。未知键仍原样保留（不裁剪）。

    ``tool_choice`` 保持 SDK 原始形态（字符串 / ``ToolOrOutput`` / 工具名列表），
    由 :func:`build_chat_turn_request` 结合本次请求的工具集解析——本函数不知道
    工具集，不能在这里丢弃或放行未知工具名。
    """
    frozen: dict[str, Any] = {
        key: value for key, value in model_settings.items() if key != "timeout" and key not in _PROJECTED_SETTING_KEYS
    }

    tool_choice = model_settings.get("tool_choice")
    if tool_choice is not None and not isinstance(tool_choice, str | ToolOrOutput | list):
        raise ModelTurnProtocolError("invalid_field", "$.settings.tool_choice")
    if isinstance(tool_choice, list) and any(not isinstance(name, str) for name in tool_choice):
        raise ModelTurnProtocolError("invalid_field", "$.settings.tool_choice")

    cache_setting = model_settings.get("cache")
    cache_policy: Mapping[str, Any] | None = None
    if isinstance(cache_setting, bool):
        cache_policy = {"enabled": cache_setting}
    elif isinstance(cache_setting, str):
        cache_policy = {"enabled": True, "retention": cache_setting}
    elif isinstance(cache_setting, Mapping):
        cache_policy = {"enabled": True, **dict(cache_setting)}

    thinking_level = model_settings.get("thinking")
    thinking_summary = model_settings.get("thinking_summary")
    thinking_policy: dict[str, Any] = {}
    if isinstance(thinking_level, str):
        thinking_policy["effort"] = thinking_level
    elif thinking_level is True:
        thinking_policy["effort"] = "medium"
    if thinking_summary is not None:
        if not isinstance(thinking_summary, bool):
            raise ModelTurnProtocolError("invalid_field", "$.settings.thinking_summary")
        thinking_policy["summary"] = thinking_summary

    return frozen, tool_choice, cache_policy, thinking_policy or None


def derive_model_call_id(call_identity: str, turn_index: int) -> str:
    """持久执行身份 + 回合序号 → 确定性模型调用身份（R2-I41）。

    ``call_identity`` 为装配侧给出的**持久执行身份**（如叶 workflow 稳定 ID /
    计划身份 ``execution:round:node``），``turn_index`` 为该身份范围内第 N 个
    模型回合（自 0 起、按发出顺序）。同一 (身份, 序号) 在崩溃恢复后重放时复得
    同一调用号，账本以 invocation 主键幂等复用原 operation；不引入随机源，也
    不硬编码任何身份。

    契约：``call_identity`` 必须唯一标识**一个持久步骤执行**——同一步骤被拆成
    多个持久步骤时，装配侧须把步骤名并入身份，否则不同步骤的回合序号会碰撞。

    Raises:
        ValueError: ``call_identity`` 非非空文本或 ``turn_index`` 非非负整数。
    """
    if not isinstance(call_identity, str) or not call_identity:
        raise ValueError("call_identity must be non-empty text")
    if isinstance(turn_index, bool) or not isinstance(turn_index, int) or turn_index < 0:
        raise ValueError("turn_index must be a non-negative int")
    return stable_id(_MODEL_CALL_ID_KIND, [call_identity, str(turn_index)])


def build_chat_turn_request(
    messages: Sequence[ModelMessage],
    model_settings: Mapping[str, Any],
    model_request_parameters: ModelRequestParameters,
    *,
    tool_schema_version: str,
    model_call_id: str,
    default_timeout: float | None = None,
    forced_tool_choice_unavailable_reason: str | None = None,
) -> ChatTurnRequest:
    """SDK 消息 → core ``ChatTurnRequest`` 一次投影（§6.3）。

    - 消息保序映射（未识别 part 明确拒绝 zero outbound，R21 不裁剪）；
    - 工具：``function_tools`` → 权限工具，``output_tools`` → 结构 final
      （output_tool=True）；``output_object``（native/prompted 模式）→
      ``output_schema``；
    - 输出模式：``model_request_parameters.output_mode`` 原样落 ``output_mode``
      （text/tool/native/prompted）；其余 SDK 模式（auto/image/遗留
      tool_or_text）明确拒绝，不静默降级；
    - 冻结：``frozen_params`` 全量透传（timeout 消费为 deadline）、
      ``max_output_tokens`` 取 ``max_tokens``、deadline 取单调时钟换算；
    - ``model_call_id`` **必填**：调用方按持久执行身份派生（
      :func:`derive_model_call_id`），桥层不生成随机身份（恢复不得新造调用号
      自动外发，R2-I41）。

    Raises:
        ModelTurnProtocolError: 未识别 part / 非法 tool_call_id / timeout 缺失
            或畸形 / schema 版本缺失 / 不支持的 output_mode / 空 ``model_call_id``
            （zero outbound，R21）。
    """
    if not tool_schema_version:
        raise ModelTurnProtocolError("invalid_field", "$.tool_schema_version")
    output_mode = model_request_parameters.output_mode
    if output_mode not in CHAT_OUTPUT_MODES:
        raise ModelTurnProtocolError("invalid_field", "$.output_mode")
    instructions: list[str] = []
    chat_messages: list[ChatMessage] = []
    for index, message in enumerate(messages):
        message_path = f"$.messages[{index}]"
        match message:
            case ModelRequest():
                msg_instructions, msg_messages = _map_request_parts(message, message_path)
                instructions.extend(msg_instructions)
                chat_messages.extend(msg_messages)
            case ModelResponse():
                chat_messages.append(_map_response_history(message, message_path))
            case _:
                raise _reject_part(message, message_path)
    # 请求级 instructions（prepare_request 已装配 instruction_parts：静态
    # Agent(instructions=...) 与动态部分保序）；无独立 instructions 字段（§6.3
    # SystemPromptPart/instructions 保序由 messages 内 SystemPromptPart +
    # instruction_parts 共同承载）
    # ERR-05：静态部分先快照（能力动态 part 如剩余预算/当前日期逐轮变化，不得进入
    # 提示缓存键）。判据取框架给出的 ``InstructionPart.dynamic``——静态
    # ``Agent(instructions=...)`` 为 ``False``，函数/能力注入为 ``True``；空文本
    # （append 块撤回）不入快照，``ChatTurnRequest.ensure_valid`` 拒绝空串。
    static_instructions: list[str] = [text for text in instructions if text]
    for part in model_request_parameters.instruction_parts or []:
        instructions.append(part.content)
        if not part.dynamic and part.content:
            static_instructions.append(part.content)
    cache_static_instructions = tuple(static_instructions)

    output_tools = tuple(
        _map_tool_spec(spec, output_tool=True, schema_version=tool_schema_version)
        for spec in model_request_parameters.output_tools
    )
    function_tools = tuple(
        _map_tool_spec(spec, output_tool=False, schema_version=tool_schema_version)
        for spec in model_request_parameters.function_tools
    )
    output_object = model_request_parameters.output_object
    frozen_params, tool_choice, cache_policy, thinking_policy = _project_settings(model_settings)
    if isinstance(tool_choice, ToolOrOutput):
        # 2.80 ``WrapUpAtLimits`` 收尾轮在存在 output_tools 时下发的是
        # ``ToolOrOutput(function_tools=[...])``（限制函数工具、保留全部输出工具），
        # 不是字符串 "none"。按框架 ``resolve_tool_choice`` 语义解析：
        # 允许直接文本/图片输出 → ``('auto', tools)``（不下发 tool_choice）；
        # 否则（典型 ``ToolOutput``，``allow_text_output=False``）→ ``('required', tools)``，
        # 必须调用其中之一。若降级为 auto，模型回纯文本会被判无效输出而重试，
        # 额度耗尽时重试抛 ``UsageLimitExceeded``，partial 抢救仍失败（ERR-01）。
        allowed_tool_names = set(tool_choice.function_tools)
        unknown_tool_names = allowed_tool_names - {tool.name for tool in function_tools}
        if unknown_tool_names:
            # 未知工具名不得静默丢弃（把「限制」伪装成「无限制」，R21）。
            raise ModelTurnProtocolError("invalid_field", "$.settings.tool_choice")
        effective_tools = (*(tool for tool in function_tools if tool.name in allowed_tool_names), *output_tools)
        allow_direct_output = bool(
            model_request_parameters.allow_text_output or model_request_parameters.allow_image_output
        )
        if allow_direct_output:
            effective_tool_choice = None
        elif effective_tools:
            # OPT-06：长尾 OpenAI-compatible 端点可能声明不支持强制工具调用
            # （``supports_forced_tool_choice`` / 思考模式下不支持）。桥层**自解析**
            # 的 required 按原生语义降级为不强制（只有显式 ``tool_choice`` 才应显式
            # 失败）；否则收尾轮必然 400/422，partial 抢救一并失败。
            effective_tool_choice = None if forced_tool_choice_unavailable_reason else "required"
        else:
            # 不允许直接输出又无任何可用工具：协议无法满足，显式拒绝（不空缺省）。
            raise ModelTurnProtocolError("invalid_field", "$.settings.tool_choice")
    elif isinstance(tool_choice, list):
        # 强制指定工具集合（必须调用其中之一）无法在本网关的字符串 tool_choice 上一对一
        # 表达；明确拒绝而非静默弱化为 auto（R21）。
        raise ModelTurnProtocolError("invalid_field", "$.settings.tool_choice")
    # WrapUpAtLimits 收尾轮会下发 tool_choice="none"：若使用 ToolOutput，必须移除
    # 普通 function_tools、仅保留 output_tools，且不得把 "none" 发往供应商，否则
    # 模型被协议禁止调用 submit_research_report，partial 抢救路径必然失败。
    # 无 output_tools 时维持原语义（普通工具收尾仍禁用工具调用）。
    elif tool_choice == "none" and output_tools:
        effective_tools = output_tools
        effective_tool_choice = None
    else:
        effective_tools = (*function_tools, *output_tools)
        effective_tool_choice = tool_choice
    request = ChatTurnRequest(
        model_call_id=model_call_id,
        messages=tuple(chat_messages),
        instructions=tuple(instructions),
        tools=effective_tools,
        output_schema=output_object.json_schema if output_object is not None else None,
        frozen_params=frozen_params,
        max_output_tokens=model_settings.get("max_tokens"),
        deadline=_deadline_from_settings(model_settings, default_timeout=default_timeout),
        output_mode=cast("ChatOutputMode", output_mode),
        tool_choice=effective_tool_choice,
        cache_policy=cache_policy,
        thinking_policy=thinking_policy,
        cache_static_instructions=cache_static_instructions,
    )
    request.ensure_valid()
    return request


# ---------------------------------------------------------------------------
# core 回合事实 → SDK 响应（§6.3：拒绝保真、费用缺失保 None）
# ---------------------------------------------------------------------------

#: core FinishReason（§10.1：final/tool_calls/refused/length/error）→ SDK FinishReason
#: （stop/length/content_filter/tool_call/error）；refused → content_filter 保真
_FINISH_REASON_MAP: Final[dict[str, str]] = {
    "final": "stop",
    "length": "length",
    "tool_calls": "tool_call",
    "refused": "content_filter",
    "error": "error",
}


def map_finish_reason(finish_reason: FinishReason) -> str:
    """core finish_reason → SDK FinishReason；未知值明确拒绝（不伪装）。"""
    mapped = _FINISH_REASON_MAP.get(finish_reason)
    if mapped is None:
        raise ModelTurnProtocolError("invalid_field", f"$.finish_reason.{finish_reason}")
    return mapped


def map_usage(usage: NormalizedLLMUsage | None) -> RequestUsage:
    """NormalizedLLMUsage → SDK ``RequestUsage``（仅 SDK 记账语义）。

    账本事实由 Recorder 经 ``execute_chat_turn`` 承载——SDK 默认 0 **不倒灌
    账本**（§6.3）；核心字段 None（未计量）在 SDK 层以 0 + unmeasured 标记
    承载，不进入任何落账路径。缓存读写写入 ``RequestUsage`` **顶层一等字段**
    （而非 ``details``），使 ``2.77.0`` ``WarnOnCacheBusts`` 能直接生效（§3.1-5）。
    """
    if usage is None:
        return RequestUsage(unmeasured_requests=1)
    return RequestUsage(
        input_tokens=usage.input_total_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        cache_read_tokens=usage.cache_read_tokens or 0,
        cache_write_tokens=usage.cache_write_tokens or 0,
        # 2.81.0：思考 token 只进入 SDK 记账层（字段为 int，无 None 表示）。缺失时
        # SDK 记为 0（不参与任何落账），账本事实仍以 ``NormalizedLLMUsage`` 的 None
        # 为准（R21），故此处不改变账本语义。
        output_reasoning_tokens=usage.reasoning_tokens or 0,
    )


def _attach_usage_cost(
    usage: RequestUsage,
    actual_model: str | None,
    *,
    provider: str | None = None,
    fallback_model: str | None = None,
) -> None:
    """把 litellm 美元成本写入 SDK ``usage.cost``（X-1 熔断通道）。

    SDK 的 ``fill_response_cost`` 按 ``model_name`` 走 genai-prices 查价；项目
    运行前缀模型名（``deepseek/deepseek-chat`` / ``qwen/qwen-max`` 等）不在其
    目录 → cost 保持 ``None``，``UsageLimits(cost_limit=...)`` 只告警不熔断。
    此处用 litellm 价格表（AI-01 唯一计价源）换算美元后回填；SDK 不会覆盖已
    设置的成本。未计量 / 不可计价保持 ``None``，不伪装为零成本（R21）。

    F-02：供应商常返回裸模型名（DeepSeek 官方 API 的 ``deepseek-chat``），仅凭
    ``actual_model`` 无法还原目录键。优先按 ``(provider, actual_model)`` 计价，
    未命中再回退 ``(provider, connection_model)``——即命中连接声明的模型名；两者
    均不可计价时保持 ``None``（不伪造 0.0）。``usage.cost`` 已存在时不重算（流式
    ``usage()`` / ``get()`` 双通道幂等）。
    """
    if usage.unmeasured_requests or usage.cost is not None:
        return

    def _estimate(model: str | None) -> float | None:
        if not model:
            return None
        return estimate_cost_usd(
            model,
            usage.input_tokens,
            usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens or 0,
            cache_write_tokens=usage.cache_write_tokens or 0,
            provider=provider,
        )

    cost = _estimate(actual_model)
    if cost is None and fallback_model and fallback_model != actual_model:
        cost = _estimate(fallback_model)
    if cost is None:
        return
    usage.cost = Decimal(str(cost))


def map_response_parts(response: ChatTurnResponse) -> tuple[ModelResponsePart, ...]:
    """ChatTurnResponse 事实 → SDK parts（最终文本一次转出，§6.3）。

    text 与 tool_calls 均为事实原样承载（可并存）；``structured_output`` 单独
    存在（无 text / tool_calls）时按确定性 JSON 文本承载（prompted 模式消费方
    按最终文本解析）。
    """
    parts: list[ModelResponsePart] = []
    if response.text:
        parts.append(TextPart(content=response.text))
    for call in response.tool_calls:
        parts.append(
            ToolCallPart(
                tool_name=call.name,
                args=call.arguments_json,
                tool_call_id=call.call_id,
            )
        )
    if not parts and response.structured_output is not None:
        parts.append(TextPart(content=json.dumps(response.structured_output, ensure_ascii=False, sort_keys=True)))
    return tuple(parts)


# ---------------------------------------------------------------------------
# 流通道（owner-loop 有界队列；跨 loop 直接 await 禁止 §10.1）
# ---------------------------------------------------------------------------


class _TurnChannel:
    """生产者（execute_chat_turn 任务）与消费者（SDK 流迭代）之间的有界通道。

    - ``push``：on_event 回调（生产侧 await 受阻即背压）；
    - ``get``：消费侧逐事件取出——先取尽已入队事件，通道关闭后投递错误
      （一次性）或返回 None（哨兵语义经关闭事件承载，不占队列槽位）；
    - ``close``：**同步非阻塞**——登记终态事实并唤醒阻塞读者（R-B02-1：旧实现
      在队列满时 ``await put(None)`` 会在消费方停读时永久挂死关闭方）；关闭后
      生产侧以取消唤醒（close_stream 路径）；
    - ``join``：join 生产任务——已投递错误静默回收，未投递错误就地抛出
      （CancelledError 始终传播，R2）。

    仅在 owner 事件循环内使用（§10.1：不跨 loop 直接 await Queue）。
    ``producer`` 由 ``request_stream`` 在任务创建后回填（装配期瞬态 None，
    同一 owner 循环内顺序执行，无并发窗口）。
    """

    def __init__(self) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=_CHANNEL_MAXSIZE)
        self._closed = False
        self._closed_event = asyncio.Event()  # R11_ALLOWED: 实例仅在 owner 事件循环内创建/使用，不跨循环共享
        self.producer: asyncio.Task[None] | None = None
        self._outcome: ChatTurnOutcome | None = None
        self._error: BaseException | None = None
        self._error_delivered = False

    async def push(self, event: ChatStreamEvent) -> None:
        await self._queue.put(event)

    def close(self, *, outcome: ChatTurnOutcome | None = None, error: BaseException | None = None) -> None:
        """登记终态并唤醒阻塞读者（同步非阻塞；幂等登记以最后调用为准）。"""
        self._outcome = outcome
        self._error = error
        self._closed = True
        self._closed_event.set()

    async def get(self) -> ChatStreamEvent | None:
        while True:
            try:
                return cast(ChatStreamEvent, self._queue.get_nowait())
            except asyncio.QueueEmpty:
                pass
            if self._closed:
                # 关闭且取尽：一次性投递错误，此后干净结束（§6.4-4 终态事实保真）
                if self._error is not None and not self._error_delivered:
                    self._error_delivered = True
                    raise self._error
                return None
            item = await self._wait_get_or_close()
            if item is not _TURN_CLOSED:
                return cast(ChatStreamEvent, item)
            # 关闭唤醒：回到顶部重查残留事件，再按关闭语义结束

    async def _wait_get_or_close(self) -> Any:
        """空时等待事件或关闭唤醒（先完成者生效；二者同时完成以取件优先）。"""
        get_task = asyncio.ensure_future(self._queue.get())
        closed_task = asyncio.ensure_future(self._closed_event.wait())
        try:
            await asyncio.wait({get_task, closed_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (get_task, closed_task):
                if not task.done():
                    task.cancel()
        # done() 而非 wait 返回集：取件可能已投递、完成步晚于 close 完成
        if get_task.done() and not get_task.cancelled():
            return get_task.result()
        return _TURN_CLOSED

    @property
    def outcome(self) -> ChatTurnOutcome | None:
        return self._outcome

    async def join(self) -> None:
        """join 生产任务：回收任务结果；未投递错误就地抛出（R2 取消传播）。"""
        producer = self.producer
        if producer is None:
            return
        try:
            await producer
        except asyncio.CancelledError:
            raise
        except BaseException:
            if self._error is not None and self._error_delivered:
                return  # 已就地向消费方投递，不再二次抛出
            raise


@dataclass
class GatewayStreamedResponse(StreamedResponse):
    """聊天回合流响应（B-02-4）：``ChatStreamEvent`` → SDK 流事件穷举分发。

    ``deadline`` 为请求冻结的绝对期限（单调时钟秒）：收尾（``close_stream``）以它
    为界，超出仍无法确认生产任务收敛即如实失败——不把「未核收尾」当成干净关闭
    （R21）。
    """

    channel: _TurnChannel
    model_call_id: str
    deadline: float | None = None
    _timestamp: datetime = field(default_factory=lambda: datetime.now(UTC), init=False)
    # 声明计量追踪选择（SDK StreamedResponse._usage_received 契约：供应商可省略
    # usage 的流以 False 默认声明此字段选择加入——流结束未上报任何 usage 时，
    # SDK usage 属性追加 unmeasured_requests=1 标记，费用缺失不伪 0，§6.3/R21）。
    # 检视 S-B02-7 曾判为死字段，经 SDK 源码核验为误判（models/__init__.py
    # 「opts in by declaring this field with a False default」），保留不删。
    _usage_received: bool | None = field(default=False, init=False, repr=False, compare=False)

    @property
    def model_name(self) -> str:
        """终态可得时回报真实模型名（与非流路径 ``response.actual_model`` 一致）。

        SDK 在 ``get()`` 时以本属性构造最终 ``ModelResponse``；流式消费（公开事件
        回调）据此沿真实模型身份保存归属，不把绑定别名当成真实模型（R21）。
        """

        outcome = self.channel.outcome
        response = outcome.response if outcome is not None else None
        if response is not None and response.actual_model:
            return response.actual_model
        return BOUND_MODEL_ALIAS

    @property
    def provider_name(self) -> str | None:
        return "qtrading"

    @property
    def provider_url(self) -> str | None:
        return None

    @property
    def timestamp(self) -> datetime:
        return self._timestamp

    def get(self) -> ModelResponse:
        """终态响应（§3.1-4）：保留 ``2.77.0`` 原生 ``state`` / ``failed_attempts``
        判定，仅回填真实服务模型 ID（流式 failover 不被主候选别名掩盖）。
        """
        response = super().get()
        outcome = self.channel.outcome
        actual: str | None = None
        provider: str | None = None
        connection_model: str | None = None
        if outcome is not None and outcome.response is not None:
            actual = outcome.response.actual_model
            provider = outcome.response.provider
            connection_model = outcome.response.connection_model
        model_id = f"qtrading:{actual}" if isinstance(actual, str) and actual else BOUND_MODEL_ALIAS
        _attach_usage_cost(
            response.usage,
            actual,
            provider=provider,
            fallback_model=connection_model,
        )
        return replace(response, model_id=model_id)

    async def _get_event_iterator(self) -> AsyncIterator[ModelResponseStreamEvent]:
        # model_call_id 经 provider_response_id 承载（SDK 请求追踪通道；账本
        # 关联经 invocation=model_call_id 双通道稳定，HANDOFF §6.1 L197）
        self.provider_response_id = self.model_call_id
        while True:
            item = await self.channel.get()
            if item is None:
                break
            match item.kind:
                case "text":
                    # TextPartDelta 穷举分发（pydantic-ai 模型适配器规范）
                    if item.text_delta is None:
                        raise ModelTurnProtocolError("invalid_field", "$.text_delta")
                    for event in self._parts_manager.handle_text_delta(vendor_part_id=None, content=item.text_delta):
                        yield event
                case "thinking_summary":
                    # 只读思考摘要（E4）：仅临时展示通道；历史映射跳过 ThinkingPart，
                    # 不进入公开桥/导出。无摘要请求时不产生该事件。
                    if item.text_delta is None:
                        raise ModelTurnProtocolError("invalid_field", "$.text_delta")
                    for event in self._parts_manager.handle_thinking_delta(
                        vendor_part_id=_THINKING_VENDOR_PREFIX, content=item.text_delta
                    ):
                        yield event
                case "tool_call_delta":
                    # M04：SDK 语义（锁定版 ToolCallPartDelta.apply）——tool_name 是
                    # 增量拼接，tool_call_id 非增量（只能替换 None，非匹配值即错误）。
                    # 已建 part 后：名称按「累积名 - 既有名」后缀续拼（对齐 SDK 最终
                    # 聚合），id 相同不再重复携带、不同即身份漂移 fail-closed。
                    vendor_id = (_TOOL_VENDOR_PREFIX, item.call_index)
                    existing = self._parts_manager.get_part_by_vendor_id(vendor_id)
                    tool_name = item.name
                    tool_call_id = item.call_id
                    if existing is not None:
                        existing_name = getattr(existing, "tool_name", None)
                        if not isinstance(existing_name, str):
                            raise ModelTurnProtocolError("invalid_field", "$.tool_name")
                        if item.call_id != getattr(existing, "tool_call_id", None):
                            raise ModelTurnProtocolError("invalid_field", "$.tool_call_id")
                        tool_call_id = None
                        if not item.name or not item.name.startswith(existing_name):
                            raise ModelTurnProtocolError("invalid_field", "$.tool_name")
                        tool_name = item.name[len(existing_name) :] or None
                    event = self._parts_manager.handle_tool_call_delta(
                        vendor_part_id=vendor_id,
                        tool_name=tool_name,
                        args=item.arguments_fragment,
                        tool_call_id=tool_call_id,
                    )
                    if event is not None:
                        yield event
                case "tool_call_closed":
                    # M04：闭合事件是完整事实——已建 part 时逐项核验名称 / id /
                    # 参数（增量拼接必须等于闭合事实，不一致即协议失败，不静默
                    # 采用任一方）；从未建 part（身份齐备前无增量事件）时整块建件。
                    vendor_id = (_TOOL_VENDOR_PREFIX, item.call_index)
                    if item.closed_arguments_json is None or not item.name or not item.call_id:
                        raise ModelTurnProtocolError("invalid_field", "$.tool_call_closed")
                    existing = self._parts_manager.get_part_by_vendor_id(vendor_id)
                    if existing is None:
                        yield self._parts_manager.handle_tool_call_part(
                            vendor_part_id=vendor_id,
                            tool_name=item.name,
                            args=item.closed_arguments_json,
                            tool_call_id=item.call_id,
                        )
                    else:
                        if getattr(existing, "tool_name", None) != item.name:
                            raise ModelTurnProtocolError("invalid_field", "$.tool_name")
                        if getattr(existing, "tool_call_id", None) != item.call_id:
                            raise ModelTurnProtocolError("invalid_field", "$.tool_call_id")
                        if getattr(existing, "args", None) != item.closed_arguments_json:
                            raise ModelTurnProtocolError("invalid_field", "$.closed_arguments_json")
                case "finish":
                    # §6.4-4 分别确认：finish（协议事实，缺失即协议错误）/
                    # usage（缺失保 None → unmeasured 标记）/ 流关闭（通道
                    # 哨兵）/ 结算（账本事实，随 outcome 由 Recorder 承载）
                    if item.finish_reason is None:
                        raise ModelTurnProtocolError("invalid_field", "$.finish_reason")
                    self.finish_reason = cast(Any, map_finish_reason(item.finish_reason))
                    if item.usage is not None:
                        self._add_usage(map_usage(item.usage), reported=True)
                case _:
                    # 未识别流事件：明确失败（外发事实已存在——确认失败收敛，
                    # 不伪装成功，R21）
                    raise ModelTurnProtocolError("unknown_part", f"$.stream_event.{item.kind}")
        # 流关闭确认（§6.4-4）：终态事实保真——失败回合（拒绝 / 分片后失败）
        # 就地抛出（分片已公开，不拼不同 attempt），不伪装干净结束
        outcome = self.channel.outcome
        if outcome is not None:
            refused = _refused_response(outcome)
            if refused is not None:
                raise ModelTurnRefusedError(_REFUSED_MESSAGE, refused.refusal)
            if outcome.status == "failed":
                # 上下文超窗（零公开分片）：转译为原生异常，触发单次压缩重试；
                # 已公开分片后仍按普通失败收敛（不拼半截内容为整回合，R21）。
                if outcome.partial_text is None and outcome.error_code == CONTEXT_WINDOW_EXCEEDED_CODE:
                    raise ModelContextWindowExceededError(
                        self.model_name, "chat turn rejected: context window exceeded", in_stream=True
                    )
                # P0-4：供应商拒绝请求参数（零公开分片）→ 原生 ModelFeatureUnsupportedError，
                # 打通 leaf_agent 的现网捕获（LEAF_MODEL_FEATURE_UNSUPPORTED）。
                if outcome.partial_text is None and outcome.error_code == PROVIDER_PARAMS_REJECTED_CODE:
                    raise ModelFeatureUnsupportedError(
                        self.model_name,
                        PROVIDER_PARAMS_REJECTED_CODE,
                        "chat turn rejected: provider params rejected",
                    )
                raise UnexpectedModelBehavior(f"chat turn failed: {outcome.error_code}", outcome.partial_text)
        # X-1 / F-02：outcome 就绪后即时回填 ``usage.cost``。producer 只在
        # ``execute_chat_turn`` 完整返回后才 ``channel.close(outcome=...)``，因此
        # ``case "finish"`` 时刻 ``channel.outcome`` 尚未就绪，不可在那里读；此处
        # 已过失败/拒绝检查，``streamed.usage()`` 与 ``get()`` 双通道立即得到成本
        # （``get()`` 内保留幂等回填）。未观测 usage 不伪造零成本（R21）。
        if outcome is not None and outcome.response is not None and self._usage_received:
            _attach_usage_cost(
                self._usage,
                outcome.response.actual_model,
                provider=outcome.response.provider,
                fallback_model=outcome.response.connection_model,
            )
        # 截断流（通道干净结束但从未收到 finish 事件）不得当作成功回合：无终止
        # 确认即「未核收尾」，外层结果与账本须按失败收敛（R21，不静默截断）。
        if self.finish_reason is None:
            raise ModelTurnProtocolError("invalid_field", "$.finish_reason")

    async def close_stream(self) -> None:
        """消费取消路径（AgentStream.cancel）：中止生产任务并 join。

        生产任务取消沿 Executor F19 受限清理收敛后传播 CancelledError（R2）；
        未投递错误就地抛出。收尾以请求冻结期限为界：期限已过或 join 超时仍无法
        确认收敛 → 抛 ``ModelTurnProtocolError``（未核收尾，不返回成功）。
        """
        producer = self.channel.producer
        if producer is None or producer.done():
            await self.channel.join()
            return
        remaining: float | None = None
        if self.deadline is not None:
            remaining = float(self.deadline) - asyncio.get_running_loop().time()
        producer.cancel()
        if remaining is not None and remaining <= 0:
            raise ModelTurnProtocolError("unconfirmed_close", "$.stream.close")
        if remaining is None:
            await self.channel.join()
            return
        try:
            await asyncio.wait_for(self.channel.join(), timeout=remaining)
        except TimeoutError:
            raise ModelTurnProtocolError("unconfirmed_close", "$.stream.close") from None


class GatewayModel(Model):
    """聊天回合固定框架模型（B-02-4，§10.1）。

    DI：executor（聊天执行边界）/ binding（受理冻结模型绑定）/ snapshot（派发
    时点冻结执行快照）/ tool_schema_version（工具 schema 版本事实，装配侧提供）/
    call_identity（持久执行身份，装配侧提供；本实例是该身份下一次持久步骤的
    执行，回合调用号据此确定性派生，见 :func:`derive_model_call_id`）。
    """

    # 桥层语义：全部通用 settings 原样透传 frozen_params（适配器 / 供应商对
    # 不支持键自行报错）；不声明任何「忽略」键，SDK 通用告警口径不适用
    unsupported_settings: ClassVar[frozenset[str]] = frozenset()

    def __init__(
        self,
        executor: ChatTurnExecutor,
        binding: Mapping[str, Any],
        snapshot: ExecutionSnapshot,
        *,
        tool_schema_version: str,
        call_identity: str,
        profile: ModelProfile | None = None,
        default_timeout_provider: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(settings=None, profile=profile)
        self._executor = executor
        self._binding = binding
        self._snapshot = snapshot
        self._tool_schema_version = tool_schema_version
        if not isinstance(call_identity, str) or not call_identity:
            raise ValueError("call_identity must be non-empty text (persistent execution identity)")
        self._call_identity = call_identity
        # 原生内部子请求（FileUnderstanding / Advisor / SummarizingCompaction 的
        # 摘要 Agent）不传 timeout：装配期注入同一冻结绝对期限的剩余秒数，避免
        # 内部子调用在裸 settings 下 fail-closed（§3.1-1）；默认 None 保持裸调用。
        self._default_timeout_provider = default_timeout_provider
        # 上次实际服务模型（用于 ``model_id`` 回报真实身份而非绑定别名，§3.1-4）
        self._actual_model: str | None = None
        # 本步骤内已发出的模型回合数：重放从步骤起点重新执行时归零，同一回合
        # 复得同一调用号（账本 invocation 幂等复用，恢复不新造 operation）。
        self._turn_index = 0
        # 请求绑定的真实 Profile（装配侧按连接证据解析后传入，含该证据的
        # revision 事实）：原样承载，不在此重新解析 / 合并默认值。未提供 /
        # 不可解析 → 空 Profile（无任何能力声明 = unknown），不猜（M06）。
        self._bound_profile: ModelProfile = (
            cast(ModelProfile, dict(profile)) if isinstance(profile, Mapping) else ModelProfile()
        )

    # Model 抽象面 ---------------------------------------------------------

    @property
    def model_name(self) -> str:
        return BOUND_MODEL_ALIAS

    @property
    def model_id(self) -> str:
        """SDK 完全限定模型身份（§3.1-4）。

        基类默认 ``f"{system}:{model_name}"`` 会产生 ``qtrading:qtrading:bound``
        的双前缀并把绑定别名当成真实模型。此处回报上次实际服务模型的
        ``qtrading:<actual_model>``；实际模型未知时**只**回报绑定别名
        ``qtrading:bound``（不臆造具体模型，R21）。
        """
        actual = self._actual_model
        if isinstance(actual, str) and actual:
            return f"qtrading:{actual}"
        return BOUND_MODEL_ALIAS

    @property
    def system(self) -> str:
        return "qtrading"

    @property
    def provider(self) -> None:
        return None

    @property
    def profile(self) -> ModelProfile:
        """请求绑定的真实 Profile（不构造新默认值，M06）。

        桥层无供应商解析机制，能力事实来自受理时冻结的连接证据；装配侧把该
        证据解析出的 Profile 经构造函数注入，本属性原样返回。未注入 → 空
        Profile：不声明任何能力（unknown），既不乐观地假定 supports_tools，
        也不以 DEFAULT_PROFILE 冒充已核验事实。
        """
        return self._bound_profile

    # 回合执行 -------------------------------------------------------------

    def _next_model_call_id(self) -> str:
        """派发本回合的确定性调用号（R2-I41）。

        序号在发起外发前同步推进（事件循环内无 await 间隙，单实例内无竞态）；
        一个模型实例对应一次持久步骤执行，回合按序发出（Agent 主轮与摘要回合
        共用本实例，序号连续），故重放顺序与序号一一对齐、身份可复现。
        并发多回合共用同一实例不在契约内（会破坏序号与重放的对应关系）。
        """
        turn_index = self._turn_index
        self._turn_index += 1
        return derive_model_call_id(self._call_identity, turn_index)

    def _default_timeout_for(self, settings: Mapping[str, Any] | None) -> float | None:
        """缺省 timeout 的内部子请求取同一冻结期限剩余秒数（§3.1-1）。

        调用方显式给出 timeout 时**不**调用 provider（不覆盖显式预算）；未注入
        provider 时返回 ``None``，由 ``_deadline_from_settings`` 维持 fail-closed。
        """
        if self._default_timeout_provider is None:
            return None
        if isinstance(settings, Mapping) and "timeout" in settings:
            return None
        return self._default_timeout_provider()

    def _forced_tool_choice_unavailable_reason(self, settings: Mapping[str, Any] | None) -> str | None:
        """OPT-06：本回合能否发送强制工具调用（原生 ``ModelProfile`` 事实）。

        长尾 OpenAI-compatible 端点常在收尾交卷轮拒绝 ``tool_choice='required'``
        （400/422）。原生 profile 已声明两类事实（``supports_forced_tool_choice`` /
        ``supports_forced_tool_choice_with_thinking``），此处只读事实、不改判据：
        声明不支持时桥层自解析的强制选择降级为不强制（与库对「框架自解析强制选择」
        的降级语义一致）；未声明（空 profile）按支持处理，既有行为不变。
        """

        if not self.profile.get("supports_forced_tool_choice", True):
            return "model does not support forcing tool use"
        thinking = bool((settings or {}).get("thinking"))
        if thinking and not self.profile.get("supports_forced_tool_choice_with_thinking", True):
            return "model does not support forcing tool use while thinking is enabled"
        return None

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: Any = None,
    ) -> ModelResponse:
        """完整模型回合（非流）：一次投影 + execute_chat_turn + 一次转出。

        ERR-09：框架 ``_prepare_attempt`` 已在派发前执行 ``prepare_request`` /
        ``prepare_messages``；本桥**直接消费**已预处理载荷，不再二次变换
        （重复预处理会与框架单次口径分叉）。
        """
        request = build_chat_turn_request(
            messages,
            model_settings or {},
            model_request_parameters,
            tool_schema_version=self._tool_schema_version,
            model_call_id=self._next_model_call_id(),
            default_timeout=self._default_timeout_for(model_settings),
            forced_tool_choice_unavailable_reason=self._forced_tool_choice_unavailable_reason(model_settings),
        )
        outcome = await self._executor.execute_chat_turn(request, self._snapshot, binding=self._binding, on_event=None)
        return self._response_from_outcome(outcome)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: Any = None,
    ) -> AsyncIterator[GatewayStreamedResponse]:
        """流式回合（Agent 准入必需，§10.2）：每回合一个生产任务（§6.4-1）。

        生产任务拥有 ``execute_chat_turn`` 至结算；有界通道背压（SQ-02）；
        消费退出 / 取消兜底 join（CancelledError 继续传播，R2）。

        ERR-09：同 :meth:`request`，直接消费框架已预处理载荷，不重复
        ``prepare_request`` / ``prepare_messages``。
        """
        request = build_chat_turn_request(
            messages,
            model_settings or {},
            model_request_parameters,
            tool_schema_version=self._tool_schema_version,
            model_call_id=self._next_model_call_id(),
            default_timeout=self._default_timeout_for(model_settings),
            forced_tool_choice_unavailable_reason=self._forced_tool_choice_unavailable_reason(model_settings),
        )
        channel = _TurnChannel()
        streamed = GatewayStreamedResponse(
            channel=channel,
            model_call_id=request.model_call_id,
            model_request_parameters=model_request_parameters,
            deadline=request.deadline,
        )
        producer = asyncio.create_task(self._run_turn(request, streamed))
        channel.producer = producer
        try:
            yield streamed
        finally:
            # 消费侧退出（正常读完 / 异常 / 取消）兜底：中止未完成生产任务并
            # join——未投递错误就地抛出，CancelledError 继续传播（R2）
            if channel.producer is not None and not channel.producer.done():
                channel.producer.cancel()
            await channel.join()

    async def _run_turn(self, request: ChatTurnRequest, streamed: GatewayStreamedResponse) -> None:
        """生产任务（§6.4-1）：拥有 execute_chat_turn 至结算，事件推通道。"""
        channel = streamed.channel
        try:
            outcome = await self._executor.execute_chat_turn(
                request, self._snapshot, binding=self._binding, on_event=channel.push
            )
        except BaseException as e:  # 关闭唤醒读者后由 join 按 R2 分流
            channel.close(error=e)
            raise
        else:
            channel.close(outcome=outcome)

    def _response_from_outcome(self, outcome: ChatTurnOutcome) -> ModelResponse:
        """ChatTurnOutcome → ModelResponse（拒绝保真、失败如实抛出）。

        畸形响应（缺必需字段 / finish_reason 越出核心词汇 / tool_calls 与
        finish 不自洽等）先经 ``ChatTurnResponse.ensure_valid`` 明确拒绝，不以
        部分字段拼装成功响应（R21 不伪装）。确定拒绝（succeeded / failed 两种
        形状）统一抛 ``ModelTurnRefusedError``，与协议 / 传输失败分类。
        """
        refused = _refused_response(outcome)
        if refused is not None:
            # 拒绝保真（§6.3）：拒绝语义与原文一次转出——SDK 惯例以异常抛出，
            # 账本事实已由 Recorder 承载；message 不含原文（R9）
            raise ModelTurnRefusedError(_REFUSED_MESSAGE, refused.refusal)
        if outcome.status == "succeeded" and outcome.response is not None:
            response = outcome.response
            response.ensure_valid()
            finish = map_finish_reason(response.finish_reason)
            if response.actual_model:
                self._actual_model = response.actual_model
            usage = map_usage(response.usage)
            _attach_usage_cost(
                usage,
                response.actual_model,
                provider=response.provider,
                fallback_model=response.connection_model,
            )
            return ModelResponse(
                parts=map_response_parts(response),
                usage=usage,
                model_name=response.actual_model,
                model_id=self.model_id,
                provider_response_id=outcome.model_call_id,
                finish_reason=cast(Any, finish),
            )
        # 上下文超窗（2.77.0 #11454）：零公开分片时转译为原生异常，触发
        # 框架的单次压缩重试（§3.1-6）；已公开分片后的失败保持普通失败，
        # 不把半截内容伪装成可重试的整回合（R21）。
        if outcome.partial_text is None and outcome.error_code == CONTEXT_WINDOW_EXCEEDED_CODE:
            raise ModelContextWindowExceededError(self.model_name, "chat turn rejected: context window exceeded")
        # P0-4：供应商拒绝请求参数（零公开分片）→ 原生 ModelFeatureUnsupportedError，
        # 与超窗转译同范式；leaf_agent 据此映射 LEAF_MODEL_FEATURE_UNSUPPORTED。
        if outcome.partial_text is None and outcome.error_code == PROVIDER_PARAMS_REJECTED_CODE:
            raise ModelFeatureUnsupportedError(
                self.model_name,
                PROVIDER_PARAMS_REJECTED_CODE,
                "chat turn rejected: provider params rejected",
            )
        # 失败终态（transport failed / 非流路径零公开分片）：如实抛出稳定码，
        # 不伪造响应（R21）；工作流侧经 DBOS 重试语义接续
        raise UnexpectedModelBehavior(f"chat turn failed: {outcome.error_code}", outcome.partial_text)


# 图片直传（S8 步骤 B）：``BinaryContent``（PNG/JPEG）在桥层映射为
# ``ImageContentPart(binary_ref=data:<mime>;base64,...)``，出口适配器据此直接
# 外发 ``image_url``；非 data URL 的旧 ``binary_ref`` 仍显式拒绝零外发。
