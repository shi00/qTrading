"""AIService LiteLLM 云端调用子模块（review01-A5b-2）。

自 ``services/ai_service.py`` 移出的 LiteLLM 常量、模块级惰性加载全局、
辅助函数（惰性加载 / 推理支持检测 / API 错误分类）与云端调用方法。

设计约定（测试兼容）：
- 模块级可变全局（litellm / acompletion / LITELLM_AVAILABLE /
  _litellm_import_attempted）经 ``services.ai_service`` 模块属性读写
  （函数内 ``import services.ai_service as _ai``），保证既有测试
  ``patch("services.ai_service.acompletion")`` 等 patch 目标仍生效。
- ``ConfigHandler`` / ``DataSanitizer`` 同样经 ``_ai.ConfigHandler`` /
  ``_ai.DataSanitizer`` 访问，保证测试 ``patch("services.ai_service.ConfigHandler")`` /
  ``patch("services.ai_service.DataSanitizer")`` 生效（本模块不顶层 import 二者）。
- ``LiteLLMClient`` 经构造参数持有 ``AIService`` 实例以访问共享状态
  （``_litellm_config`` / ``_failover_credentials`` / semaphore 等），
  本模块不 import ``services.ai_service`` 顶层符号，避免循环依赖。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import hashlib
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Final, NamedTuple
from urllib.parse import urlparse

import httpx

from core.errors import (
    AIConfigError,
    AIContentRefusedError,
    AIPolicyNotAcknowledgedError,
    AIProviderParamsRejectedError,
)
from core.i18n import Message
from core.model_management_types import (
    AdapterResponse,
    AssistantToolCall,
    AttemptContext,
    ChatMessage,
    ChatStreamEvent,
    ChatStreamEventHandler,
    ChatTurnRequest,
    ChatTurnResponse,
    FinishReason,
    ImageContentPart,
    InferenceRequest,
    ModelOutputValidationError,
    ModelTurnProtocolError,
    NormalizedLLMUsage,
    ResolvedConnection,
    TextContentPart,
    validate_closed_tool_arguments,
)
from services.ai_service.pricing import estimate_cost
from services.ai_service.token_budget import _estimate_tokens, _get_model_context_window
from services.local_model_manager import (
    _DEFAULT_INVOKE_SYSTEM_PROMPT,
    LocalInferenceTimeoutError,
    LocalModelManager,
)
from utils.egress_ack import is_egress_acknowledged, verify_egress_ack_permit
from utils.egress_audit import destination_host_from_url
from utils.error_classifier import classify_error, classify_severity, log_classified
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.thread_pool import TaskType, ThreadPoolManager

if TYPE_CHECKING:
    from pydantic import BaseModel

    from services.ai_service import AIService

logger = logging.getLogger(__name__)

# === LiteLLM 全局配置 ===
LITELLM_MAX_RETRIES = 2
# HTTP 客户端
DEFAULT_CLOUD_TIMEOUT = 30.0
CONNECT_TIMEOUT = 5.0

# 默认并发数
DEFAULT_ANALYSIS_CONCURRENCY = 5
DEFAULT_NEWS_CONCURRENCY = 1
# 默认超时（秒）
DEFAULT_ANALYSIS_TIMEOUT = 120.0
DEFAULT_VERIFY_TIMEOUT = 10.0
# 本地模型默认 max_tokens
DEFAULT_LOCAL_MAX_TOKENS = 256
# 错误消息截断长度
ERROR_MESSAGE_TRUNCATE_LEN = 100
# M17：真流收尾关流的最短宽限（秒）。deadline 已耗尽时若按剩余预算（≤0）关流，
# 关闭动作会被立即取消（真实流漏关）；无界宽限则收尾可无限挂起。该宽限只作用于
# 关流阶段，不延长任何读取 / 背压 / on_event 预算。
_STREAM_CLOSE_GRACE_S: Final[float] = 1.0

# R16: LiteLLM 是重库（首次 import 可达 18s+），改为惰性加载，避免 import ai_service
# 时同步阻塞 UI 主循环。模块级符号 (litellm/acompletion/LITELLM_AVAILABLE) 保留以兼容
# 现有测试的 patch 与调用点。__init__ 链（_configure_litellm/_setup_client）不得触发
# import，仅首个真正需要 litellm 的调用点经 _ensure_litellm_loaded() 触发。
LITELLM_AVAILABLE = False
litellm: Any = None
acompletion: Any = None
# 独立 import 重试哨兵：避免以 litellm=False 作哨兵与 `litellm is not None` 判空冲突。
_litellm_import_attempted = False
# F-11：import 是否已「结束」（成功或永久失败）。``_litellm_import_attempted`` 在
# 导入开始即置 True，不能区分「导入中」与「已结束」：异步加载包装器的无锁快路径
# 必须等导入真正结束后才可用，否则会把导入中误判为不可用、或失败后每次调用都
# 重复抢 loop-local 锁。仅由 ``_ensure_litellm_loaded`` 的 finally 置 True。
_litellm_import_finished = False

# L4：litellm.Router 惰性加载全局。_litellm_router 缓存单例 Router 实例（跨请求复用
# 内部的鲁棒性健康检查/重试/fallback 状态），_router_import_attempted 为构造哨兵，
# 语义与 _litellm_import_attempted 一致。配置变更（reload_config）失效两全局，
# 下次调用重建。
_litellm_router: Any = None
_router_import_attempted = False


class AIServiceUnavailableError(Exception):
    """P1-12: 所有 LLM 供应商都不可用时抛出"""

    pass


def _resolve_effective_model(llm_config: dict, model_override: str | None) -> str:
    """解析本次真实发送的 effective model（SEC-03 审计 destination 单点来源）。

    - model_override（failover 传入，可带 provider/app 前缀如 ``qwen/qwen-max``）优先；
    - 否则回退配置 ``provider/model`` 拼接。

    与 ``_chat_completion_litellm`` 的 model 解析逻辑保持一致，抽为单点防止漂移：
    审计记录与真实请求必须指向同一个 model。
    """
    if model_override:
        return model_override
    provider = llm_config.get("provider", "")
    model_id = llm_config.get("model", "")
    return f"{provider}/{model_id}" if provider else model_id


def _provider_from_routed_model(model: str | None) -> str | None:
    """从 ``"<provider_id>/<model>"`` 形态提取 provider 段（F-02 计价上下文）。

    failover 候选按 ``get_failover_config`` 约定为 ``<provider_id>/<model>``；裸模型名
    或形态不完整返回 None（由品牌前缀回溯兜底），不做任何猜测。
    """
    if isinstance(model, str) and "/" in model:
        provider, _, tail = model.partition("/")
        if provider and tail:
            return provider
    return None


async def _audit_egress_outcome(
    *,
    destination: str,
    category: str,
    item_count: int,
    payload_size_bytes: int,
    status: str,
    destination_host: str | None,
    error_category: str | None = None,
) -> None:
    """SEC-03（UIR-F23-003）：按一次尝试的**最终结果**落一条外发审计记录。

    dispatch 前记录「意图」会把未成功的尝试也渲染为 ``sent``，审计因此无法回答
    「是否真的外发成功、发往哪」。本函数在结果确定后调用：成功 ``sent``、失败/
    超时/内容拒绝 ``failed`` + ``error_category``、取消 ``cancelled``；每条尝试
    恰一条记录（不双记意图与结果）。审计写失败仅降级，绝不改变主流程结果；
    ``CancelledError`` 仍传播（R2）。不记录 prompt / 响应正文（防二次泄露）。
    """
    try:
        from utils.egress_audit import EgressAudit

        await EgressAudit().record(
            destination=destination,
            category=category,
            item_count=item_count,
            payload_size_bytes=payload_size_bytes,
            status=status,
            destination_host=destination_host,
            error_category=error_category,
        )
    except asyncio.CancelledError:
        raise  # R2: 必须传播
    except Exception:
        pass  # 审计失败不阻断 AI 主流程


async def _close_chat_stream(stream: Any, deadline: float) -> None:
    """关闭真实流并做有界收尾（M17）：预算耗尽 / 取消 / 异常路径均不得漏关。

    - 优先异步 ``aclose``（LiteLLM ``CustomStreamWrapper`` 实现且幂等），回落同步
      ``close``；没有关闭接口时直接返回；
    - 关闭等待受同一绝对预算的剩余量约束，预算已耗尽时取 ``_STREAM_CLOSE_GRACE_S``
      最短宽限——零宽限会漏关，无界宽限会挂死收尾；
    - 关闭失败只降级为 warning（R9 脱敏），不改变主流程结果；
    - ``asyncio.CancelledError`` 始终传播（R2）。
    """
    if stream is None:
        return

    import services.ai_service as _ai

    close_budget = max(deadline - asyncio.get_running_loop().time(), _STREAM_CLOSE_GRACE_S)
    try:
        closer = getattr(stream, "aclose", None) or getattr(stream, "close", None)
        if not callable(closer):
            return
        outcome = closer()
        if isawaitable(outcome):
            await asyncio.wait_for(outcome, timeout=close_budget)
    except asyncio.CancelledError:
        raise  # R2: 必须传播
    except Exception as close_err:
        logger.warning(
            "[AIService] ChatTurn | Failed to close provider stream within %.2fs: %s",
            close_budget,
            _ai.DataSanitizer.sanitize_error(close_err),
        )


def normalize_litellm_usage(usage: Any) -> NormalizedLLMUsage | None:
    """五字段用量归一化（S2，ADR-0014 §9.1 MM-08 口径；P0-1 对齐真实 LiteLLM 语义）。

    LiteLLM 已在 ``Usage`` 中把 Anthropic 的 ``input_tokens + cache_creation +
    cache_read`` 归并为 ``prompt_tokens``（实测 ``AnthropicConfig.calculate_usage``：
    原始 ``{input:200, creation:1000, read:5000}`` → ``prompt_tokens=6200``，
    ``prompt_tokens_details.text_tokens=200``）。因此：

    - **含 ``prompt_tokens``（LiteLLM 归一化结果）**：``input_total = prompt_tokens``，
      绝不再加回缓存两段（旧实现二次相加导致 input 虚高近 2 倍、uncached 虚高 31 倍）；
      ``uncached`` 优先取 ``prompt_tokens_details.text_tokens``（当
      ``text + cache_read + cache_creation == prompt_tokens``），否则退化为
      ``max(0, prompt_tokens - cache_read - cache_creation)``；
    - **无 ``prompt_tokens`` 仅有裸 Anthropic ``input_tokens``**：才做
      ``input_total = input_tokens + cache_creation + cache_read`` 的加法归并，
      ``uncached = input_tokens``；
    - 缓存读/写同时兼容顶层 ``cache_read_input_tokens`` / ``cache_creation_input_tokens``
      与 ``prompt_tokens_details.cached_tokens`` / ``cache_creation_tokens`` /
      ``cache_write_tokens``；
    - 字段为非负整数或 None：缺失不默认 0（R21 同源语义）、bool 排除、非整数
      拒绝为 None、负值 clamp 0；全部业务字段不可用时返回 None。
    """
    if usage is None:
        return None

    def _get(obj: Any, name: str) -> Any:
        if isinstance(obj, Mapping):
            return obj.get(name)
        return getattr(obj, name, None)

    def _int_of(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return max(0, value)

    def _first_int(*values: Any) -> int | None:
        for value in values:
            parsed = _int_of(value)
            if parsed is not None:
                return parsed
        return None

    prompt_tokens = _int_of(_get(usage, "prompt_tokens"))
    completion_tokens = _int_of(_get(usage, "completion_tokens"))
    detail = _get(usage, "prompt_tokens_details")
    detail_cached = _get(detail, "cached_tokens") if detail is not None else None
    detail_creation = _get(detail, "cache_creation_tokens") if detail is not None else None
    detail_write = _get(detail, "cache_write_tokens") if detail is not None else None
    detail_text = _get(detail, "text_tokens") if detail is not None else None
    # 2.81.0 观测补齐：LiteLLM 把供应商思考 token 放在
    # ``completion_tokens_details.reasoning_tokens``（含在 completion 内）；未上报
    # 保持 None，不填 0（R21）。
    completion_detail = _get(usage, "completion_tokens_details")
    reasoning_tokens = _first_int(_get(completion_detail, "reasoning_tokens"))

    cache_read = _first_int(_get(usage, "cache_read_input_tokens"), detail_cached)
    cache_write = _first_int(_get(usage, "cache_creation_input_tokens"), detail_creation, detail_write)

    if prompt_tokens is not None:
        # LiteLLM 归一化结果：prompt_tokens 已含缓存两段，禁止二次相加。
        input_total = prompt_tokens
        text_tokens = _int_of(detail_text)
        if text_tokens is not None and text_tokens + (cache_read or 0) + (cache_write or 0) == prompt_tokens:
            uncached = text_tokens
        else:
            uncached = max(0, prompt_tokens - (cache_read or 0) - (cache_write or 0))
    else:
        raw_input = _int_of(_get(usage, "input_tokens"))
        if raw_input is not None:
            # 裸 Anthropic 载荷：input_tokens 不含缓存 token，归一化时加回。
            uncached = raw_input
            input_total = raw_input + (cache_read or 0) + (cache_write or 0)
        else:
            input_total = None
            uncached = None

    if input_total is None and completion_tokens is None:
        return None

    return NormalizedLLMUsage(
        input_total_tokens=input_total,
        uncached_input_tokens=uncached,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        output_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens,
    )


async def _consume_unified_single_stream(
    request_params: dict[str, Any],
    on_chunk: Callable[[str, bool], None],
    deadline: float,
    *,
    strict_json: bool,
) -> tuple[str, Any, str | None, str | None]:
    """消费统一单链真流（P1-4）：逐片回调 content / reasoning，返回聚合事实。

    - ``deadline``（loop.time() 口径的绝对单调截止值）环绕建立流、逐 chunk 读取
      与收尾关流；耗尽即关流并抛 ``TimeoutError``（不无限挂起、不漏关）；
    - 回调签名与旧链一致 ``(content, is_reasoning)``，按 50 字符缓冲降低调用频率；
    - usage 取末块原始对象（供缓存折扣计价），缺失保持 None（R21 不填 0）；
    - 内容安全拒绝（``delta.refusal`` / ``finish_reason == content_filter``）提炼为
      ``AIContentRefusedError``（策略终态，Executor 据此禁止换候选绕过）；
    - ``strict_json`` 下断流 / 超时 / 流正常结束但缺 ``finish_reason``（截断流）一律
      原样重抛或抛 ``ModelOutputValidationError``（R21：截断 JSON 不得当有效），否则
      返回已收到的 partial（与旧链非 JSON 路径行为一致）。
    """

    import services.ai_service as _ai

    loop = asyncio.get_running_loop()
    response: Any = None
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    refusal_parts: list[str] = []
    usage_object: Any = None
    finish_reason: str | None = None
    actual_model: str | None = None
    content_buf: list[str] = []
    reasoning_buf: list[str] = []
    buffer_chars = 50

    def _flush(buf: list[str], is_reasoning: bool) -> None:
        if buf:
            on_chunk("".join(buf), is_reasoning)
            buf.clear()

    deadline_guard = asyncio.timeout_at(deadline)
    try:
        async with deadline_guard:
            response = await _ai.acompletion(stream=True, **request_params)
            iterator = response.__aiter__()
            while True:
                # 持续小片下迭代可能长时间无等待点，逐分片显式核对同一绝对预算。
                if loop.time() >= deadline:
                    raise TimeoutError("Unified single stream deadline exhausted.")
                try:
                    chunk = await iterator.__anext__()
                except StopAsyncIteration:
                    break
                usage_raw = getattr(chunk, "usage", None)
                if usage_raw is not None:
                    usage_object = usage_raw
                # 部分异步迭代器 / 代理流只在 chunk 上携带生效模型（容器无 .model），
                # 逐块兜底采集，避免账本与计价丢掉 actual_model。
                chunk_model = getattr(chunk, "model", None)
                if isinstance(chunk_model, str) and chunk_model:
                    actual_model = chunk_model
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue  # usage 终块（choices 为空）仅承载 usage
                choice = choices[0]
                delta = getattr(choice, "delta", None)
                if delta is not None:
                    reasoning = getattr(delta, "reasoning_content", None)
                    if isinstance(reasoning, str) and reasoning:
                        reasoning_parts.append(reasoning)
                        reasoning_buf.append(reasoning)
                        if sum(len(s) for s in reasoning_buf) >= buffer_chars:
                            _flush(reasoning_buf, True)
                    text = getattr(delta, "content", None)
                    if isinstance(text, str) and text:
                        content_parts.append(text)
                        content_buf.append(text)
                        if sum(len(s) for s in content_buf) >= buffer_chars:
                            _flush(content_buf, False)
                    refusal = getattr(delta, "refusal", None)
                    if isinstance(refusal, str) and refusal:
                        refusal_parts.append(refusal)
                finish_raw = getattr(choice, "finish_reason", None)
                if finish_raw is not None and finish_reason is None:
                    finish_reason = finish_raw
            _flush(content_buf, False)
            _flush(reasoning_buf, True)
    except TimeoutError:
        # 先送达已收到的分片再决定失败语义：调用方需看到 partial 才能配合
        # 「已输出分片后不重试」的防拼串语义（Executor exposure 置位）。
        _flush(content_buf, False)
        _flush(reasoning_buf, True)
        if strict_json:
            raise
        logger.warning(
            "[AIService] UnifiedChain | Stream timed out after %d chars; returning partial result.",
            sum(len(part) for part in content_parts),
        )
    except (
        httpx.ReadTimeout,
        httpx.ConnectTimeout,
        httpx.ReadError,
        httpx.ConnectError,
        ConnectionError,
        ConnectionResetError,
        BrokenPipeError,
        OSError,
    ) as stream_err:
        # 同上：断流前已收到的分片先交付（strict JSON 下随后仍按失败重抛）。
        _flush(content_buf, False)
        _flush(reasoning_buf, True)
        if strict_json:
            # strict JSON 下断流即失败：重抛原始网络异常，不得把截断文本当有效（R21）。
            raise
        logger.warning(
            "[AIService] UnifiedChain | Stream interrupted after %d chars: %s. Returning partial result.",
            sum(len(part) for part in content_parts),
            _ai.DataSanitizer.sanitize_error(stream_err),
        )
    finally:
        await _close_chat_stream(response, deadline)

    refusal_text = "".join(refusal_parts)
    if refusal_text.strip() or finish_reason == "content_filter":
        raise AIContentRefusedError(
            Message("llm_err_content_policy"),
            detail="Provider content policy refusal extracted from streaming response "
            "(delta.refusal / finish_reason=content_filter).",
        )

    # R21：流正常结束但没有终止标记 = 上游提前断流/代理截断，半截 JSON 不得当有效输出。
    # 已收到的分片此前已 flush 给调用方（保留 exposure 语义，Executor 据此不重试/换候选）；
    # 拒绝信号优先于截断判定（上面的 content_filter / refusal 分支先行）。
    if strict_json and finish_reason is None:
        logger.warning(
            "[AIService] UnifiedChain | Stream ended without finish_reason after %d chars; "
            "rejecting truncated output (strict JSON).",
            sum(len(part) for part in content_parts),
        )
        raise ModelOutputValidationError("unified single stream ended without finish_reason")

    content = "".join(content_parts)
    reasoning = "".join(reasoning_parts)
    return content, usage_object, actual_model or getattr(response, "model", None), reasoning or None


def resolve_credential(credential_ref: str | None) -> str | None:
    """credential_ref 三形态 → 实际秘密（同步实现，调用方须经 ThreadPoolManager offload）。

    - ``None`` → 无凭据（如 loopback 自部署 API）；
    - ``env:<VAR_NAME>`` → 读环境变量（内存操作，运行开始解析一次，§5.2）；
    - ``keyring:<item>`` → ``keyring.get_password(KEYRING_SERVICE_NAME, item)``
      （同步 IO，仅在线程池中执行）；
    - 其他 scheme → ValueError（配置校验失败，显式失败不静默降级）。

    R9：异常消息只含引用形态与项名/变量名（非秘密），底层异常经 DataSanitizer 脱敏。
    """
    if credential_ref is None:
        return None
    if credential_ref.startswith("env:"):
        var_name = credential_ref[len("env:") :]
        if not var_name:
            raise ValueError("Malformed env credential_ref: empty variable name.")
        value = os.environ.get(var_name)
        if value is None:
            raise ValueError(f"Credential environment variable not set: {var_name}")
        return value
    if credential_ref.startswith("keyring:"):
        item = credential_ref[len("keyring:") :]
        if not item:
            raise ValueError("Malformed keyring credential_ref: empty item name.")
        import services.ai_service as _ai
        import utils.config_handler as cfg

        try:
            secret = cfg.keyring.get_password(cfg.KEYRING_SERVICE_NAME, item)
        except Exception as exc:
            raise RuntimeError(
                f"Credential keyring lookup failed for item {item}: {_ai.DataSanitizer.sanitize_error(exc)}"
            ) from exc
        if secret is None:
            raise ValueError(f"Credential keyring item not found: {item}")
        return secret
    scheme = credential_ref.split(":", 1)[0]
    raise ValueError(f"Unsupported credential_ref scheme: {scheme!r}")


def _ensure_litellm_loaded() -> bool:
    """惰性加载 litellm 并返回是否可用（R16）。

    仅当真正需要调用 litellm（acompletion 调用点）时才触发 import，
    避免 import ai_service 或 AIService.__init__ 链同步阻塞 UI 主循环。
    加载失败后以 _litellm_import_attempted 阻止重复 import，litellm 保持 None，
    不破坏 `litellm is None` 判空 guard。
    首次成功加载时完成 LiteLLM 全局参数配置（原模块顶层 import 块的职责）。

    可变全局经 ``services.ai_service`` 模块属性读写，保证测试 patch 目标不变。
    经 ``sys.modules`` 而非 ``import`` 获取模块引用，避免触发 ``builtins.__import__``
    （测试以 ``patch("builtins.__import__")`` 验证 no-op/失败路径时不被误拦截）。
    """
    # Any 标注：sys.modules 返回 ModuleType（无已知属性），消除 pyright warning。
    _ai: Any = sys.modules["services.ai_service"]

    if _ai._litellm_import_attempted:
        return _ai.LITELLM_AVAILABLE
    _ai._litellm_import_attempted = True
    try:
        import litellm as _lt  # type: ignore[import-untyped]
        from litellm import acompletion as _ac  # type: ignore[import-untyped]

        _lt.suppress_debug_info = True
        _lt.set_verbose = False  # type: ignore[reportPrivateImportUsage]  # LiteLLM private API usage for logging suppression
        # P0-6：默认 INFO 级将用户消息写入日志（含 prompt 明文，违反脱敏边界）。
        _lt.turn_off_message_logging = True
        _lt.drop_params = True
        # OSS 检视 A1: litellm 无模块级 set_timeout/max_retries（Python 允许任意赋值
        # 导致死代码静默空转）。重试经 _build_litellm_params 以 per-request num_retries
        # 传递（completion 主路径仅读取请求参数；模块级 num_retries 不参与）。
        # 超时经 request_params["timeout"] = httpx.Timeout(...) 逐请求兜底。
        _lt.success_callback = []
        _lt.failure_callback = []
        _lt.modify_params = True
        _ai.litellm, _ai.acompletion = _lt, _ac
        _ai.LITELLM_AVAILABLE = True
        return True
    except Exception as exc:
        # 兼容不同 litellm 版本：import 或全局参数配置（如某版本缺失某属性抛
        # AttributeError）失败均视为"不可用"，优雅降级而非向上传播。
        # 注意 except Exception 不捕获 asyncio.CancelledError / KeyboardInterrupt (R2)。
        # 记录真实异常（R9：经 DataSanitizer 脱敏），避免 P0 类故障（如 tiktoken
        # 编码文件离线下载失败）在降级路径上无迹可循。
        _ai.LITELLM_AVAILABLE = False
        logger.warning(
            "[AIService] LiteLLM not available, cloud LLM features disabled: %s",
            _ai.DataSanitizer.sanitize_error(exc),
        )
        return False
    finally:
        # 成功 / 永久失败都在此收尾（F-11）：异步加载包装器据此走无锁快路径。
        _ai._litellm_import_finished = True


async def _ensure_litellm_loaded_async() -> bool:
    """异步惰性加载 litellm（P0-6 / R16）：首次 import 卸载到 CPU 线程池。

    首次 ``import litellm`` 可能耗时十余秒（含 tiktoken / 定价表初始化）；直接在各
    async 云出口的事件循环线程同步执行会冻结 UI。本包装器把首次加载交给
    ``ThreadPoolManager`` 的 CPU 池，并用 loop-local 锁保证同循环内只加载一次。

    测试兼容：若 ``_ensure_litellm_loaded`` 被 monkeypatch（50+ 处现存 patch 目标），
    直接调用该补丁函数，保持既有同步语义与断言，不影响任何存量测试。
    """
    _ai: Any = sys.modules["services.ai_service"]
    if _ai._ensure_litellm_loaded is not _ensure_litellm_loaded:
        return bool(_ai._ensure_litellm_loaded())
    # 仅当导入已「结束」时才走无锁快路径（F-11）：``_litellm_import_attempted`` 在
    # CPU 线程开始导入时即置 True，但可用性要等 import 完成才确定——若在此直接
    # 返回 LITELLM_AVAILABLE，会把「导入中」误判为「不可用」（并发云出口 /
    # auto_probe 会抛 not installed）；导入成功但尚未结束时同样必须进锁等待。
    # ``_litellm_import_finished`` 在 finally 置 True，失败（持久不可用）后每次
    # 调用也直接返回缓存结果，不再重复抢 loop-local 锁。
    if _ai._litellm_import_finished:
        return bool(_ai.LITELLM_AVAILABLE)

    from utils.loop_local import get_loop_local

    lock = get_loop_local("litellm_import_lock", asyncio.Lock)
    async with lock:
        if _ai._litellm_import_attempted:
            return bool(_ai.LITELLM_AVAILABLE)
        await ThreadPoolManager().run_async(TaskType.CPU, _ai._ensure_litellm_loaded)
        return bool(_ai.LITELLM_AVAILABLE)


# === Agent 出口严格出站（检视 M20：禁删参 / 禁隐式重发）===
# 锁定 LiteLLM 的 OpenAI 系处理器（llms/openai/openai.py 的 acompletion / streaming）
# 在收到 HTTP 422 时，只要 ``litellm.drop_params is True``（本模块加载时置 True，
# 旧链依赖该全局兜底）就会删去报错参数并在**同一 attempt 内**再发一次（``range(2)``）；
# per-call ``drop_params=False`` 无法覆盖（条件是「全局 OR 调用」），``num_retries=0``
# 也不作用于该分支。Agent 出口要求该策略可核（不临时切全局造成与旧链竞态），故对
# 端点/凭据显式可镜像的 OpenAI 系连接按调用注入独立 OpenAI SDK client，并在首个
# 422 响应处直接中止：参数原样（不删参）、出站一次（不隐重发）。
_STRICT_422_PREFIXES: Final[frozenset[str]] = frozenset({"openai", "deepseek"})
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"localhost", "127.0.0.1", "::1"})
# P0-7：留空 api_base 时项目侧可确定默认端点的供应商（OpenAI 官方走 SDK 默认 /v1）。
_STRICT_DEFAULT_ENDPOINT_PROVIDERS: Final[frozenset[str]] = frozenset(
    {"deepseek", "qwen", "zhipu", "moonshot", "minimax"}
)
_OPENAI_DEFAULT_HOST: Final[str] = "api.openai.com"
# 池化 client 的固定默认超时：真实 per-call timeout 由 LiteLLM 传给 SDK 请求
# （openai handler 的 ``create(timeout=...)``），故池键不含动态 timeout。
_STRICT_CLIENT_TIMEOUT: Final[httpx.Timeout] = httpx.Timeout(DEFAULT_CLOUD_TIMEOUT, connect=CONNECT_TIMEOUT)
_STRICT_HTTP_LIMITS: Final[httpx.Limits] = httpx.Limits(
    max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0
)
_STRICT_CLIENT_POOL_KEY: Final[str] = "litellm_strict_client_pool"
_STRICT_CLIENT_POOL_MAXSIZE: Final[int] = 8


class _StrictParamRefusal(Exception):
    """内部哨兵：出站首个 422 被严格策略中止（不进入 SDK 删参重发分支）。"""


class _StrictNoDropResendGuard:
    """单次尝试的 422 严格守卫（M20）：记录首个 422 并中止该次 httpx 请求。

    httpx response 钩子抛出的异常会被 OpenAI SDK 归为连接错误（不携带状态码），
    故由 :func:`_strict_params_policy_error` 依据 ``rejected_status`` 重新给出
    策略异常，保证错误语义与 attempt 身份可核。

    ``close_error``（N04）：尝试结束时的 client 关闭失败——只作收尾状态单列，
    不回写本次尝试的结果/用量（关闭在响应解析与计量之后，失败不影响已获响应）。
    """

    __slots__ = ("close_error", "rejected_status")

    def __init__(self) -> None:
        self.rejected_status: int | None = None
        self.close_error: Exception | None = None

    async def on_response(self, response: httpx.Response) -> None:
        # httpx.AsyncClient 会 await 响应钩子，故必须是协程；在 SDK 解析 422 前抛错，
        # 使 LiteLLM 的删参重发分支（except openai.UnprocessableEntityError）不可达。
        if response.status_code == 422 and self.rejected_status is None:
            self.rejected_status = response.status_code
            raise _StrictParamRefusal("HTTP 422 refused before LiteLLM drop_params resend")


# P0-7：422 守卫按请求绑定。共享池化 client 时并发请求各自持有独立 ContextVar
# 副本（httpx 响应钩子在发起请求的协程上下文内执行），互不串扰。
_STRICT_GUARD_CONTEXT: ContextVar[Any] = ContextVar("litellm_strict_guard", default=None)


async def _strict_response_guard_hook(response: httpx.Response) -> None:
    guard = _STRICT_GUARD_CONTEXT.get()
    if guard is not None:
        await guard.on_response(response)


def _strict_endpoint_host(base_url: str | None, provider: str) -> str:
    """解析代理判定用目标 host（``base_url=None`` 的 OpenAI 官方端点按默认域处理）。"""
    if base_url:
        return (urlparse(base_url).hostname or "").lower()
    return _OPENAI_DEFAULT_HOST if provider == "openai" else ""


def _resolve_strict_base_url(provider: str, api_base: str | None) -> tuple[bool, str | None]:
    """返回 ``(可镜像, base_url)``；不可镜像表示该形态没有可确定的默认端点。

    - 显式 ``api_base`` 原样使用；
    - ``provider == "openai"`` 留空 → ``(True, None)``：``LLM_PROVIDERS["openai"]``
      的 base_url 无 ``/v1``，直接传给 SDK 会打到 ``/chat/completions`` 404，必须
      传 ``None`` 走 SDK 默认 ``https://api.openai.com/v1``；
    - 国内兼容厂商留空 → 取 ``LLM_PROVIDERS[provider]["base_url"]``；
    - ``azure``（部署制）/ ``custom``（无默认端点）→ ``(False, None)``。
    """
    if api_base:
        return True, api_base
    if provider == "openai":
        return True, None
    if provider in _STRICT_DEFAULT_ENDPOINT_PROVIDERS:
        from utils.llm_providers import LLM_PROVIDERS

        default = LLM_PROVIDERS.get(provider, {}).get("base_url") or ""
        if not default:
            # fail-closed：目录缺默认端点时不得回落到 SDK 默认 OpenAI 官方域，
            # 否则国内厂商凭据可能被发往错误目的域。
            return False, None
        return True, default
    return False, None


def _strict_client_target(
    *,
    provider: str,
    litellm_model: str,
    api_base: str | None,
    api_key: str | None,
) -> tuple[str | None, str] | None:
    """返回 ``(base_url, host)``；``None`` 表示不注入 client。

    不注入的三种形态：原生 SDK provider（anthropic / gemini / mistral，422 直接
    上抛无删参分支）、凭据未显式给出（无法等价镜像 LiteLLM 默认解析）、
    ``azure`` / ``custom`` 留空 ``api_base``（无默认端点，调用方更早处零出站拒绝）。
    """
    prefix = litellm_model.split("/", 1)[0]
    if provider != "azure" and prefix not in _STRICT_422_PREFIXES:
        return None
    if not api_key:
        return None
    supported, base_url = _resolve_strict_base_url(provider, api_base)
    if not supported:
        return None
    return base_url, _strict_endpoint_host(base_url, provider)


def _build_strict_guard_client(
    *,
    provider: str,
    litellm_model: str,
    api_base: str | None,
    api_key: str | None,
    api_version: str | None,
    timeout: httpx.Timeout,
    organization: str | None = None,
) -> Any | None:
    """构造带 422 拒绝钩子的 OpenAI SDK client（Agent 出口专用）。

    保留为唯一**工厂锚点**：单测 patch 本函数时 ``_strict_egress_dispatch`` 退回
    「逐 attempt 构造 + 一次性关闭」的 N04 语义；未被 patch 时由
    :class:`_StrictClientPool` 复用（仅在池淘汰 / 停机时关闭）。返回 ``None`` 时
    保持既有调用形态（不注入 client），判定见 :func:`_strict_client_target`。

    ``organization`` 必须与池键（:func:`_strict_client_pool_key`）同源透传，否则
    不同 organization 会共用一个丢弃了 organization 的 client（D06-06）。仅非空
    且非空白时传给 SDK：``organization=None`` 会让 SDK 回落 ``OPENAI_ORG_ID``
    环境变量，与连接配置不一致。
    """
    target = _strict_client_target(provider=provider, litellm_model=litellm_model, api_base=api_base, api_key=api_key)
    if target is None:
        return None
    base_url, host = target
    # 代理按目标 host 显式决策：本机端点强制直连，其余按 NO_PROXY 白名单；注入
    # client 后不再依赖 litellm_env_context 写入的进程 env（解除全局代理污染）。
    from utils.proxy_manager import ProxyManager

    proxy_kwargs: dict[str, Any] = (
        {"trust_env": False} if host in _LOOPBACK_HOSTS else ProxyManager.get_httpx_proxy_kwargs(host)
    )
    http_client = httpx.AsyncClient(
        event_hooks={"response": [_strict_response_guard_hook]},
        timeout=timeout,
        limits=_STRICT_HTTP_LIMITS,
        **proxy_kwargs,
    )
    if provider == "azure":
        from openai import AsyncAzureOpenAI

        # Azure 以 endpoint / deployment 界定资源，organization 不参与寻址；池键虽含
        # organization（多槽不误用），但不下传 SDK（避免非 OpenAI 语义参数被拒绝）。
        return AsyncAzureOpenAI(
            azure_endpoint=base_url or "",
            api_version=api_version,
            api_key=api_key,
            timeout=timeout,
            max_retries=0,  # 与 per-call num_retries=0 同义：无 SDK 隐藏重试
            http_client=http_client,
        )
    from openai import AsyncOpenAI

    org = organization.strip() if organization else None
    org_kwargs: dict[str, Any] = {"organization": org} if org else {}
    return AsyncOpenAI(
        base_url=base_url,  # OpenAI 官方端点必须为 None 才走 SDK 默认 /v1（防 404）
        api_key=api_key,
        timeout=timeout,
        max_retries=0,
        http_client=http_client,
        **org_kwargs,
    )


_ORIGINAL_STRICT_CLIENT_FACTORY = _build_strict_guard_client


def _strict_client_factory_is_patched() -> bool:
    """单测 patch 工厂时退回逐 attempt 一次性关闭（保留 N04 降级契约）。"""
    return _build_strict_guard_client is not _ORIGINAL_STRICT_CLIENT_FACTORY


async def _close_pooled_client(client: Any, *, label: str) -> None:
    """关闭池化 client（淘汰 / 停机路径）：失败只告警，不改写任何已获结果（N04）。"""
    closer = getattr(client, "close", None) or getattr(client, "aclose", None)
    if not callable(closer):
        return
    try:
        outcome = closer()
        if isawaitable(outcome):
            await asyncio.wait_for(outcome, timeout=_STREAM_CLOSE_GRACE_S)
    except asyncio.CancelledError:
        raise  # R2: 必须传播
    except Exception as close_err:
        import services.ai_service as _ai

        logger.warning(
            "[AIService] Strict egress | Pooled client close failed (%s): %s",
            label,
            _ai.DataSanitizer.sanitize_error(close_err),
        )


class _StrictClientPool:
    """loop-local 有界 LRU 客户端池（P0-7；R11：经 ``get_loop_local`` 挂载）。

    仅服务 strict 新链（``max_retries=0``），不与旧链（``num_retries=2``）共池；
    key 不含动态 ``timeout``（per-call timeout 由 LiteLLM 传给 SDK 请求）。正常
    调用结束只释放引用、不关闭；仅在 LRU 淘汰或停机 ``aclose_all`` 时关闭，关闭
    失败只告警（N04：不得回写任何请求结果）。
    """

    def __init__(self, maxsize: int = _STRICT_CLIENT_POOL_MAXSIZE) -> None:
        self._maxsize = maxsize
        self._clients: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._in_use: dict[tuple[Any, ...], int] = {}
        self._close_tasks: set[asyncio.Task] = set()
        # 配置热重载时仍在用的旧键（F-11）：release() 计数归零后关闭并移除。
        self._stale_keys: set[tuple[Any, ...]] = set()

    def acquire(self, key: tuple[Any, ...], factory: Any) -> Any | None:
        client = self._clients.get(key)
        if client is None:
            client = factory()
            if client is None:
                return None
            self._clients[key] = client
        else:
            self._clients.move_to_end(key)
        # 同键复用即视为该凭证重新启用：撤销热重载时留下的过期标记，避免后续
        # release() 关掉仍被新在途请求持有的 client。
        self._stale_keys.discard(key)
        self._in_use[key] = self._in_use.get(key, 0) + 1
        self._evict_overflow()
        return client

    def release(self, key: tuple[Any, ...]) -> None:
        remaining = self._in_use.get(key, 0) - 1
        if remaining > 0:
            self._in_use[key] = remaining
            return
        self._in_use.pop(key, None)
        if key in self._stale_keys:
            # 热重载前发起、重载时仍在途的请求已全部结束：此刻关闭旧 client。
            self._stale_keys.discard(key)
            client = self._clients.pop(key, None)
            if client is not None:
                self._schedule_close(client)
            return
        # 全部在用期间的临时超界在释放后收敛（否则峰值后长期超上界）。
        self._evict_overflow()

    def invalidate_idle(self) -> None:
        """配置热重载（F-11）：释放旧凭证连接，不打断在途请求。

        空闲 client 立即调度关闭并移除池键（含明文旧密钥的键随对象释放）；
        在用 client 仅标记过期，待 ``release()`` 计数归零后再关闭。调用方必须
        处于运行中事件循环（关闭任务经 ``loop.create_task`` 调度）。
        """
        idle_keys = [key for key in self._clients if self._in_use.get(key, 0) == 0]
        for key in idle_keys:
            self._schedule_close(self._clients.pop(key))
        self._stale_keys.update(key for key, count in self._in_use.items() if count > 0)

    def _evict_overflow(self) -> None:
        while len(self._clients) > self._maxsize:
            victim = next((key for key in self._clients if self._in_use.get(key, 0) == 0), None)
            if victim is None:
                return  # 全部在用：允许临时超出上界，释放后再收敛
            self._schedule_close(self._clients.pop(victim))

    def _schedule_close(self, client: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(_close_pooled_client(client, label="evicted"))
        self._close_tasks.add(task)
        task.add_done_callback(self._close_tasks.discard)

    async def aclose_all(self) -> None:
        clients = list(self._clients.values())
        self._clients.clear()
        self._in_use.clear()
        self._stale_keys.clear()
        for client in clients:
            await _close_pooled_client(client, label="shutdown")
        if self._close_tasks:
            # 等待淘汰路径的在途关闭任务，避免停机后仍有挂起 Task 被销毁。
            await asyncio.gather(*tuple(self._close_tasks), return_exceptions=True)


def _get_strict_client_pool() -> _StrictClientPool:
    from utils.loop_local import get_loop_local

    return get_loop_local(_STRICT_CLIENT_POOL_KEY, _StrictClientPool)


def reset_strict_client_pool() -> None:
    """测试隔离（R7）：丢弃当前循环的池实例（不关闭；停机关闭见 ``aclose_strict_client_pool``）。"""
    from utils.loop_local import del_loop_local

    del_loop_local(_STRICT_CLIENT_POOL_KEY)


def invalidate_strict_client_pool() -> bool:
    """配置热重载：关闭空闲旧 client，在用 client 在 release 后关闭（F-11）。

    仅调度关闭、不阻塞；空闲 client 的关闭任务由事件循环执行。无运行中事件循环
    时不做任何事（无法安全 await 关闭，且不得只移除引用不关闭），返回 ``False``。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    _get_strict_client_pool().invalidate_idle()
    return True


