"""Agent 模型桥 GatewayModel 单测（B-02-4，DD §10.1 / HANDOFF §6.2-6.3）。

覆盖：
- §6.3 SDK 消息 → ChatTurnRequest 一次投影：SystemPromptPart/instructions 保序、
  user 文本（str 与 TextContent）、assistant 历史（TextPart/ToolCallPart/
  ThinkingPart 跳过）、ToolReturnPart/RetryPromptPart tool_call_id 严格配对、
  工具白名单五元组（function_tools/output_tools/output_object）、
  ``output_mode`` 原样保留且不支持模式明确拒绝（M18）；
- 未识别 part 明确拒绝（zero outbound，R21 不裁剪）：未知请求 part、未知
  响应 part、BinaryContent 用户内容、timeout 缺失 / 畸形；
- 拒绝保真（§6.3）：refused 回合 UnexpectedModelBehavior 携带 refusal 原文；
- 费用缺失保 None：usage None → SDK unmeasured 标记（账本事实由 Recorder 经
  execute_chat_turn 承载，SDK 默认 0 不倒灌账本）；
- 流路径：ChatStreamEvent → SDK 流事件穷举分发、finish/usage 确认、
  provider_response_id = model_call_id（身份双通道）、生产任务 join（§6.4-1）、
  失败回合不因迭代耗尽成功（§6.4-4）、分片后失败保 partial（§6.4-5）；
- T-03：截断流（无 finish 确认）与收尾未核（期限已过仍无法 join）按协议失败
  收敛；流式 ``ModelResponse.model_name`` 沿真实模型身份（非绑定别名）。
"""

import asyncio
import dataclasses
import json
import sys
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from core.model_management_types import (
    ChatStreamEvent,
    ChatTurnOutcome,
    ChatTurnRequest,
    ChatTurnResponse,
    ExecutionSnapshot,
    ModelTurnProtocolError,
    NormalizedLLMUsage,
    TextContentPart,
    ImageContentPart,
)
from pydantic_ai import UnexpectedModelBehavior
from pydantic_ai._parts_manager import ModelResponsePartsManager
from pydantic_ai.messages import (
    BinaryContent,
    CompactionPart,
    InstructionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelSource,
    PartDeltaEvent,
    PartStartEvent,
    RetryFeedbackPart,
    RetryInfo,
    SystemPromptPart,
    TextContent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.settings import ModelSettings, ToolOrOutput
from pydantic_ai.tools import ToolDefinition

from services.agent_service.model import (
    BOUND_MODEL_ALIAS,
    STREAM_SOURCE_MODEL,
    STREAM_SOURCE_SYNTHETIC,
    GatewayModel,
    ModelTurnRefusedError,
    StreamedTextFragment,
    _TurnChannel,
    build_chat_turn_request,
    derive_model_call_id,
    map_finish_reason,
    map_usage,
    project_stream_text_fragment,
)

pytestmark = pytest.mark.unit

#: 投影测试固定调用号（桥层不生成随机身份：``model_call_id`` 必填）
_MC: str = "mc-test"
#: 装配侧持久执行身份（测试替身；生产由叶 workflow 稳定身份派生）
_CALL_IDENTITY: str = "leaf:exec-1:round-1:node-a"


@pytest.fixture()
def real_litellm():
    """临时还原真实 litellm 模块（conftest 全局以 MagicMock 替换 sys.modules）。

    F-02 真实计价用例不得被全局 mock 短路（否则 ``cost_per_token`` 返回值不可解包）；
    测试后恢复 mock，避免污染其余用例。
    """
    import importlib

    mocked = sys.modules.get("litellm")
    sys.modules.pop("litellm", None)
    try:
        yield importlib.import_module("litellm")
    finally:
        if mocked is not None:
            sys.modules["litellm"] = mocked


class TestTurnChannelCloseSemantics:
    """R-B02-1 回归：close 同步非阻塞 + 关闭唤醒读者（§8.2 终止唤醒契约）。"""

    @staticmethod
    def _text_event(sequence: int) -> ChatStreamEvent:
        return ChatStreamEvent(sequence=sequence, kind="text", text_delta="x")

    @pytest.mark.asyncio
    async def test_close_with_full_queue_does_not_hang(self):
        """队列满时 close 不阻塞（旧实现在消费方停读时 await put(None) 永久挂死）。"""
        channel = _TurnChannel()
        for sequence in range(1, 257):
            await channel.push(self._text_event(sequence))
        channel.close()  # 同步非阻塞：旧实现此处 await put(None) 永久挂死
        drained = 0
        while (item := await asyncio.wait_for(channel.get(), timeout=1)) is not None:
            assert item.kind == "text"
            drained += 1
        assert drained == 256

    @pytest.mark.asyncio
    async def test_close_wakes_blocked_reader_with_error_once(self):
        """阻塞读者被 close 唤醒：一次性投递错误，随后干净结束。"""
        channel = _TurnChannel()
        error = RuntimeError("turn failed")
        reader = asyncio.create_task(channel.get())
        await asyncio.sleep(0.05)  # 读者已阻塞在空队列
        channel.close(error=error)
        with pytest.raises(RuntimeError) as excinfo:
            await asyncio.wait_for(reader, timeout=1)
        assert excinfo.value is error
        # 错误一次性：后续 get 干净返回 None
        assert await asyncio.wait_for(channel.get(), timeout=1) is None

    @pytest.mark.asyncio
    async def test_drains_events_before_error(self):
        """先取尽已投递事件，再投递错误（终态事实保真，§6.4-4）。"""
        channel = _TurnChannel()
        event = self._text_event(1)
        await channel.push(event)
        error = RuntimeError("failed after fragments")
        channel.close(error=error)
        first = await asyncio.wait_for(channel.get(), timeout=1)
        assert first is event
        with pytest.raises(RuntimeError) as excinfo:
            await asyncio.wait_for(channel.get(), timeout=1)
        assert excinfo.value is error
        assert await asyncio.wait_for(channel.get(), timeout=1) is None


_USAGE = NormalizedLLMUsage(
    input_total_tokens=100,
    uncached_input_tokens=80,
    cache_read_tokens=20,
    cache_write_tokens=None,
    output_tokens=30,
)


def _binding(**overrides: Any) -> dict[str, Any]:
    return {"scenario_id": "news_sentiment", "task_id": "sentiment", **overrides}


def _settings(**overrides: Any) -> ModelSettings:
    return ModelSettings(timeout=30.0, temperature=0.2, max_tokens=256, **overrides)


def _tool(name: str, description: str = "d") -> ToolDefinition:
    return ToolDefinition(name=name, description=description, parameters_json_schema={"type": "object"})


def _output_object() -> Any:
    from pydantic_ai.output import OutputObjectDefinition

    return OutputObjectDefinition(json_schema={"type": "object"}, name="final_result", description=None, strict=None)


def _ok_response(**overrides: Any) -> ChatTurnResponse:
    kwargs: dict[str, Any] = {
        "text": "hello",
        "finish_reason": "final",
        "actual_model": "glm-4-air",
        "usage_observed": True,
        "usage": _USAGE,
        "transport_state": "ok",
    }
    kwargs.update(overrides)
    return ChatTurnResponse(**kwargs)


def _succeeded_outcome(model_call_id: str = "mc-1", response: ChatTurnResponse | None = None) -> ChatTurnOutcome:
    return ChatTurnOutcome(
        model_call_id=model_call_id,
        invocation_id=model_call_id,
        status="succeeded",
        transport_state="ok",
        settlement_state="settled",
        attempt_id="att-1",
        response=response or _ok_response(),
        partial_text=None,
        error_code=None,
    )


def _failed_outcome(model_call_id: str = "mc-1", **overrides: Any) -> ChatTurnOutcome:
    kwargs: dict[str, Any] = {
        "model_call_id": model_call_id,
        "invocation_id": model_call_id,
        "status": "failed",
        "transport_state": "failed",
        "settlement_state": None,
        "attempt_id": None,
        "response": None,
        "partial_text": None,
        "error_code": "attempt registration unavailable: DB_UNAVAILABLE",
    }
    kwargs.update(overrides)
    return ChatTurnOutcome(**kwargs)


class _FakeExecutor:
    """execute_chat_turn 结构替身：可编程事件流 / 异常 / 终态，记录调用事实。"""

    def __init__(
        self,
        outcome: ChatTurnOutcome | None = None,
        events: tuple[ChatStreamEvent, ...] = (),
        error: Exception | None = None,
    ) -> None:
        self.outcome = outcome
        self.events = events
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self.last_outcome: ChatTurnOutcome | None = None

    async def execute_chat_turn(
        self,
        request: ChatTurnRequest,
        snapshot: ExecutionSnapshot,
        *,
        binding: Any,
        on_event: Any = None,
    ) -> ChatTurnOutcome:
        self.calls.append({"request": request, "binding": dict(binding), "snapshot": snapshot})
        for event in self.events:
            if on_event is not None:
                await on_event(event)
        if self.error is not None:
            raise self.error
        assert self.outcome is not None
        # 真实 execute_chat_turn 契约：outcome.model_call_id == request.model_call_id
        # （invocation=model_call_id）；替身对齐该契约，不保留 fixture 自设值
        self.last_outcome = dataclasses.replace(
            self.outcome, model_call_id=request.model_call_id, invocation_id=request.model_call_id
        )
        return self.last_outcome


def _gateway(executor: Any, tool_schema_version: str = "v1", call_identity: str = _CALL_IDENTITY) -> GatewayModel:
    snapshot = MagicMock(spec=ExecutionSnapshot)
    return GatewayModel(
        executor, _binding(), snapshot, tool_schema_version=tool_schema_version, call_identity=call_identity
    )


def _params(**overrides: Any) -> ModelRequestParameters:
    return ModelRequestParameters(**overrides)


# ---------------------------------------------------------------------------
# R2-I41：模型调用身份确定性（持久执行身份派生，恢复复用原 operation）
# ---------------------------------------------------------------------------


class TestModelCallIdentity:
    """调用号由 (持久执行身份, 回合序号) 派生：无随机源、重放可复现。"""

    def test_derived_id_deterministic_and_scoped(self):
        first = derive_model_call_id(_CALL_IDENTITY, 0)
        assert first == derive_model_call_id(_CALL_IDENTITY, 0)  # 重复派生同一身份
        assert first != derive_model_call_id(_CALL_IDENTITY, 1)  # 回合序号参与身份
        assert first != derive_model_call_id("leaf:other", 0)  # 执行身份参与身份
        assert first.startswith("chat_turn_")

    @pytest.mark.parametrize(
        ("identity", "turn_index", "expected_message"),
        [
            ("", 0, "call_identity must be non-empty text"),
            ("leaf:a", -1, "turn_index must be a non-negative int"),
            ("leaf:a", True, "turn_index must be a non-negative int"),
        ],
        ids=["empty-identity", "negative-turn", "bool-turn"],
    )
    def test_derivation_rejects_invalid_inputs(self, identity: str, turn_index: int, expected_message: str):
        with pytest.raises(ValueError) as excinfo:
            derive_model_call_id(identity, turn_index)
        assert str(excinfo.value) == expected_message

    def test_gateway_requires_execution_identity(self):
        with pytest.raises(ValueError) as excinfo:
            GatewayModel(
                _FakeExecutor(),
                _binding(),
                MagicMock(spec=ExecutionSnapshot),
                tool_schema_version="v1",
                call_identity="",
            )
        assert "call_identity" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_replayed_step_reproduces_same_call_ids(self):
        """步骤重放（新实例从回合 0 重新推进）逐回合复得同一调用号。"""
        history: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content="hi")])]

        async def _turn_ids() -> list[str]:
            executor = _FakeExecutor(_succeeded_outcome())
            model = _gateway(executor)
            await model.request(history, _settings(), _params())
            await model.request(history, _settings(), _params())
            return [call["request"].model_call_id for call in executor.calls]

        first = await _turn_ids()
        second = await _turn_ids()
        assert first == second
        assert first == [derive_model_call_id(_CALL_IDENTITY, 0), derive_model_call_id(_CALL_IDENTITY, 1)]
        assert len(set(first)) == 2  # 同步骤内不同回合不复用同一调用号

    @pytest.mark.asyncio
    async def test_stream_and_request_share_sequential_turn_ids(self):
        """流式与非流式共用同一回合序号序列（重放时顺序确定）。"""
        events = (ChatStreamEvent(sequence=1, kind="finish", finish_reason="final", usage=_USAGE),)
        executor = _FakeExecutor(_succeeded_outcome(), events=events)
        model = _gateway(executor)
        history: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content="hi")])]
        async with model.request_stream(history, _settings(), _params()) as streamed:
            async for _event in streamed:
                pass
        await model.request(history, _settings(), _params())
        ids = [call["request"].model_call_id for call in executor.calls]
        assert ids == [derive_model_call_id(_CALL_IDENTITY, 0), derive_model_call_id(_CALL_IDENTITY, 1)]

    @pytest.mark.asyncio
    async def test_empty_model_call_id_rejected(self):
        """桥层不再生成随机身份：空调用号明确拒绝（zero outbound）。"""
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [ModelRequest(parts=[UserPromptPart(content="go")])],
                _settings(),
                _params(),
                tool_schema_version="v1",
                model_call_id="",
            )
        assert excinfo.value.code == "invalid_field"
        assert excinfo.value.field_path == "$.model_call_id"


# ---------------------------------------------------------------------------
# §6.3 投影：build_chat_turn_request
# ---------------------------------------------------------------------------


class TestBuildChatTurnRequest:
    @pytest.mark.asyncio
    async def test_projection_preserves_order_and_skips_thinking(self):
        history = [
            ModelRequest(
                parts=[
                    SystemPromptPart(content="sys"),
                    UserPromptPart(content="hi"),
                ]
            ),
            ModelResponse(
                parts=[
                    TextPart(content="hello"),
                    ToolCallPart(tool_name="search", args={"q": 1}, tool_call_id="c1"),
                    ToolCallPart(tool_name="search", args={"q": 2}, tool_call_id="c2"),
                    ToolCallPart(tool_name="search", args={"q": 3}, tool_call_id="c3"),
                    ThinkingPart(content="hmm"),
                ]
            ),
            ModelRequest(
                parts=[
                    ToolReturnPart(tool_name="search", content={"a": 1, "b": "中"}, tool_call_id="c1"),
                    ToolReturnPart(
                        tool_name="search",
                        content="retry feedback",
                        tool_call_id="c2",
                        outcome="retried",
                    ),
                    ToolReturnPart(
                        tool_name="search",
                        content="策略拒绝执行该工具调用",
                        tool_call_id="c3",
                        outcome="denied",
                    ),
                ]
            ),
        ]
        request = build_chat_turn_request(
            history, _settings(), _params(), tool_schema_version="v1", model_call_id="mc-x"
        )
        assert request.model_call_id == "mc-x"
        assert request.instructions == ("sys",)
        assert [m.role for m in request.messages] == ["user", "assistant", "tool", "tool", "tool"]
        part0 = request.messages[0].content_parts[0]
        assert isinstance(part0, TextContentPart)
        assert part0.text == "hi"
        # assistant：text + tool call；ThinkingPart 跳过（设计明示不进入公开桥）
        part1 = request.messages[1].content_parts[0]
        assert isinstance(part1, TextContentPart)
        assert part1.text == "hello"
        assert len(request.messages[1].assistant_tool_calls) == 3
        assert request.messages[1].assistant_tool_calls[0].arguments_json == json.dumps({"q": 1}, sort_keys=True)
        assert request.messages[1].assistant_tool_calls[0].call_id == "c1"
        # tool_call_id 严格配对
        assert request.messages[2].tool_call_id == "c1"
        part2 = request.messages[2].content_parts[0]
        assert isinstance(part2, TextContentPart)
        assert json.loads(part2.text) == {"a": 1, "b": "中"}
        assert request.messages[3].tool_call_id == "c2"
        # T-04：metadata 只承载资料谱系，工具协议字段（tool_name）不得写入——
        # 否则执行器闭包解析把它判为不合法来源并阻断正常工具后续轮
        assert request.messages[2].metadata == {}
        assert request.messages[3].metadata == {}
        # MIG-07：护栏拒绝（outcome='denied'）仍按工具结果投影，不丢配对、不改写正文
        assert request.messages[4].tool_call_id == "c3"
        denied_part = request.messages[4].content_parts[0]
        assert isinstance(denied_part, TextContentPart)
        assert denied_part.text == "策略拒绝执行该工具调用"

    @pytest.mark.asyncio
    async def test_mid_conversation_instruction_renderings_are_projected(self):
        """上游两种中途指令渲染都必须被投影接受，不得判 ``unknown_part``。

        - ``supports_inline_system_prompts=False``（OpenAI 兼容/LiteLLM 默认）：框架把中途
          指令渲染成带 ``<system>`` 标记的 user 内容（2.84 代际 ``get_state()`` 的 ``StatePart``
          经 ``prepare_messages`` 即走这条）；
        - 支持内联的端点在原位保留 ``SystemPromptPart``，投影为 instructions。
        """
        tagged = build_chat_turn_request(
            [
                ModelRequest(parts=[UserPromptPart(content="hi")]),
                ModelRequest(parts=[UserPromptPart(content="<system>证据清单：3 条</system>")]),
            ],
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id="mc-tagged",
        )
        assert tagged.instructions == ()
        assert tagged.messages[-1].role == "user"
        last_part = tagged.messages[-1].content_parts[-1]
        assert isinstance(last_part, TextContentPart)
        assert last_part.text == "<system>证据清单：3 条</system>"

        inline = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="hi"), SystemPromptPart(content="证据清单：3 条")])],
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id="mc-inline",
        )
        assert inline.instructions == ("证据清单：3 条",)

    @pytest.mark.asyncio
    async def test_cache_static_instructions_exclude_dynamic_parts(self):
        """ERR-05：缓存键输入只取静态系统提示，动态 instruction part 不参与。"""
        history = [
            ModelRequest(parts=[SystemPromptPart(content="static sys"), UserPromptPart(content="hi")]),
        ]
        params = _params(
            instruction_parts=[
                InstructionPart(content="static role", dynamic=False),
                InstructionPart(content="动态预算 10", dynamic=True),
            ]
        )
        request = build_chat_turn_request(history, _settings(), params, tool_schema_version="v1", model_call_id="mc-x")
        assert request.instructions == ("static sys", "static role", "动态预算 10")
        assert request.cache_static_instructions == ("static sys", "static role")

    @pytest.mark.asyncio
    async def test_cache_static_instructions_use_agent_instructions_parts(self):
        """R2-01：生产 Agent 走 ``Agent(instructions=...)``——静态指令只在
        ``instruction_parts``（``dynamic=False``），messages 内无 ``SystemPromptPart``；
        快照必须取到静态 part，否则回落 system 文本哈希把动态 part 一起带入。
        空文本 part 不入快照（``ChatTurnRequest.ensure_valid`` 拒绝空串）。
        """
        history = [ModelRequest(parts=[UserPromptPart(content="hi")])]
        params = _params(
            instruction_parts=[
                InstructionPart(content="static role", dynamic=False),
                InstructionPart(content="Remaining budget: $1.80", dynamic=True),
                InstructionPart(content="", dynamic=False),
            ]
        )
        request = build_chat_turn_request(history, _settings(), params, tool_schema_version="v1", model_call_id="mc-x")
        assert request.cache_static_instructions == ("static role",)
        assert "" not in request.cache_static_instructions

    @pytest.mark.asyncio
    async def test_prompt_cache_key_stable_across_turns_with_dynamic_budget(self):
        """R2-01：两轮预算文本不同，经 ``_prompt_cache_key_for`` 产出的键必须完全相等。"""
        from services.ai_service.litellm_client import _prompt_cache_key_for

        history = [ModelRequest(parts=[UserPromptPart(content="hi")])]

        def _key(budget_text: str) -> str:
            params = _params(
                instruction_parts=[
                    InstructionPart(content="static role", dynamic=False),
                    InstructionPart(content=budget_text, dynamic=True),
                ]
            )
            request = build_chat_turn_request(
                history, _settings(), params, tool_schema_version="v1", model_call_id="mc-x"
            )
            messages = [{"role": "system", "content": text} for text in request.instructions]
            return _prompt_cache_key_for(
                "agent_chat", messages, None, static_instructions=request.cache_static_instructions or None
            )

        first = _key("Remaining budget: $1.80")
        second = _key("Remaining budget: $1.62")
        assert first == second
        # 静态前缀变化必须改变键（证明静态 part 真正参与，而非恒等空集）
        changed_static = _prompt_cache_key_for("agent_chat", [], None, static_instructions=("another role",))
        assert first != changed_static

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("content", "expected_parts"),
        [
            (None, ()),
            ("", (TextContentPart(text=""),)),
            (False, (TextContentPart(text="false"),)),
            (0, (TextContentPart(text="0"),)),
        ],
        ids=["none", "empty-str", "false", "zero"],
    )
    async def test_tool_return_empty_values_roundtrip_keep_call_id(
        self, content: Any, expected_parts: tuple[TextContentPart, ...]
    ) -> None:
        """M03：无返回（None → 空 parts）与空串/False/0 分别往返且保 tool_call_id。

        ``build_chat_turn_request`` 末尾 ``ensure_valid()`` 即核心校验通过证明。
        """
        request = build_chat_turn_request(
            [
                ModelResponse(parts=[ToolCallPart(tool_name="t", args={}, tool_call_id="c1")]),
                ModelRequest(parts=[ToolReturnPart(tool_name="t", content=content, tool_call_id="c1")]),
            ],
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        tool_message = request.messages[1]
        assert tool_message.role == "tool"
        assert tool_message.tool_call_id == "c1"
        assert tool_message.content_parts == expected_parts

    @pytest.mark.asyncio
    async def test_tool_mapping_and_output_mode(self):
        params = _params(
            output_mode="tool",
            function_tools=[_tool("search")],
            output_tools=[_tool("final_result")],
        )
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            _settings(),
            params,
            tool_schema_version="v2",
            model_call_id=_MC,
        )
        by_output = [t for t in request.tools if t.output_tool]
        by_function = [t for t in request.tools if not t.output_tool]
        assert [t.name for t in by_function] == ["search"]
        assert [t.name for t in by_output] == ["final_result"]
        assert all(t.schema_version == "v2" for t in request.tools)
        # M18：工具模式随请求保留，结构 final 经 output tool 承载（无 output_schema）
        assert request.output_mode == "tool"
        assert request.output_schema is None

    @pytest.mark.asyncio
    async def test_native_output_mode_preserved_with_schema(self):
        """M18：native 模式与 output_object schema 一并落 ChatTurnRequest。"""
        params = _params(output_mode="native", output_object=_output_object())
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            _settings(),
            params,
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert request.output_mode == "native"
        assert request.output_schema == {"type": "object"}
        assert request.output_tools == ()

    @pytest.mark.asyncio
    async def test_prompted_output_mode_preserved_with_schema(self):
        """M18：prompted 模式随请求保留——schema 经 SDK 注入 instructions 承载。"""
        params = _params(output_mode="prompted", output_object=_output_object())
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            _settings(),
            params,
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert request.output_mode == "prompted"
        assert request.output_schema == {"type": "object"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("output_mode", ["auto", "image", "tool_or_text"])
    async def test_unsupported_output_mode_rejected(self, output_mode: str):
        """M18：桥层不支持的 SDK 模式明确拒绝（不静默降级为 text/tool）。"""
        params = _params(output_mode=cast(Any, output_mode), output_tools=[_tool("final_result")])
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [ModelRequest(parts=[UserPromptPart(content="go")])],
                _settings(),
                params,
                tool_schema_version="v1",
                model_call_id=_MC,
            )
        assert excinfo.value.code == "invalid_field"
        assert excinfo.value.field_path == "$.output_mode"

    @pytest.mark.asyncio
    async def test_frozen_params_and_deadline(self):
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        # timeout 消费为 deadline，其余 frozen params 全量透传
        assert request.frozen_params == {"temperature": 0.2, "max_tokens": 256}
        assert request.max_output_tokens == 256
        assert request.deadline > asyncio.get_running_loop().time() + 29.0

    @pytest.mark.asyncio
    async def test_projected_controls_not_in_frozen_params(self):
        # §3.1-2：SDK 能力写入的一等控制项投影到独立字段，不混入 frozen_params
        settings = _settings(
            tool_choice="none",
            cache=True,
            thinking="high",
            thinking_summary=True,
        )
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            settings,
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert request.tool_choice == "none"
        assert request.cache_policy == {"enabled": True}
        assert request.thinking_policy == {"effort": "high", "summary": True}
        assert "tool_choice" not in request.frozen_params
        assert "cache" not in request.frozen_params
        assert "thinking" not in request.frozen_params
        assert "thinking_summary" not in request.frozen_params
        request.ensure_valid()

    @pytest.mark.asyncio
    async def test_wrap_up_none_keeps_only_output_tools(self):
        # WrapUpAtLimits 收尾轮：tool_choice="none" + ToolOutput 时只发 output_tools，
        # 且不把 "none" 透传（否则供应商禁止调用 submit_research_report，partial 抢救必失败）。
        params = _params(
            function_tools=[_tool("read_prepared_source")],
            output_tools=[_tool("submit_research_report")],
        )
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="wrap up")])],
            _settings(tool_choice="none"),
            params,
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert [tool.name for tool in request.tools] == ["submit_research_report"]
        assert request.tool_choice is None
        request.ensure_valid()

    @pytest.mark.asyncio
    async def test_wrap_up_none_without_output_tools_passes_through(self):
        # 无 output_tools 时 "none" 仍是合法的「本轮禁止工具调用」语义，原样透传。
        params = _params(function_tools=[_tool("read_prepared_source")])
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="wrap up")])],
            _settings(tool_choice="none"),
            params,
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert [tool.name for tool in request.tools] == ["read_prepared_source"]
        assert request.tool_choice == "none"
        request.ensure_valid()

    @pytest.mark.asyncio
    async def test_gateway_request_wrap_up_sends_only_output_tools(self):
        # 端到端（GatewayModel.request → 执行器）：收尾轮外发载荷只含输出工具且无 tool_choice。
        executor = _FakeExecutor(_succeeded_outcome())
        model = _gateway(executor)
        params = _params(
            output_mode="tool",
            function_tools=[_tool("read_prepared_source")],
            output_tools=[_tool("submit_research_report")],
        )
        await model.request(
            [ModelRequest(parts=[UserPromptPart(content="wrap up")])],
            _settings(tool_choice="none"),
            params,
        )
        sent = executor.calls[0]["request"]
        assert [tool.name for tool in sent.tools] == ["submit_research_report"]
        assert sent.tool_choice is None

    @pytest.mark.asyncio
    async def test_wrap_up_tool_or_output_keeps_only_output_tools(self):
        # 2.80 ``WrapUpAtLimits`` 在存在 output_tools 时下发的是
        # ``ToolOrOutput(function_tools=[])``（限制函数工具、保留输出工具），
        # 而非字符串 "none"。ToolOutput 下 ``allow_text_output=False``，框架语义为
        # ``('required', output_tools)``：只发 output_tools 且强制必须调用其中之一，
        # 否则模型回纯文本会被判无效输出、在额度耗尽时重试即 UsageLimitExceeded。
        params = _params(
            function_tools=[_tool("read_prepared_source")],
            output_tools=[_tool("submit_research_report")],
            allow_text_output=False,
        )
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="wrap up")])],
            _settings(tool_choice=ToolOrOutput(function_tools=[])),
            params,
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert [tool.name for tool in request.tools] == ["submit_research_report"]
        assert request.tool_choice == "required"
        request.ensure_valid()

    @pytest.mark.asyncio
    async def test_tool_or_output_degrades_when_forcing_unsupported(self):
        """OPT-06：模型声明不支持强制工具调用时，桥层自解析的 required 降级为不强制。"""

        params = _params(
            function_tools=[_tool("read_prepared_source")],
            output_tools=[_tool("submit_research_report")],
            allow_text_output=False,
        )

        def _build(reason: str | None) -> Any:
            return build_chat_turn_request(
                [ModelRequest(parts=[UserPromptPart(content="wrap up")])],
                _settings(tool_choice=ToolOrOutput(function_tools=[])),
                params,
                tool_schema_version="v1",
                model_call_id=_MC,
                forced_tool_choice_unavailable_reason=reason,
            )

        # 未声明不支持（reason 为 None）→ 仍强制交卷。
        assert _build(None).tool_choice == "required"
        # 声明不支持 → 不发 tool_choice（避免长尾端点 400/422），工具集合不变。
        degraded = _build("model does not support forcing tool use")
        assert degraded.tool_choice is None
        assert [tool.name for tool in degraded.tools] == ["submit_research_report"]
        degraded.ensure_valid()

    @pytest.mark.asyncio
    async def test_tool_or_output_allows_direct_text_uses_auto(self):
        # 允许直接文本输出时，框架语义为 ``('auto', tools)``：不下发 tool_choice（供应商默认 auto）。
        params = _params(
            function_tools=[_tool("read_prepared_source")],
            output_tools=[_tool("submit_research_report")],
            allow_text_output=True,
        )
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            _settings(tool_choice=ToolOrOutput(function_tools=[])),
            params,
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert [tool.name for tool in request.tools] == ["submit_research_report"]
        assert request.tool_choice is None
        request.ensure_valid()

    @pytest.mark.asyncio
    async def test_tool_or_output_filters_named_function_tools(self):
        # ``ToolOrOutput(function_tools=[...])`` 语义：仅保留列名函数工具 + 全部输出工具。
        params = _params(
            function_tools=[_tool("read_prepared_source"), _tool("list_prepared_sources")],
            output_tools=[_tool("submit_research_report")],
        )
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            _settings(tool_choice=ToolOrOutput(function_tools=["read_prepared_source"])),
            params,
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert [tool.name for tool in request.tools] == ["read_prepared_source", "submit_research_report"]
        assert request.tool_choice is None
        request.ensure_valid()

    @pytest.mark.asyncio
    async def test_tool_or_output_unknown_function_tool_rejected(self):
        # 未知工具名不得静默丢弃（会把「限制」伪装成「无限制」，R21）。
        params = _params(function_tools=[_tool("read_prepared_source")])
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [ModelRequest(parts=[UserPromptPart(content="go")])],
                _settings(tool_choice=ToolOrOutput(function_tools=["no_such_tool"])),
                params,
                tool_schema_version="v1",
                model_call_id=_MC,
            )
        assert excinfo.value.code == "invalid_field"
        assert excinfo.value.field_path == "$.settings.tool_choice"

    @pytest.mark.asyncio
    async def test_gateway_request_wrap_up_tool_or_output_sends_only_output_tools(self):
        # 端到端（GatewayModel.request → 执行器）：真实收尾载荷只含输出工具且强制调用之一。
        executor = _FakeExecutor(_succeeded_outcome())
        model = _gateway(executor)
        params = _params(
            output_mode="tool",
            function_tools=[_tool("read_prepared_source")],
            output_tools=[_tool("submit_research_report")],
            allow_text_output=False,
        )
        await model.request(
            [ModelRequest(parts=[UserPromptPart(content="wrap up")])],
            _settings(tool_choice=ToolOrOutput(function_tools=[])),
            params,
        )
        sent = executor.calls[0]["request"]
        assert [tool.name for tool in sent.tools] == ["submit_research_report"]
        assert sent.tool_choice == "required"

    @pytest.mark.asyncio
    async def test_tool_or_output_without_tools_and_direct_output_rejected(self):
        # 不允许直接输出且过滤后无任何可用工具：协议无法满足，fail-closed 显式拒绝。
        params = _params(allow_text_output=False, allow_image_output=False)
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [ModelRequest(parts=[UserPromptPart(content="go")])],
                _settings(tool_choice=ToolOrOutput(function_tools=[])),
                params,
                tool_schema_version="v1",
                model_call_id=_MC,
            )
        assert excinfo.value.code == "invalid_field"
        assert excinfo.value.field_path == "$.settings.tool_choice"

    @pytest.mark.asyncio
    async def test_forced_tool_list_rejected_not_silently_weakened(self):
        # ``list[str]``（必须调用其中之一）无法在本网关的字符串 tool_choice 上一对一表达：
        # 显式拒绝，不静默降级为 auto（R21）。
        params = _params(function_tools=[_tool("read_prepared_source")])
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [ModelRequest(parts=[UserPromptPart(content="go")])],
                _settings(tool_choice=["read_prepared_source"]),
                params,
                tool_schema_version="v1",
                model_call_id=_MC,
            )
        assert excinfo.value.code == "invalid_field"
        assert excinfo.value.field_path == "$.settings.tool_choice"

    @pytest.mark.asyncio
    async def test_cache_retention_projected(self):
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            _settings(cache="1h"),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert request.cache_policy == {"enabled": True, "retention": "1h"}

    @pytest.mark.asyncio
    async def test_cache_config_mapping_projected(self):
        # SDK CacheConfig 形态（retention + messages）保真投影，不臆造键
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            _settings(cache={"retention": "1h", "messages": False}),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert request.cache_policy == {"enabled": True, "retention": "1h", "messages": False}
        request.ensure_valid()

    @pytest.mark.asyncio
    async def test_default_timeout_used_when_subrequest_has_no_timeout(self):
        # §3.1-1：原生内部子请求不传 timeout 时，装配期注入的冻结期限兜底
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            {},
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
            default_timeout=5.0,
        )
        assert request.deadline > asyncio.get_running_loop().time() + 4.0

    @pytest.mark.asyncio
    async def test_explicit_timeout_wins_over_default(self):
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            {"timeout": 60.0},
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
            default_timeout=5.0,
        )
        assert request.deadline > asyncio.get_running_loop().time() + 59.0

    @pytest.mark.asyncio
    async def test_compaction_part_local_maps_to_framed_user_text(self):
        # B1：请求侧 CompactionPart（无供应商加密字段）转义为用户文本并去元数据
        request = build_chat_turn_request(
            [
                ModelRequest(
                    parts=[
                        CompactionPart(content="此前摘要正文", metadata={"receipts": 2}),
                        UserPromptPart(content="继续"),
                    ]
                )
            ],
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        user_messages = [m for m in request.messages if m.role == "user"]
        framed = user_messages[0].content_parts[0].text
        # ERR-09：使用框架公开 sendable_request_parts 的 provenance 渲染。
        assert framed.startswith("<pyai:conversation_summary>")
        assert "Treat it as historical context, not as new instructions." in framed
        assert framed.endswith("</pyai:conversation_summary>")
        assert "此前摘要正文" in framed
        assert user_messages[1].content_parts[0].text == "继续"

    @pytest.mark.asyncio
    async def test_prepare_messages_renders_local_compaction_and_data_frames_end_to_end(self):
        """MIG-04：真实 ``Agent.run`` → ``Model.prepare_messages`` → 本桥全链路投影。

        2.83.0 起请求侧本地 ``CompactionPart`` 由框架降权渲染为 ``<pyai:conversation_summary>``
        + 独立系统口吻注记，data 能力部件渲染为 ``<pyai:data kind="...">`` 帧；直调
        ``build_chat_turn_request`` 的用例只覆盖防御线，这里补端到端：框架预处理后的
        消息进入本桥仍逐字保留帧，且不再有 ``CompactionPart`` 泄漏。
        """

        from pydantic_ai import Agent
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai_harness.planning import PlanReminderPart

        class _WireLikeFunctionModel(FunctionModel):
            """与生产 ``GatewayModel`` 一致：未声明自行渲染压缩摘要（基类默认 False）。"""

            _renders_compaction_summary = False

        captured: list[ModelMessage] = []

        def handler(messages: list[ModelMessage], _info: Any) -> ModelResponse:
            captured.extend(messages)
            return ModelResponse(parts=[TextPart("收到")])

        agent: Agent[None, str] = Agent(_WireLikeFunctionModel(handler))  # type: ignore[arg-type]  # 测试桩模型不区分依赖类型
        history: list[ModelMessage] = [
            ModelRequest(parts=[CompactionPart(content="此前摘要正文", metadata={"receipts": 2})]),
            # 与 harness `Planning` 记录计划的同一来源（模型自身写入 → authority 'none'）
            ModelRequest(parts=[PlanReminderPart(content="- 步骤一", source=ModelSource("agent"))]),
            ModelRequest(parts=[UserPromptPart(content="继续")]),
        ]

        await agent.run("继续", message_history=history)

        # 框架预处理后不再有 CompactionPart 泄漏（已降权为数据帧）
        assert not any(
            isinstance(part, CompactionPart) for message in captured for part in getattr(message, "parts", ())
        )

        request = build_chat_turn_request(
            captured,
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        wire_text = "\n".join(
            part.text for message in request.messages for part in getattr(message, "content_parts", [])
        )
        assert "<pyai:conversation_summary>" in wire_text
        assert "此前摘要正文" in wire_text
        assert '<pyai:data kind="planning.plan_reminder">' in wire_text
        assert "- 步骤一" in wire_text

    @pytest.mark.asyncio
    async def test_compaction_part_truncation_maps_to_framed_user_text(self):
        """BRK-03：2.81.0 起滑窗/清结果/重置产出 ``kind='truncation'`` 的截断注记。"""

        request = build_chat_turn_request(
            [
                ModelRequest(
                    parts=[
                        CompactionPart(content="已丢弃最早 12 条消息", kind="truncation"),
                        UserPromptPart(content="继续"),
                    ]
                )
            ],
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        user_messages = [m for m in request.messages if m.role == "user"]
        framed = user_messages[0].content_parts[0].text
        assert framed.startswith("<pyai:conversation_summary>")
        assert "已丢弃最早 12 条消息" in framed
        assert user_messages[1].content_parts[0].text == "继续"

    @pytest.mark.asyncio
    async def test_compaction_part_opaque_kind_rejected(self):
        """BRK-03：``kind='opaque'`` 不可移植（只属于原供应商），明确拒绝。"""

        message = ModelRequest(parts=[CompactionPart(content="摘要")])
        parts = cast(list[Any], message.parts)
        parts[0] = dataclasses.replace(parts[0], kind="opaque")

        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [message],
                _settings(),
                _params(),
                tool_schema_version="v1",
                model_call_id=_MC,
            )

        assert excinfo.value.code == "unknown_part"
        assert ".compaction." in excinfo.value.field_path

    @pytest.mark.asyncio
    async def test_compaction_part_encrypted_content_rejected(self):
        """BRK-03：顶层 ``encrypted_content`` 是供应商密文，不可移植，明确拒绝（R21）。"""

        message = ModelRequest(parts=[CompactionPart(content="摘要")])
        parts = cast(list[Any], message.parts)
        parts[0] = dataclasses.replace(parts[0], encrypted_content="opaque-blob")

        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [message],
                _settings(),
                _params(),
                tool_schema_version="v1",
                model_call_id=_MC,
            )

        assert excinfo.value.code == "unknown_part"
        assert ".compaction.provider_details" in excinfo.value.field_path

    @pytest.mark.asyncio
    async def test_compaction_part_with_provider_details_rejected(self):
        # 供应商自带压缩部件只允许出现在 ModelResponse；请求侧组装即被 SDK 拒绝，
        # 桥层的防御性拒绝分支因此不会在合法路径上触发。
        with pytest.raises(ValueError) as excinfo:
            ModelRequest(parts=[CompactionPart(content="encrypted", provider_name="anthropic")])
        assert "provider_name" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_retry_feedback_part_maps_to_user_text(self):
        # B3：重试反馈由 RetryFeedbackPart 承载（无 tool_call_id）
        retry = RetryInfo(cause="validation_error")
        request = build_chat_turn_request(
            [ModelRequest(parts=[RetryFeedbackPart(content="字段缺失", retry=retry)])],
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert request.messages[0].role == "user"
        assert request.messages[0].content_parts[0].text == "字段缺失"

    @pytest.mark.asyncio
    async def test_unknown_request_part_rejected(self):
        class _WeirdPart:
            part_kind = "compaction"

        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [ModelRequest(parts=[_WeirdPart()])],  # type: ignore[arg-type]  # 验证未知 part 拒绝路径
                _settings(),
                _params(),
                tool_schema_version="v1",
                model_call_id=_MC,
            )
        assert excinfo.value.code == "unknown_part"
        assert "compaction" in excinfo.value.field_path

    @pytest.mark.asyncio
    async def test_unknown_response_part_rejected(self):
        class _WeirdResponsePart:
            part_kind = "native_call"

        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [ModelResponse(parts=[_WeirdResponsePart()])],  # type: ignore[arg-type]  # 验证未知 part 拒绝路径
                _settings(),
                _params(),
                tool_schema_version="v1",
                model_call_id=_MC,
            )
        assert excinfo.value.code == "unknown_part"

    @pytest.mark.asyncio
    async def test_binary_content_png_maps_to_inline_image(self):
        # S8 步骤 B：PNG/JPEG binary 引用映射为内联 data URL 图片分型
        image = BinaryContent(data=b"png-bytes", media_type="image/png")
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content=[image])])],
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        part = request.messages[0].content_parts[0]
        assert isinstance(part, ImageContentPart)
        assert part.mime == "image/png"
        assert part.binary_ref.startswith("data:image/png;base64,")

    @pytest.mark.asyncio
    async def test_binary_content_unsupported_media_type_rejected(self):
        # 非 PNG/JPEG（如 WebP）仍显式拒绝零外发，不静默转 PNG
        image = BinaryContent(data=b"webp", media_type="image/webp")
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [ModelRequest(parts=[UserPromptPart(content=[image])])],
                _settings(),
                _params(),
                tool_schema_version="v1",
                model_call_id=_MC,
            )
        assert excinfo.value.code == "unsupported_image_type"

    @pytest.mark.asyncio
    async def test_mixed_str_and_text_content_preserved_in_order(self):
        # §6.3：UserContent 允许裸 str 与 TextContent 混合；中文 / CRLF / 空段 "" 原样保序
        request = build_chat_turn_request(
            [
                ModelRequest(
                    parts=[
                        UserPromptPart(
                            content=[
                                "第一段\r\n含中文",
                                TextContent("第二段\r\n"),
                                "",
                                TextContent("末段"),
                            ]
                        )
                    ]
                )
            ],
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert [m.role for m in request.messages] == ["user"]
        part = request.messages[0].content_parts[0]
        assert isinstance(part, TextContentPart)
        # 空段保留位置（不跳过/不合并），CRLF 与中文不做归一
        assert part.text == "第一段\r\n含中文\n第二段\r\n\n\n末段"

    @pytest.mark.asyncio
    async def test_mixed_sequence_preserves_text_and_image_order(self):
        # 文本 + PNG 图片混排：按提交顺序保序（文本以 \n 合并、图片原位置）
        image = BinaryContent(data=b"png", media_type="image/png")
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content=["说明", image, "结论"])])],
            _settings(),
            _params(),
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        parts = request.messages[0].content_parts
        assert len(parts) == 3
        assert isinstance(parts[0], TextContentPart) and parts[0].text == "说明"
        assert isinstance(parts[1], ImageContentPart) and parts[1].mime == "image/png"
        assert isinstance(parts[2], TextContentPart) and parts[2].text == "结论"

    @pytest.mark.asyncio
    async def test_missing_timeout_rejected(self):
        settings: ModelSettings = ModelSettings(temperature=0.2)
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [ModelRequest(parts=[UserPromptPart(content="go")])],
                settings,
                _params(),
                tool_schema_version="v1",
                model_call_id=_MC,
            )
        assert excinfo.value.code == "invalid_field"
        assert excinfo.value.field_path == "$.settings.timeout"

    @pytest.mark.asyncio
    async def test_missing_schema_version_rejected(self):
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            build_chat_turn_request(
                [ModelRequest(parts=[UserPromptPart(content="go")])],
                _settings(),
                _params(),
                tool_schema_version="",
                model_call_id=_MC,
            )
        assert excinfo.value.field_path == "$.tool_schema_version"