async def aclose_strict_client_pool() -> None:
    """停机：优雅关闭当前循环池内全部 client（失败降级，不影响退出流程）。"""
    pool = _get_strict_client_pool()
    await pool.aclose_all()


def _coerce_stream_usage_int(value: Any) -> int:
    """流式 usage 计数字段安全转换：非整数（缺失 / 异常对象）一律按 0。

    litellm 末 chunk 的 usage 在部分供应商 / 测试替身中可能缺失或不是 int；
    直接把原值透传给计价会触发 ``TypeError``（R21：不可计量按 0 计数并由
    计价层降级为成本未知，不因脏 usage 中断整个流式响应）。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _strict_client_pool_key(
    *,
    provider: str,
    base_url: str | None,
    api_version: str | None,
    api_key: str,
    organization: str | None,
    host: str,
) -> tuple[Any, ...]:
    """池键：``(provider, base_url, api_version, api_key, proxy_key, organization)``。

    ``proxy_key = (bypass, proxy_url)``：``ProxyManager.reapply_proxy_policy()`` 生效
    后键随之变化 → 自动切新槽，旧槽随后按 LRU 淘汰。

    凭据原文直接参与键（仅驻留进程内存、**永不记录日志**）：凭据轮换即换槽；
    不对凭据做哈希——``sha256(api_key)`` 会被 CodeQL 判为「对敏感数据使用弱哈希」
    （py/weak-sensitive-data-hashing），而进程内池键无需摘要保护。
    """
    from utils.proxy_manager import ProxyManager

    proxy_key = ProxyManager.get_proxy_config_key(host)
    return (
        provider,
        base_url,
        api_version,
        api_key,
        proxy_key,
        organization,
    )


@asynccontextmanager
async def _strict_egress_dispatch(
    request_params: dict,
    *,
    provider: str,
    litellm_model: str,
    api_version: str | None,
) -> AsyncIterator[_StrictNoDropResendGuard]:
    """在一次尝试内完成严格守卫绑定与 client 注入（池化复用 / patch 兼容）。

    - **未被 patch**：经 loop-local :class:`_StrictClientPool` 复用 ``AsyncOpenAI`` /
      ``AsyncAzureOpenAI``，422 守卫经 ``ContextVar`` 绑定本次尝试（并发零串扰），
      正常结束只释放引用、不关闭（关闭只在池淘汰 / 停机）；
    - **被单测 patch**：逐 attempt 调用工厂并一次性关闭，保留 N04 降级契约；
    - **未注入 client**（原生 SDK provider / 未显式给出凭据）：保留
      ``litellm_env_context()`` 代理环境；注入 client 时解除该全局 env 改写
      （代理已按目标 host 显式决策）。

    N04：关闭属于收尾动作——已获响应与报告用量已在离开本上下文前解析完毕，关闭
    失败（异常 / 挂起超时）只降级为 warning 并单列到 ``guard.close_error``，不得
    改写本次尝试的结果与用量（有界宽限同 ``_close_chat_stream``）。取消始终传播
    （R2）。
    """
    from utils.proxy_manager import ProxyManager

    guard = _StrictNoDropResendGuard()
    token = _STRICT_GUARD_CONTEXT.set(guard)
    client: Any | None = None
    pool: _StrictClientPool | None = None
    pool_key: tuple[Any, ...] | None = None
    patched = _strict_client_factory_is_patched()
    api_base = request_params.get("api_base")
    api_key = request_params.get("api_key")
    try:
        if patched:
            client = _build_strict_guard_client(
                provider=provider,
                litellm_model=litellm_model,
                api_base=api_base,
                api_key=api_key,
                api_version=api_version,
                timeout=request_params["timeout"],
                organization=request_params.get("organization"),
            )
        else:
            target = _strict_client_target(
                provider=provider, litellm_model=litellm_model, api_base=api_base, api_key=api_key
            )
            if target is not None:
                base_url, host = target
                pool = _get_strict_client_pool()
                # 池键与工厂参数必须同源（D06-06）：organization 进入池键区分槽位，
                # 构造 client 时同样透传，否则不同 organization 共用丢弃组织的 client。
                organization = request_params.get("organization")
                pool_key = _strict_client_pool_key(
                    provider=provider,
                    base_url=base_url,
                    api_version=api_version,
                    api_key=api_key or "",
                    organization=organization,
                    host=host,
                )
                client = pool.acquire(
                    pool_key,
                    lambda: _build_strict_guard_client(
                        provider=provider,
                        litellm_model=litellm_model,
                        api_base=api_base,
                        api_key=api_key,
                        api_version=api_version,
                        timeout=_STRICT_CLIENT_TIMEOUT,
                        organization=organization,
                    ),
                )
        if client is not None:
            request_params["client"] = client
        env_ctx = nullcontext() if client is not None else ProxyManager.litellm_env_context()
        with env_ctx:
            yield guard
    finally:
        _STRICT_GUARD_CONTEXT.reset(token)
        if patched:
            if client is not None:
                try:
                    await asyncio.wait_for(client.close(), timeout=_STREAM_CLOSE_GRACE_S)
                except asyncio.CancelledError:
                    raise  # R2: 必须传播
                except Exception as close_err:
                    guard.close_error = close_err
                    import services.ai_service as _ai

                    logger.warning(
                        "[AIService] Strict egress | Injected client close failed after dispatch "
                        "(response kept, cleanup status single-column): %s",
                        _ai.DataSanitizer.sanitize_error(close_err),
                    )
        elif pool is not None and pool_key is not None:
            pool.release(pool_key)


def _strict_params_policy_error(
    guard: _StrictNoDropResendGuard | None,
    attempt_context: AttemptContext,
) -> AIProviderParamsRejectedError | None:
    """首个 422 被严格中止时给出带 attempt 身份的策略异常（否则 ``None``）。

    消息只含状态码与 attempt / invocation 身份（R9：不含凭据与请求正文）。
    """
    if guard is None or guard.rejected_status is None:
        return None
    return AIProviderParamsRejectedError(
        detail=(
            f"Provider rejected request parameters with HTTP {guard.rejected_status}; "
            "strict Agent egress stopped before LiteLLM drop_params resend "
            f"(attempt_id={getattr(attempt_context, 'attempt_id', None)}, "
            f"invocation_id={getattr(attempt_context, 'invocation_id', None)})"
        )
    )


# === Agent 出口单候选钉定（检视 M17：禁跨部署 fallback / 禁部署级 auto_router）===
# ``litellm.acompletion`` 在请求未显式传 fallbacks 时读取模块级全局
# ``litellm.model_fallbacks``（litellm.main：``fallbacks = fallbacks or litellm.model_fallbacks``），
# 非空即会在失败时静默改发别的部署/模型：本次连接的固定候选、授权目标与审计
# destination 全部失效，且 Router 式 fallback 可能以非流式重发截断已产出的流式
# 内容。部署级 ``auto_router/...`` 模型同理（部署内部再路由）。Agent 出口要求每
# 请求候选可核，故两者命中即零出站拒绝；不改全局配置（避免与旧链竞态），旧链
# （``_router_failover`` 的部署级 fallback）行为保持不变。
_AUTO_ROUTER_MODEL_PREFIX: Final[str] = "auto_router/"


def _effective_cross_deployment_fallbacks() -> list[Any]:
    """当前生效的 LiteLLM 全局跨部署 fallback 列表（生产为真实 litellm 模块）。

    litellm 声明该全局为 ``Optional[list]``；测试替身（MagicMock/SimpleNamespace）
    等其它形态不构成「已配置的 fallback 列表」，按未配置处理（不伪装已核验）。
    """
    import services.ai_service as _ai

    raw = getattr(_ai.litellm, "model_fallbacks", None)
    if isinstance(raw, (list, tuple)):
        return [item for item in raw if item]
    return []


def _assert_fixed_candidate_egress(litellm_model: str, bare_model: str, attempt_context: AttemptContext) -> None:
    """Agent 出口单候选钉定（M17）：跨部署 fallback / 部署级 auto_router 零出站拒绝。

    判据（任一命中即拒绝，均在凭据解析与网络之前）：
    - 全局跨部署 fallback 非空——失败时 LiteLLM 会静默改发其它部署，候选不可核、
      连接/目标与本次授权不一致，且可能非流式重发截断流式输出；
    - 模型为部署级 auto_router（``auto_router/...``）——部署内部自行再路由，同样
      绕过本次固定候选。

    消息只含 attempt 身份与模型名（R9：不含凭据、不含请求正文）。
    """
    if _effective_cross_deployment_fallbacks():
        raise ValueError(
            "Agent egress forbids cross-deployment fallbacks: litellm.model_fallbacks is configured, "
            f"candidate is not fixed (attempt_id={attempt_context.attempt_id}, model={litellm_model}); "
            "refusing outbound dispatch"
        )
    if bare_model.startswith(_AUTO_ROUTER_MODEL_PREFIX) or litellm_model.startswith(_AUTO_ROUTER_MODEL_PREFIX):
        raise ValueError(
            "Agent egress forbids deployment-level auto_router models "
            f"(attempt_id={attempt_context.attempt_id}, model={litellm_model}); refusing outbound dispatch"
        )


# Anthropic 思考预算下限：``budget_tokens >= 1024`` 且 ``budget_tokens < max_tokens``。
_ANTHROPIC_MIN_THINKING_BUDGET_TOKENS: Final[int] = 1024


def _is_anthropic_family(model: str) -> bool:
    """模型是否属于 Anthropic（Claude）家族。

    ``bedrock/`` / ``vertex_ai/`` 同时托管非 Claude 模型，故托管前缀之后仍需
    模型名证据，避免把其他供应商模型误判为 Anthropic。
    """

    lowered = model.lower()
    return lowered.startswith(("anthropic/", "bedrock/", "vertex_ai/")) and "claude" in lowered


# Claude 思考参数形态按代际分流：4.5 使用 ``type=enabled + budget_tokens``；
# 4.6 起 Anthropic 弃用/移除 ``budget_tokens``，改为 adaptive thinking +
# ``output_config.effort``（字段名以锁定 litellm 的推导结果为准）。
# 次版本分隔符同时接受 ``-`` 与 ``.``：``claude-sonnet-4.5`` / ``4.6`` 的点号写法
# 若不识别会被误判为 4.0（丢失摘要并击穿小输出上限守卫）。次版本限 1~2 位且不得
# 再接数字：``claude-sonnet-4-20250514`` 的日期后缀不得被误读为次版本（否则 4.0
# 会被判成 4.20250514）。
_CLAUDE_MODEL_VERSION_PATTERN: Final = re.compile(r"claude-(?:opus|sonnet|haiku)-(\d{1,2})(?:[.-](\d{1,2})(?!\d))?")
_CLAUDE_BUDGETED_THINKING_GENERATION: Final = (4, 5)
_CLAUDE_ADAPTIVE_THINKING_GENERATION: Final = (4, 6)
_ANTHROPIC_THINKING_EFFORTS: Final = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})


def _claude_thinking_mode(model: str) -> str:
    """按 Claude 代际判定思考参数形态：``"adaptive"`` / ``"budgeted"`` / ``"none"``。

    放弃逐模型子串白名单——Claude 4.7+/5.x 不列入旧白名单时会整体丢失思考摘要
    （落入 ``reasoning_effort`` 分支且被 ``"claude" not in model`` 过滤）。代际由
    模型名中的 ``claude-<family>-<major>[-<minor>]`` 片段解析，``bedrock/`` /
    ``vertex_ai/`` 托管 id（``anthropic.claude-...`` / ``claude-...@date``）同样适用。
    """

    if not _is_anthropic_family(model):
        return "none"
    match = _CLAUDE_MODEL_VERSION_PATTERN.search(model.lower())
    if match is None:
        return "none"
    generation = (int(match.group(1)), int(match.group(2) or 0))
    if generation >= _CLAUDE_ADAPTIVE_THINKING_GENERATION:
        return "adaptive"
    if generation >= _CLAUDE_BUDGETED_THINKING_GENERATION:
        return "budgeted"
    return "none"


#: 私有能力探测失败的一次性告警去重键（``<阶段>:<异常类型>``）。键空间只随
#: litellm 的失败形态增长（导入失败 / 调用失败 × 少量异常类型），不随请求数增长。
_anthropic_effort_probe_failure_keys: set[str] = set()


def _reset_anthropic_effort_probe_warnings() -> None:
    """清除私有 API 探测告警去重状态（测试隔离用，R7 合规）。"""

    _anthropic_effort_probe_failure_keys.clear()


def _warn_anthropic_effort_probe_failure(stage: str, model: str, provider: str | None, exc: BaseException) -> None:
    """私有 API 探测失败按固定键去重告警（R9：只含模型名与异常类型，不含凭据/正文）。"""

    key = f"{stage}:{type(exc).__name__}"
    if key in _anthropic_effort_probe_failure_keys:
        # 并发下至多多打一条重复告警，不影响返回值语义，故不加锁。
        return
    _anthropic_effort_probe_failure_keys.add(key)
    logger.warning(
        "[AIService] litellm AnthropicConfig._model_supports_effort_param 探测失败"
        "(stage=%s, exc=%s)，Claude adaptive 思考档位将不下发 output_config.effort"
        "（服务端取默认档）；疑似 litellm 私有 API 变更 (model=%s, provider=%s)",
        stage,
        type(exc).__name__,
        model,
        provider or "anthropic",
    )


def _anthropic_effort_param_supported(model: str, provider: str | None) -> bool:
    """litellm 成本表是否允许该模型通过 ``output_config.effort`` 承载思考档位。

    adaptive thinking 的档位不在 ``thinking`` 载荷内，而由 litellm 依据
    ``reasoning_effort`` 转译为 ``output_config.effort``。同代际的 Haiku（如 4.6）
    虽支持 adaptive thinking 却不支持该字段，直接下发会被 litellm 以
    ``BadRequestError`` 拒绝。能力查询失败时保守返回 ``False``：仍保留 adaptive
    摘要，只是不下发档位（服务端取默认档），绝不以未知参数触发出站失败。

    所依赖的 ``_model_supports_effort_param`` 是 litellm 私有符号，升级后可能改名
    或移除；探测失败（导入或调用异常）时按固定键去重打一次 ``WARNING``，避免
    档位无声失效且不逐请求刷屏。``except Exception`` 不覆盖 ``CancelledError``
    （``BaseException``），取消信号照常传播（R2）。
    """

    try:
        from litellm.llms.anthropic.chat.transformation import AnthropicConfig
    except Exception as exc:
        _warn_anthropic_effort_probe_failure("import", model, provider, exc)
        return False
    try:
        return bool(AnthropicConfig._model_supports_effort_param(model, provider or "anthropic"))
    except Exception as exc:
        _warn_anthropic_effort_probe_failure("call", model, provider, exc)
        return False


def _thinking_summary_request(
    effort: str, model: str, max_output_tokens: int | None
) -> tuple[dict[str, Any], int | None] | None:
    """按 Claude 代际把 ``thinking_policy.summary`` 转译为可读摘要请求（不可判定即 None）。

    - Claude 4.5（``budgeted``）：``{"type": "enabled", "budget_tokens": ...,
      "display": "summarized"}``；预算取 litellm 官方努力档常量，并保证
      ``budget_tokens < max_tokens``（Anthropic 硬约束）。
    - Claude 4.6+/5.x（``adaptive``）：``{"type": "adaptive", "display": "summarized"}``，
      不再携带 ``budget_tokens``；档位由调用方经 ``reasoning_effort`` 交给 litellm
      转译为 ``output_config.effort``。
    - 返回第二项为本次生效输出上限，供调用方在连接未配置输出上限时补齐
      ``max_tokens``（4.5 按 ``budget + OUTPUT_RESERVE_TOKENS`` 推导，adaptive 沿用
      项目输出预留）；连接已配置时原样返回。
    - 其他供应商/模型返回 None，保持既有 ``reasoning_effort`` 路径，不发送未知参数。
    """

    mode = _claude_thinking_mode(model)
    if mode == "none" or effort not in _ANTHROPIC_THINKING_EFFORTS:
        return None
    if mode == "adaptive":
        effective_max_output = max_output_tokens
        if effective_max_output is None:
            from services.ai_service.token_budget import OUTPUT_RESERVE_TOKENS

            # adaptive 无思考预算下限，但 Anthropic 仍要求 max_tokens；沿用项目输出预留。
            effective_max_output = int(OUTPUT_RESERVE_TOKENS)
        return ({"type": "adaptive", "display": "summarized"}, effective_max_output)
    try:
        from litellm.constants import (
            DEFAULT_REASONING_EFFORT_HIGH_THINKING_BUDGET,
            DEFAULT_REASONING_EFFORT_LOW_THINKING_BUDGET,
            DEFAULT_REASONING_EFFORT_MAX_THINKING_BUDGET,
            DEFAULT_REASONING_EFFORT_MEDIUM_THINKING_BUDGET,
            DEFAULT_REASONING_EFFORT_MINIMAL_THINKING_BUDGET,
            DEFAULT_REASONING_EFFORT_XHIGH_THINKING_BUDGET,
        )
    except Exception:
        return None
    budgets = {
        "minimal": DEFAULT_REASONING_EFFORT_MINIMAL_THINKING_BUDGET,
        "low": DEFAULT_REASONING_EFFORT_LOW_THINKING_BUDGET,
        "medium": DEFAULT_REASONING_EFFORT_MEDIUM_THINKING_BUDGET,
        "high": DEFAULT_REASONING_EFFORT_HIGH_THINKING_BUDGET,
        "xhigh": DEFAULT_REASONING_EFFORT_XHIGH_THINKING_BUDGET,
        "max": DEFAULT_REASONING_EFFORT_MAX_THINKING_BUDGET,
    }
    budget = budgets.get(effort)
    if not isinstance(budget, int):
        return None
    effective_max_output = max_output_tokens
    if effective_max_output is None:
        from services.ai_service.token_budget import OUTPUT_RESERVE_TOKENS

        # 预算之外仍需给正文留出项目输出预留，避免 thinking 占满 max_tokens。
        effective_max_output = int(budget) + int(OUTPUT_RESERVE_TOKENS)
    available = effective_max_output - 1
    if available < _ANTHROPIC_MIN_THINKING_BUDGET_TOKENS:
        return None
    return (
        {
            "type": "enabled",
            "budget_tokens": min(budget, available),
            "display": "summarized",
        },
        effective_max_output,
    )


def _check_reasoning_support(model: str) -> bool:
    """检查模型是否支持推理增强 (reasoning_content)

    R16: litellm 惰性加载后，__init__ 链不得触发 import。此处仅当 litellm 已加载
    （模块级符号非 None）时才用 litellm.utils.supports_reasoning；未加载或调用异常
    时保守返回 ``False``（不可判定即视为不支持，见 §3.1c-review #2）。

    P0-3：先经 ``resolve_catalog_model_id`` 把运行前缀（qwen/openai/google…）归一为
    litellm 官方目录键（dashscope/zai/gemini…），否则国内模型与 Gemini 能力恒判 False。
    """
    import services.ai_service as _ai
    from utils.llm_providers import resolve_catalog_model_id

    model = resolve_catalog_model_id(model)
    if _ai.litellm is not None:
        try:
            return _ai.litellm.utils.supports_reasoning(model=model)
        except Exception as exc:
            log_classified(
                logger,
                exc,
                "general",
                "[AIService] supports_reasoning check failed (%s) for %s: %s, treating as not reasoning",
                model,
                exc_info=True,
            )
    return False


def _check_response_schema_support(model: str) -> bool:
    """检查模型是否支持 'response_schema' 结构化输出（OSS 检视 A4）。

    与 ``_check_reasoning_support`` 同一范式：litellm 惰性加载后才能用
    ``litellm.utils.supports_response_schema`` 精确判定；未加载或调用异常时
    保守返回 ``False``（不可判定即视为不支持，见 §3.1c-review #2），调用方
    保持既有 ``json_object`` 路径，行为退化为现状（不回归）。
    """
    import services.ai_service as _ai
    from utils.llm_providers import resolve_catalog_model_id

    model = resolve_catalog_model_id(model)
    if _ai.litellm is not None:
        try:
            return _ai.litellm.utils.supports_response_schema(model=model)
        except Exception as exc:
            log_classified(
                logger,
                exc,
                "general",
                "[AIService] supports_response_schema check failed (%s) for %s: %s, treating as unsupported",
                model,
                exc_info=True,
            )
    return False


def _is_message_cache_provider(model: str) -> bool:
    """消息级 ``cache_control`` 标注只对显式缓存点供应商有意义（§3.1-2）。

    OpenAI 等自动缓存供应商不接受 ``cache_control_injection_points``；按模型
    前缀保守判定，未列出的供应商静默忽略（不以外参触发 422）。
    """

    return model.startswith(("anthropic/", "bedrock/", "vertex_ai/", "openrouter/"))


def _check_prompt_caching_support(model: str) -> bool:
    """模型是否支持提示缓存标注（§3.1-2 缓存策略转译的前提）。

    与 ``_check_reasoning_support`` 同一范式：litellm 已加载时用
    ``supports_prompt_caching`` 精确判定；不可判定即视为不支持（保守忽略缓存
    策略，不以非法外参触发 ``drop_params=False`` 拒绝）。
    """
    import services.ai_service as _ai
    from utils.llm_providers import resolve_catalog_model_id

    model = resolve_catalog_model_id(model)
    if _ai.litellm is not None:
        try:
            return _ai.litellm.utils.supports_prompt_caching(model=model)
        except Exception as exc:
            log_classified(
                logger,
                exc,
                "general",
                "[AIService] supports_prompt_caching check failed (%s) for %s: %s, treating as unsupported",
                model,
                exc_info=True,
            )
    return False


# P1-1：消息级缓存断点上限与 litellm.constants.MAX_CACHE_CONTROL_BLOCKS 对齐
# （4）；此处自带常量避免导入期触达 litellm（R16）。
_MAX_CACHE_CONTROL_BLOCKS: Final[int] = 4
# P1-1：注入 system 缓存断点的最小 System Prompt 规模（tokens）。低于该阈值缓存
# 收益不足以抵消断点元数据开销。
_PROMPT_CACHE_MIN_TOKENS: Final[int] = 1024
# F-09：追加多轮历史断点（``index: -1``）的最小非 system 消息数。不足 3 条视为
# 首轮/短会话，追加只会白付 cache write 溢价。
_PROMPT_CACHE_HISTORY_MIN_MESSAGES: Final[int] = 3


def _build_cache_injection_points(messages: list[dict], tools: list[dict] | None) -> list[dict]:
    """构造消息级缓存断点（P1-1/F-09）：末条 system + 多轮负索引 + 工具定义，上限 4 块。

    F-09：``role="system"`` 会逐条占用消息级槽位（litellm ``AnthropicCacheControlHook``
    为 ``tool_config`` 预留 1 槽后仅剩 3 槽），≥3 条 system 消息即挤掉多轮历史断点。
    改为只标记**最后一条非空 system** 消息的显式索引：Anthropic 前缀累计缓存覆盖
    其前全部 system 消息，单槽即达同等效果。
    ``{"index": -1}`` 指向最后一条消息，仅在非 system 消息数 ≥
    ``_PROMPT_CACHE_HISTORY_MIN_MESSAGES`` 且末条消息未被 system 断点覆盖时追加；
    ``tool_config`` 缓存工具定义块。
    """
    points: list[dict] = []
    system_indices = [index for index, message in enumerate(messages) if message.get("role") == "system"]
    # Anthropic 转译会丢弃空文本 system block；断点须落在可承载文本的最后一条 system 上，
    # 否则断点随空 block 一起消失，system 缓存静默失效。
    cache_target: int | None = next(
        (index for index in reversed(system_indices) if str(messages[index].get("content") or "").strip()),
        None,
    )
    if cache_target is not None:
        points.append({"location": "message", "index": cache_target})
    if len(messages) - len(system_indices) >= _PROMPT_CACHE_HISTORY_MIN_MESSAGES and cache_target != len(messages) - 1:
        points.append({"location": "message", "index": -1})
    if tools:
        points.append({"location": "tool_config"})
    return points[:_MAX_CACHE_CONTROL_BLOCKS]


def _supports_prompt_cache_key(provider: str, api_base: str | None, adapter_options: Mapping[str, Any] | None) -> bool:
    """``prompt_cache_key`` 仅 OpenAI 官方端点原生支持（P1-1）。

    实测 DeepSeek / DashScope 转换器不识别该参数（仅因继承 OpenAI 配置而透出），
    Anthropic / Gemini / Zai 在 ``drop_params=False`` 下直接抛
    ``UnsupportedParamsError``。非官方兼容端点须经
    ``adapter_options["enable_prompt_cache_key"]=True`` 显式开启。
    """
    if provider != "openai":
        return False
    if (adapter_options or {}).get("enable_prompt_cache_key") is True:
        return True
    if not api_base:
        return True
    return (urlparse(api_base).hostname or "").lower() == _OPENAI_DEFAULT_HOST


def _prompt_cache_key_for(
    scope: str,
    messages: list[dict],
    tools: list[dict] | None = None,
    *,
    static_instructions: Sequence[str] | None = None,
) -> str:
    """基于**共享静态前缀**生成稳定的非敏感缓存路由键（F-03 / ERR-05，P1-1）。

    仅静态前缀参与摘要：``static_instructions`` 非空时以其为唯一文本来源（能力
    动态 instruction part 如剩余预算逐轮变化，不得进入键，ERR-05）；否则回退取
    system 消息内容。批量选股的逐股 user prompt、聊天的逐轮历史
    （user/assistant/tool 消息）不属于共享前缀，纳入后同一 System Prompt 会为
    每个请求生成唯一键，OpenAI 缓存路由 0% 复用（检视 F-03）。文本按出现顺序
    去重（会话级 system 提示可能随历史逐轮重复出现，重复不得改变键）；工具按
    序列化文本排序后摘要，工具列表顺序变化不影响键（路由稳定）。

    ``scope`` 为调用方给定的稳定路由域（场景 id / 固定通道名），只允许非敏感
    常量或哈希缩写；键本身只含摘要（``qtrading:<scope>:<12 位摘要>``，agent_chat
    下 32 字符，不超供应商键长上限），不含 prompt 正文与会话明文（R9）。
    """
    if static_instructions:
        static_payload: dict[str, Any] = {"instructions": list(dict.fromkeys(static_instructions))}
    else:
        system_contents = [
            json.dumps(message.get("content"), ensure_ascii=False, sort_keys=True, default=str)
            for message in messages
            if message.get("role") == "system"
        ]
        static_payload = {"system": list(dict.fromkeys(system_contents))}
    if tools:
        static_payload["tools"] = sorted(
            json.dumps(tool, ensure_ascii=False, sort_keys=True, default=str) for tool in tools
        )
    serialized = json.dumps(static_payload, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:12]
    return f"qtrading:{scope}:{digest}"


def build_router_model_list(
    failover_config: dict,
    failover_credentials: dict[str, dict] | None = None,
) -> tuple[list[dict], list[str]]:
    """primary + fallbacks → litellm.Router.model_list（L4，构造期 D8-1 校验）。

    复用 ``LiteLLMClient._build_litellm_params`` 的跨供应商凭据隔离逻辑作为单点解析
    （零漂移）：每个候选模型以 model_override 形式送入，取回 model/api_key/api_base。

    D8-1 迁移（R9 凭证跨域泄露防护）：
    - 跨供应商 fallback 缺专属 key 时该调用抛 ``AIConfigError``，此处捕获后**排除该项**，
      记入返回的 ``excluded`` 清单（绝不静默以全局 key 回退，也不连坐 primary —
      primary 永不因 fallback 配置缺陷中断）。
    - primary 构造失败（缺 model / 无 key）向上传播：云端口已由 ``is_cloud_available``
      前置把关，primary 缺失属程序错误，不可静默丢弃。

    Returns:
        (model_list, excluded):
        - model_list: ``[{"model_name": str, "litellm_params": {...}}]``，
          每项 litellm_params 含 model/api_key/api_base（Azure 含 api_version）。
        - excluded: 因缺专属 key 被排除的 "provider/model" 字符串列表（供调用方 warning）。
    """
    if failover_credentials is None:
        failover_credentials = {}

    primary = failover_config.get("primary", "")
    fallbacks = failover_config.get("fallbacks", []) or []
    primary_config = failover_config.get("primary_config") or {}

    model_list: list[dict] = []
    excluded: list[str] = []

    def _resolve(candidate: str, *, is_primary: bool) -> dict:
        """单个候选模型 → litellm_params（经 _build_litellm_params 单点解析）。"""
        # 空 messages：_build_litellm_params 只解析 provider/model/凭据，不消耗消息内容
        return LiteLLMClient._build_litellm_params(
            primary_config,
            messages=[],
            model_override=candidate if not is_primary else None,
            failover_credentials=failover_credentials,
        )

    def _to_litellm_params(params: dict) -> dict:
        """候选解析结果 → Router litellm_params（含已解析的 api_version 透传）。"""
        litellm_params: dict = {
            "model": params.get("model"),
            "api_key": params.get("api_key"),
            "api_base": params.get("api_base"),
        }
        # D06-03：Azure 路由依赖 api_version，非空时原样透传；非 Azure 候选不引入该键。
        api_version = params.get("api_version")
        if api_version:
            litellm_params["api_version"] = api_version
        return litellm_params

    if primary:
        params = _resolve(primary, is_primary=True)
        model_list.append({"model_name": primary, "litellm_params": _to_litellm_params(params)})

    for fb in fallbacks:
        if not fb:
            continue
        try:
            params = _resolve(fb, is_primary=False)
        except AIConfigError:
            # D8-1：缺专属 key → 排除该项，不静默回退全局 key；不阻断 primary 与其他 fallback
            excluded.append(fb)
            continue
        model_list.append({"model_name": fb, "litellm_params": _to_litellm_params(params)})

    return model_list, excluded


def _ensure_router_loaded(failover_credentials: dict[str, dict] | None = None) -> bool:
    """惰性构造 litellm.Router 并返回是否可用（L4）。

    与 ``_ensure_litellm_loaded`` 同一范式（构造哨兵 + 失败优雅降级）：
    - model_list 经 ``build_router_model_list`` 从最新 failover 配置单点构造——
      跨供应商缺专属 key 的 fallback 已排除（D8-1），排除项记 warning 不连坐 primary。
    - ``failover_credentials`` 复用 AIService._setup_client 预加载的跨供应商凭据缓存
      （_router_failover 传入），避免构造期在 hot path 触发同步 keyring 调用
      （检视 MINOR-3 修复）。
    - fallback 映射表（Router.fallbacks，{model_name: [fallback names]}）只登记
      model_list 中实际存在的 model_name：excluded 项不可引用，否则 Router 构造校验
      失败（引用未注册 model_name）。
    - 重试/冷却/fallback 表在 Router 构造级配置（retry_policy / context_window 等
      精调见 M3）。

    返回 False 含义：litellm 未加载 / failover 配置缺 primary / 构造异常。调用方
    （``_router_failover``）收敛为 AIServiceUnavailableError，不静默回退任何
    非 Router 路径。
    """
    # Any 标注：sys.modules 返回 ModuleType（与 _ensure_litellm_loaded 同风格）。
    _ai: Any = sys.modules["services.ai_service"]

    if _ai._router_import_attempted:
        return _ai._litellm_router is not None
    _ai._router_import_attempted = True

    # Router 是 litellm 子模块，须先完成 litellm 加载（_ensure_litellm_loaded 幂等）。
    if not _ai._ensure_litellm_loaded():
        return False

    from utils.config_handler import ConfigHandler

    try:
        failover_config = ConfigHandler.get_failover_config()
        model_list, excluded = build_router_model_list(failover_config, failover_credentials=failover_credentials)
        if excluded:
            logger.warning(
                "[AIService] Failover | %d fallback(s) excluded from Router (missing dedicated API key): %s",
                len(excluded),
                ", ".join(excluded),
            )

        primary = failover_config.get("primary", "")
        fallbacks = failover_config.get("fallbacks", []) or []
        available_names = {item["model_name"] for item in model_list}
        accessible_fallbacks = [fb for fb in fallbacks if fb in available_names]
        # litellm 1.102.1 校验 fallbacks/context_window_fallbacks 为 list-of-dicts
        # 形式 [{model_name: [fallback model_names]}]（validate_fallbacks 逐项要求 dict）。
        cross_model_fallbacks = [{primary: accessible_fallbacks}] if (primary and accessible_fallbacks) else []

        # 参数语义（M3，经 litellm 1.102.1 源码 + 构造验证）：
        # - num_retries：同供应商瞬时错误（429/5xx/超时）原地重试次数，与旧手写循环的
        #   LITELLM_MAX_RETRIES（per-request num_retries）对齐（A2 语义：瞬时可自动重试
        #   的错误交由 litellm 承担，Router 负责跨供应商切换）。
        # - retry_policy AuthenticationErrorRetries=0：401 认证错误契约保险——源码默认
        #   行为已在 should_retry_this_error 中因部署数=1 直接 raise（不重试不 fallback），
        #   显式置 0 防 litellm 版本演进悄悄改变该语义；其余字段留 None 走默认
        #   _should_retry(status_code) 判定（401→raise，429/5xx→重试）。
        # - context_window_fallbacks：超长请求（ContextWindowExceededError）专属 fallback
        #   表，与客户端超长预检（_router_failover 内 _estimate_tokens 标尺）构成双层防线。
        # - fallbacks：普通可重试错误（429/5xx/超时）的跨模型切换表（按序尝试；受
        #   max_fallbacks=5 与业务 fallback 数量自然双限）。
        # - cooldown_time：供应商连续失败后的冷却秒数（健康路由避免请求打到刚失败的供应商）。
        # - ContentPolicyViolationError 未配置专属 content_policy_fallbacks：Router 默认
        #   会尝试普通 fallback（行为增强，旧循环直抛语义不再保留——落在文档/ADR 中说明）。
        _ai._litellm_router = _ai.litellm.Router(
            model_list=model_list,
            num_retries=LITELLM_MAX_RETRIES,
            retry_policy=_ai.litellm.RetryPolicy(AuthenticationErrorRetries=0),
            fallbacks=cross_model_fallbacks,
            context_window_fallbacks=cross_model_fallbacks,
            cooldown_time=30.0,
        )
        return True
    except Exception as exc:
        # 兼容不同 litellm 版本 / 构造参数校验失败：Router 不可用即降级（不向上抛，
        # 避免把配置缺陷升级为全局崩溃；失败由 _router_failover 的
        # AIServiceUnavailableError 承载）。except Exception 不误捕
        # asyncio.CancelledError / KeyboardInterrupt（R2）。
        _ai._litellm_router = None
        logger.warning(
            "[AIService] Failover | Router construction failed, cloud failover disabled: %s",
            _ai.DataSanitizer.sanitize_error(exc),
        )
        return False


def _azure_endpoint(config: dict) -> str:
    """Azure endpoint：优先 resource_name，其次连接 base_url。"""
    azure_resource_name = config.get("azure_resource_name", "")
    if azure_resource_name:
        return f"https://{azure_resource_name}.openai.azure.com"
    return config.get("base_url", "")


class _UnifiedDispatchPrep(NamedTuple):
    """统一链（单连接 / 聊天回合）共享准备段产物（P2-1a，纯重构，行为不变）。"""

    provider: str
    litellm_model: str
    api_version: str | None
    api_key: str | None
    timeout: httpx.Timeout


async def _prepare_unified_dispatch(
    *,
    resolved_connection: ResolvedConnection,
    deadline: float,
    attempt_context: AttemptContext,
    invocation_id: str,
    dispatch_kind: str,
) -> _UnifiedDispatchPrep:
    """统一链双出口共享准备段（P2-1a）：门控 → 前缀 → 租约 → 凭据 → 超时裁剪。

    与 ``invoke_single_connection`` / ``invoke_chat_connection`` 内联版本逐段同源：
    SEC-01 许可复核（零出站）→ 惰性加载 litellm → deadline 预算双查（F29）→
    provider 前缀（azure / LLM_PROVIDERS）→ azure/custom 空 api_base 零出站（P0-7）
    → M17 单候选钉定 → F06 凭据租约一致性 → 凭据解析（keyring 同步 IO offload）。

    ``dispatch_kind`` 仅用于保持两条链既有的 TimeoutError 文案（cloud inference /
    chat turn），不参与任何分支判定。
    """
    loop = asyncio.get_running_loop()
    verify_egress_ack_permit(
        getattr(attempt_context, "egress_permit", None),
        attempt_context=attempt_context,
        resolved_connection=resolved_connection,
        invocation_id=invocation_id,
        now=loop.time(),
    )

    if not await _ensure_litellm_loaded_async():
        raise RuntimeError("LiteLLM not installed, cloud LLM features disabled")

    remaining = deadline - loop.time()
    if remaining <= 0:
        raise TimeoutError(f"Deadline exhausted before {dispatch_kind} dispatch.")

    adapter_options = resolved_connection.adapter_options
    adapter_timeout = float(adapter_options.get("timeout", DEFAULT_CLOUD_TIMEOUT) or DEFAULT_CLOUD_TIMEOUT)
    timeout_val = min(adapter_timeout, remaining)
    if timeout_val <= 0:
        raise TimeoutError("Deadline exhausted after adapter timeout resolution.")

    # model 前缀拼接（ResolvedConnection.model 为裸 deployment/model 名）。
    model = resolved_connection.model
    provider = resolved_connection.provider
    if provider == "azure":
        litellm_model = f"azure/{model}"
        from utils.llm_providers import AZURE_DEFAULT_API_VERSION

        api_version: str | None = adapter_options.get("api_version", AZURE_DEFAULT_API_VERSION)
    else:
        from utils.llm_providers import LLM_PROVIDERS

        prefix = LLM_PROVIDERS.get(provider, {}).get("litellm_prefix", "openai")
        litellm_model = f"{prefix}/{model}"
        api_version = None

    # P0-7：azure（部署制）/ custom（无默认端点）留空 api_base 时没有可镜像的
    # 默认端点，任何出站都可能把凭据发往错误目的域 → 零出站拒绝（UI 侧同步
    # 强制必填，见 ModelConnectionsViewModel._validate_draft）。
    if provider in ("azure", "custom") and not resolved_connection.api_base:
        raise ValueError(f"Provider '{provider}' requires a non-empty api_base; refusing outbound dispatch")

    # M17：单候选钉定（零 keyring 读、零网络的最早可核点）——全局跨部署 fallback
    # 或部署级 auto_router 命中即拒绝，禁止「按部署顺手开」的隐式改发。
    _assert_fixed_candidate_egress(litellm_model, model, attempt_context)

    # F06：解析租约一致性——版本化凭据的 ref 必须由 credential_version 派生
    # （形态与 ModelConfigurationService.prepare_credential_version 生成侧
    # ``keyring:model-connection-{version}`` 同源），否则许可校验的版本与实际
    # 解析目标不同源（快照数据损坏 / ref 被偷换），fail-closed 拒绝出站
    # （零 keyring 读、零网络）。version=None（ref 缺失 / env: / 旧手工项）
    # 无租约语义，不校验。
    if resolved_connection.credential_version is not None:
        expected_ref = f"keyring:model-connection-{resolved_connection.credential_version}"
        if resolved_connection.credential_ref != expected_ref:
            raise ValueError(
                "Credential ref does not match versioned lease "
                f"(version={resolved_connection.credential_version}), refusing outbound dispatch"
            )

    # R16：keyring 为同步 IO，凭据解析 offload 线程池（None 亦走同路径，
    # 语义为「解析即得无凭据」而非跳过解析）。
    api_key = await ThreadPoolManager().run_async(TaskType.IO, resolve_credential, resolved_connection.credential_ref)

    # F29：凭据解析（同步 keyring offload）耗时不受 deadline 预算约束——出站前
    # 重核剩余预算，耗尽即拒绝（零出站零审计）；httpx 总超时按解析后剩余重新裁剪，
    # 禁止沿用解析前计算的 stale 预算（总时限 = 入口冻结 deadline 全程有效）。
    remaining = deadline - loop.time()
    if remaining <= 0:
        raise TimeoutError("Deadline exhausted after credential resolution, refusing outbound dispatch.")
    timeout_val = min(adapter_timeout, remaining)

    return _UnifiedDispatchPrep(
        provider=provider,
        litellm_model=litellm_model,
        api_version=api_version,
        api_key=api_key,
        timeout=httpx.Timeout(timeout_val, connect=CONNECT_TIMEOUT),
    )


class LiteLLMClient:
    """LiteLLM 云端 LLM 调用子模块（review01-A5b-2）。

    持有 ``AIService`` 实例经 ``self._service`` 访问共享状态（_litellm_config /
    _failover_credentials / 云端可用性 / semaphore / 本地模型加载），
    本模块不 import ``services.ai_service`` 顶层符号以避免循环依赖。
    """

    def __init__(self, service: AIService) -> None:
        self._service = service

    @staticmethod
    def _build_litellm_params(
        llm_config: dict,
        messages: list,
        model_override: str | None = None,
        failover_credentials: dict[str, dict] | None = None,
        **kwargs,
    ) -> dict:
        """
        构建 LiteLLM 请求参数 (静态方法，供 test_connection 复用)

        Args:
            llm_config: LLM 配置字典
            messages: 消息列表
            model_override: 覆盖 llm_config 中的 model 字段（用于 failover 切换供应商）
            failover_credentials: 预加载的跨供应商凭证缓存 {provider: config_dict}
            **kwargs: 其他参数

        Azure 特殊处理:
        - base_url: https://{resource_name}.openai.azure.com (不含 deployments 路径)
        - model: azure/{deployment_name}
        - api_version: 作为独立参数传递
        """
        # 经组合根模块属性访问 ConfigHandler：保证测试
        # patch("services.ai_service.ConfigHandler.get_llm_config_for_provider") 生效。
        import services.ai_service as _ai

        provider = llm_config.get("provider", "custom")
        model = model_override or llm_config.get("model", "")

        if not model:
            raise ValueError("Model ID is required but empty")

        request_params: dict = {
            "messages": messages,
        }

        model_has_prefix = "/" in model
        override_provider_prefix = model.split("/")[0] if model_has_prefix else None
        is_cross_provider = model_has_prefix and model_override is not None and override_provider_prefix != provider

        if provider == "azure" and not model_has_prefix:
            request_params["model"] = f"azure/{model}"
            request_params["api_key"] = llm_config.get("api_key")
            request_params["api_base"] = _azure_endpoint(llm_config)
            from utils.llm_providers import AZURE_DEFAULT_API_VERSION

            request_params["api_version"] = llm_config.get("api_version", AZURE_DEFAULT_API_VERSION)
        elif model_has_prefix:
            # failover 候选格式为 "<provider_id>/<model>"（get_failover_config 约定）：
            # litellm 路由前缀必须按目标供应商的 litellm_prefix 重写（qwen→openai、
            # google→gemini、azure→azure），不可把 provider_id 直接当 litellm 前缀透传。
            from utils.llm_providers import LLM_PROVIDERS

            override_provider, _, sub_model = model.partition("/")
            if is_cross_provider:
                # Use pre-loaded failover credentials cache to avoid keyring calls on hot path
                override_llm_config = (failover_credentials or {}).get(
                    override_provider
                ) or _ai.ConfigHandler.get_llm_config_for_provider(override_provider)
                if override_llm_config.get("api_key"):
                    request_params["api_key"] = override_llm_config["api_key"]
                else:
                    # D8-1: 跨供应商 failover 无专属 key 时显式失败，而非静默继续。
                    # 禁止以全局 key 回退：全局 ai_api_key 语义上属于当前主供应商，
                    # 复用会把 A 的凭证发往 B 的 endpoint（凭证跨域泄露）。此处
                    # 显式抛错使 failover 明确失败并可给出可操作提示。
                    raise AIConfigError(
                        Message(
                            "ai_failover_missing_credential",
                            {"provider": override_provider},
                        ),
                        detail=(
                            f"Cross-provider failover target '{override_provider}' has no "
                            "dedicated API key; refusing to reuse the global api_key"
                        ),
                    )
                if override_provider == "azure":
                    request_params["api_base"] = _azure_endpoint(override_llm_config)
                else:
                    # Prefer credential's base_url, fallback to LLM_PROVIDERS default
                    override_base_url = override_llm_config.get("base_url")
                    if override_base_url:
                        request_params["api_base"] = override_base_url
                    else:
                        # Fallback to default base_url from LLM_PROVIDERS configuration
                        default_base_url = LLM_PROVIDERS.get(override_provider, {}).get("base_url", "")
                        if default_base_url:
                            request_params["api_base"] = default_base_url
            else:
                # 同供应商 fallback：凭据/endpoint 复用主配置。
                override_llm_config = llm_config
                request_params["api_key"] = llm_config.get("api_key")
                if override_provider == "azure":
                    request_params["api_base"] = _azure_endpoint(llm_config)
                else:
                    request_params["api_base"] = llm_config.get("base_url", "")

            if override_provider == "azure":
                from utils.llm_providers import AZURE_DEFAULT_API_VERSION

                request_params["model"] = f"azure/{sub_model}"
                request_params["api_version"] = override_llm_config.get("api_version") or AZURE_DEFAULT_API_VERSION
            elif override_provider in LLM_PROVIDERS:
                prefix = LLM_PROVIDERS[override_provider].get("litellm_prefix", "openai")
                request_params["model"] = f"{prefix}/{sub_model}"
            else:
                # 未注册前缀（如 custom 供应商下含 "/" 的原始模型 id）：保持原样透传。
                request_params["model"] = model
        else:
            from utils.llm_providers import LLM_PROVIDERS

            provider_config = LLM_PROVIDERS.get(provider, {})
            prefix = provider_config.get("litellm_prefix", "openai")
            request_params["model"] = f"{prefix}/{model}"
            request_params["api_key"] = llm_config.get("api_key")
            request_params["api_base"] = llm_config.get("base_url", "")

        if "temperature" in kwargs:
            request_params["temperature"] = kwargs["temperature"]
        if "max_tokens" in kwargs:
            request_params["max_tokens"] = kwargs["max_tokens"]
        if "response_format" in kwargs:
            request_params["response_format"] = kwargs["response_format"]
        if "tools" in kwargs:
            request_params["tools"] = kwargs["tools"]

        timeout_val = kwargs.get("timeout", DEFAULT_CLOUD_TIMEOUT)
        request_params["timeout"] = httpx.Timeout(timeout_val, connect=CONNECT_TIMEOUT)

        # OSS 检视 A1: litellm 重试经 per-request num_retries 生效——completion 主路径
        # 只读取请求参数（num_retries 或 max_retries），模块级赋值不参与。同一供应商的
        # 瞬时错误（429/503/timeout）先在原地重试 num_retries+1 次，再交由 failover 切供应商
        # （A2 语义分层：瞬时重试由 litellm 承担，自研 failover 循环只负责跨供应商切换）。
        request_params["num_retries"] = LITELLM_MAX_RETRIES

        return request_params

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE, log_args=False)
    async def _chat_completion_litellm(
        self,
        messages: list,
        on_chunk=None,
        model_override: str | None = None,
        **kwargs,
    ) -> dict:
        """
        LiteLLM 1.82+ 版本的云端调用

        Args:
            messages: 消息列表
            on_chunk: 流式回调函数 (content, is_reasoning)
            model_override: 覆盖配置中的 model（用于 failover 切换供应商）
            **kwargs: 其他参数

        Returns:
            {"content": str, "usage": dict, "reasoning_content": str}
        """
        llm_config = self._service._litellm_config
        request_params = self._build_litellm_params(
            llm_config,
            messages,
            model_override=model_override,
            failover_credentials=self._service._failover_credentials,
            **kwargs,
        )

        token_model = model_override or (llm_config.get("model") if isinstance(llm_config.get("model"), str) else "")
        total_tokens = sum(_estimate_tokens(m.get("content"), token_model) for m in messages)
        context_window = _get_model_context_window(llm_config, model_override)
        if total_tokens > context_window:
            logger.warning(
                "[AIService] Cloud | Prompt may exceed context window: ~%d tokens (window %d)",
                total_tokens,
                context_window,
            )

        # S1-4 fix: Real-time reasoning support check for model switching
        # （须在 _ensure_litellm_loaded 之后，litellm 已加载时才能用精确 supports_reasoning 判定）
        from utils.proxy_manager import ProxyManager

        # R16: 首个真正需要 litellm 的调用点才触发惰性加载（用户主动 AI 调用）。
        # 辅助函数经组合根模块 (services.ai_service) 调用，保证既有测试对
        # `services.ai_service._ensure_litellm_loaded` / `_check_reasoning_support`
        # 的 patch 目标生效。
        import services.ai_service as _ai

        if not await _ensure_litellm_loaded_async():
            raise RuntimeError("LiteLLM not installed, cloud LLM features disabled")

        effective_model = _resolve_effective_model(llm_config, model_override)
        supports_reasoning = _ai._check_reasoning_support(effective_model)

        # OSS 检视 A4: 对 supports_response_schema 的模型，直接下传 pydantic 输出契约
        # （response_schema 由调用方提供）作为 response_format —— litellm 内部经
        # get_optional_params 的 get_json_schema_from_pydantic_object 转为 json_schema 交给
        # 供应商侧保证 schema 合规。此时 request_params["response_format"] 由
        # _build_litellm_params 从 json_object 兜底 dict 覆盖为 pydantic model；不支持或
        # 未提供契约的模型保持既有 {"type":"json_object"} 路径（启发式解析退化为纯兜底）。
        schema_override: type[BaseModel] | None = kwargs.get("response_schema")
        if schema_override is not None and _ai._check_response_schema_support(effective_model):
            request_params["response_format"] = schema_override

        stream = kwargs.get("stream", False) or on_chunk is not None
        # json_mode 由调用方经 response_format / response_schema 契约传入（_chat_completion
        # 同源）：仅 json_mode 下把流中断视为失败重抛，避免把截断文本误判为 Invalid JSON
        # 并先落 sent 审计（R21）。
        json_mode = kwargs.get("response_format") is not None or kwargs.get("response_schema") is not None

        with ProxyManager.litellm_env_context():
            if stream:
                # AI-01 计价链路（REVIEW-04 复核 D2）：流式调用无条件请求 usage
                # （末 chunk 携带），否则非 reasoning 模型的流式路径 usage 缺失 →
                # 零记账（连 unpriced 都不计）。litellm drop_params=True 兜底不支持
                # stream_options 的 provider（静默丢弃参数，行为退化为现状不报错）。
                request_params["stream_options"] = {"include_usage": True}

                # M17：真流收尾必须关流。预算与请求超时同源（绝对单调截止值），
                # 预算耗尽时 `_close_chat_stream` 取最短宽限，不漏关也不无限挂起。
                response: Any = None
                deadline = asyncio.get_running_loop().time() + float(kwargs.get("timeout", DEFAULT_CLOUD_TIMEOUT))
                response_content = ""
                reasoning_content = ""
                usage = None
                # P1-1/C-4：保留原始 Usage 对象供缓存折扣计价（不能只存归一化 dict，
                # 否则 cache_read/creation 丢失、整单按无折扣计价）。
                usage_object: Any = None

                _CHUNK_BUFFER_CHARS = 50
                _content_buf: list[str] = []
                _reasoning_buf: list[str] = []

                def _flush_content_buf():
                    nonlocal _content_buf
                    if _content_buf and on_chunk:
                        on_chunk("".join(_content_buf), False)
                    _content_buf = []

                def _flush_reasoning_buf():
                    nonlocal _reasoning_buf
                    if _reasoning_buf and on_chunk:
                        on_chunk("".join(_reasoning_buf), True)
                    _reasoning_buf = []

                # D06-07/M17：同一绝对预算必须环绕「建立流 + 逐 chunk 读取」——httpx
                # 的 timeout 只约束单次读操作，慢速滴流会不断重置它而无限挂起，长期占住
                # analysis/news 信号量；预算耗尽即经 finally 关流，随后按既有语义收尾
                # （json_mode 重抛为失败，非 json_mode 返回已收到的 partial）。
                try:
                    async with asyncio.timeout_at(deadline):
                        response = await _ai.acompletion(stream=True, **request_params)
                        async for chunk in response:  # type: ignore[reportGeneralTypeIssues]  # LiteLLM stream response type mismatch
                            # 持续小片下迭代可能长时间不产生等待点（超时回调得不到执行），
                            # 逐分片显式核对同一绝对预算（与 _consume_unified_single_stream 同源）。
                            if asyncio.get_running_loop().time() >= deadline:
                                raise TimeoutError("Chat completion stream deadline exhausted.")
                            # P1-1：usage 提取与 choices 解耦——部分供应商末 chunk 同时
                            # 携带 choices 与 usage，旧写法（仅在 not chunk.choices 时提取）
                            # 会 100% 漏计。
                            if getattr(chunk, "usage", None):
                                usage_object = chunk.usage
                                usage = {
                                    "prompt_tokens": _coerce_stream_usage_int(getattr(chunk.usage, "prompt_tokens", 0)),
                                    "completion_tokens": _coerce_stream_usage_int(
                                        getattr(chunk.usage, "completion_tokens", 0)
                                    ),
                                    "total_tokens": _coerce_stream_usage_int(getattr(chunk.usage, "total_tokens", 0)),
                                }
                            if not chunk.choices:
                                continue

                            delta = chunk.choices[0].delta

                            if supports_reasoning:
                                reasoning = getattr(delta, "reasoning_content", None)
                                if reasoning:
                                    reasoning_content += reasoning
                                    if on_chunk:
                                        _reasoning_buf.append(reasoning)
                                        if sum(len(s) for s in _reasoning_buf) >= _CHUNK_BUFFER_CHARS:
                                            _flush_reasoning_buf()

                            if delta.content:
                                response_content += delta.content
                                if on_chunk:
                                    _content_buf.append(delta.content)
                                    if sum(len(s) for s in _content_buf) >= _CHUNK_BUFFER_CHARS:
                                        _flush_content_buf()
                except (
                    httpx.ReadTimeout,
                    httpx.ConnectTimeout,
                    httpx.ReadError,
                    httpx.ConnectError,
                    ConnectionError,
                    ConnectionResetError,
                    BrokenPipeError,
                    OSError,
                    TimeoutError,
                ) as stream_err:
                    if json_mode:
                        # json_mode 下断流即失败：重抛原始网络/超时异常，由上层按
                        # failed 落审计（不得把截断文本当成功 sent，也不得误判为
                        # "Invalid JSON"，R21）。
                        raise
                    logger.warning(
                        "[AIService] Stream interrupted after %d chars: %s. Returning partial result.",
                        len(response_content),
                        _ai.DataSanitizer.sanitize_error(stream_err),
                    )
                finally:
                    await _close_chat_stream(response, deadline)

                try:
                    _flush_content_buf()
                    _flush_reasoning_buf()
                except Exception as flush_err:
                    log_classified(
                        logger,
                        flush_err,
                        "general",
                        "[AIService] Failed to flush chunk buffer after stream (%s): %s",
                        exc_info=True,
                    )

                # D06-07/R21：json_mode 下 content 为空即模型未输出正文（思考模型耗尽
                # max_tokens 是典型形态），把思路草稿当正文会让下游启发式提取出伪结论；
                # 非 json_mode 仅有思考内容时仍按既有语义回填。
                if not response_content and reasoning_content and not json_mode:
                    response_content = reasoning_content

                result = {"content": response_content}
                # Mi2（review-pr1073）：携带生效模型 id，供上层 unpriced 明细（model→calls）聚合。
                result["model"] = effective_model
                if reasoning_content:
                    result["reasoning_content"] = reasoning_content
                if usage:
                    result["usage"] = usage
                    result["cost"] = estimate_cost(
                        effective_model,
                        usage.get("prompt_tokens", 0),
                        usage.get("completion_tokens", 0),
                        usage_object=usage_object,
                    )

                return result
            else:
                response = await _ai.acompletion(**request_params)
                content = response.choices[0].message.content  # type: ignore[union-attr]
                result = {"content": content}
                # Mi2（review-pr1073）：非流式路径亦携带生效模型 id（明细聚合用）。
                result["model"] = effective_model

                if hasattr(response, "usage") and response.usage:  # type: ignore[union-attr]
                    # `or 0` 归一化同流式分支：litellm Usage 字段为 Optional，
                    # 值可为 None，None 传入 estimate_cost 会抛 TypeError。
                    result["usage"] = {
                        "prompt_tokens": getattr(response.usage, "prompt_tokens", 0) or 0,  # type: ignore[union-attr]
                        "completion_tokens": getattr(response.usage, "completion_tokens", 0) or 0,  # type: ignore[union-attr]
                        "total_tokens": getattr(response.usage, "total_tokens", 0) or 0,  # type: ignore[union-attr]
                    }
                    result["cost"] = estimate_cost(
                        effective_model,
                        result["usage"]["prompt_tokens"],
                        result["usage"]["completion_tokens"],
                        usage_object=response.usage,
                    )

                return result

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE, log_args=False)
    async def invoke_single_connection(
        self,
        request: InferenceRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
        *,
        on_chunk: Callable[[str, bool], None] | None = None,
    ) -> AdapterResponse:
        """统一单连接云端推理（S2，ADR-0014 §6.1/§6.2）：只执行当前目标。

        - 不读全局配置、不走 Router、不做候选切换/重试（``num_retries=0``）；
          Tenacity 重试与冷却归 S3 ScenarioExecutor；provider 以 HTTP 422 拒绝参数时
          严格出站直接失败（M20：禁删参 / 禁隐式重发，见 :func:`_strict_egress_dispatch`）；
          M17：本次连接的 provider/model/api_base 即唯一候选——全局跨部署 fallback
          （``litellm.model_fallbacks``）或部署级 ``auto_router/`` 命中即零出站拒绝
          （见 :func:`_assert_fixed_candidate_egress`）；
        - model 前缀按 provider 的 ``litellm_prefix`` 拼接（azure 走
          ``azure/<deployment>``），api_base 取连接定义；
        - 凭据经 ``resolve_credential`` 三形态解析（keyring 读取为同步 IO，
          offload 线程池，R16）；
        - deadline 为单调时钟截止值（loop.time() 口径）：剩余预算裁剪 httpx
          总超时，dispatch 前耗尽抛 ``TimeoutError``（零出站）；
        - usage 经 ``normalize_litellm_usage`` 归一化为五字段（MM-08）；
        - ``attempt_context.egress_permit``（D13-002）：本次尝试的外发确认许可，由
          S3 Executor 在许可线性化点绑定 attempt / 连接 / 目标 / 有效期；缺失或与
          本次上下文不符即零出站拒绝，禁止跨 attempt / 跨会话复用。
        - ``asyncio.CancelledError`` 始终传播（R2），不包装。

        Raises:
            AIPolicyNotAcknowledgedError: SEC-01 外发知情确认未通过（R06-D3：统一链
                四场景 stock_analysis / news_annotation / news_risk / synthetic_test
                全部收敛到本出口，未确认即零出站拒绝；stock_analysis 已有
                run_ai_analysis 入口确认，此处为出口兜底纵深防御，其余三场景以本
                检查为唯一 SEC-01 边界）。
            AIContentRefusedError: F27 云响应内容安全拒绝（``message.refusal`` /
                ``finish_reason == "content_filter"``）提炼为策略终态——Executor
                据此终止整个候选遍历，禁止重试与换候选绕过（覆盖边界见提取点注释）。
            AIProviderParamsRejectedError: provider 以 HTTP 422 拒绝请求参数（M20：
                严格出站中止，未删参、未重发；detail 含 attempt 身份）。
            ValueError: adapter_kind 非 litellm_chat / credential_ref 形态非法 /
                版本化凭据 ref 与 credential_version 租约不同源（F06，零出站拒绝）/
                跨部署 fallback 或部署级 auto_router 命中（M17，零出站拒绝）。
            TimeoutError: dispatch 前 deadline 已耗尽。
            RuntimeError: litellm 不可用 / keyring 读取失败。
        """
        if resolved_connection.adapter_kind != "litellm_chat":
            raise ValueError(
                f"invoke_single_connection requires adapter_kind='litellm_chat', got {resolved_connection.adapter_kind!r}"
            )

        # SEC-01（R06-D3 / D13-002）：统一链云出口知情确认门控，置于凭据解析 /
        # litellm 加载 / 网络之前（零 keyring 读、零 import、零出站的最早 fail-closed 点）。
        # 判定对象不再是进程级「当前全局主 provider」，而是本次尝试的许可：
        # attempt / invocation / owner / 连接 / provider / 模型 / 目标 / scope_version /
        # 有效期全部匹配，且按实际 provider 现场复查用户确认（撤销即时生效）。许可
        # 缺失 / 跨 attempt / 跨会话 / 换目标 / 过期一律拒绝，不放宽既有二次确认。
        # 异常与 i18n key 与旧链门控（_chat_completion / _router_failover）同源，语义为
        # 非可重试策略阻断（调用方按策略拒绝降级，不重试不切换可修复语义）。
        # P2-1a：门控 → 前缀 → 租约 → 凭据 → 超时裁剪与聊天回合共用同一准备段。
        prep = await _prepare_unified_dispatch(
            resolved_connection=resolved_connection,
            deadline=deadline,
            attempt_context=attempt_context,
            invocation_id=request.invocation_id,
            dispatch_kind="cloud inference",
        )

        import services.ai_service as _ai

        payload = request.payload
        response_schema = payload.get("response_schema")
        if response_schema is not None:
            from pydantic import BaseModel

            if not (isinstance(response_schema, type) and issubclass(response_schema, BaseModel)):
                raise ValueError("payload['response_schema'] must be a pydantic BaseModel subclass")
        provider = prep.provider
        litellm_model = prep.litellm_model
        api_version = prep.api_version
        api_key = prep.api_key

        # F-04：能力查询键由「连接原始 provider + 裸模型名」解析（qwen/qwq-32b →
        # dashscope/qwq-32b），而非仅凭拼好的路由前缀（openai/qwq-32b 无法回溯目录键）。
        from utils.llm_providers import resolve_catalog_model_id

        catalog_model = resolve_catalog_model_id(provider, resolved_connection.model)

        messages = [
            {"role": "system", "content": str(payload.get("system_prompt", _DEFAULT_INVOKE_SYSTEM_PROMPT))},
            {"role": "user", "content": str(payload.get("prompt", ""))},
        ]
        request_params: dict = {
            "messages": messages,
            "model": litellm_model,
            "num_retries": 0,  # §6.2：单连接无 SDK 隐藏重试，重试/冷却归 Executor
            "drop_params": False,  # M20：声明禁静默丢参（真正阻断见 _strict_egress_dispatch）
            "timeout": prep.timeout,
        }
        if api_version is not None:
            request_params["api_version"] = api_version
        if resolved_connection.api_base:
            request_params["api_base"] = resolved_connection.api_base
        if api_key is not None:
            request_params["api_key"] = api_key
        if "temperature" in payload:
            request_params["temperature"] = float(payload["temperature"])
        if "max_tokens" in payload:
            request_params["max_tokens"] = int(payload["max_tokens"])
        # S4（§8.1）：JSON mode / 结构化输出经 payload 透传（旧链 _chat_completion 同语义）。
        # P1-3：payload["response_schema"] 为可选 Pydantic 类；支持模型下传 strict
        # json_schema（litellm 原生转换 OpenAI/Anthropic/Gemini），不支持模型平滑降级
        # json_object，保持既有解析路径（不因 schema 不可用而失败）。
        if response_schema is not None:
            request_params["response_format"] = (
                response_schema if _check_response_schema_support(catalog_model) else {"type": "json_object"}
            )
        elif payload.get("json_mode"):
            request_params["response_format"] = {"type": "json_object"}
        # P1-1：长 System Prompt 且模型支持显式缓存点时注入消息级断点（批量选股每只
        # 复用同一 System Prompt，命中缓存显著降本）；OpenAI/Gemini 为自动缓存，
        # 不接受该参数，保持白名单外零注入。
        if (
            _is_message_cache_provider(litellm_model)
            and _check_prompt_caching_support(catalog_model)
            and _estimate_tokens(messages[0]["content"], litellm_model) >= _PROMPT_CACHE_MIN_TOKENS
        ):
            request_params["cache_control_injection_points"] = [{"location": "message", "role": "system"}]
        # P1-1 / F-03：prompt_cache_key 仅 OpenAI 官方端点原生支持（非官方兼容端点需
        # 显式 enable_prompt_cache_key）；键只由共享静态前缀（system 消息）派生，
        # 批量选股的逐股 user prompt 不参与——同场景同 System Prompt 的全部股票路由
        # 到同一缓存分片。键为非敏感哈希，杜绝未知参数导致 400/422。
        if _supports_prompt_cache_key(provider, resolved_connection.api_base, resolved_connection.adapter_options):
            request_params["prompt_cache_key"] = _prompt_cache_key_for(request.scenario_id, messages)
        # P1-4：调用方提供流式回调时走真流（单并发选股分析不再 30~120s 黑盒等待）。
        # usage 由末块携带（stream_options）；`stream=True` 在消费函数显式传入。
        if on_chunk is not None:
            request_params["stream_options"] = {"include_usage": True}

        # SEC-03（R06-D2 / UIR-F23-003）：统一链云出口接既有 EgressAudit（审计状态栏
        # 消费同一账本，禁止平行账本）。每条记录 = 一次尝试的**最终结果**（意图与结果
        # 合并为一条，避免「意图 sent + 结果 failed」双记导致审计误判）：成功 sent、
        # 失败/超时 failed（附 classify_error 分类码）、取消 cancelled（R2 照常传播）。
        # destination 用真实发送的 litellm_model（含 provider 前缀），category 用场景 id
        # （stock_analysis / news_annotation / news_risk / synthetic_test，比旧链
        # analysis/news 二值更精确）；destination_host 为连接 api_base 的 host[:port]
        # （自定义出口代理可见，剔除凭据/路径，R9），api_base 缺失记 None（R21）。
        # 不记录 prompt / 响应正文（防二次泄露）；审计失败不阻断 AI 主流程。
        audit_kwargs: dict = {
            "destination": f"llm:{litellm_model}",
            "category": request.scenario_id,
            "item_count": len(messages),
            # D8-04/R21：按 UTF-8 真实字节计量，不用字符数冒充字节数。
            "payload_size_bytes": _chat_payload_size_bytes(messages),
            "destination_host": destination_host_from_url(resolved_connection.api_base),
        }

        # 记录范围覆盖 dispatch + 响应解释全段：任一环节失败都回写 failed，避免
        # 「已出站但无审计」或「失败被记成 sent」。异常解释与结果记录都在同一
        # try/except 内完成，保证每次尝试恰一条记录（无意图+结果双记）。
        # P0-7：代理与 422 守卫由 _strict_egress_dispatch 统一处理（注入 client 时
        # 不再改写全局 os.environ；未注入的原生 provider 保留 litellm_env_context）。
        strict_guard: _StrictNoDropResendGuard | None = None
        content: str | None = None
        usage: NormalizedLLMUsage | None = None
        actual_model: str | None = None
        adapter_metadata: dict[str, Any] = {}
        try:
            async with _strict_egress_dispatch(
                request_params,
                provider=provider,
                litellm_model=litellm_model,
                api_version=api_version,
            ) as strict_guard:
                if on_chunk is not None:
                    # P1-4：真流路径——reasoning_content 逐片回调并落 metadata，
                    # 响应解析在关闭注入 client 之前完成（N04 同上）。
                    content, raw_usage, actual_model, reasoning = await _consume_unified_single_stream(
                        request_params,
                        on_chunk,
                        deadline,
                        strict_json=bool(response_schema is not None or payload.get("json_mode")),
                    )
                    usage = normalize_litellm_usage(raw_usage)
                    if reasoning:
                        adapter_metadata["reasoning_content"] = reasoning
                else:
                    response = await _ai.acompletion(**request_params)
                    # N04：响应解析与用量归一化在**关闭注入 client 之前**完成——
                    # 关闭属收尾动作，其失败（见 _strict_egress_dispatch）不得让已获
                    # 响应与报告用量随之丢失。
                    #
                    # F27 内容安全拒绝提取（云响应 → 策略终态信号）：只读 content 会把
                    # refusal / content_filter 伪装成「无输出」，Executor 将按输出非法类
                    # 切换候选绕过安全拒绝。此处将拒绝信号提炼为 AIContentRefusedError
                    # （策略终态，Executor 终止整个候选遍历，禁止重试与换候选绕过）。
                    # 覆盖边界（R21 诚实声明）：识别 OpenAI 兼容 chat completions 响应模式的
                    # ``message.refusal`` 与 ``finish_reason == "content_filter"``（OpenAI / Azure
                    # 及 LiteLLM 归一化透传该模式的 provider；SDK 层内容策略异常
                    # ContentPolicyViolationError 由 Executor 异常分类承载）；Anthropic / Gemini
                    # 等原生拒绝块格式（如 Gemini promptFeedback.blockReason）未核验、不伪装
                    # 已覆盖。Retry-After 同理仅承诺数值形态（见 Executor _backoff）。
                    choice = response.choices[0]
                    message = choice.message  # type: ignore[union-attr]
                    content = message.content  # type: ignore[union-attr]
                    refusal = getattr(message, "refusal", None)
                    finish_reason = getattr(choice, "finish_reason", None)
                    if (isinstance(refusal, str) and refusal.strip()) or finish_reason == "content_filter":
                        logger.warning(
                            "[AIService] UnifiedChain | Content refused by provider policy "
                            "(refusal=%s, finish_reason=%s) — raising terminal refusal for scenario '%s'",
                            bool(refusal),
                            finish_reason,
                            request.scenario_id,
                        )
                        raise AIContentRefusedError(
                            Message("llm_err_content_policy"),
                            detail="Provider content policy refusal extracted from non-streaming response "
                            "(message.refusal / finish_reason=content_filter).",
                        )
                    usage = normalize_litellm_usage(getattr(response, "usage", None))
                    actual_model = getattr(response, "model", None)
                    # F-07：非流分支同样提取思考模型推理正文，保证流/非流 metadata 契约一致
                    # （缺失不写键，R21 不用空串伪装）。
                    reasoning_raw = getattr(message, "reasoning_content", None)
                    if isinstance(reasoning_raw, str) and reasoning_raw:
                        adapter_metadata["reasoning_content"] = reasoning_raw
        except asyncio.CancelledError:
            await _audit_egress_outcome(status="cancelled", error_category="cancelled", **audit_kwargs)
            raise  # R2: 必须传播
        except Exception as exc:
            # M20：首个 422 被严格中止 → 以携带 attempt 身份的策略异常失败
            # （不重试同一连接、参数原样未删）。审计记账随策略异常分类码。
            policy_exc = _strict_params_policy_error(strict_guard, attempt_context)
            # 内容拒绝经 AppError.to_error_info 直接给出 content_policy 分类码；
            # 其余按 llm 语境分类（timeout / network / auth_failed / server_error ...）。
            await _audit_egress_outcome(
                status="failed",
                error_category=classify_error(policy_exc or exc, context="llm").get("code"),
                **audit_kwargs,
            )
            if policy_exc is not None:
                raise policy_exc from exc
            raise

        # N04：收尾（client 关闭）失败只单列状态，不改变本次尝试的成功语义与用量。
        if strict_guard is not None and strict_guard.close_error is not None:
            adapter_metadata["cleanup_status"] = "close_failed"
        await _audit_egress_outcome(status="sent", **audit_kwargs)
        return AdapterResponse(
            content=content,
            usage=usage,
            actual_model=actual_model,
            metadata=adapter_metadata,
        )

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE, log_args=False)
    async def invoke_chat_connection(
        self,
        request: ChatTurnRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
        *,
        stream: bool = True,
        response_format: Mapping[str, Any] | None = None,
        tool_choice: str | None = None,
        on_event: ChatStreamEventHandler | None = None,
    ) -> ChatTurnResponse:
        """单连接完整聊天回合 SDK 出口（B-02-1，HANDOFF §6.1/§6.3/§6.4）。

        与 :meth:`invoke_single_connection`（旧链单 prompt 出口）并列：接受完整
        ``messages`` / ``tools`` / ``response_format`` / ``stream``，``num_retries=0``
        且 per-call ``drop_params=False``；``response_format`` 必须是调用方已生成的
        供应商完整形态——native 结构化输出的 ``json_schema`` 封装由 Executor 按
        ``ChatTurnRequest.output_mode`` 生成（LiteLLM 锁定版对 dict 原样透传，不会
        补封装，裸 schema 直传无效，M18）；SDK 全局 ``drop_params=True`` 下的 422 删参
        重发由 :func:`_strict_egress_dispatch` 在首个 422 处中止（M20：出站一次、
        参数不删、错误含 attempt 身份）；**不做路由和业务 final 校验**（候选
        策略与结算归 Executor / Recorder）；M17：全局跨部署 fallback 或部署级
        ``auto_router/`` 命中即零出站拒绝（本次连接即唯一候选，禁止静默换模型
        重发导致流式内容截断）。

        - 门控与预算：SEC-01 本次尝试许可校验（D13-002，与
          :meth:`invoke_single_connection` 同源，零出站）、惰性加载、
          deadline 单调预算（dispatch 前与凭据解析后双查，F29）、model 前缀
          （azure / LLM_PROVIDERS）、凭据租约一致性（F06，零出站零 keyring 读）；
        - 出口映射（§6.3）：``instructions`` 前置为 system 消息，``ChatMessage``
          保序映射，tool-only ``content=None``；图片分型在桥层无二进制解析
          （连接 image_input 能力表未落地）→ 显式拒绝零出站；
          # NOTE(lazy): image 出口按 binary_ref 直映射。 ceiling: 当前设计正本未定义
          # binary_ref 落桥形态，能力按连接 revision 证据映射（unknown 不置 True）。
          # upgrade: 连接能力表 + 资产二进制解析落地（E-02）时按已核能力接 data URL 出站。
        - 真流（§6.4）：真实 delta 逐事件经 ``on_event`` 可等待回调产出（不把完整
          文本切块充真流）；按 choice/tool index 与稳定 call_id 聚合，参数闭合且
          校验通过才派发 ``tool_call_closed``；缺结束标记（断流）不得因迭代耗尽
          而成功（``ModelTurnProtocolError``）；finish 与 usage 分步确认
          （``stream_options={"include_usage": True}``，usage 缺失保 None 不倒灌）；
        - 拒绝信号（``message.refusal`` / ``finish_reason=content_filter`` / 流式
          ``delta.refusal``）映射 ``finish_reason="refused"`` + ``refusal`` 文本
          （F27 同源语义，以类型契约承载，拒绝不换候选规避由 Executor 承载）；
        - ``asyncio.CancelledError`` 始终传播（R2），不包装。

        Raises:
            AIPolicyNotAcknowledgedError: SEC-01 本次尝试外发确认许可缺失 / 与本次
                provider / 目标 / 调用身份 / 有效期不符 / provider 未确认（零出站）。
            ModelTurnProtocolError: 入站消息/工具协议非法、闭合参数非法 JSON、
                图片分型不可解析、finish 缺失 / 未知、拒绝缺 refusal 文本。
            ValueError: adapter_kind 非 litellm_chat / credential 租约失配（F06）/
                frozen_params 键非法或占用保留键 / 跨部署 fallback 或部署级
                auto_router 命中（M17，零出站拒绝）。
            TimeoutError: dispatch 前 deadline 已耗尽（含凭据解析后复查）；或流消费
                期间同一绝对预算耗尽（读取 / on_event 背压 / 关流任一阶段）——真实
                流已关闭，usage 不伪造、由上层按 unknown 结算（M17，R21）。
            RuntimeError: litellm 不可用。
        """
        request.ensure_valid()
        if resolved_connection.adapter_kind != "litellm_chat":
            raise ValueError(
                f"invoke_chat_connection requires adapter_kind='litellm_chat', got {resolved_connection.adapter_kind!r}"
            )

        # SEC-01（R06-D3 / D13-002）：与 invoke_single_connection 完全对齐——校验本次
        # 尝试的许可（attempt / invocation / owner / 连接 / provider / 模型 / 目标 /
        # scope_version / 有效期），而非旧的进程级全局确认。置于凭据解析 / litellm
        # 加载 / 网络之前（零 keyring 读、零 import、零出站的最早 fail-closed 点）。
        # 纯统一模型管理用户即便从未写过旧链全局确认项，只要本次许可与其 provider /
        # 目标已确认即可出站；反之许可缺失 / 跨 attempt / 换目标 / 过期 / 未确认一律
        # 拒绝（loopback 连接同样走统一门，不因地址为本地而豁免）。
        # P2-1a：与 invoke_single_connection 共用同一准备段（原 NOTE(lazy) 双份已收敛）。
        prep = await _prepare_unified_dispatch(
            resolved_connection=resolved_connection,
            deadline=deadline,
            attempt_context=attempt_context,
            invocation_id=attempt_context.invocation_id,
            dispatch_kind="chat turn",
        )

        import services.ai_service as _ai

        provider = prep.provider
        litellm_model = prep.litellm_model
        api_version = prep.api_version
        api_key = prep.api_key

        # F-04：与 invoke_single_connection 同源——能力查询键按「连接原始 provider +
        # 裸模型名」解析，不丢失 qwen/zhipu/minimax 等共享运行前缀下的目录键。
        from utils.llm_providers import resolve_catalog_model_id

        catalog_model = resolve_catalog_model_id(provider, resolved_connection.model)

        # 出口映射（§6.3）：instructions 前置 system，messages 保序。
        litellm_messages: list[dict] = [
            {"role": "system", "content": instruction} for instruction in request.instructions
        ]
        for index, message in enumerate(request.messages):
            litellm_messages.append(_chat_message_to_litellm(message, f"$.messages[{index}]"))

        request_params: dict = {
            "messages": litellm_messages,
            "model": litellm_model,
            "num_retries": 0,  # §6.1：单连接无 SDK 隐藏重试
            "drop_params": False,  # M20：声明禁静默丢参（真正阻断见 _strict_egress_dispatch）
            "timeout": prep.timeout,
        }
        if api_version is not None:
            request_params["api_version"] = api_version
        if resolved_connection.api_base:
            request_params["api_base"] = resolved_connection.api_base
        if api_key is not None:
            request_params["api_key"] = api_key
        chat_tools = _chat_tools_to_litellm((*request.tools, *request.output_tools))
        if chat_tools:
            request_params["tools"] = chat_tools
        for key, value in request.frozen_params.items():
            if not isinstance(key, str) or not key:
                raise ValueError(f"ChatTurnRequest.frozen_params contains invalid key: {key!r}")
            if key in _CHAT_RESERVED_PARAM_KEYS:
                raise ValueError(f"ChatTurnRequest.frozen_params key collides with dispatch parameter: {key!r}")
            request_params[key] = value
        if request.max_output_tokens is not None:
            request_params["max_tokens"] = int(request.max_output_tokens)
        if response_format is not None:
            request_params["response_format"] = dict(response_format)
        # §3.1-2：tool_choice / cache / thinking 由桥层一等字段承载，不混入
        # frozen_params；此处按供应商能力转译，不支持的形态静默忽略（不以外参
        # 触发 drop_params=False 的 422 拒绝）。
        effective_tool_choice = request.tool_choice if request.tool_choice is not None else tool_choice
        # 无工具时 tool_choice 无意义且部分供应商会直接拒绝（"tool_choice requires tools"），
        # 故只在确有工具时透出（P1-4：``output_tools`` 同样经 ``chat_tools`` 入站，
        # 旧判据仅看 ``request.tools`` 会漏发 output-tool 的 tool_choice）。
        if effective_tool_choice is not None and chat_tools:
            request_params["tool_choice"] = effective_tool_choice
        if request.cache_policy is not None and request.cache_policy.get("enabled") is True:
            if (
                request.cache_policy.get("messages", True) is not False
                and _is_message_cache_provider(litellm_model)
                and _check_prompt_caching_support(catalog_model)
            ):
                # P1-1/F-09：末条 system + 多轮负索引 + 工具定义断点（上限 4），充分利用
                # AnthropicCacheControlHook 的多断点能力且不挤占多轮历史断点。
                cache_points = _build_cache_injection_points(litellm_messages, chat_tools)
                # F-09：无可缓存前缀（无 system、短会话、无工具）时不下发空断点参数。
                if cache_points:
                    request_params["cache_control_injection_points"] = cache_points
        # P1-1 / F-03：prompt_cache_key 严格收敛 OpenAI 官方端点（非官方兼容端点需显式开启）。
        # F-03：不得使用 ``request.model_call_id``（含逐轮 turn_index，每轮新值）或
        # ``attempt_context.owner_session_id``（scenario_executor 每请求 uuid4 生成的
        # F23 fencing 身份，非会话身份）作前缀——二者都会让同一 Agent 会话的第 1~N 轮
        # 产出互不相同的键，破坏跨轮复用。此处只用稳定静态前缀（instructions 转成的
        # system 消息 + 工具定义）：同一会话各轮 messages 只增长非 system 历史，键保持不变。
        # ERR-05：优先使用 ``cache_static_instructions``（排除 RemainingBudgetPart 等逐轮
        # 变化的能力 instruction part），避免动态注入把键逐轮改变。
        if _supports_prompt_cache_key(provider, resolved_connection.api_base, resolved_connection.adapter_options):
            request_params["prompt_cache_key"] = _prompt_cache_key_for(
                "agent_chat",
                litellm_messages,
                chat_tools,
                static_instructions=request.cache_static_instructions or None,
            )
        thinking_summary_requested = False
        if request.thinking_policy is not None:
            effort = request.thinking_policy.get("effort")
            if isinstance(effort, str) and effort:
                summary = request.thinking_policy.get("summary")
                claude_mode = _claude_thinking_mode(litellm_model)
                if (
                    _is_anthropic_family(litellm_model)
                    and claude_mode != "adaptive"
                    and request.max_output_tokens is not None
                    and request.max_output_tokens <= _ANTHROPIC_MIN_THINKING_BUDGET_TOKENS
                ):
                    # F-14：非 adaptive 的 Anthropic 推理模型（Claude 3.7 / 4.0 / 4.5，
                    # 含点号版本号与日期后缀写法）统一受 ``budget_tokens >= 1024`` 且
                    # ``budget_tokens < max_tokens`` 硬约束；输出上限不足时 thinking 无法
                    # 合法注入，而回落发送 reasoning_effort 会被 LiteLLM 展开为默认预算，
                    # 同样触发 400/422。adaptive 代际无预算下限（litellm 不下发
                    # budget_tokens），故不在此列。
                    logger.debug(
                        "[AIService] thinking skipped: Anthropic max_output_tokens=%s below thinking budget "
                        "minimum (model=%s)",
                        request.max_output_tokens,
                        litellm_model,
                    )
                else:
                    thinking_request = _thinking_summary_request(effort, litellm_model, request.max_output_tokens)
                    if summary is True and thinking_request is not None:
                        # 显式请求可读摘要（Claude 4.5 budgeted / 4.6+ adaptive）；不发送私有载荷。
                        thinking, effective_max_output = thinking_request
                        request_params["thinking"] = thinking
                        if thinking.get("type") == "adaptive" and _anthropic_effort_param_supported(
                            litellm_model, provider
                        ):
                            # Claude 4.6+/5.x：思考档位由 litellm 依据 reasoning_effort
                            # 转译为 ``output_config.effort``（thinking 载荷内不再带档位）。
                            request_params["reasoning_effort"] = effort
                        if effective_max_output is not None and request.max_output_tokens is None:
                            # 连接未配置输出上限：补齐 max_tokens，否则 Anthropic 会因
                            # budget_tokens 缺少上界（4.5）或缺失 max_tokens 而拒绝请求。
                            request_params["max_tokens"] = effective_max_output
                        thinking_summary_requested = True
                    elif claude_mode == "adaptive":
                        # Claude 4.6+/5.x 未开摘要：档位同样只经 reasoning_effort 承载
                        # （litellm 自行补齐 adaptive thinking 载荷），故必须先过
                        # ``_anthropic_effort_param_supported``——Haiku 4.6 等模型支持
                        # adaptive thinking 却不接受 ``output_config.effort``，直接下发
                        # 会被 litellm 以 BadRequestError 拒绝。
                        if _anthropic_effort_param_supported(litellm_model, provider):
                            request_params["reasoning_effort"] = effort
                        else:
                            logger.debug(
                                "[AIService] thinking effort skipped: model does not accept output_config.effort "
                                "(model=%s, effort=%s)",
                                litellm_model,
                                effort,
                            )
                    elif _check_reasoning_support(catalog_model):
                        request_params["reasoning_effort"] = effort
                        # Anthropic 家族的摘要只走上面的 display="summarized" 路径；
                        # 未进入该路径的 Claude 版本（如输出上限过小被 F-14 跳过）不得
                        # 承诺 reasoning_content 摘要，避免 UI 出现空摘要。
                        if summary is True and "claude" not in litellm_model.lower():
                            # P1-4/C-3：非 Anthropic 推理模型（DeepSeek/Qwen/Gemini 等）
                            # 显式开启摘要时同样按 reasoning_content 产出 thinking_summary
                            # 事件；仅 `summary is True` 才置位（F-06 契约不变）。
                            thinking_summary_requested = True
        if stream:
            request_params["stream"] = True
            request_params["stream_options"] = {"include_usage": True}

        # SEC-03：与旧链出口同源 EgressAudit（一次尝试一条最终结果记录）。
        # 聊天回合不属于四类旧场景，category 用 "agent_chat"；不记录消息正文
        # （防二次泄露），payload 体积按文本内容估算。
        audit_kwargs: dict = {
            "destination": f"llm:{litellm_model}",
            "category": "agent_chat",
            "item_count": len(litellm_messages),
            "payload_size_bytes": _chat_payload_size_bytes(litellm_messages),
            "destination_host": destination_host_from_url(resolved_connection.api_base),
        }

        # P0-7：代理与 422 守卫由 _strict_egress_dispatch 统一处理（注入 client 时
        # 不再改写全局 os.environ；未注入的原生 provider 保留 litellm_env_context）。
        strict_guard: _StrictNoDropResendGuard | None = None
        try:
            async with _strict_egress_dispatch(
                request_params,
                provider=provider,
                litellm_model=litellm_model,
                api_version=api_version,
            ) as strict_guard:
                if stream:
                    chat_response = await self._consume_chat_stream(
                        request_params, on_event, deadline, thinking_summary=thinking_summary_requested
                    )
                else:
                    chat_response = _interpret_chat_response(await _ai.acompletion(**request_params))
        except asyncio.CancelledError:
            await _audit_egress_outcome(status="cancelled", error_category="cancelled", **audit_kwargs)
            raise  # R2: 必须传播
        except Exception as exc:
            # M20：首个 422 被严格中止 → 以携带 attempt 身份的策略异常失败。
            policy_exc = _strict_params_policy_error(strict_guard, attempt_context)
            await _audit_egress_outcome(
                status="failed",
                error_category=classify_error(policy_exc or exc, context="llm").get("code"),
                **audit_kwargs,
            )
            if policy_exc is not None:
                raise policy_exc from exc
            raise

        await _audit_egress_outcome(status="sent", **audit_kwargs)
        # F-02：回填命中连接的非敏感计价上下文——供应商常返回裸模型名
        # （DeepSeek 官方 API 的 deepseek-chat），桥层据此还原 litellm 目录键并
        # 回填 usage.cost（X-1 成本熔断）。provider/model 均为非敏感标识（R9）。
        return replace(
            chat_response,
            provider=provider or None,
            connection_model=resolved_connection.model or None,
        )

    async def _consume_chat_stream(
        self,
        request_params: dict,
        on_event: ChatStreamEventHandler | None,
        deadline: float,
        *,
        thinking_summary: bool = False,
    ) -> ChatTurnResponse:
        """消费真流 chunk（§6.4）：真实 delta 逐事件产出，finish/usage 分步确认。

        聚合状态按 choice/tool index 与稳定 call_id 承载；``tool_call_closed`` 仅在
        累积分片闭合且校验通过后产出；流耗尽而无结束标记即协议失败。本方法只在
        ``invoke_chat_connection`` 的审计 try 块内被调用（取消/失败审计由其承载）。

        M17（同一绝对预算）：``deadline``（loop.time() 口径的单调截止值）环绕本次
        流的全部阶段——建立流、逐 chunk 读取、``on_event`` 等待（有界通道背压）与
        收尾关流；任一阶段耗尽即关闭真实流并抛 ``TimeoutError``，不无限挂起、不
        漏关。费用不伪造：超时不产出 usage，由上层按 unknown 结算（R21）。LiteLLM
        的可选最大流时长（``LITELLM_MAX_STREAMING_DURATION_SECONDS``，默认 None）
        仅在 chunk 到达时检查，不消费本应用单调 deadline，不能替代本预算。
        """

        import services.ai_service as _ai

        loop = asyncio.get_running_loop()
        sequence = 0
        calls: dict[int, dict] = {}
        text_parts: list[str] = []
        refusal_parts: list[str] = []
        finish_buffered: str | None = None
        usage: NormalizedLLMUsage | None = None
        actual_model: str | None = None

        async def _emit(event: ChatStreamEvent) -> None:
            event.ensure_valid()
            if on_event is not None:
                outcome = on_event(event)
                if isawaitable(outcome):
                    await outcome

        stream_response: Any = None
        deadline_guard = asyncio.timeout_at(deadline)
        try:
            async with deadline_guard:
                stream_response = await _ai.acompletion(**request_params)
                iterator = stream_response.__aiter__()
                while True:
                    # 持续小片下迭代可能长时间不产生等待点（事件循环得不到空转机会），
                    # 逐分片显式核对同一绝对预算，避免超时回调永远得不到执行。
                    if loop.time() >= deadline:
                        raise TimeoutError("Chat stream deadline exhausted.")
                    try:
                        chunk = await iterator.__anext__()
                    except StopAsyncIteration:
                        break
                    usage_raw = getattr(chunk, "usage", None)
                    if usage_raw is not None:
                        usage = normalize_litellm_usage(usage_raw) or usage
                    # 部分异步迭代器 / OpenAI 兼容代理只在 chunk 上携带生效模型（流容器
                    # 无 .model），逐块采集，避免账本与 UI 的模型身份回落为绑定别名；
                    # 空串与非字符串不采信（不伪造，R21）。
                    chunk_model = getattr(chunk, "model", None)
                    if isinstance(chunk_model, str) and chunk_model:
                        actual_model = chunk_model
                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue  # usage 终块（choices 为空）仅承载 usage
                    choice = choices[0]  # 本链恒 n=1；多 choice 非聊天回合出口契约
                    delta = getattr(choice, "delta", None)
                    if delta is not None:
                        content = getattr(delta, "content", None)
                        if isinstance(content, str) and content:
                            text_parts.append(content)
                            sequence += 1
                            await _emit(ChatStreamEvent(sequence=sequence, kind="text", text_delta=content))
                        reasoning = getattr(delta, "reasoning_content", None)
                        if thinking_summary and isinstance(reasoning, str) and reasoning:
                            sequence += 1
                            await _emit(
                                ChatStreamEvent(sequence=sequence, kind="thinking_summary", text_delta=reasoning)
                            )
                        refusal_delta = getattr(delta, "refusal", None)
                        if isinstance(refusal_delta, str) and refusal_delta:
                            refusal_parts.append(refusal_delta)
                        for tc in getattr(delta, "tool_calls", None) or []:
                            index = int(tc.index)
                            state = calls.setdefault(
                                index, {"call_id": None, "name": "", "fragments": [], "emitted": 0}
                            )
                            tc_id = getattr(tc, "id", None)
                            if tc_id:
                                # M04：SDK 语义 tool_call_id 非增量（ToolCallPartDelta
                                # docstring：只能替换 None，非匹配值即错误）——同 index
                                # 出现不同 id 即身份漂移，fail-closed 不猜。
                                if state["call_id"] is not None and tc_id != state["call_id"]:
                                    raise ModelTurnProtocolError("invalid_field", f"$.stream.tool_calls[{index}].id")
                                state["call_id"] = tc_id
                            function = getattr(tc, "function", None)
                            name_part = getattr(function, "name", None) if function is not None else None
                            if name_part:
                                state["name"] += name_part
                            fragment = getattr(function, "arguments", None) if function is not None else None
                            if fragment:
                                state["fragments"].append(fragment)
                            # M04：id/name 齐备后一次性补发此前缓冲的全部分片（含身份
                            # 未齐时的 leading 分片），保证「增量拼接 == 闭合事实」；
                            # 此后逐片续发，闭合事件与增量的累积内容逐字节一致。
                            if state["call_id"] and state["name"] and len(state["fragments"]) > state["emitted"]:
                                pending = "".join(state["fragments"][state["emitted"] :])
                                state["emitted"] = len(state["fragments"])
                                sequence += 1
                                await _emit(
                                    ChatStreamEvent(
                                        sequence=sequence,
                                        kind="tool_call_delta",
                                        call_index=index,
                                        call_id=state["call_id"],
                                        name=state["name"],
                                        arguments_fragment=pending,
                                    )
                                )
                    finish_raw = getattr(choice, "finish_reason", None)
                    if finish_raw is not None and finish_buffered is None:
                        finish_buffered = finish_raw
                        # 闭合事件：按 index 序派发，参数闭合且校验通过才产出（§6.4-2）
                        for call_index in sorted(calls):
                            state = calls[call_index]
                            if not state["call_id"] or not state["name"]:
                                raise ModelTurnProtocolError("invalid_field", f"$.stream.tool_calls[{call_index}]")
                            closed_json = "".join(state["fragments"])
                            validate_closed_tool_arguments(closed_json)
                            sequence += 1
                            await _emit(
                                ChatStreamEvent(
                                    sequence=sequence,
                                    kind="tool_call_closed",
                                    call_index=call_index,
                                    call_id=state["call_id"],
                                    name=state["name"],
                                    closed_arguments_json=closed_json,
                                )
                            )

                # 断流：缺结束标记不得因迭代耗尽而成功（§6.4-4）
                if finish_buffered is None:
                    raise ModelTurnProtocolError("missing_finish", "$.stream")
                # M05：拒绝优先与非流式 :func:`_interpret_chat_response` 同序——观测到
                # refusal 文本即终态 ``refused``，先于 finish 原值解释。纯拒绝、混文本+
                # 拒绝、以 ``stop`` 结束的拒绝都不得被映射成 ``final``（否则 Executor
                # 记 succeeded 并可按输出非法类换候选绕过拒绝）。
                refusal_text = "".join(refusal_parts)
                has_refusal = bool(refusal_text.strip())
                if not has_refusal:
                    refusal_text = ""
                finish_reason = "refused" if has_refusal else _map_chat_finish_reason(finish_buffered)
                if finish_reason == "refused" and not refusal_text:
                    refusal_text = "content_filter"  # provider 信号原文，ensure_valid 要求非空

                tool_calls = tuple(
                    AssistantToolCall(
                        call_id=calls[index]["call_id"],
                        name=calls[index]["name"],
                        arguments_json="".join(calls[index]["fragments"]),
                    )
                    for index in sorted(calls)
                )
                sequence += 1
                await _emit(ChatStreamEvent(sequence=sequence, kind="finish", finish_reason=finish_reason, usage=usage))
        except TimeoutError:
            # 仅本预算耗尽才改写成流收尾语义；provider 自身 TimeoutError 原样传播
            # （两条路径都会经 finally 关闭真实流，不得漏关）。
            if not deadline_guard.expired() and loop.time() < deadline:
                raise
            raise TimeoutError(
                f"Chat stream deadline exhausted after {sequence} event(s); "
                "stream closed and usage left unknown (no usage fabricated)."
            ) from None
        finally:
            await _close_chat_stream(stream_response, deadline)

        chat_response = ChatTurnResponse(
            text="".join(text_parts) if text_parts else None,
            finish_reason=finish_reason,
            actual_model=actual_model or getattr(stream_response, "model", None),
            usage_observed=usage is not None,
            usage=usage,
            transport_state="ok",
            tool_calls=tool_calls,
            refusal=refusal_text or None,
        )
        chat_response.ensure_valid()
        return chat_response

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE, log_args=False)
    async def _chat_completion(
        self,
        messages: list,
        model: str | None = None,
        provider: str = "cloud",
        temperature: float = 0.3,
        timeout: float = DEFAULT_CLOUD_TIMEOUT,
        json_mode: bool = True,
        on_chunk=None,
        purpose: str = "analysis",
        local_max_tokens: int = DEFAULT_LOCAL_MAX_TOKENS,
        response_schema: type[BaseModel] | None = None,
    ) -> dict:
        """
        Unified helper for Chat Completions (Cloud or Local).
        Args:
            messages: List of {"role":..., "content":...}
            model: Model name (optional, defaults to config)
            provider: 'cloud' or 'local'
            temperature: sampling temp
            timeout: timeout in seconds
            json_mode: whether to enforce JSON return
            local_max_tokens: max tokens for local model inference (default 256 for news classification)
            response_schema: pydantic 输出契约（OSS 检视 A4）。cloud + json_mode 下若
                模型 supports_response_schema，则以 pydantic model 作为 response_format
                下传（litellm 内部转 json_schema，供应商侧保证 schema 合规）；
                模型不支持或非 cloud 时忽略（走既有 json_object / 纯文本路径）。
        Returns:
            dict: Parsed JSON content (or raw dict if non-json)
        Raises:
            Exception: on failure (caller should handle fallback)
        """
        import services.ai_service as _ai

        response_content = ""

        # --- Local Provider ---
        # AI-01 计价链路（REVIEW-04 复核 D1）：cloud 分支暂存 litellm 层元数据
        # （model/usage/cost/reasoning_content，Mi2 引入），local 分支无计量保持空。
        llm_metadata: dict = {}

        if provider == "local":
            await self._service._setup_local_model()
            manager = await LocalModelManager.get_instance()

            system_prompt = next(
                (m["content"] for m in messages if m["role"] == "system"),
                "You are a helpful assistant.",
            )
            user_prompt = next(
                (m["content"] for m in messages if m["role"] == "user"),
                "",
            )

            if not manager.get_loaded_model_path():
                raise ValueError("Local model not loaded")

            response_content = await manager.run_inference(
                prompt=user_prompt,
                max_tokens=local_max_tokens,
                temperature=temperature,
                system_prompt=system_prompt,
            )

        # --- Cloud Provider ---
        else:
            if not self._service.is_cloud_available():
                raise ValueError("Cloud LLM not configured. Please set up API Key.")

            # SEC-01：新闻分类通过 _chat_completion(provider="cloud", purpose="news")
            # 是独立于 run_ai_analysis 的云端外发通道，须先通过外发知情确认门控再发起
            # 云端请求（未确认绝不外发）。analysis 通道在入口由 run_ai_analysis 门控。
            # 非交互降级：未确认即抛策略阻断异常，由调用方（news_classifier）降级为默认分类。
            if purpose == "news" and not is_egress_acknowledged():
                logger.warning(
                    "[AIService] Cloud | News egress policy not acknowledged — skipping cloud "
                    "classification (no external requests initiated)",
                )
                raise AIPolicyNotAcknowledgedError(
                    Message("ai_external_acknowledgment_prompt"),
                    detail="News cloud egress requires user acknowledgment (SEC-01); "
                    "no external request was initiated.",
                )

            sem = self._service._get_news_semaphore() if purpose == "news" else self._service._get_analysis_semaphore()
            async with sem:
                logger.debug(
                    "[AIService] Cloud | Invoking LiteLLM (%d messages)",
                    len(messages),
                )

                # SEC-03（D8-04）：审计记录移至真实调用出口——只有拿到最终结果后
                # 才按 sent / failed / cancelled 落一条记录，绝不「未发先记 sent」。
                # 审计失败不阻断 AI 主流程（_record_cloud_egress 内部降级，R2 例外）。
                base_url = self._service._litellm_config.get("base_url")
                egress_kwargs: dict = {
                    "model": model,
                    "category": purpose,
                    "destination_host": destination_host_from_url(base_url if isinstance(base_url, str) else None),
                }
                # 经组合根 (self._service) 调用：保证测试对 AIService 实例属性
                # （如 `svc._chat_completion_litellm = AsyncMock(...)`）的 monkeypatch 生效。
                try:
                    result = await self._service._chat_completion_litellm(
                        messages,
                        on_chunk=on_chunk,
                        model_override=model,
                        temperature=temperature,
                        timeout=timeout,
                        response_format={"type": "json_object"} if json_mode else None,
                        response_schema=response_schema if (json_mode and response_schema is not None) else None,
                    )
                except asyncio.CancelledError:
                    await self._record_cloud_egress(
                        messages,
                        status="cancelled",
                        error_category="cancelled",
                        **egress_kwargs,
                    )
                    raise  # R2: 取消必须传播
                except Exception as exc:
                    await self._record_cloud_egress(
                        messages,
                        status="failed",
                        error_category=classify_error(exc, context="llm").get("code"),
                        **egress_kwargs,
                    )
                    raise
                await self._record_cloud_egress(messages, status="sent", **egress_kwargs)
                # `or ""`：message.content 为 None（tool_calls/reasoning 响应合法形态）
                # 时，None 直传会让下游 json.loads 抛 TypeError 绕过 "Invalid JSON"
                # 收敛语义；归一为空串后统一走 JSONDecodeError → ValueError 收敛。
                response_content = result["content"] or ""
                llm_metadata = {k: v for k, v in result.items() if k != "content"}

        # --- Post-Processing (JSON Parsing) ---
        # AI-01 计价链路（REVIEW-04 复核 D1）：litellm 层已携带 model/usage/cost/
        # reasoning_content 元数据（Mi2），JSON 解析后必须回填——下游 _accumulate_usage
        # 在本层之后消费 usage/cost/model，丢弃即把真实云端消耗呈现为零（R21 回归，
        # 预算软停/unpriced 确认全部空转）。
        if json_mode:
            try:
                # 1. Cleaner: Try direct parse
                parsed = json.loads(response_content)
                # 元数据键覆盖模型输出同名键（系统计量可信度高于模型输出，模型
                # 幻觉输出的 usage/cost 键不可覆盖真实计量）；非 dict 解析结果
                # （null/list 等）维持原语义返回，无从附加元数据。
                return {**parsed, **llm_metadata} if isinstance(parsed, dict) else parsed
            except json.JSONDecodeError:
                pass

            # 2. Heuristic Extraction
            try:
                start = response_content.find("{")
                if start != -1:
                    try:
                        obj, _idx = json.JSONDecoder().raw_decode(  # 保留剩余位置信息供调试，实际仅用 obj
                            response_content[start:],
                        )
                        return {**obj, **llm_metadata} if isinstance(obj, dict) else obj
                    except json.JSONDecodeError:
                        pass
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "general",
                    "[AIService] JSON heuristic extraction failed (%s): %s",
                    exc_info=True,
                )

            raise ValueError(f"Invalid JSON response: {_ai.DataSanitizer.sanitize_error(response_content[:100])}...")

        return {**llm_metadata, "content": response_content}

    async def _record_cloud_egress(
        self,
        messages: list,
        *,
        model: str | None,
        category: str,
        status: str,
        error_category: str | None = None,
        destination_host: str | None = None,
    ) -> None:
        """SEC-03 集中云端外发元数据审计（各 cloud 出口路径共享的单一事实源）。

        **按一次尝试的最终结果记录**（D8-04）：``status`` 必须由真实结局决定——
        成功 ``sent``、失败/超时/内容拒绝 ``failed`` + ``error_category``、取消
        ``cancelled``。禁止在发起网络请求前以默认 ``sent`` 预记（未证实的外发
        不得伪装成功，R21）。

        记录时间/目的地/类别/载荷字节/条目数，**不记 prompt 内容本身**，避免二次泄露。
        ``payload_size_bytes`` 按 UTF-8 真实字节计量（``_chat_payload_size_bytes``）。
        destination 用真实 effective model（含 failover cross-provider 前缀，经
        ``_resolve_effective_model`` 单点解析）；``destination_host`` 为已知出口主机，
        无法确定时保持 ``None``（R21 不伪装）。

        仅 **cloud** 出口调用（local 分支数据不出本机，无需记录）。审计失败不阻断 AI
        主流程（R2：CancelledError 必须传播）。
        """
        try:
            llm_config = self._service._litellm_config
            effective_model = _resolve_effective_model(llm_config, model)
            payload_size_bytes = _chat_payload_size_bytes(messages)
        except Exception:
            # 审计元数据构造失败（异常配置/不可序列化多模态分段）仅降级，
            # 绝不因记账失败掩盖或阻断真实调用结果（R2 取消除外）。
            return
        await _audit_egress_outcome(
            destination=f"llm:{effective_model}",
            category=category,
            item_count=len(messages),
            payload_size_bytes=payload_size_bytes,
            status=status,
            destination_host=destination_host,
            error_category=error_category,
        )

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE, log_args=False)
    async def _router_failover(
        self,
        messages: list,
        timeout: float = DEFAULT_ANALYSIS_TIMEOUT,
        json_mode: bool = True,
        on_chunk=None,
        purpose: str = "analysis",
        response_schema: type[BaseModel] | None = None,
    ) -> dict:
        """
        L4: 基于 litellm.Router 的带多供应商 fallback 的云端分析

        替换原手写 failover 循环（126 行）：同供应商瞬时错误重试 / 跨供应商切换 /
        冷却等语义交由 litellm.Router 承担，本层只负责入口门控、SEC-03 审计、
        流式解析与错误收敛。

        - SEC-01：failover 是独立云端出口通道，须先通过外发知情确认门控
          （purpose="news" 且未确认时抛 AIPolicyNotAcknowledgedError，调用方降级）。
        - SEC-03 双层审计：入口按 primary 意图记录一次；响应后若实际生效模型与
          primary 不一致（Router 已跨供应商 fallback），补记实际目的地一次。
        - 错误收敛：非瞬态错误（Auth / ContentPolicy 等）Router 不重试不 fallback
          直接抛出，保持原语义上抛原异常；瞬态错误经 Router 内部重试 + fallback
          仍失败 → AIServiceUnavailableError（Tried 从 model_list 构造）。

        Args:
            messages: 消息列表
            timeout: 超时时间
            json_mode: 是否启用 JSON 模式
            on_chunk: 流式回调
            purpose: 云端出口类别（SEC-01/SEC-03 审计用，默认 "analysis"）
            response_schema: pydantic 输出契约（S5-1，可选）。json_mode 下且全部候选
                模型均 supports_response_schema 时作为 response_format 下传；否则
                保持既有 {"type": "json_object"}（不可判定/不支持即降级，不回归）。

        Returns:
            dict: 解析后的响应

        Raises:
            AIServiceUnavailableError: 所有供应商都失败时抛出
        """
        # 注意：failover 配置须经真实 ConfigHandler 局部导入读取（与旧循环一致，
        # 既有测试 patch 目标 ``utils.config_handler.ConfigHandler.get_failover_config``
        # 保持不变）。仅错误日志路径的 DataSanitizer 经组合根模块属性访问。
        from utils.config_handler import ConfigHandler

        import services.ai_service as _ai

        from utils.proxy_manager import ProxyManager

        # SEC-01：与 _chat_completion 保持同一外发知情确认门控——news 通道未确认
        # 绝不外发（非交互降级为默认分类）。
        if purpose == "news" and not is_egress_acknowledged():
            logger.warning(
                "[AIService] Cloud | News egress policy not acknowledged — skipping cloud "
                "classification (no external requests initiated)",
            )
            raise AIPolicyNotAcknowledgedError(
                Message("ai_external_acknowledgment_prompt"),
                detail="News cloud egress requires user acknowledgment (SEC-01); no external request was initiated.",
            )

        failover_config = ConfigHandler.get_failover_config()
        primary = failover_config.get("primary", "")
        fallbacks = failover_config.get("fallbacks", []) or []

        # 入口门控链：cloud 可用性 → primary 存在 → litellm 加载 → Router 构造可用。
        # 任一不满足即显式失败（绝不静默回退到任何非 Router 路径）。
        if not self._service.is_cloud_available():
            raise ValueError("Cloud LLM not configured. Please set up API Key.")
        if not primary:
            raise AIServiceUnavailableError("No primary LLM provider configured for failover")
        if not await _ensure_litellm_loaded_async():
            raise AIServiceUnavailableError("LiteLLM not installed, cloud LLM features disabled")
        # 复用 AIService._setup_client 预加载的跨供应商凭据缓存，避免构造期 hot path
        # 触发同步 keyring 调用（检视 MINOR-3 修复）。
        if not _ai._ensure_router_loaded(self._service._failover_credentials):
            raise AIServiceUnavailableError("Failover router unavailable, cloud LLM features disabled")

        router = _ai._litellm_router
        llm_config = self._service._litellm_config
        sem = self._service._get_news_semaphore() if purpose == "news" else self._service._get_analysis_semaphore()

        async with sem:
            logger.debug(
                "[AIService] Failover | Router invoking via '%s' (%d messages, stream=%s)",
                primary,
                len(messages),
                on_chunk is not None,
            )

            # 客户端超长预检（方案 v2）：context_window_fallbacks 的兜底防线——请求前先按
            # 主模型上下文窗口估算 token，超长即 warning（语义与 _chat_completion_litellm
            # 的预检一致；真实拦截交由用户配置/供应商侧 ContextWindowExceededError 经
            # context_window_fallbacks 切换更大窗口模型）。预检不阻断请求（与既有语义一致）。
            # 窗口按 primary（override）查取：跨供应商 primary 时取该模型的窗口而非主配置
            # 模型（检视 MINOR-5 修复，与 _chat_completion_litellm 的 override 语义对齐）。
            token_model = primary.split("/")[-1] if "/" in primary else (llm_config.get("model") or "")
            total_tokens = sum(_estimate_tokens(m.get("content"), token_model) for m in messages)
            context_window = _get_model_context_window(llm_config, primary)
            if total_tokens > context_window:
                logger.warning(
                    "[AIService] Cloud | Prompt may exceed context window: ~%d tokens (window %d)",
                    total_tokens,
                    context_window,
                )

            # SEC-03（D8-04）：不再在调用前预记 primary 为 sent——审计移至结果确定后，
            # 按 sent / failed / cancelled 落盘。Router 为黑盒：内部重试/中间 fallback
            # 的真实子尝试次数不可观测，本层**不伪造精确尝试计数**；每条记录只表达
            # 「本次外层分发的最终结局」，fallback 时补记实际生效目的地（见下）。
            stream = on_chunk is not None
            # Router 以池内 model_name 定位模型（build_router_model_list 的
            # model_name=primary）；timeout/temperature/response_format 与
            # _chat_completion_litellm 对齐（temperature=0.3 为分析默认，检视
            # MAJOR-2 修复——缺失会让 Router 走供应商默认采样温度，输出随机性回归）。
            router_params: dict = {
                "model": primary,
                "messages": messages,
                "stream": stream,
                "temperature": 0.3,
                "timeout": httpx.Timeout(timeout, connect=CONNECT_TIMEOUT),
            }
            if json_mode:
                router_params["response_format"] = {"type": "json_object"}
            # P1-3 Phase 2（S5-1）：调用方提供 pydantic 输出契约、且本次全部候选模型
            # 均支持 structured outputs 时，以契约替换 json_object 兜底（构造方式与
            # 统一链 invoke_single_connection 同源：litellm 内部转为 json_schema 交给
            # 供应商侧保证合规）。任一候选不支持则整体保持 json_object——Router 是
            # 单请求多候选黑盒，无法逐候选差异化下参，向不支持 strict schema 的
            # fallback 强塞契约会直接 400（旧链不允许该回归）。
            if json_mode and response_schema is not None:
                # 仅接受字符串候选（配置里的 llm_failover_models 可能含非字符串脏值，
                # 能力探测不接受非模型 id）。
                candidates = [m for m in (primary, *fallbacks) if isinstance(m, str) and m]
                if all(_ai._check_response_schema_support(m) for m in candidates):
                    router_params["response_format"] = response_schema

            # M17：真流收尾预算（绝对单调截止值），与请求超时同源；预算耗尽时
            # `_close_chat_stream` 取最短宽限。
            deadline = asyncio.get_running_loop().time() + float(timeout)

            # 审计幂等标记：网络结局一旦确定即置 True，后续 JSON 解析异常不得再补记
            # 一条 failed（同一次尝试只落一条终态记录）。
            egress_recorded = False
            try:
                if stream:
                    # AI-01 计价链路（与 _chat_completion_litellm 同源）：流式无条件
                    # include_usage（末 chunk 携带），否则非 reasoning 模型流式路径
                    # usage 缺失 → 零记账。drop_params=True 兜底不支持 stream_options
                    # 的 provider（静默丢弃，行为退化为现状）。
                    router_params["stream_options"] = {"include_usage": True}
                    # 与其他 4 处云端出口一致：Router 调用同样须挂代理环境上下文，
                    # 否则开启全局代理时 failover 流量无法按 NO_PROXY 规则直连。
                    with ProxyManager.litellm_env_context():
                        result = await self._consume_router_stream(
                            router,
                            router_params,
                            on_chunk,
                            primary,
                            json_mode=json_mode,
                            deadline=deadline,
                        )
                else:
                    with ProxyManager.litellm_env_context():
                        response = await router.acompletion(**router_params)
                    content = response.choices[0].message.content  # type: ignore[union-attr]
                    result = {"content": content}
                    # 非流式 response.model 为实际调用模型（Router fallback 后为备选模型）
                    result["model"] = getattr(response, "model", None) or primary

                    if hasattr(response, "usage") and response.usage:  # type: ignore[union-attr]
                        # `or 0`：litellm Usage 字段为 Optional，值可为 None（与
                        # _chat_completion_litellm 同源处理）。
                        result["usage"] = {
                            "prompt_tokens": getattr(response.usage, "prompt_tokens", 0) or 0,  # type: ignore[union-attr]
                            "completion_tokens": getattr(response.usage, "completion_tokens", 0) or 0,  # type: ignore[union-attr]
                            "total_tokens": getattr(response.usage, "total_tokens", 0) or 0,  # type: ignore[union-attr]
                        }
                        result["cost"] = estimate_cost(
                            result["model"],
                            result["usage"]["prompt_tokens"],
                            result["usage"]["completion_tokens"],
                            usage_object=response.usage,
                            # F-02：Router 返回裸模型名（如 deepseek-chat）时借
                            # primary 的 provider 段补全计价目录键。
                            provider=_provider_from_routed_model(primary),
                        )

                # SEC-03（D8-04）：按真实结局记录。实际生效模型与 primary 不一致
                # 说明 Router 已跨供应商 fallback：primary 不再是 sent（记 failed；
                # 其失败原因被 Router 吞没，分类码记 unknown，不猜具体错误），实际
                # 目的地单独记 sent——双层审计保留真实目的地，success 计数不重复。
                # Router 内部子尝试次数不可观测，本条记录 ≠ 精确单次尝试计数。
                actual_model = result.get("model") or primary
                egress_recorded = True
                if actual_model != primary:
                    await self._record_cloud_egress(
                        messages,
                        model=primary,
                        category=purpose,
                        status="failed",
                        error_category="unknown",
                    )
                    await self._record_cloud_egress(messages, model=actual_model, category=purpose, status="sent")
                    logger.info(
                        "[AIService] Failover | ✅ Succeeded on fallback model: %s",
                        actual_model,
                    )
                else:
                    await self._record_cloud_egress(messages, model=primary, category=purpose, status="sent")

                # --- JSON 解析（与 _chat_completion 同源语义，AI-01 计量元数据回填） ---
                # litellm 层元数据（model/usage/cost/reasoning_content）随 result 携带，
                # 解析后必须回填——下游 _accumulate_usage 在本层之后消费 usage/cost/model，
                # 丢弃即把真实云端消耗呈现为零（R21 回归）。
                llm_metadata = {k: v for k, v in result.items() if k != "content"}
                # `or ""`：与 _chat_completion 同源——content 为 None（tool_calls
                # 响应形态）时 json.loads(None) 的 TypeError 会落入本方法外层
                # except Exception 被 classify_error 误分类（可能收敛为"所有供应商
                # 失败"并触发无意义重试）；归一为空串后统一 ValueError 收敛。
                response_content = result["content"] or ""
                if json_mode:
                    try:
                        parsed = json.loads(response_content)
                        # 元数据键覆盖模型输出同名键（系统计量可信度高于模型输出，模型
                        # 幻觉输出的 usage/cost 键不可覆盖真实计量）；非 dict 解析结果
                        # （null/list 等）维持原语义返回，无从附加元数据。
                        return {**parsed, **llm_metadata} if isinstance(parsed, dict) else parsed
                    except json.JSONDecodeError:
                        pass
                    # Heuristic Extraction（与 _chat_completion 同源：容忍包络文本）
                    try:
                        start = response_content.find("{")
                        if start != -1:
                            try:
                                obj, _idx = json.JSONDecoder().raw_decode(
                                    response_content[start:],
                                )
                                return {**obj, **llm_metadata} if isinstance(obj, dict) else obj
                            except json.JSONDecodeError:
                                pass
                    except Exception as e:
                        log_classified(
                            logger,
                            e,
                            "general",
                            "[AIService] JSON heuristic extraction failed (%s): %s",
                            exc_info=True,
                        )
                    raise ValueError(
                        f"Invalid JSON response: {_ai.DataSanitizer.sanitize_error(response_content[:100])}..."
                    )
                return {**llm_metadata, "content": response_content}

            except asyncio.CancelledError:
                # R2：先按 cancelled 终态落审计，再原样传播取消。
                if not egress_recorded:
                    await self._record_cloud_egress(
                        messages,
                        model=primary,
                        category=purpose,
                        status="cancelled",
                        error_category="cancelled",
                    )
                logger.debug("[AIService] Failover | Cancelled during Router invocation")
                raise
            except LocalInferenceTimeoutError:
                # 本地模型超时不属于云端 failover 范畴，直接抛出
                # （analyze_stock 的 except LocalInferenceTimeoutError 返回本地超时提示）
                raise
            except Exception as e:
                error_info = classify_error(e, context="llm")
                severity = classify_severity(e, context="llm")
                log_classified(
                    logger,
                    e,
                    "llm",
                    "[AIService] Failover | Router invocation failed (%s): %s",
                    exc_info=True,
                )
                # 网络/路由结局已确定为失败（含 Router 内部重试/fallback 全败）：
                # 落 failed 终态 + 分类码，绝不伪报 sent（D8-04/R21）。
                if not egress_recorded:
                    await self._record_cloud_egress(
                        messages,
                        model=primary,
                        category=purpose,
                        status="failed",
                        error_category=error_info.get("code"),
                    )
                # System-level errors (MemoryError, etc.) must propagate at CRITICAL
                if severity == "system":
                    raise
                # 非瞬态错误（认证/内容策略等）：Router 不重试不 fallback 直接抛出，
                # 保持旧循环"永久错误直接抛出"语义，由调用方按具体错误呈现。
                if not bool(error_info.get("should_retry", False)):
                    raise
                # 瞬态错误经 Router 内部重试+fallback 仍失败 → 所有供应商失败。
                # Router 日志已记录逐供应商失败过程，此处收敛为统一异常。
                # Tried 从 Router.model_list 实际注册的模型构造（不包含 D8-1 排除项，
                # 检视 MINOR-4 修复——excluded 项未实际尝试不应出现在错误消息）。
                available_models = [item["model_name"] for item in getattr(router, "model_list", [])]
                all_models_tried = ", ".join(m for m in (available_models or [primary, *fallbacks]) if m)
                raise AIServiceUnavailableError(f"All LLM providers failed. Tried: [{all_models_tried}]") from e

    async def _consume_router_stream(
        self,
        router: Any,
        router_params: dict,
        on_chunk,
        primary: str,
        *,
        json_mode: bool,
        deadline: float,
    ) -> dict:
        """消费 Router 流式响应，返回与 _chat_completion_litellm 同构的 result dict（L4）。

        与 _chat_completion_litellm 的流式处理同源同构（chunk 缓冲 flush / usage 采集 /
        流中断降级 / reasoning 回填），差异点：
        - reasoning_content 采用**动态字段检测**（每次 getattr），不依赖入口静态
          supports_reasoning 探测——fallback 模型与 primary 的推理支持可能不同，
          静态探测会错误跳过 fallback 模型的 reasoning 内容。
        - 实际生效模型经 chunk.model 动态收集（Router fallback 后的真实目的地），
          供 SEC-03 补记审计与计价使用；流 chunk 不含 model 时退化为 primary。
        """
        import services.ai_service as _ai

        # M17：真流收尾必须关流（正常结束 / 断流 / 取消均经 finally 关闭）。
        response: Any = None
        response_content = ""
        reasoning_content = ""
        usage = None
        # P1-1/C-4：保留原始 Usage 对象供缓存折扣计价。
        usage_object: Any = None
        actual_model = primary

        _CHUNK_BUFFER_CHARS = 50
        _content_buf: list[str] = []
        _reasoning_buf: list[str] = []

        def _flush_content_buf():
            nonlocal _content_buf
            if _content_buf and on_chunk:
                on_chunk("".join(_content_buf), False)
            _content_buf = []

        def _flush_reasoning_buf():
            nonlocal _reasoning_buf
            if _reasoning_buf and on_chunk:
                on_chunk("".join(_reasoning_buf), True)
            _reasoning_buf = []

        # D06-07/M17：同一绝对预算必须环绕「建立流 + 逐 chunk 读取」（与
        # _chat_completion_litellm 同源）——httpx 的 timeout 只约束单次读操作，慢速
        # 滴流会不断重置它而无限挂起；预算耗尽即经 finally 关流，随后按既有语义收尾
        # （json_mode 重抛为失败，非 json_mode 返回已收到的 partial）。
        try:
            async with asyncio.timeout_at(deadline):
                response = await router.acompletion(**router_params)
                async for chunk in response:  # type: ignore[reportGeneralTypeIssues]  # LiteLLM stream response type mismatch
                    # 持续小片下迭代可能长时间不产生等待点（超时回调得不到执行），
                    # 逐分片显式核对同一绝对预算（与 _consume_unified_single_stream 同源）。
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError("Router stream deadline exhausted.")
                    # P1-1：usage 提取与 choices 解耦（末 chunk 同带 choices 与 usage 时
                    # 旧写法会漏计；与 _chat_completion_litellm 同源处理）。
                    if getattr(chunk, "usage", None):
                        usage_object = chunk.usage
                        usage = {
                            "prompt_tokens": _coerce_stream_usage_int(getattr(chunk.usage, "prompt_tokens", 0)),
                            "completion_tokens": _coerce_stream_usage_int(getattr(chunk.usage, "completion_tokens", 0)),
                            "total_tokens": _coerce_stream_usage_int(getattr(chunk.usage, "total_tokens", 0)),
                        }
                    if not chunk.choices:
                        continue

                    actual_model = getattr(chunk, "model", None) or actual_model
                    delta = chunk.choices[0].delta

                    # 动态字段检测（方案 v2）：不依赖入口静态 supports_reasoning 探测，
                    # fallback 模型与 primary 推理能力不同时仍能正确收 reasoning_content。
                    reasoning = getattr(delta, "reasoning_content", None)
                    if reasoning:
                        reasoning_content += reasoning
                        if on_chunk:
                            _reasoning_buf.append(reasoning)
                            if sum(len(s) for s in _reasoning_buf) >= _CHUNK_BUFFER_CHARS:
                                _flush_reasoning_buf()

                    if delta.content:
                        response_content += delta.content
                        if on_chunk:
                            _content_buf.append(delta.content)
                            if sum(len(s) for s in _content_buf) >= _CHUNK_BUFFER_CHARS:
                                _flush_content_buf()
        except (
            httpx.ReadTimeout,
            httpx.ConnectTimeout,
            httpx.ReadError,
            httpx.ConnectError,
            ConnectionError,
            ConnectionResetError,
            BrokenPipeError,
            OSError,
            TimeoutError,
        ) as stream_err:
            if json_mode:
                # json_mode 下断流即失败：重抛原始网络/超时异常，由 `_router_failover`
                # 落 failed 审计；禁止返回截断文本后先落 sent 再误报 Invalid JSON（R21）。
                raise
            logger.warning(
                "[AIService] Stream interrupted after %d chars: %s. Returning partial result.",
                len(response_content),
                _ai.DataSanitizer.sanitize_error(stream_err),
            )
        finally:
            await _close_chat_stream(response, deadline)

        try:
            _flush_content_buf()
            _flush_reasoning_buf()
        except Exception as flush_err:
            log_classified(
                logger,
                flush_err,
                "general",
                "[AIService] Failed to flush chunk buffer after stream (%s): %s",
                exc_info=True,
            )

        # D06-07/R21：json_mode 下 content 为空即模型未输出正文，禁止把思路草稿当
        # 正文（与 _chat_completion_litellm 同源）。
        if not response_content and reasoning_content and not json_mode:
            response_content = reasoning_content

        result = {"content": response_content}
        # Mi2 语义同源：携带生效模型 id，供上层 unpriced 明细（model→calls）聚合。
        result["model"] = actual_model
        if reasoning_content:
            result["reasoning_content"] = reasoning_content
        if usage:
            result["usage"] = usage
            result["cost"] = estimate_cost(
                actual_model,
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
                usage_object=usage_object,
                # F-02：流式 chunk 的 model 常为裸名（deepseek-chat），借 primary 的
                # provider 段补全目录键，避免成本恒 None。
                provider=_provider_from_routed_model(primary),
            )
        return result

    @log_async_operation(
        operation_name="AIService.verify_connection",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def verify_connection(self) -> bool:
        """
        Verify API connection by sending a minimal request.

        D06-03：公开的连通性验证出口不经业务层门控，必须在任何出站前自校验外发
        知情确认（SEC-01，零出站），成功 / 失败 / 取消全路径以 ``category="verify"``
        写一条 ``EgressAudit`` 终态记录（R2：取消先审计后 raise）。
        """
        if not self._service.is_cloud_available():
            return False

        # 依赖可用性与「仅本地模式」已由 is_cloud_available() 前置判定（缺 litellm /
        # 本地模式返回 False），不会把「无法发起请求」误报为「待确认外发」。
        # 与 test_connection 同源：经真实 ConfigHandler 局部导入读取确认记录，既有测试
        # patch 目标 ``utils.config_handler.ConfigHandler.is_ai_external_acknowledged``。
        from utils.config_handler import ConfigHandler

        llm_config = self._service._litellm_config
        # provider 缺失时归一为 "custom"（与 _build_litellm_params 默认一致）：绝不能传
        # None——None 在 is_ai_external_acknowledged 中是「任一 provider 已确认」的宽松
        # 语义，会把精确判定放宽为任意授权。
        provider = str(llm_config.get("provider") or "custom")
        if not ConfigHandler.is_ai_external_acknowledged(provider=provider):
            logger.warning(
                "[AIService] Verify | Egress acknowledgment missing for provider '%s' — "
                "connection verification refused (no external requests initiated)",
                provider,
            )
            raise AIPolicyNotAcknowledgedError(
                Message("ai_external_acknowledgment_prompt"),
                detail="Connection verification requires user acknowledgment (SEC-01); "
                "no external request was initiated.",
            )

        messages = [{"role": "user", "content": "Hi"}]
        audit_kwargs: dict = {
            # 与 _chat_completion_litellm 的 model 解析同源（审计目的地 = 真实请求模型）
            "destination": f"llm:{_resolve_effective_model(llm_config, None)}",
            "category": "verify",
            "item_count": len(messages),
            # D8-04/R21：UTF-8 真实字节（非 Unicode 字符数）。
            "payload_size_bytes": _chat_payload_size_bytes(messages),
            "destination_host": destination_host_from_url(llm_config.get("base_url")),
        }

        try:
            # 经组合根 (self._service) 调用：保证测试对 AIService 实例属性
            # （如 `svc._chat_completion_litellm = AsyncMock(...)`）的 monkeypatch 生效。
            await self._service._chat_completion_litellm(
                messages=messages,
                max_tokens=1,
                timeout=DEFAULT_VERIFY_TIMEOUT,
            )
        except asyncio.CancelledError:
            await _audit_egress_outcome(status="cancelled", error_category="cancelled", **audit_kwargs)
            raise  # R2: 先审计后传播，不得吞没取消
        except Exception as e:
            error_info = log_classified(
                logger,
                e,
                "llm",
                "[AIService] Verify | ❌ Connection verification failed (%s): %s",
                exc_info=True,
            )
            logger.debug("[AIService] Verify | Connection verification traceback:", exc_info=True)
            await _audit_egress_outcome(status="failed", error_category=error_info["code"], **audit_kwargs)
            raise

        await _audit_egress_outcome(status="sent", **audit_kwargs)
        return True

    @staticmethod
    @log_async_operation(
        operation_name="AIService.test_connection",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def test_connection(
        provider: str = "deepseek",
        model: str = "",
        base_url: str = "",
        api_key: str = "",
        **kwargs,
    ) -> dict:
        """
        Static method to test connection with provided credentials (without saving).

        Args:
            provider: 供应商 ID
            model: 模型 ID
            base_url: API 基础 URL
            api_key: API Key
            **kwargs: 扩展字段 (如 Azure 的 azure_resource_name, api_version)

        Returns:
            {"success": bool, "message": str, "usage": dict}

        D6-03：出站前强制本地模式禁令（SEC-03）与外发知情确认（SEC-01）——均为零出站
        校验；依赖可用性（litellm 是否安装）优先于知情确认判定（缺依赖不应误报为待确认
        外发）。成功 / 失败 / 取消全路径以真实目标（实际 provider/model + 出口主机）写
        一条 ``EgressAudit`` 终态记录（R2：取消先审计后 raise）。
        """
        if not api_key:
            return {"success": False, "message": "llm_test_need_key"}

        if not model:
            return {"success": False, "message": "llm_test_need_model"}

        # SEC-03：旧链测试出口不经业务门控，必须在任何出站前自校验本地模式禁令。
        from utils.config_handler import ConfigHandler

        if ConfigHandler.is_ai_local_only_mode():
            logger.warning(
                "[AIService] TestConn | Local-only mode is enabled — cloud test refused (no external requests initiated)"
            )
            return {"success": False, "message": "llm_test_local_only_blocked"}

        # 依赖可用性优先判定：litellm 未安装时无法发起任何测试（零出站），应早于
        # 外发知情确认返回 llm_err_litellm_not_installed，避免把「缺依赖」误报为
        # 「待确认外发」。
        #
        # 经组合根模块属性访问：保证测试 patch services.ai_service._ensure_litellm_loaded /
        # _check_reasoning_support / acompletion 生效。sys.modules 而非 import 避免触发
        # builtins.__import__（与 _ensure_litellm_loaded 约定一致）。
        # Any 标注：sys.modules 返回 ModuleType（无已知属性），消除 pyright warning。
        _ai: Any = sys.modules["services.ai_service"]

        if not await _ensure_litellm_loaded_async():
            return {"success": False, "message": "llm_err_litellm_not_installed"}

        # SEC-01：外发知情确认缺失则拒绝（零出站）。
        if not ConfigHandler.is_ai_external_acknowledged(provider=provider):
            logger.warning(
                "[AIService] TestConn | Egress acknowledgment missing for provider '%s' — cloud test refused "
                "(no external requests initiated)",
                provider,
            )
            return {"success": False, "message": "ai_external_acknowledgment_prompt"}

        try:
            test_config = {
                "provider": provider,
                "model": model,
                "base_url": base_url,
                "api_key": api_key,
                **kwargs,
            }

            litellm_model = f"{provider}/{model}" if provider else model
            supports_reasoning = _ai._check_reasoning_support(litellm_model)

            test_messages = [{"role": "user", "content": "Hi"}]
            request_params = LiteLLMClient._build_litellm_params(
                test_config,
                test_messages,
                max_tokens=1,
                timeout=DEFAULT_VERIFY_TIMEOUT,
            )
        except Exception as e:
            # 参数构建失败即零出站：不写外发审计（未发生的尝试不得伪装为 failed 外发）
            error_info = log_classified(
                logger,
                e,
                "llm",
                "[AIService] TestConn | Test connection failed (%s): %s",
                exc_info=True,
            )
            return {
                "success": False,
                "message": error_info["message_key"],
                "error_code": error_info["code"],
            }

        audit_kwargs: dict = {
            "destination": f"llm:{litellm_model}",
            "category": "verify",
            "item_count": len(test_messages),
            # D8-04/R21：UTF-8 真实字节（非 Unicode 字符数）。
            "payload_size_bytes": _chat_payload_size_bytes(test_messages),
            "destination_host": destination_host_from_url(base_url),
        }

        from utils.proxy_manager import ProxyManager

        try:
            with ProxyManager.litellm_env_context():
                response = await _ai.acompletion(**request_params)
        except asyncio.CancelledError:
            await _audit_egress_outcome(status="cancelled", error_category="cancelled", **audit_kwargs)
            raise  # R2: 先审计后传播
        except Exception as e:
            error_info = log_classified(
                logger,
                e,
                "llm",
                "[AIService] TestConn | Test connection failed (%s): %s",
                exc_info=True,
            )
            await _audit_egress_outcome(status="failed", error_category=error_info["code"], **audit_kwargs)
            return {
                "success": False,
                "message": error_info["message_key"],
                "error_code": error_info["code"],
            }

        result = {"success": True, "message": "Connection successful"}

        if hasattr(response, "usage") and response.usage:  # type: ignore[union-attr]
            result["usage"] = {
                "prompt_tokens": getattr(response.usage, "prompt_tokens", 0),  # type: ignore[union-attr]
                "completion_tokens": getattr(response.usage, "completion_tokens", 0),  # type: ignore[union-attr]
                "total_tokens": getattr(response.usage, "total_tokens", 0),  # type: ignore[union-attr]
            }

        if supports_reasoning:
            result["reasoning_supported"] = True

        await _audit_egress_outcome(status="sent", **audit_kwargs)
        return result


# ---------------------------------------------------------------------------
# 聊天回合出口映射（B-02-1，HANDOFF §6.3）
# ---------------------------------------------------------------------------

#: frozen_params 禁止占用的派发保留键（冲突即配置损坏，显式拒绝零出站）。
_CHAT_RESERVED_PARAM_KEYS: Final[frozenset[str]] = frozenset(
    {
        "model",
        "messages",
        "tools",
        "num_retries",
        "drop_params",
        "client",
        "timeout",
        "stream",
        "stream_options",
        "api_key",
        "api_base",
        "api_version",
        "response_format",
        "tool_choice",
        "prompt_cache_key",
    }
)


def _chat_message_to_litellm(message: ChatMessage, path_prefix: str) -> dict:
    """ChatMessage → OpenAI chat completions 出口字典（§6.3 出口规则）。

    - 保序：多 text 分型按原顺序映射（user 单 text 退化为纯 str 内容）；
    - 图片分型：``binary_ref`` 必须是内联 ``data:<mime>;base64,...``（桥层已把
      PNG/JPEG 二进制转成 data URL）；非 data URL 显式拒绝零出站，不静默丢弃；
    - assistant tool-only ``content=None`` 有效；tool 严格携带 ``tool_call_id``。
    """

    text_parts: list[str] = []
    segments: list[dict] = []
    has_image = False
    for index, part in enumerate(message.content_parts):
        path = f"{path_prefix}.content_parts[{index}]"
        if isinstance(part, TextContentPart):
            text_parts.append(part.text)
            segments.append({"type": "text", "text": part.text})
        elif isinstance(part, ImageContentPart):
            if not part.binary_ref.startswith(f"data:{part.mime};base64,"):
                raise ModelTurnProtocolError("image_not_resolvable", path)
            has_image = True
            segments.append({"type": "image_url", "image_url": {"url": part.binary_ref}})
        else:
            raise ModelTurnProtocolError("image_not_resolvable", path)

    if message.role == "system":
        return {"role": "system", "content": "\n".join(text_parts)}
    if message.role == "user":
        if not has_image and len(segments) == 1:
            return {"role": "user", "content": segments[0]["text"]}
        return {"role": "user", "content": segments}
    if message.role == "assistant":
        entry: dict = {"role": "assistant", "content": "\n".join(text_parts) if text_parts else None}
        if message.assistant_tool_calls:
            entry["tool_calls"] = [
                {
                    "id": call.call_id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments_json},
                }
                for call in message.assistant_tool_calls
            ]
        return entry
    # tool：出口 content 必须为字符串（无分型时为空串，不伪装成业务内容）
    return {"role": "tool", "tool_call_id": message.tool_call_id, "content": "\n".join(text_parts)}


def _chat_tools_to_litellm(specs: Any) -> list[dict]:
    """FunctionToolSpec → OpenAI function tool 出口字典（research 与 output 工具同形）。"""

    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": dict(spec.json_schema),
            },
        }
        for spec in specs
    ]


def _chat_payload_size_bytes(litellm_messages: list[dict]) -> int:
    """出站 payload 体积（审计用）：按 UTF-8 编码字节数累计，不含工具参数。

    R21/D8-04：``len(str)`` 是 Unicode 字符数，中文每字符占 3 个 UTF-8 字节，
    直接相加会把外发流量系统性低估 2~3 倍。字符串内容必须按
    ``len(text.encode("utf-8"))`` 计量。

    多模态分段（content 为 list）：文本分段按 UTF-8 字节；非文本分段（image_url
    等）无法从结构预测实际传输体积，按紧凑 JSON 序列化的 UTF-8 字节数给出**估算**
    （审计口径明确为估算，不伪装精确）。
    """

    total = 0
    for message in litellm_messages:
        content = message.get("content")
        if isinstance(content, str):
            total += len(content.encode("utf-8"))
        elif isinstance(content, list):
            for segment in content:
                if isinstance(segment, str):
                    total += len(segment.encode("utf-8"))
                elif isinstance(segment, dict):
                    text = segment.get("text")
                    if isinstance(text, str):
                        total += len(text.encode("utf-8"))
                    else:
                        total += len(
                            json.dumps(segment, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
                        )
    return total


def _map_chat_finish_reason(raw: str | None) -> FinishReason:
    """provider finish_reason → 协议 FinishReason（未知值显式拒绝，不伪装 error）。"""

    if raw == "stop":
        return "final"
    if raw in ("tool_calls", "function_call"):
        return "tool_calls"
    if raw == "length":
        return "length"
    if raw == "content_filter":
        return "refused"
    raise ModelTurnProtocolError("invalid_finish", "$.finish_reason")


def _interpret_chat_response(response: Any) -> ChatTurnResponse:
    """非流式响应 → ChatTurnResponse 组装（拒绝信号提炼，闭合参数校验）。"""

    choice = response.choices[0]
    message = choice.message
    finish_raw = getattr(choice, "finish_reason", None)
    refusal_raw = getattr(message, "refusal", None)
    refusal_text = refusal_raw if isinstance(refusal_raw, str) and refusal_raw.strip() else None
    if finish_raw == "content_filter" or refusal_text:
        # F27 同源语义：拒绝信号（refusal 文本 / content_filter）优先于 finish 原值
        finish_reason: FinishReason = "refused"
        refusal_text = refusal_text or "content_filter"
    else:
        finish_reason = _map_chat_finish_reason(finish_raw)

    tool_calls = tuple(
        AssistantToolCall(call_id=tc.id, name=tc.function.name, arguments_json=tc.function.arguments)
        for tc in (getattr(message, "tool_calls", None) or [])
    )
    for call in tool_calls:
        call.ensure_valid()
    usage = normalize_litellm_usage(getattr(response, "usage", None))

    chat_response = ChatTurnResponse(
        text=message.content if isinstance(message.content, str) else None,
        finish_reason=finish_reason,
        actual_model=getattr(response, "model", None),
        usage_observed=usage is not None,
        usage=usage,
        transport_state="ok",
        tool_calls=tool_calls,
        refusal=refusal_text,
    )
    chat_response.ensure_valid()
    return chat_response


class LiteLLMChatAdapter:
    """``litellm_chat`` 适配器（B-02-1 / 检视 M01，HANDOFF §6.1）。

    同时满足两个入口协议（新旧入口分别校验、不混协议）：
    ``invoke_chat`` 薄委托 :meth:`LiteLLMClient.invoke_chat_connection`（聊天回合
    新入口，:class:`core.model_management_types.ChatInferenceAdapter`）；
    ``invoke`` 薄委托 :meth:`LiteLLMClient.invoke_single_connection`（旧链单 prompt
    入口，:class:`core.model_management_types.InferenceAdapter`）。聊天入口只调用
    ``invoke_chat``，零旧 ``invoke`` 触达。组装能力核验（FinBERT 等非聊天适配器
    不接聊天协议）由组装方按 adapter_kind 装配承载。真流默认开启（§6.4）。
    """

    def __init__(self, client: LiteLLMClient) -> None:
        self._client = client

    async def invoke(
        self,
        request: InferenceRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
        *,
        on_chunk: Callable[[str, bool], None] | None = None,
    ) -> AdapterResponse:
        return await self._client.invoke_single_connection(
            request,
            resolved_connection,
            deadline,
            attempt_context,
            on_chunk=on_chunk,
        )

    async def invoke_chat(
        self,
        request: ChatTurnRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
        *,
        stream: bool = True,
        response_format: Mapping[str, Any] | None = None,
        on_event: ChatStreamEventHandler | None = None,
    ) -> ChatTurnResponse:
        kwargs: dict[str, Any] = {
            "stream": stream,
            "response_format": response_format,
            "on_event": on_event,
        }
        if request.tool_choice is not None:
            kwargs["tool_choice"] = request.tool_choice
        return await self._client.invoke_chat_connection(
            request,
            resolved_connection,
            deadline,
            attempt_context,
            **kwargs,
        )