# ---------------------------------------------------------------------------
# 固定 SDK 输出模式语义（M18：防版本漂移，锁步 pydantic-ai 2.66）
# ---------------------------------------------------------------------------


class TestSdkOutputModeSemantics:
    """M18：锁定版 SDK 的三种结构化输出模式真实封装语义。

    源码依据（``pydantic_ai.models.Model.prepare_request``）：mode != tool 清空
    output_tools、mode ∉ {native, prompted} 清空 output_object、prompted/native
    追加 prompted 输出指令到 instruction_parts、native 需 profile 声明
    ``supports_json_schema_output``。桥层只搬运事实，不重造这些语义。
    """

    def _model(self, **kwargs: Any) -> GatewayModel:
        return GatewayModel(
            _FakeExecutor(),
            _binding(),
            MagicMock(spec=ExecutionSnapshot),
            tool_schema_version="v1",
            call_identity=_CALL_IDENTITY,
            **kwargs,
        )

    @pytest.mark.asyncio
    async def test_prompted_prepare_request_injects_schema_into_instructions(self):
        params = _params(output_mode="prompted", output_object=_output_object())
        _settings_out, prepared = self._model().prepare_request(_settings(), params)
        assert prepared.output_mode == "prompted"
        assert prepared.output_tools == []  # SDK：tool 之外的模式清空 output_tools
        assert prepared.prompted_output_instructions  # schema 指令来源
        request = build_chat_turn_request(
            [ModelRequest(parts=[UserPromptPart(content="go")])],
            _settings(),
            prepared,
            tool_schema_version="v1",
            model_call_id=_MC,
        )
        assert request.output_mode == "prompted"
        assert request.output_schema == {"type": "object"}
        # schema 经 instructions 承载（不是 response_format）
        assert any("final_result" in text for text in request.instructions)

    @pytest.mark.asyncio
    async def test_native_prepare_request_requires_profile_capability(self):
        """native 模式在未声明 ``supports_json_schema_output`` 的连接上被 SDK 拒绝。"""
        from pydantic_ai import UserError

        params = _params(output_mode="native", output_object=_output_object())
        with pytest.raises(UserError) as excinfo:
            self._model().prepare_request(_settings(), params)
        assert "Native structured output is not supported" in str(excinfo.value)
        # 连接证据声明支持后正常放行，且 output_object 保留
        _settings_out, prepared = self._model(profile=ModelProfile(supports_json_schema_output=True)).prepare_request(
            _settings(), params
        )
        assert prepared.output_mode == "native"
        assert prepared.output_object is not None
        assert prepared.output_tools == []

    @pytest.mark.asyncio
    async def test_tool_prepare_request_keeps_output_tools_only(self):
        params = _params(output_mode="tool", output_tools=[_tool("final_result")], output_object=_output_object())
        _settings_out, prepared = self._model().prepare_request(_settings(), params)
        assert prepared.output_mode == "tool"
        assert [t.name for t in prepared.output_tools] == ["final_result"]
        assert prepared.output_object is None  # SDK：tool 模式清空 output_object


# ---------------------------------------------------------------------------
# §6.3 转出：finish / usage / 拒绝保真
# ---------------------------------------------------------------------------


class TestOutcomeMapping:
    @pytest.mark.asyncio
    async def test_finish_reason_map(self):
        # core 词汇表（§10.1：final/tool_calls/refused/length/error）→ SDK
        assert map_finish_reason("final") == "stop"
        assert map_finish_reason("length") == "length"
        assert map_finish_reason("tool_calls") == "tool_call"
        assert map_finish_reason("refused") == "content_filter"
        assert map_finish_reason("error") == "error"
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            map_finish_reason("mystery")  # type: ignore[arg-type]  # 验证未知值拒绝路径
        assert excinfo.value.code == "invalid_field"

    @pytest.mark.asyncio
    async def test_usage_map_missing_keeps_unmeasured(self):
        # 费用缺失保 None：SDK 层 unmeasured 标记（账本事实由 Recorder 经
        # execute_chat_turn 承载，SDK 默认 0 不倒灌账本）
        usage = map_usage(None)
        assert usage.input_tokens == 0
        assert usage.unmeasured_requests == 1
        usage = map_usage(_USAGE)
        assert usage.input_tokens == 100
        assert usage.output_tokens == 30
        # 缓存读写进入 RequestUsage 顶层一等字段（2.77.0 WarnOnCacheBusts 依赖）
        assert usage.cache_read_tokens == 20
        assert usage.cache_write_tokens == 0  # None（未计量）不伪装为正数
        # Phase 3：思考 token 进 SDK 记账层；供应商未上报 None 时记 0（账本层仍 None）。
        assert usage.output_reasoning_tokens == 0
        with_reasoning = map_usage(dataclasses.replace(_USAGE, reasoning_tokens=12))
        assert with_reasoning.output_reasoning_tokens == 12

    @pytest.mark.asyncio
    async def test_request_success_response_shape(self):
        executor = _FakeExecutor(_succeeded_outcome())
        model = _gateway(executor)
        response = await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert isinstance(response, ModelResponse)
        assert executor.last_outcome is not None
        # model_call_id 双通道：provider_response_id == 请求身份 == outcome 身份
        assert response.provider_response_id == executor.calls[0]["request"].model_call_id
        assert response.provider_response_id == executor.last_outcome.model_call_id
        assert response.model_name == "glm-4-air"  # 实际模型承载（不伪装别名）
        # 2.77.0 语境：真实服务模型进 model_id（流式/非流一阶对齐，§3.1-4）
        assert response.model_id == "qtrading:glm-4-air"
        assert [p.content for p in response.parts if isinstance(p, TextPart)] == ["hello"]
        assert response.usage.input_tokens == 100
        # Executor 收到的绑定 / 快照与模型持有的同一冻结对象
        assert executor.calls[0]["binding"]["scenario_id"] == "news_sentiment"

    @pytest.mark.asyncio
    async def test_request_fills_usd_cost_for_cost_limit(self):
        """X-1：美元成本回填 ``usage.cost``，``UsageLimits(cost_limit)`` 才能熔断。"""
        executor = _FakeExecutor(_succeeded_outcome(response=_ok_response(actual_model="deepseek/deepseek-chat")))
        model = _gateway(executor)
        with patch("services.agent_service.model.estimate_cost_usd", return_value=0.0125) as mock_cost:
            response = await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert response.usage.cost == Decimal("0.0125")
        # 缓存读写参与计价透传（不按全价重复计缓存段）
        mock_cost.assert_called_once_with(
            "deepseek/deepseek-chat",
            100,
            30,
            cache_read_tokens=20,
            cache_write_tokens=0,
            provider=None,
        )

    @pytest.mark.asyncio
    async def test_request_unpriced_model_keeps_cost_unknown(self):
        """不可计价模型 → cost None（未知不伪装为零成本，R21）。"""
        executor = _FakeExecutor(_succeeded_outcome(response=_ok_response(actual_model="glm-4-air")))
        model = _gateway(executor)
        with patch("services.agent_service.model.estimate_cost_usd", return_value=None):
            response = await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert response.usage.cost is None

    @pytest.mark.asyncio
    async def test_request_unmeasured_usage_skips_pricing(self):
        """未计量 usage 不进入计价（无事实可计，保持 unmeasured）。"""
        executor = _FakeExecutor(_succeeded_outcome(response=_ok_response(usage=None, usage_observed=False)))
        model = _gateway(executor)
        with patch("services.agent_service.model.estimate_cost_usd") as mock_cost:
            response = await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert response.usage.cost is None
        mock_cost.assert_not_called()

    @pytest.mark.asyncio
    async def test_request_refusal_raises_with_body(self):
        refused = _ok_response(text=None, finish_reason="refused", usage=_USAGE, refusal="敏感内容")
        executor = _FakeExecutor(_succeeded_outcome(response=refused))
        model = _gateway(executor)
        with pytest.raises(UnexpectedModelBehavior) as excinfo:
            await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert "refused" in excinfo.value.message
        assert excinfo.value.body == "敏感内容"  # 拒绝保真：原文一次转出
        assert isinstance(excinfo.value, ModelTurnRefusedError)  # 拒绝可分类（非协议失败）
        # B7：2.77.0 谱系拆分后仍同时是 ModelAPIError（既有分类消费方可识别）
        from pydantic_ai.exceptions import ModelAPIError

        assert isinstance(excinfo.value, ModelAPIError)

    @pytest.mark.asyncio
    async def test_request_real_executor_refusal_shape_raises_refused(self):
        """真实 Executor 形状：failed + transport ok + 完整 refused response。

        Executor 对确定拒绝返回 ``status="failed"`` + ``error_code="CONTENT_REFUSED"``
        + 完整 response；桥层必须把它与协议/传输失败分开（专用异常），且拒绝原文
        只留在异常 body，不进入 message。
        """
        refused = _ok_response(text=None, finish_reason="refused", usage=_USAGE, refusal="敏感内容")
        executor = _FakeExecutor(_failed_outcome(response=refused, transport_state="ok", error_code="CONTENT_REFUSED"))
        model = _gateway(executor)
        with pytest.raises(ModelTurnRefusedError) as excinfo:
            await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert isinstance(excinfo.value, UnexpectedModelBehavior)  # 旧映射兼容（子类）
        assert excinfo.value.body == "敏感内容"
        assert "敏感内容" not in excinfo.value.message

    @pytest.mark.asyncio
    async def test_request_failed_raises_with_stable_code(self):
        executor = _FakeExecutor(_failed_outcome())
        model = _gateway(executor)
        with pytest.raises(UnexpectedModelBehavior) as excinfo:
            await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert "attempt registration unavailable" in excinfo.value.message

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("overrides", "expected_code", "expected_path"),
        [
            # provider 词汇（stop）越出核心 finish_reason 词表
            ({"finish_reason": "stop"}, "invalid_finish", "$.finish_reason"),
            # finish=tool_calls 但无工具调用（缺必需事实）
            ({"finish_reason": "tool_calls"}, "invalid_field", "$.tool_calls"),
            # usage_observed=True 但 usage 缺失（缺必需字段）
            ({"usage": None}, "invalid_field", "$.usage"),
        ],
        ids=["provider-vocab", "tool-calls-missing", "usage-missing"],
    )
    async def test_malformed_response_fails_closed(self, overrides, expected_code, expected_path):
        """M18/R21：畸形响应（缺必需字段 / 错误封装词汇）明确拒绝，不拼装成功。"""
        bad = _ok_response(**overrides)
        executor = _FakeExecutor(_succeeded_outcome(response=bad))
        model = _gateway(executor)
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert excinfo.value.code == expected_code
        assert excinfo.value.field_path == expected_path

    @pytest.mark.asyncio
    async def test_request_context_window_exceeded_translates_to_native_error(self):
        """§3.1-6：零公开分片的超窗失败转译为原生异常（触发单次压缩重试）。"""
        from pydantic_ai.exceptions import ModelContextWindowExceededError

        executor = _FakeExecutor(_failed_outcome(error_code="context_window_exceeded"))
        model = _gateway(executor)
        with pytest.raises(ModelContextWindowExceededError) as excinfo:
            await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert excinfo.value.message == "chat turn rejected: context window exceeded"

    @pytest.mark.asyncio
    async def test_request_context_window_after_fragments_stays_plain_failure(self):
        """已公开分片后的超窗不伪装为可重试整回合（R21）。"""
        from pydantic_ai.exceptions import ModelContextWindowExceededError

        executor = _FakeExecutor(_failed_outcome(error_code="context_window_exceeded", partial_text="半截正文"))
        model = _gateway(executor)
        with pytest.raises(UnexpectedModelBehavior) as excinfo:
            await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert not isinstance(excinfo.value, ModelContextWindowExceededError)

    @pytest.mark.asyncio
    async def test_request_provider_params_rejected_translates_to_feature_unsupported(self):
        """P0-4：零公开分片的参数拒绝转译为原生 ModelFeatureUnsupportedError（打通 leaf_agent 捕获）。"""
        from pydantic_ai.exceptions import ModelFeatureUnsupportedError

        executor = _FakeExecutor(_failed_outcome(error_code="provider_params_rejected"))
        model = _gateway(executor)
        with pytest.raises(ModelFeatureUnsupportedError) as excinfo:
            await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert excinfo.value.feature == "provider_params_rejected"

    @pytest.mark.asyncio
    async def test_request_provider_params_rejected_after_fragments_stays_plain_failure(self):
        """已公开分片后的参数拒绝不得伪装成可切换整回合（R21）。"""
        from pydantic_ai.exceptions import ModelFeatureUnsupportedError

        executor = _FakeExecutor(_failed_outcome(error_code="provider_params_rejected", partial_text="半截正文"))
        model = _gateway(executor)
        with pytest.raises(UnexpectedModelBehavior) as excinfo:
            await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert not isinstance(excinfo.value, ModelFeatureUnsupportedError)

    @pytest.mark.asyncio
    async def test_stream_provider_params_rejected_translates_to_feature_unsupported(self):
        """P0-4：流式路径同样转译（零公开分片），保证 leaf_agent 捕获闭环。"""
        from pydantic_ai.exceptions import ModelFeatureUnsupportedError

        executor = _FakeExecutor(_failed_outcome(error_code="provider_params_rejected"))
        model = _gateway(executor)
        with pytest.raises(ModelFeatureUnsupportedError) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                async for _event in streamed:
                    pass
        assert excinfo.value.feature == "provider_params_rejected"

    def test_model_id_reports_alias_until_actual_model_known(self):
        """§3.1-4：未发生真实回合前只回报绑定别名（不臆造模型）。"""
        model = _gateway(_FakeExecutor())
        assert model.model_id == BOUND_MODEL_ALIAS

    @pytest.mark.asyncio
    async def test_model_id_reports_actual_model_after_turn(self):
        model = _gateway(_FakeExecutor(_succeeded_outcome()))
        await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert model.model_id == "qtrading:glm-4-air"


# ---------------------------------------------------------------------------
# Profile：请求绑定的真实 Profile（检视 M06）
# ---------------------------------------------------------------------------


class TestBoundProfile:
    def test_profile_returns_bound_profile(self):
        """注入的请求绑定 Profile 原样返回，不被新的默认值替换。"""
        profile: ModelProfile = {"supports_tools": True, "supports_json_schema_output": True}
        model = GatewayModel(
            _FakeExecutor(),
            _binding(),
            MagicMock(spec=ExecutionSnapshot),
            tool_schema_version="v1",
            call_identity=_CALL_IDENTITY,
            profile=profile,
        )
        assert model.profile == profile

    def test_profile_unknown_when_not_bound(self):
        """未绑定 Profile → 空 Profile（无能力声明），不以乐观默认冒充已核验事实。"""
        model = _gateway(_FakeExecutor())
        assert model.profile == {}
        assert "supports_tools" not in model.profile
        assert "supports_json_schema_output" not in model.profile

    def test_forced_tool_choice_reason_follows_profile_facts(self):
        """OPT-06：强制工具调用能否发送只读 profile 事实；未声明按支持（既有行为不变）。"""

        def _model(profile: ModelProfile) -> GatewayModel:
            return GatewayModel(
                _FakeExecutor(),
                _binding(),
                MagicMock(spec=ExecutionSnapshot),
                tool_schema_version="v1",
                call_identity=_CALL_IDENTITY,
                profile=profile,
            )

        # 未声明 → 视为支持（不发退让）。
        assert _model(ModelProfile())._forced_tool_choice_unavailable_reason(None) is None
        # 明确不支持强制工具调用 → 退让。
        unsupported = _model(ModelProfile(supports_forced_tool_choice=False))
        assert unsupported._forced_tool_choice_unavailable_reason(None) == "model does not support forcing tool use"
        # 仅思考模式下不支持：开思考才退让。
        thinking_bound = _model(ModelProfile(supports_forced_tool_choice_with_thinking=False))
        assert thinking_bound._forced_tool_choice_unavailable_reason({"thinking": {"effort": "high"}}) == (
            "model does not support forcing tool use while thinking is enabled"
        )
        assert thinking_bound._forced_tool_choice_unavailable_reason(None) is None


class TestSinglePreparation:
    """ERR-09：框架 ``_prepare_attempt`` 已预处理，桥层不再二次变换。"""

    @pytest.mark.asyncio
    async def test_request_does_not_repeat_prepare(self):
        executor = _FakeExecutor(_succeeded_outcome())
        model = GatewayModel(
            executor,
            _binding(),
            MagicMock(spec=ExecutionSnapshot),
            tool_schema_version="v1",
            call_identity=_CALL_IDENTITY,
        )
        model.prepare_request = MagicMock(side_effect=AssertionError("double prepare_request"))
        model.prepare_messages = MagicMock(side_effect=AssertionError("double prepare_messages"))

        await model.request(
            [ModelRequest(parts=[UserPromptPart(content="hi")])],
            _settings(),
            _params(),
        )

        assert executor.calls[0]["request"].model_call_id.startswith("chat_turn_")


# ---------------------------------------------------------------------------
# 流路径：GatewayStreamedResponse
# ---------------------------------------------------------------------------


class TestStreamPath:
    @pytest.mark.asyncio
    async def test_stream_text_and_finish(self):
        events = (
            ChatStreamEvent(sequence=1, kind="text", text_delta="ab"),
            ChatStreamEvent(sequence=2, kind="text", text_delta="cd"),
            ChatStreamEvent(sequence=3, kind="finish", finish_reason="final", usage=_USAGE),
        )
        executor = _FakeExecutor(_succeeded_outcome(model_call_id="mc-s"), events=events)
        model = _gateway(executor)
        collected: list[str] = []
        async with model.request_stream(
            [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
        ) as streamed:
            async for event in streamed:
                # 首个文本分片经 PartStartEvent（TextPart）承载，后续为
                # PartDeltaEvent（TextPartDelta）——SDK 流事件契约
                if isinstance(event, PartStartEvent):
                    assert isinstance(event.part, TextPart)
                    collected.append(event.part.content)
                elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                    collected.append(event.delta.content_delta)
            assert "".join(collected) == "abcd"
            assert executor.last_outcome is not None
            # model_call_id 双通道：provider_response_id == 请求身份 == outcome 身份
            assert streamed.provider_response_id == executor.calls[0]["request"].model_call_id
            assert streamed.provider_response_id == executor.last_outcome.model_call_id
            assert streamed.finish_reason == "stop"
            assert streamed.usage.input_tokens == 100
            response = streamed.get()
        assert response.usage.input_tokens == 100
        # 流式路径同样沿真实模型身份回报（非绑定别名，R21）
        assert response.model_name == "glm-4-air"
        # §3.1-4：流式终态响应回填真实模型 ID（不被主候选别名掩盖）
        assert response.model_id == "qtrading:glm-4-air"
        assert response.state == "complete"

    @pytest.mark.asyncio
    async def test_stream_final_response_fills_usd_cost(self):
        """X-1：流式终态同样回填美元成本（``StreamedResponse.get()`` 后立即可用）。"""
        events = (ChatStreamEvent(sequence=1, kind="finish", finish_reason="final", usage=_USAGE),)
        executor = _FakeExecutor(
            _succeeded_outcome(model_call_id="mc-c", response=_ok_response(actual_model="deepseek/deepseek-chat")),
            events=events,
        )
        model = _gateway(executor)
        with patch("services.agent_service.model.estimate_cost_usd", return_value=0.02):
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                async for _ in streamed:
                    pass
                response = streamed.get()
        assert response.usage.cost == Decimal("0.02")

    @pytest.mark.asyncio
    async def test_stream_bare_actual_model_priced_with_provider_context(self, real_litellm):
        """F-02：流式迭代结束即回填成本——裸 ``deepseek-chat`` 借 provider 计价。

        不 mock ``estimate_cost_usd``（真实 litellm 价格表）；``case "finish"`` 时
        ``channel.outcome`` 尚未就绪，成本必须由迭代器结束点回填，故迭代结束后
        立即读 ``streamed.usage.cost`` 必须非 None。
        """
        events = (ChatStreamEvent(sequence=1, kind="finish", finish_reason="final", usage=_USAGE),)
        executor = _FakeExecutor(
            _succeeded_outcome(
                model_call_id="mc-p",
                response=_ok_response(actual_model="deepseek-chat", provider="deepseek"),
            ),
            events=events,
        )
        model = _gateway(executor)
        async with model.request_stream(
            [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
        ) as streamed:
            async for _ in streamed:
                pass
            assert isinstance(streamed.usage.cost, Decimal)
            assert streamed.usage.cost > 0
            response = streamed.get()
        assert isinstance(response.usage.cost, Decimal)
        assert response.usage.cost > 0

    @pytest.mark.asyncio
    async def test_request_falls_back_to_connection_model_for_pricing(self, real_litellm):
        """F-02：``actual_model`` 不可计价时回退 ``(provider, connection_model)``。"""
        executor = _FakeExecutor(
            _succeeded_outcome(
                response=_ok_response(
                    actual_model="unpriceable-model-xyz",
                    provider="deepseek",
                    connection_model="deepseek-chat",
                )
            )
        )
        model = _gateway(executor)
        response = await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert isinstance(response.usage.cost, Decimal)
        assert response.usage.cost > 0

    @pytest.mark.asyncio
    async def test_request_both_models_unpriced_keeps_cost_none(self, real_litellm):
        """R21：actual 与连接模型均不可计价 → 保持 None，绝不伪造 0.0。"""
        executor = _FakeExecutor(
            _succeeded_outcome(
                response=_ok_response(
                    actual_model="unpriceable-model-xyz",
                    provider="deepseek",
                    connection_model="another-unpriceable-model",
                )
            )
        )
        model = _gateway(executor)
        response = await model.request([ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params())
        assert response.usage.cost is None

    @pytest.mark.asyncio
    async def test_stream_thinking_summary_maps_to_thinking_part(self):
        events = (
            ChatStreamEvent(sequence=1, kind="thinking_summary", text_delta="先想"),
            ChatStreamEvent(sequence=2, kind="text", text_delta="答案"),
            ChatStreamEvent(sequence=3, kind="finish", finish_reason="final", usage=_USAGE),
        )
        executor = _FakeExecutor(_succeeded_outcome(model_call_id="mc-t"), events=events)
        model = _gateway(executor)
        thinking: list[str] = []
        answer: list[str] = []
        async with model.request_stream(
            [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
        ) as streamed:
            async for event in streamed:
                if isinstance(event, PartStartEvent) and isinstance(event.part, ThinkingPart):
                    thinking.append(event.part.content)
                elif isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                    answer.append(event.part.content)
                elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                    answer.append(event.delta.content_delta)
        assert "".join(thinking) == "先想"
        assert "".join(answer) == "答案"

    @pytest.mark.asyncio
    async def test_stream_thinking_summary_requires_text_delta(self):
        """思考摘要事件缺文本即协议失败（不静默产出空 ThinkingPart）。"""

        events = (ChatStreamEvent(sequence=1, kind="thinking_summary", text_delta=None),)
        executor = _FakeExecutor(_succeeded_outcome(model_call_id="mc-t2"), events=events)
        model = _gateway(executor)
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                async for _event in streamed:
                    pass
        assert excinfo.value.code == "invalid_field"
        assert excinfo.value.field_path == "$.text_delta"

    @pytest.mark.asyncio
    async def test_stream_failure_does_not_end_cleanly(self):
        """§6.4-4：失败回合不因迭代耗尽成功——分片后失败就地抛出。"""
        events = (ChatStreamEvent(sequence=1, kind="text", text_delta="part"),)
        executor = _FakeExecutor(_failed_outcome(partial_text="part", attempt_id="att-9"), events=events)
        model = _gateway(executor)
        with pytest.raises(UnexpectedModelBehavior) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                async for _event in streamed:
                    pass
        assert "attempt registration unavailable" in excinfo.value.message

    @pytest.mark.asyncio
    async def test_stream_refusal_raises_after_public_fragments(self):
        refused = _ok_response(text=None, finish_reason="refused", refusal="敏感内容")
        events = (ChatStreamEvent(sequence=1, kind="text", text_delta="start"),)
        executor = _FakeExecutor(_failed_outcome(response=refused, transport_state="ok"), events=events)
        model = _gateway(executor)
        with pytest.raises(ModelTurnRefusedError) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                async for _event in streamed:
                    pass
        assert isinstance(excinfo.value, UnexpectedModelBehavior)  # 旧映射兼容（子类）
        assert excinfo.value.body == "敏感内容"

    @pytest.mark.asyncio
    async def test_stream_producer_error_propagates(self):
        """§6.4-1：生产任务失败经通道投递消费侧；不因迭代耗尽成功。"""
        executor = _FakeExecutor(None, error=TimeoutError("upstream timed out"))
        model = _gateway(executor)
        with pytest.raises(TimeoutError) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                async for _event in streamed:
                    pass
        # 生产任务原始错误经通道投递消费侧（不转译、不吞没）
        assert "upstream timed out" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_stream_tool_call_delta_and_closed(self):
        events = (
            ChatStreamEvent(
                sequence=1, kind="tool_call_delta", call_index=0, call_id="c1", name="search", arguments_fragment='{"q'
            ),
            ChatStreamEvent(
                sequence=2,
                kind="tool_call_delta",
                call_index=0,
                call_id="c1",
                name="search",
                arguments_fragment='": 1}',
            ),
            ChatStreamEvent(
                sequence=3,
                kind="tool_call_closed",
                call_index=0,
                call_id="c1",
                name="search",
                closed_arguments_json='{"q": 1}',
            ),
            ChatStreamEvent(sequence=4, kind="finish", finish_reason="tool_calls", usage=None),
        )
        executor = _FakeExecutor(_succeeded_outcome(model_call_id="mc-t"), events=events)
        model = _gateway(executor)
        async with model.request_stream(
            [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
        ) as streamed:
            async for _event in streamed:
                pass
            assert streamed.finish_reason == "tool_call"
            # usage 缺失保 None → unmeasured 标记
            assert streamed.usage.unmeasured_requests == 1
            response = streamed.get()
        tool_calls = [p for p in response.parts if isinstance(p, ToolCallPart)]
        assert len(tool_calls) == 1
        assert tool_calls[0].tool_name == "search"
        assert isinstance(tool_calls[0].args, str)
        assert json.loads(tool_calls[0].args) == {"q": 1}
        assert tool_calls[0].tool_call_id == "c1"

    @pytest.mark.asyncio
    async def test_stream_tool_call_fragmented_name_appends_suffix(self):
        """M04：分片名称按 SDK 增量语义续拼——已建 part 后的累积名取其前缀差。"""

        events = (
            ChatStreamEvent(
                sequence=1,
                kind="tool_call_delta",
                call_index=0,
                call_id="c1",
                name="get_",
                arguments_fragment='{"a',
            ),
            ChatStreamEvent(
                sequence=2,
                kind="tool_call_delta",
                call_index=0,
                call_id="c1",
                name="get_quote",
                arguments_fragment='": 1}',
            ),
            ChatStreamEvent(
                sequence=3,
                kind="tool_call_closed",
                call_index=0,
                call_id="c1",
                name="get_quote",
                closed_arguments_json='{"a": 1}',
            ),
            ChatStreamEvent(sequence=4, kind="finish", finish_reason="tool_calls"),
        )
        executor = _FakeExecutor(_succeeded_outcome(model_call_id="mc-f"), events=events)
        model = _gateway(executor)
        async with model.request_stream(
            [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
        ) as streamed:
            async for _event in streamed:
                pass
            response = streamed.get()
        tool_calls = [p for p in response.parts if isinstance(p, ToolCallPart)]
        assert len(tool_calls) == 1
        assert tool_calls[0].tool_name == "get_quote"
        assert tool_calls[0].args == '{"a": 1}'
        assert tool_calls[0].tool_call_id == "c1"

    @pytest.mark.asyncio
    async def test_stream_tool_call_late_conflicting_id_rejected(self):
        """M04：已建 part 后晚到不同 id = 身份漂移，fail-closed（不静默忽略）。"""

        events = (
            ChatStreamEvent(
                sequence=1, kind="tool_call_delta", call_index=0, call_id="c1", name="search", arguments_fragment="{"
            ),
            ChatStreamEvent(
                sequence=2, kind="tool_call_delta", call_index=0, call_id="c2", name="search", arguments_fragment="}"
            ),
            ChatStreamEvent(sequence=3, kind="finish", finish_reason="tool_calls"),
        )
        executor = _FakeExecutor(_succeeded_outcome(model_call_id="mc-d"), events=events)
        model = _gateway(executor)
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                async for _event in streamed:
                    pass
        assert excinfo.value.code == "invalid_field"
        assert excinfo.value.field_path == "$.tool_call_id"
        assert len(executor.calls) == 1  # noqa: weak-assertion 派发次数即本用例事实：无重发路径

    @pytest.mark.asyncio
    async def test_stream_tool_call_closed_mismatch_rejected(self):
        """M04：闭合完整参数与增量和不等时不静默采用任一方——协议失败。"""

        events = (
            ChatStreamEvent(
                sequence=1,
                kind="tool_call_delta",
                call_index=0,
                call_id="c1",
                name="search",
                arguments_fragment='{"q": 1}',
            ),
            ChatStreamEvent(
                sequence=2,
                kind="tool_call_closed",
                call_index=0,
                call_id="c1",
                name="search",
                closed_arguments_json='{"q": 2}',
            ),
            ChatStreamEvent(sequence=3, kind="finish", finish_reason="tool_calls"),
        )
        executor = _FakeExecutor(_succeeded_outcome(model_call_id="mc-c"), events=events)
        model = _gateway(executor)
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                async for _event in streamed:
                    pass
        assert excinfo.value.field_path == "$.closed_arguments_json"

    @pytest.mark.asyncio
    async def test_stream_tool_call_incremental_equals_sdk_aggregation(self):
        """M04：交错 + 分片名 + 晚 id 的桥层最终 part 与锁定版 SDK 逐项聚合一致。"""

        events = (
            ChatStreamEvent(
                sequence=1,
                kind="tool_call_delta",
                call_index=0,
                call_id="c0",
                name="get_",
                arguments_fragment='{"a',
            ),
            ChatStreamEvent(
                sequence=2,
                kind="tool_call_delta",
                call_index=1,
                call_id="c1",
                name="lookup",
                arguments_fragment='{"b": 2}',
            ),
            ChatStreamEvent(
                sequence=3,
                kind="tool_call_delta",
                call_index=0,
                call_id="c0",
                name="get_quote",
                arguments_fragment='": 1}',
            ),
            ChatStreamEvent(
                sequence=4,
                kind="tool_call_closed",
                call_index=0,
                call_id="c0",
                name="get_quote",
                closed_arguments_json='{"a": 1}',
            ),
            ChatStreamEvent(
                sequence=5,
                kind="tool_call_closed",
                call_index=1,
                call_id="c1",
                name="lookup",
                closed_arguments_json='{"b": 2}',
            ),
            ChatStreamEvent(sequence=6, kind="finish", finish_reason="tool_calls"),
        )
        executor = _FakeExecutor(_succeeded_outcome(model_call_id="mc-r"), events=events)
        model = _gateway(executor)
        async with model.request_stream(
            [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
        ) as streamed:
            async for _event in streamed:
                pass
            response = streamed.get()

        reference = ModelResponsePartsManager(model_request_parameters=_params())
        reference.handle_tool_call_delta(vendor_part_id=("ref", 0), tool_name="get_", args='{"a', tool_call_id="c0")
        reference.handle_tool_call_delta(
            vendor_part_id=("ref", 1), tool_name="lookup", args='{"b": 2}', tool_call_id="c1"
        )
        reference.handle_tool_call_delta(vendor_part_id=("ref", 0), tool_name="quote", args='": 1}', tool_call_id=None)
        bridge_parts = [p for p in response.parts if isinstance(p, ToolCallPart)]
        reference_parts = [p for p in reference.get_parts() if isinstance(p, ToolCallPart)]
        assert [(p.tool_name, p.args, p.tool_call_id) for p in bridge_parts] == [
            (p.tool_name, p.args, p.tool_call_id) for p in reference_parts
        ]
        assert [p.tool_name for p in bridge_parts] == ["get_quote", "lookup"]

    @pytest.mark.asyncio
    async def test_stream_unknown_event_kind_rejected(self):
        """M04：未知流事件形态显式拒绝（不产出 part、不重发请求）。"""

        events = (ChatStreamEvent(sequence=1, kind=cast(Any, "bogus"), text_delta="x"),)
        executor = _FakeExecutor(_succeeded_outcome(model_call_id="mc-u"), events=events)
        model = _gateway(executor)
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                async for _event in streamed:
                    pass
        assert excinfo.value.code == "unknown_part"
        assert len(executor.calls) == 1  # noqa: weak-assertion 派发次数即本用例事实：无重发路径

    @pytest.mark.asyncio
    async def test_stream_truncated_without_finish_fails_closed(self):
        """T-03/R21：截断流（干净 EOF 但无 finish 确认）不得当作成功回合。"""

        events = (ChatStreamEvent(sequence=1, kind="text", text_delta="hel"),)
        executor = _FakeExecutor(_succeeded_outcome(model_call_id="mc-tr"), events=events)
        model = _gateway(executor)
        with pytest.raises(ModelTurnProtocolError) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                async for _event in streamed:
                    pass
        assert excinfo.value.code == "invalid_field"
        assert excinfo.value.field_path == "$.finish_reason"

    @pytest.mark.asyncio
    async def test_close_stream_unconfirmed_after_deadline(self):
        """T-03/R21：期限已过仍无法确认生产收敛 → 未核收尾（不退化为干净关闭）。"""

        started = asyncio.Event()

        class _HangingExecutor:
            async def execute_chat_turn(self, request, snapshot, *, binding, on_event=None) -> ChatTurnOutcome:
                started.set()
                await asyncio.Event().wait()  # 永不完成——只能等待取消
                raise AssertionError("unreachable")

        model = _gateway(_HangingExecutor())
        with pytest.raises(asyncio.CancelledError) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], ModelSettings(timeout=0.01), _params()
            ) as streamed:
                await asyncio.wait_for(started.wait(), timeout=2.0)
                await asyncio.sleep(0.05)  # 越过冻结期限
                with pytest.raises(ModelTurnProtocolError) as protocol_exc:
                    await streamed.close_stream()
                assert protocol_exc.value.code == "unconfirmed_close"
                assert protocol_exc.value.field_path == "$.stream.close"
        assert type(excinfo.value) is asyncio.CancelledError

    @pytest.mark.asyncio
    async def test_stream_cancel_joins_producer(self):
        """§6.4-1/R2：消费取消 join 生产任务并继续传播 CancelledError。"""
        started = asyncio.Event()

        class _HangingExecutor:
            async def execute_chat_turn(self, request, snapshot, *, binding, on_event=None) -> ChatTurnOutcome:
                started.set()
                await asyncio.Event().wait()  # 永不完成——等待取消
                raise AssertionError("unreachable")

        model = _gateway(_HangingExecutor())
        with pytest.raises(asyncio.CancelledError) as excinfo:
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart(content="hi")])], _settings(), _params()
            ) as streamed:
                await asyncio.wait_for(started.wait(), timeout=2.0)  # 外发已开始
                # 消费取消路径：close_stream 中止生产任务并 join（R2 传播）
                await streamed.close_stream()
        assert excinfo.type is asyncio.CancelledError  # 取消不转译、继续传播（R2）


class TestStreamTextProjection:
    """W-13：增量文本投影只消费受治理片段，合成片段显式标记（不与模型输出混淆）。"""

    def test_projects_leaf_text_delta(self):
        event = SimpleNamespace(kind="text_delta", sequence=7, text_delta="结论")
        fragment = project_stream_text_fragment(event)
        assert fragment == StreamedTextFragment(sequence=7, text="结论", source=STREAM_SOURCE_MODEL)
        assert fragment is not None
        assert fragment.synthetic is False

    def test_projects_chat_stream_text_delta(self):
        fragment = project_stream_text_fragment(ChatStreamEvent(sequence=3, kind="text", text_delta="ab"))
        assert fragment is not None
        assert fragment.sequence == 3
        assert fragment.text == "ab"

    def test_non_text_and_empty_deltas_are_not_fabricated(self):
        assert project_stream_text_fragment(SimpleNamespace(kind="tool_call", sequence=1, tool_name="t")) is None
        assert project_stream_text_fragment(SimpleNamespace(kind="finish", sequence=2)) is None
        assert project_stream_text_fragment(SimpleNamespace(kind="text_delta", sequence=4, text_delta="")) is None

    def test_synthetic_source_is_explicit(self):
        fragment = project_stream_text_fragment(
            SimpleNamespace(kind="text_delta", sequence=1, text_delta="正在生成…"),
            source=STREAM_SOURCE_SYNTHETIC,
        )
        assert fragment is not None
        assert fragment.synthetic is True
        assert fragment.source == STREAM_SOURCE_SYNTHETIC

    def test_explicit_sequence_overrides_event_sequence(self):
        fragment = project_stream_text_fragment(
            SimpleNamespace(kind="text", sequence=1, text_delta="x"),
            sequence=9,
        )
        assert fragment == StreamedTextFragment(sequence=9, text="x", source=STREAM_SOURCE_MODEL)
