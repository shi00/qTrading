"""B-02-1 单连接聊天 SDK 测试（HANDOFF §6.1/§6.3/§6.4）。

覆盖 ``LiteLLMClient.invoke_chat_connection`` 单连接聊天契约：
- 完整 messages/tools/response_format/stream 出站组装（``num_retries=0``、
  ``drop_params=False``，不做路由与业务 final 校验）；
- ChatMessage / instructions / FunctionToolSpec → OpenAI chat completions 出口
  映射（§6.3 出口规则：保序、tool-only content=None、未知/不可解析分型显式拒绝
  零出站）；
- 真流片段（§6.4）：真实 delta 逐事件经 on_event 可等待回调产出，tool 参数
  闭合且校验通过才派发 tool_call_closed；缺结束标记（断流）不得因迭代耗尽
  而成功；
- usage 经 ``normalize_litellm_usage`` 归一化，缺失保 None 不倒灌 0（R21）；
- deadline 预算、凭据租约一致性（F06）、SEC-01 本次尝试许可门（D13-002，零出站）、
  CancelledError 传播（R2）；
- ``ChatInferenceAdapter`` 聊天适配器协议（云实现委托单连接入口）。

非目标：ScenarioExecutor 路由/候选/结算（B-02-3）、GatewayModel SDK 映射
（B-02-4）、Recorder 结算（B-02-2）。
"""

from __future__ import annotations

import asyncio
import base64
import builtins
import io
import logging
import sys
from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from PIL import Image

from core.model_management_types import (
    AssistantToolCall,
    AttemptContext,
    ChatMessage,
    ChatTurnRequest,
    ChatStreamEvent,
    ChatTurnResponse,
    FunctionToolSpec,
    ImageContentPart,
    ModelTurnProtocolError,
    NormalizedLLMUsage,
    ResolvedConnection,
    TextContentPart,
)
from services.ai_service.litellm_client import (
    LiteLLMChatAdapter,
    LiteLLMClient,
    _anthropic_effort_param_supported,
    _build_cache_injection_points,
    _claude_thinking_mode,
    _prompt_cache_key_for,
    _reset_anthropic_effort_probe_warnings,
    _thinking_summary_request,
)
from utils.egress_ack import bind_egress_ack_permit, verify_egress_ack_permit


@pytest.fixture(autouse=True)
def _gate_and_audit_isolation(tmp_path):
    """SEC-01 许可门控默认放行（门控绑定语义由 TestInvokeChatConnectionGates 以真实
    实现专项覆盖）；审计落盘隔离到临时目录。"""

    from utils.egress_audit import EgressAudit

    EgressAudit._reset_singleton()
    EgressAudit._configure_for_tests(str(tmp_path / "egress_audit.jsonl"))
    with patch("services.ai_service.litellm_client.verify_egress_ack_permit"):
        yield


# ---------------------------------------------------------------------------
# 测试构造 helper
# ---------------------------------------------------------------------------
def _attempt_context() -> AttemptContext:
    return AttemptContext(
        owner_session_id="sess-1",
        owner_epoch=1,
        invocation_id="inv-1",
        attempt_id="att-1",
    )


def _permit_context(connection: ResolvedConnection) -> AttemptContext:
    """构造绑定本次尝试 / 连接 / 目标 / 有效期的外发确认许可（D13-002）。"""
    loop = asyncio.get_running_loop()
    base = _attempt_context()
    permit = bind_egress_ack_permit(
        attempt_context=base,
        resolved_connection=connection,
        now=loop.time(),
        deadline=loop.time() + 60.0,
    )
    return replace(base, egress_permit=permit)


def _connection(**overrides: Any) -> ResolvedConnection:
    base = {
        "connection_id": "conn-1",
        "connection_revision": 1,
        "adapter_kind": "litellm_chat",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "api_base": "https://api.openai.com/v1",
        "adapter_options": {},
        "context_window": None,
        "concurrency_limit": 1,
        "credential_ref": None,
        "credential_version": None,
    }
    base.update(overrides)
    return ResolvedConnection(**base)


def _tool_spec(name: str = "get_quote", description: str = "行情查询") -> FunctionToolSpec:
    return FunctionToolSpec(
        name=name,
        description=description,
        json_schema={"type": "object", "properties": {"symbol": {"type": "string"}}, "required": ["symbol"]},
        schema_version="v1",
    )


def _messages() -> tuple[ChatMessage, ...]:
    return (
        ChatMessage(role="system", content_parts=(TextContentPart(text="你是选股助手"),)),
        ChatMessage(role="user", content_parts=(TextContentPart(text="查询贵州茅台"),)),
        ChatMessage(
            role="assistant",
            content_parts=(),
            assistant_tool_calls=(
                AssistantToolCall(call_id="call_9", name="get_quote", arguments_json='{"symbol":"600519"}'),
            ),
        ),
        ChatMessage(role="tool", content_parts=(TextContentPart(text="价格 1700"),), tool_call_id="call_9"),
    )


def _turn_messages(turn: int) -> tuple[ChatMessage, ...]:
    """F-03：构造逐轮增长的多轮会话消息（turn=1 → 2 条，turn=2 → 4 条）。"""
    messages = [
        ChatMessage(role="system", content_parts=(TextContentPart(text="你是选股助手"),)),
        ChatMessage(role="user", content_parts=(TextContentPart(text="查询贵州茅台"),)),
    ]
    for index in range(1, turn):
        messages.append(ChatMessage(role="assistant", content_parts=(TextContentPart(text=f"第{index}轮回答"),)))
        messages.append(ChatMessage(role="user", content_parts=(TextContentPart(text=f"第{index}轮追问"),)))
    return tuple(messages)


def _chat_request(
    messages: tuple[ChatMessage, ...] | None = None,
    *,
    model_call_id: str = "mc-1",
    tools: tuple[FunctionToolSpec, ...] = (),
    output_tools: tuple[FunctionToolSpec, ...] = (),
    instructions: tuple[str, ...] = (),
    frozen_params: dict[str, Any] | None = None,
    max_output_tokens: int | None = 123,
    deadline: float | None = None,
    tool_choice: str | None = None,
    cache_policy: dict[str, Any] | None = None,
    thinking_policy: dict[str, Any] | None = None,
) -> ChatTurnRequest:
    if deadline is None:
        deadline = asyncio.get_running_loop().time() + 60.0
    return ChatTurnRequest(
        model_call_id=model_call_id,
        messages=messages if messages is not None else _messages(),
        instructions=instructions,
        tools=tools,
        output_schema=None,
        frozen_params=frozen_params if frozen_params is not None else {"temperature": 0.2},
        max_output_tokens=max_output_tokens,
        deadline=deadline,
        output_tools=output_tools,
        tool_choice=tool_choice,
        cache_policy=cache_policy,
        thinking_policy=thinking_policy,
        cache_static_instructions=tuple(instructions),
    )


def _nonstream_response(
    content: str = "结果",
    finish_reason: str = "tool_calls",
    model: str = "gpt-4o-mini-2024",
    tool_calls: list[Any] | None = None,
    refusal: str | None = None,
    usage: Any = None,
) -> Any:
    message = SimpleNamespace(content=content, refusal=refusal, tool_calls=tool_calls if tool_calls is not None else [])
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
        model=model,
        usage=usage,
    )


def _stream_chunks(chunks: list[Any]) -> AsyncIterator[Any]:
    async def _gen() -> AsyncIterator[Any]:
        for chunk in chunks:
            yield chunk

    return _gen()


def _text_delta(text: str, finish_reason: str | None = None) -> Any:
    delta = SimpleNamespace(content=text, refusal=None, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)], usage=None)


def _text_delta_with_model(text: str, model: Any, finish_reason: str | None = None) -> Any:
    """携带 ``model`` 的文本 chunk（R2-06：流容器无 ``.model`` 的代理流替身）。"""
    delta = SimpleNamespace(content=text, refusal=None, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)], usage=None, model=model)


def _tool_delta(index: int, call_id: str | None, name: str | None, fragment: str) -> Any:
    delta = SimpleNamespace(
        content=None,
        refusal=None,
        tool_calls=[SimpleNamespace(index=index, id=call_id, function=SimpleNamespace(name=name, arguments=fragment))],
    )
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)], usage=None)


def _usage_chunk(usage: Any) -> Any:
    return SimpleNamespace(choices=[], usage=usage)


def _finish_chunk(finish_reason: str = "tool_calls") -> Any:
    delta = SimpleNamespace(content=None, refusal=None, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)], usage=None)


def _events_from(on_event_calls: list[ChatStreamEvent]) -> Any:
    async def _on_event(event: ChatStreamEvent) -> None:
        on_event_calls.append(event)

    return _on_event


def _real_image_bytes(fmt: str, size: tuple[int, int] = (8, 6)) -> bytes:
    """Pillow 真实编码的图片字节（不接受手写替身：能力门拒的是真实图片分型）。"""

    buffer = io.BytesIO()
    Image.new("RGB", size, (255, 0, 0)).save(buffer, format=fmt)
    return buffer.getvalue()


def _data_url_image(fmt: str, mime: str) -> str:
    data = _real_image_bytes(fmt)
    Image.open(io.BytesIO(data)).verify()  # 自证输入是真实可解码图片
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


class _TrackedStream:
    """可计数关闭的真流替身（M17）：逐 chunk 产出，``aclose`` 次数可断言。

    不用 async generator 是因为其 ``aclose`` 可能被解释器终结器再次触发，无法
    证明「恰一次显式关闭」；用显式异步迭代器把关闭责任只留在被测代码。
    """

    def __init__(self, chunks: list[Any], *, chunk_delay: float = 0.0) -> None:
        self._chunks = list(chunks)
        self._chunk_delay = chunk_delay
        self._index = 0
        self.close_calls = 0
        self.model = "gpt-4o-mini-2024"

    def __aiter__(self) -> _TrackedStream:
        return self

    async def __anext__(self) -> Any:
        if self._index >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._index]
        self._index += 1
        if self._chunk_delay:
            await asyncio.sleep(self._chunk_delay)
        return chunk

    async def aclose(self) -> None:
        self.close_calls += 1


# ---------------------------------------------------------------------------
# 非流式：出口映射 + 响应组装
# ---------------------------------------------------------------------------
class TestInvokeChatConnectionNonStream:
    async def test_full_mapping_and_response_assembly(self):
        """完整消息/工具/指令/参数出口映射 + ChatTurnResponse 组装（含 ensure_valid）。"""

        request = _chat_request(
            tools=(_tool_spec(),),
            output_tools=(_tool_spec("final_report", "结构最终输出"),),
            instructions=("研究守则",),
        )
        response = _nonstream_response(
            tool_calls=[
                SimpleNamespace(
                    id="call_1", function=SimpleNamespace(name="get_quote", arguments='{"symbol":"600519"}')
                )
            ],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20),
        )
        acompletion = AsyncMock(return_value=response)
        with patch("services.ai_service.acompletion", acompletion):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=False
            )

        assert acompletion.await_count == 1
        kwargs = acompletion.await_args.kwargs
        assert kwargs["model"] == "openai/gpt-4o-mini"
        assert kwargs["num_retries"] == 0
        assert kwargs["drop_params"] is False
        assert kwargs["max_tokens"] == 123
        assert kwargs["temperature"] == 0.2
        assert isinstance(kwargs["timeout"], httpx.Timeout)
        # instructions → 前置 system 消息；ChatMessage 保序映射；tool-only content=None
        assert kwargs["messages"] == [
            {"role": "system", "content": "研究守则"},
            {"role": "system", "content": "你是选股助手"},
            {"role": "user", "content": "查询贵州茅台"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_9",
                        "type": "function",
                        "function": {"name": "get_quote", "arguments": '{"symbol":"600519"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_9", "content": "价格 1700"},
        ]
        # tools + output_tools 全部入站
        assert kwargs["tools"] == [
            {
                "type": "function",
                "function": {
                    "name": "get_quote",
                    "description": "行情查询",
                    "parameters": {
                        "type": "object",
                        "properties": {"symbol": {"type": "string"}},
                        "required": ["symbol"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "final_report",
                    "description": "结构最终输出",
                    "parameters": {
                        "type": "object",
                        "properties": {"symbol": {"type": "string"}},
                        "required": ["symbol"],
                    },
                },
            },
        ]
        assert result.finish_reason == "tool_calls"
        assert result.tool_calls == (
            AssistantToolCall(call_id="call_1", name="get_quote", arguments_json='{"symbol":"600519"}'),
        )
        assert result.text == "结果"
        assert result.actual_model == "gpt-4o-mini-2024"
        assert result.usage_observed is True
        assert result.usage == NormalizedLLMUsage(
            input_total_tokens=100,
            uncached_input_tokens=100,
            cache_read_tokens=None,
            cache_write_tokens=None,
            output_tokens=20,
        )
        assert result.transport_state == "ok"
        # F-02：命中连接的非敏感计价上下文随响应返回（桥层成本回填依据）
        assert result.provider == "openai"
        assert result.connection_model == "gpt-4o-mini"
        result.ensure_valid()

    async def test_user_multi_text_parts_preserve_order(self):
        """user 多 text 分型按顺序映射为 content 分段列表（§6.3 保序）。"""

        request = _chat_request(
            messages=(
                ChatMessage(
                    role="user",
                    content_parts=(TextContentPart(text="第一段"), TextContentPart(text="第二段")),
                ),
            )
        )
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with patch("services.ai_service.acompletion", acompletion):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=False
            )
        assert acompletion.await_args.kwargs["messages"] == [
            {"role": "user", "content": [{"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"}]},
        ]
        assert result.finish_reason == "final"

    async def test_response_format_passthrough(self):
        """response_format 参数透传（native JSON schema / prompted 决策在 GatewayModel）。"""

        request = _chat_request()
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                _connection(),
                request.deadline,
                _attempt_context(),
                stream=False,
                response_format={"type": "json_object"},
            )
        assert acompletion.await_args.kwargs["response_format"] == {"type": "json_object"}

    async def test_tool_choice_forwarded_only_with_tools(self):
        """§3.1-2：tool_choice 仅在有工具时透出（无工具会被部分供应商拒绝）。"""

        with_tools = _chat_request(tools=(_tool_spec(),), tool_choice="none")
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                with_tools, _connection(), with_tools.deadline, _attempt_context(), stream=False
            )
        assert acompletion.await_args.kwargs["tool_choice"] == "none"

        without_tools = _chat_request(tool_choice="none")
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                without_tools, _connection(), without_tools.deadline, _attempt_context(), stream=False
            )
        assert "tool_choice" not in acompletion.await_args.kwargs

    async def test_tool_choice_forwarded_with_output_tools_only(self):
        """P1-4：``output_tools``（如 LeafResearchReport）同样使 tool_choice 生效。"""

        request = _chat_request(output_tools=(_tool_spec("final_report", "结构最终输出"),), tool_choice="required")
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert kwargs["tool_choice"] == "required"
        assert kwargs["tools"][0]["function"]["name"] == "final_report"

    async def test_thinking_policy_maps_to_reasoning_effort_when_supported(self):
        """§3.1-2：thinking 策略在支持推理的模型上映射为 reasoning_effort。"""

        request = _chat_request(thinking_policy={"effort": "high", "summary": True})
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with (
            patch("services.ai_service.acompletion", acompletion),
            patch(
                "services.ai_service.litellm_client._check_reasoning_support",
                return_value=True,
            ),
        ):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert kwargs["reasoning_effort"] == "high"
        assert "thinking_summary" not in kwargs

    async def test_thinking_summary_maps_to_anthropic_display(self):
        """F-06：受支持的 Anthropic 4.5+ 显式请求可读摘要，不再发 reasoning_effort。"""

        request = _chat_request(
            thinking_policy={"effort": "high", "summary": True},
            max_output_tokens=16000,
        )
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model="claude-sonnet-4-5-20250929")
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert kwargs["thinking"] == {
            "type": "enabled",
            "budget_tokens": kwargs["thinking"]["budget_tokens"],
            "display": "summarized",
        }
        assert kwargs["thinking"]["budget_tokens"] < 16000
        assert "reasoning_effort" not in kwargs

    async def test_thinking_summary_derives_max_tokens_when_connection_has_none(self):
        """B-2b：连接未配置输出上限时按项目预留补齐 max_tokens，摘要不再被静默丢弃。"""

        from services.ai_service.token_budget import OUTPUT_RESERVE_TOKENS

        request = _chat_request(thinking_policy={"effort": "high", "summary": True}, max_output_tokens=None)
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model="claude-sonnet-4-5-20250929")
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert kwargs["max_tokens"] == kwargs["thinking"]["budget_tokens"] + OUTPUT_RESERVE_TOKENS
        assert kwargs["thinking"]["display"] == "summarized"
        assert kwargs["thinking"]["budget_tokens"] < kwargs["max_tokens"]

    @pytest.mark.parametrize(
        "model",
        ("claude-opus-4-6", "claude-opus-4-7", "claude-sonnet-5"),
    )
    async def test_adaptive_thinking_for_claude_4_6_plus(self, model: str):
        """ERR-10：Claude 4.6+/5.x 改发 adaptive thinking + 档位，不再携带 budget_tokens。"""

        request = _chat_request(
            thinking_policy={"effort": "high", "summary": True},
            max_output_tokens=16000,
        )
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model=model)
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert kwargs["thinking"] == {"type": "adaptive", "display": "summarized"}
        assert kwargs["max_tokens"] == 16000
        assert kwargs["reasoning_effort"] == "high"

    async def test_adaptive_thinking_without_effort_support_keeps_summary(self):
        """ERR-10：不支持 ``output_config.effort`` 的 adaptive 模型只发 thinking，仍保留摘要。

        同代际 Haiku 等模型虽支持 adaptive thinking 却不接受 effort 字段，下发
        ``reasoning_effort`` 会被 litellm 拒绝；此时必须降级为「adaptive + display」。
        """

        request = _chat_request(
            thinking_policy={"effort": "high", "summary": True},
            max_output_tokens=None,
        )
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model="claude-haiku-4-6")
        with (
            patch("services.ai_service.acompletion", acompletion),
            patch(
                "services.ai_service.litellm_client._anthropic_effort_param_supported",
                return_value=False,
            ),
        ):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert kwargs["thinking"] == {"type": "adaptive", "display": "summarized"}
        assert "reasoning_effort" not in kwargs
        # 连接未配置输出上限时按项目输出预留补齐 max_tokens。
        from services.ai_service.token_budget import OUTPUT_RESERVE_TOKENS

        assert kwargs["max_tokens"] == OUTPUT_RESERVE_TOKENS

    async def test_thinking_skipped_for_anthropic_small_max_output_tokens(self):
        """F-14：Anthropic 输出上限 <= 1024 时 thinking 与 reasoning_effort 均不注入。

        即使模型仍支持推理能力，也不得回落 ``reasoning_effort``——LiteLLM 会将其
        展开为默认思考预算，与 ``max_tokens <= 1024`` 的 Anthropic 硬约束冲突。
        """

        request = _chat_request(
            thinking_policy={"effort": "medium", "summary": True},
            max_output_tokens=1024,
        )
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model="claude-sonnet-4-5-20250929")
        with (
            patch("services.ai_service.acompletion", acompletion),
            patch(
                "services.ai_service.litellm_client._check_reasoning_support",
                return_value=True,
            ),
        ):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert "thinking" not in kwargs
        assert "reasoning_effort" not in kwargs
        assert kwargs["max_tokens"] == 1024

    @pytest.mark.parametrize(
        "model",
        (
            "claude-sonnet-4-20250514",
            "claude-sonnet-4.5",
            "claude-3-7-sonnet-20250219",
        ),
    )
    @pytest.mark.parametrize("summary", (True, False, None))
    async def test_thinking_skipped_for_non_adaptive_anthropic_small_max_output(self, model: str, summary: bool | None):
        """R2-03/F-14：非 adaptive Anthropic 模型一律受小输出上限守卫（含 Claude 4.0 与点号版本号）。

        这些代际的 thinking 由 litellm 依据 ``reasoning_effort`` 展开为
        ``budget_tokens``，而 ``budget_tokens >= 1024`` 且 ``< max_tokens`` 是 Anthropic
        硬约束；``max_tokens <= 1024`` 时任何分支（含摘要开/关）都不得下发思考参数，
        否则 litellm 会展开出 ``budget_tokens=2048 > max_tokens`` 并被 400/422 拒绝。
        """

        thinking_policy: dict[str, Any] = {"effort": "medium"}
        if summary is not None:
            thinking_policy["summary"] = summary
        request = _chat_request(thinking_policy=thinking_policy, max_output_tokens=1024)
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model=model)
        with (
            patch("services.ai_service.acompletion", acompletion),
            patch(
                "services.ai_service.litellm_client._check_reasoning_support",
                return_value=True,
            ),
        ):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert "thinking" not in kwargs
        assert "reasoning_effort" not in kwargs
        assert kwargs["max_tokens"] == 1024

    async def test_adaptive_thinking_without_summary_respects_effort_support(self):
        """R2-03：adaptive 代际未开摘要时同样不得向不支持 effort 的模型下发 reasoning_effort。

        ``anthropic/claude-haiku-4-6`` 支持 adaptive thinking，但 litellm 成本表判定其
        不接受 ``output_config.effort``；非摘要分支若绕过守卫下发 ``reasoning_effort``，
        litellm 会展开 ``output_config.effort`` 并以 ``BadRequestError`` 拒绝请求。
        """

        request = _chat_request(thinking_policy={"effort": "medium"}, max_output_tokens=16000)
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model="claude-haiku-4-6")
        with (
            patch("services.ai_service.acompletion", acompletion),
            patch(
                "services.ai_service.litellm_client._check_reasoning_support",
                return_value=True,
            ),
        ):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert "reasoning_effort" not in kwargs
        assert "thinking" not in kwargs
        assert kwargs["max_tokens"] == 16000

    async def test_adaptive_thinking_without_summary_keeps_effort_when_supported(self):
        """R2-03 对照：支持 ``output_config.effort`` 的 adaptive 模型仍下发档位（不回归）。"""

        request = _chat_request(thinking_policy={"effort": "medium"}, max_output_tokens=16000)
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model="claude-opus-4-7")
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert kwargs["reasoning_effort"] == "medium"
        # 档位由 litellm 自行补齐 adaptive thinking 载荷，调用方不下发 thinking。
        assert "thinking" not in kwargs

    async def test_non_adaptive_anthropic_keeps_effort_when_max_output_tokens_absent(self):
        """R2-03 边界：输出上限缺省时 litellm 按 ``budget + 4096`` 推导 max_tokens，无需守卫。"""

        request = _chat_request(thinking_policy={"effort": "medium"}, max_output_tokens=None)
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model="claude-sonnet-4-20250514")
        with (
            patch("services.ai_service.acompletion", acompletion),
            patch(
                "services.ai_service.litellm_client._check_reasoning_support",
                return_value=True,
            ),
        ):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert kwargs["reasoning_effort"] == "medium"
        assert "thinking" not in kwargs
        assert "max_tokens" not in kwargs

    def test_claude_thinking_mode_accepts_dot_version_separator(self):
        """R2-03：点号版本号（``4.5`` / ``4.6``）按代际分流，日期后缀不得被误判为次版本。"""

        assert _claude_thinking_mode("anthropic/claude-sonnet-4.5") == "budgeted"
        assert _claude_thinking_mode("anthropic/claude-sonnet-4-6") == "adaptive"
        assert _claude_thinking_mode("anthropic/claude-sonnet-4.6") == "adaptive"
        assert _claude_thinking_mode("vertex_ai/claude-sonnet-4.5@20250929") == "budgeted"
        # 日期后缀（``20250514``）不得被读成次版本 → 仍是 4.0。
        assert _claude_thinking_mode("anthropic/claude-sonnet-4-20250514") == "none"
        assert _claude_thinking_mode("anthropic/claude-sonnet-4-5-20250929") == "budgeted"
        assert _claude_thinking_mode("anthropic/claude-opus-4-1") == "none"
        # 旧命名（family 在代际之后）与非 Anthropic 家族均不可判定。
        assert _claude_thinking_mode("anthropic/claude-3-7-sonnet-20250219") == "none"
        assert _claude_thinking_mode("openai/gpt-4o-mini") == "none"

    def test_claude_56_generation_is_adaptive(self):
        """OPT-06：Claude 5.6 代际（``claude-opus-5-6`` / ``claude-sonnet-5-6``）识别为 adaptive。"""

        assert _claude_thinking_mode("anthropic/claude-opus-5-6") == "adaptive"
        assert _claude_thinking_mode("anthropic/claude-sonnet-5-6") == "adaptive"
        assert _claude_thinking_mode("anthropic/claude-sonnet-5.6") == "adaptive"
        # 托管 id 同型（Bedrock / Vertex 的 ``anthropic.claude-...`` 与 ``@date`` 后缀）。
        assert _claude_thinking_mode("bedrock/anthropic.claude-opus-5-6") == "adaptive"
        assert _claude_thinking_mode("vertex_ai/claude-sonnet-5-6@20260101") == "adaptive"
        # 5.x 无次版本仍按自适应代际处理，4.5 保持预算制（不得一并升格）。
        assert _claude_thinking_mode("anthropic/claude-opus-5") == "adaptive"
        assert _claude_thinking_mode("anthropic/claude-sonnet-4-5") == "budgeted"

    async def test_dot_version_adaptive_model_requests_thinking_summary(self):
        """R2-03：``claude-sonnet-4.6`` 点号写法同样进入 adaptive 摘要路径。"""

        request = _chat_request(
            thinking_policy={"effort": "high", "summary": True},
            max_output_tokens=16000,
        )
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model="claude-sonnet-4.6")
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert kwargs["thinking"] == {"type": "adaptive", "display": "summarized"}
        assert kwargs["max_tokens"] == 16000
        # 点号写法不在 litellm 成本表内 → 档位能力不可判定，保守不下发（R21 不伪造成能力）。
        assert "reasoning_effort" not in kwargs

    async def test_thinking_kept_for_anthropic_max_output_tokens_above_floor(self):
        """F-14 对照：1025 仍可容纳最小思考预算，thinking 保留且不发 reasoning_effort。"""

        request = _chat_request(
            thinking_policy={"effort": "medium", "summary": True},
            max_output_tokens=1025,
        )
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        connection = _connection(provider="anthropic", model="claude-sonnet-4-5-20250929")
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _attempt_context(), stream=False
            )
        kwargs = acompletion.await_args.kwargs
        assert kwargs["max_tokens"] == 1025
        assert kwargs["thinking"]["type"] == "enabled"
        assert kwargs["thinking"]["budget_tokens"] <= 1024
        assert kwargs["thinking"]["budget_tokens"] < kwargs["max_tokens"]
        assert "reasoning_effort" not in kwargs

    def test_thinking_summary_request_requires_supported_model_and_budget(self):
        from services.ai_service.token_budget import OUTPUT_RESERVE_TOKENS

        assert _thinking_summary_request("high", "openai/gpt-4o-mini", 16000) is None
        assert _thinking_summary_request("unknown", "anthropic/claude-sonnet-4-5", 16000) is None
        assert _thinking_summary_request("high", "anthropic/claude-sonnet-4-5", 1000) is None
        assert _thinking_summary_request("high", "anthropic/claude-sonnet-4-5", 1500) == (
            {
                "type": "enabled",
                "budget_tokens": 1499,
                "display": "summarized",
            },
            1500,
        )
        derived = _thinking_summary_request("high", "anthropic/claude-sonnet-4-5", None)
        assert derived is not None
        thinking, effective_max_output = derived
        assert effective_max_output == thinking["budget_tokens"] + OUTPUT_RESERVE_TOKENS
        assert thinking["display"] == "summarized"
        assert thinking["budget_tokens"] < effective_max_output

    def test_thinking_summary_request_switches_to_adaptive_from_claude_4_6(self):
        """ERR-10：按代际分流——4.5 维持 budgeted，4.6+/5.x 切 adaptive，更早代际无摘要。"""

        from services.ai_service.token_budget import OUTPUT_RESERVE_TOKENS

        adaptive = {"type": "adaptive", "display": "summarized"}
        for model in (
            "anthropic/claude-opus-4-6",
            "anthropic/claude-opus-4-7",
            "anthropic/claude-sonnet-5",
            "bedrock/anthropic.claude-opus-4-7-v1:0",
        ):
            assert _thinking_summary_request("high", model, 16000) == (adaptive, 16000)
        assert _thinking_summary_request("high", "anthropic/claude-opus-4-7", None) == (
            adaptive,
            OUTPUT_RESERVE_TOKENS,
        )
        # R2-03：点号版本号与连字符写法同代际等价。
        assert _thinking_summary_request("high", "anthropic/claude-sonnet-4.6", 16000) == (adaptive, 16000)
        # 4.5 仍走 legacy ``budget_tokens`` 形态（上限约束下取 max_tokens - 1）。
        assert _thinking_summary_request("high", "anthropic/claude-sonnet-4-5", 1500) == (
            {"type": "enabled", "budget_tokens": 1499, "display": "summarized"},
            1500,
        )
        assert _thinking_summary_request("high", "anthropic/claude-sonnet-4.5", 1500) == (
            {"type": "enabled", "budget_tokens": 1499, "display": "summarized"},
            1500,
        )
        # 早于 4.5 的 Claude 与未知档位均不请求摘要。
        assert _thinking_summary_request("high", "anthropic/claude-sonnet-4-20250514", 16000) is None
        assert _thinking_summary_request("unknown", "anthropic/claude-opus-4-7", 16000) is None

    def test_thinking_summary_request_returns_none_when_constants_unavailable(self, monkeypatch):
        """常量导入失败即放弃摘要请求（回落既有 reasoning_effort 路径，不发未知参数）。"""

        real_import = builtins.__import__

        def _fail(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "litellm.constants":
                raise ImportError("constants unavailable")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _fail)
        assert _thinking_summary_request("high", "anthropic/claude-sonnet-4-5", 16000) is None

    async def test_cache_policy_injected_only_for_explicit_cache_providers(self):
        """§3.1-2：仅显式缓存点供应商注入 cache_control_injection_points。"""

        request = _chat_request(cache_policy={"enabled": True})
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                _connection(provider="openai", model="gpt-4o-mini"),
                request.deadline,
                _attempt_context(),
                stream=False,
            )
        assert "cache_control_injection_points" not in acompletion.await_args.kwargs

    async def test_usage_missing_keeps_none(self):
        """usage 缺失 → usage_observed=False、usage=None，不倒灌 0（R21/§6.3）。"""

        request = _chat_request()
        response = _nonstream_response(finish_reason="stop", usage=None)
        with patch("services.ai_service.acompletion", AsyncMock(return_value=response)):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=False
            )
        assert result.usage_observed is False
        assert result.usage is None

    async def test_refusal_maps_to_refused_finish(self):
        """拒绝映射 finish=refused + refusal 文本（不换候选规避由 Executor 承载）。"""

        request = _chat_request()
        response = _nonstream_response(finish_reason="stop", refusal="无法协助该请求")
        with patch("services.ai_service.acompletion", AsyncMock(return_value=response)):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=False
            )
        assert result.finish_reason == "refused"
        assert result.refusal == "无法协助该请求"
        result.ensure_valid()

    async def test_mixed_text_and_refusal_with_stop_maps_to_refused(self):
        """M05 非流对照：混文本 + refusal 文本 + finish=stop 仍是拒绝（拒绝优先于
        finish 原值），不得映射 final 记成功。"""

        request = _chat_request()
        response = _nonstream_response(content="以下是部分回答", finish_reason="stop", refusal="无法协助该请求")
        with patch("services.ai_service.acompletion", AsyncMock(return_value=response)):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=False
            )
        assert result.finish_reason == "refused"
        assert result.refusal == "无法协助该请求"
        assert result.text == "以下是部分回答"
        result.ensure_valid()

    async def test_content_filter_without_refusal_text(self):
        """finish=content_filter 而无 refusal 文本 → refusal 取 provider 信号原文。"""

        request = _chat_request()
        response = _nonstream_response(finish_reason="content_filter", refusal=None)
        with patch("services.ai_service.acompletion", AsyncMock(return_value=response)):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=False
            )
        assert result.finish_reason == "refused"
        assert result.refusal == "content_filter"
        result.ensure_valid()

    async def test_invalid_tool_arguments_rejected(self):
        """非流式工具参数非闭合 JSON → 协议失败，不伪装成功（§10.1）。"""

        request = _chat_request()
        response = _nonstream_response(
            finish_reason="tool_calls",
            tool_calls=[SimpleNamespace(id="call_1", function=SimpleNamespace(name="get_quote", arguments='{"sym'))],
        )
        with patch("services.ai_service.acompletion", AsyncMock(return_value=response)):
            with pytest.raises(ModelTurnProtocolError) as excinfo:
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request, _connection(), request.deadline, _attempt_context(), stream=False
                )
        assert excinfo.value.code == "invalid_arguments_json"

    async def test_image_part_explicit_reject_zero_outbound(self):
        """图片分型在桥层无二进制解析（能力表未落地）→ 显式拒绝、零出站。"""

        request = _chat_request(
            messages=(
                ChatMessage(role="user", content_parts=(ImageContentPart(mime="image/png", binary_ref="asset-x"),)),
            )
        )
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with patch("services.ai_service.acompletion", acompletion):
            with pytest.raises(ModelTurnProtocolError, match="image"):
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request, _connection(), request.deadline, _attempt_context(), stream=False
                )
        assert acompletion.await_count == 0

    @pytest.mark.parametrize(("fmt", "mime"), [("PNG", "image/png"), ("JPEG", "image/jpeg")])
    async def test_real_image_bytes_pass_through_as_image_url(self, fmt: str, mime: str) -> None:
        """S8 步骤 B：data URL 承载的 PNG/JPEG 直传为 ``image_url``（不再拒绝）。"""

        binary_ref = _data_url_image(fmt, mime)
        request = _chat_request(
            messages=(
                ChatMessage(
                    role="user",
                    content_parts=(
                        TextContentPart(text="看这张图"),
                        ImageContentPart(mime=mime, binary_ref=binary_ref),
                    ),
                ),
            )
        )
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(model="gpt-4o"), request.deadline, _attempt_context(), stream=False
            )
        assert acompletion.await_args.kwargs["messages"] == [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看这张图"},
                    {"type": "image_url", "image_url": {"url": binary_ref}},
                ],
            }
        ]

    async def test_image_data_url_passes_through_stream_path(self) -> None:
        """真流路径与出口映射共用同一门：合法 data URL 图片正常外发并保序。"""

        binary_ref = _data_url_image("PNG", "image/png")
        request = _chat_request(
            messages=(
                ChatMessage(role="user", content_parts=(ImageContentPart(mime="image/png", binary_ref=binary_ref),)),
            )
        )
        events: list[ChatStreamEvent] = []
        acompletion = AsyncMock(return_value=_stream_chunks([_text_delta("x", finish_reason="stop")]))
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                _connection(model="gpt-4o"),
                request.deadline,
                _attempt_context(),
                stream=True,
                on_event=_events_from(events),
            )
        assert acompletion.await_count == 1
        assert acompletion.await_args.kwargs["messages"][0]["content"] == [
            {"type": "image_url", "image_url": {"url": binary_ref}}
        ]


# ---------------------------------------------------------------------------
# 真流（§6.4）：真实 delta 逐事件、闭合校验、finish/usage
# ---------------------------------------------------------------------------
class TestInvokeChatConnectionStream:
    async def test_stream_real_deltas_event_order_and_response(self):
        """真片段按序经 on_event 产出；closed 校验通过才派发；finish 携 usage。"""

        request = _chat_request()
        chunks = [
            _text_delta("你好"),
            _text_delta("，查询中"),
            _tool_delta(0, "call_1", "get_quote", '{"sym'),
            _tool_delta(0, None, None, 'bol":"600519"}'),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=None, refusal=None, tool_calls=None), finish_reason="tool_calls"
                    )
                ],
                usage=None,
            ),
            _usage_chunk(SimpleNamespace(prompt_tokens=10, completion_tokens=5)),
        ]
        events: list[ChatStreamEvent] = []
        acompletion = AsyncMock(return_value=_stream_chunks(chunks))
        with patch("services.ai_service.acompletion", acompletion):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                _connection(),
                request.deadline,
                _attempt_context(),
                stream=True,
                on_event=_events_from(events),
            )

        # 真流出站参数
        kwargs = acompletion.await_args.kwargs
        assert kwargs["stream"] is True
        assert kwargs["stream_options"] == {"include_usage": True}
        # 事件序列：text×2 → tool_call_delta×2 → tool_call_closed → finish
        assert [(e.sequence, e.kind) for e in events] == [
            (1, "text"),
            (2, "text"),
            (3, "tool_call_delta"),
            (4, "tool_call_delta"),
            (5, "tool_call_closed"),
            (6, "finish"),
        ]
        assert events[2].call_index == 0
        assert events[2].call_id == "call_1"
        assert events[2].name == "get_quote"
        assert events[2].arguments_fragment == '{"sym'
        assert events[3].call_id == "call_1"  # 稳定 call_id 聚合（后续分片缺 id 复用）
        assert events[3].arguments_fragment == 'bol":"600519"}'
        assert events[4].closed_arguments_json == '{"symbol":"600519"}'
        assert events[5].finish_reason == "tool_calls"
        assert events[5].usage == NormalizedLLMUsage(
            input_total_tokens=10,
            uncached_input_tokens=10,
            cache_read_tokens=None,
            cache_write_tokens=None,
            output_tokens=5,
        )
        # 响应由真实累积组装（非完整文本切块）
        assert result.text == "你好，查询中"
        assert result.tool_calls == (
            AssistantToolCall(call_id="call_1", name="get_quote", arguments_json='{"symbol":"600519"}'),
        )
        assert result.finish_reason == "tool_calls"
        assert result.usage_observed is True
        result.ensure_valid()

    async def test_stream_emits_thinking_summary_only_when_requested(self):
        """F-06：仅显式摘要请求时把 reasoning_content 投影为临时 thinking_summary 事件。"""

        request = _chat_request(
            thinking_policy={"effort": "high", "summary": True},
            max_output_tokens=16000,
        )
        thinking_delta = SimpleNamespace(content="正文", refusal=None, tool_calls=None, reasoning_content="摘要")
        chunks = [
            SimpleNamespace(
                choices=[SimpleNamespace(delta=thinking_delta, finish_reason=None)],
                usage=None,
            ),
            _text_delta("", finish_reason="stop"),
        ]
        events: list[ChatStreamEvent] = []
        acompletion = AsyncMock(return_value=_stream_chunks(chunks))
        connection = _connection(provider="anthropic", model="claude-sonnet-4-5-20250929")
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                connection,
                request.deadline,
                _attempt_context(),
                stream=True,
                on_event=_events_from(events),
            )

        kinds = [event.kind for event in events]
        assert "thinking_summary" in kinds
        summary = next(event for event in events if event.kind == "thinking_summary")
        assert summary.text_delta == "摘要"

    async def test_adaptive_claude_4_7_stream_emits_thinking_summary(self):
        """ERR-10：Claude 4.7+/5.x 不再被白名单与过滤分支双杀，显式摘要可正常产出。"""

        request = _chat_request(
            thinking_policy={"effort": "high", "summary": True},
            max_output_tokens=16000,
        )
        thinking_delta = SimpleNamespace(content="正文", refusal=None, tool_calls=None, reasoning_content="摘要")
        chunks = [
            SimpleNamespace(choices=[SimpleNamespace(delta=thinking_delta, finish_reason=None)], usage=None),
            _text_delta("", finish_reason="stop"),
        ]
        events: list[ChatStreamEvent] = []
        acompletion = AsyncMock(return_value=_stream_chunks(chunks))
        connection = _connection(provider="anthropic", model="claude-opus-4-7")
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                connection,
                request.deadline,
                _attempt_context(),
                stream=True,
                on_event=_events_from(events),
            )

        kwargs = acompletion.await_args.kwargs
        assert kwargs["thinking"] == {"type": "adaptive", "display": "summarized"}
        summary = next(event for event in events if event.kind == "thinking_summary")
        assert summary.text_delta == "摘要"

    async def test_non_anthropic_reasoning_summary_requested(self):
        """P1-4/C-3：非 Anthropic 推理模型（DeepSeek 等）显式 summary=True 同样产出摘要。"""

        request = _chat_request(
            thinking_policy={"effort": "high", "summary": True},
            max_output_tokens=16000,
        )
        thinking_delta = SimpleNamespace(content="正文", refusal=None, tool_calls=None, reasoning_content="摘要")
        chunks = [
            SimpleNamespace(
                choices=[SimpleNamespace(delta=thinking_delta, finish_reason=None)],
                usage=None,
            ),
            _text_delta("", finish_reason="stop"),
        ]
        events: list[ChatStreamEvent] = []
        acompletion = AsyncMock(return_value=_stream_chunks(chunks))
        connection = _connection(provider="deepseek", model="deepseek-reasoner")
        with (
            patch("services.ai_service.acompletion", acompletion),
            patch(
                "services.ai_service.litellm_client._check_reasoning_support",
                return_value=True,
            ),
            patch(
                "services.ai_service.litellm_client._thinking_summary_request",
                return_value=None,
            ),
        ):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                connection,
                request.deadline,
                _attempt_context(),
                stream=True,
                on_event=_events_from(events),
            )

        kwargs = acompletion.await_args.kwargs
        assert kwargs["reasoning_effort"] == "high"
        assert "thinking" not in kwargs
        assert result.text == "正文"
        summary = next(event for event in events if event.kind == "thinking_summary")
        assert summary.text_delta == "摘要"

    async def test_reasoning_check_receives_catalog_model(self):
        """F-04：能力查询按（连接原始 provider, 裸模型名）解析目录键，非共享运行前缀。

        moonshot 的运行前缀是 ``openai``（litellm_model=``openai/kimi-...``），仅凭路由串
        无法回溯 ``moonshot/...`` 目录键；thinking 能力判定必须拿到 catalog_model。
        """
        request = _chat_request(thinking_policy={"effort": "high"})
        connection = _connection(
            provider="moonshot",
            model="kimi-k2-0905-preview",
            api_base="https://api.moonshot.cn/v1",
        )
        with (
            patch("services.ai_service.acompletion", AsyncMock(return_value=_nonstream_response(finish_reason="stop"))),
            patch(
                "services.ai_service.litellm_client._thinking_summary_request",
                return_value=None,
            ),
            patch(
                "services.ai_service.litellm_client._check_reasoning_support",
                return_value=True,
            ) as mock_check,
        ):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                connection,
                request.deadline,
                _attempt_context(),
                stream=False,
            )

        mock_check.assert_called_once_with("moonshot/kimi-k2-0905-preview")

    async def test_anthropic_without_display_support_does_not_request_summary(self):
        """未覆盖 display=summarized 的 Claude 版本不得承诺 reasoning_content 摘要。"""

        request = _chat_request(
            thinking_policy={"effort": "high", "summary": True},
            max_output_tokens=16000,
        )
        thinking_delta = SimpleNamespace(content="正文", refusal=None, tool_calls=None, reasoning_content="摘要")
        chunks = [
            SimpleNamespace(choices=[SimpleNamespace(delta=thinking_delta, finish_reason=None)], usage=None),
            _text_delta("", finish_reason="stop"),
        ]
        events: list[ChatStreamEvent] = []
        acompletion = AsyncMock(return_value=_stream_chunks(chunks))
        connection = _connection(provider="anthropic", model="claude-3-7-sonnet-20250219")
        with (
            patch("services.ai_service.acompletion", acompletion),
            patch(
                "services.ai_service.litellm_client._check_reasoning_support",
                return_value=True,
            ),
        ):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                connection,
                request.deadline,
                _attempt_context(),
                stream=True,
                on_event=_events_from(events),
            )

        kwargs = acompletion.await_args.kwargs
        assert kwargs["reasoning_effort"] == "high"
        assert "thinking" not in kwargs
        assert "thinking_summary" not in [event.kind for event in events]

    async def test_stream_missing_finish_fails_loud(self):
        """断流（迭代耗尽无结束标记）不得成功——协议失败而非空结果（§6.4-4）。"""

        request = _chat_request()
        chunks = [_text_delta("半截")]
        events: list[ChatStreamEvent] = []
        with patch("services.ai_service.acompletion", AsyncMock(return_value=_stream_chunks(chunks))):
            with pytest.raises(ModelTurnProtocolError, match="finish"):
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request,
                    _connection(),
                    request.deadline,
                    _attempt_context(),
                    stream=True,
                    on_event=_events_from(events),
                )

    async def test_stream_malformed_tool_arguments_rejected(self):
        """闭合分片拼出非法 JSON → 协议失败，closed 事件不产出（闭合前不派发）。"""

        request = _chat_request()
        chunks = [
            _tool_delta(0, "call_1", "get_quote", '{"sym'),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=None, refusal=None, tool_calls=None), finish_reason="tool_calls"
                    )
                ],
                usage=None,
            ),
        ]
        events: list[ChatStreamEvent] = []
        with patch("services.ai_service.acompletion", AsyncMock(return_value=_stream_chunks(chunks))):
            with pytest.raises(ModelTurnProtocolError) as excinfo:
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request,
                    _connection(),
                    request.deadline,
                    _attempt_context(),
                    stream=True,
                    on_event=_events_from(events),
                )
        assert excinfo.value.code == "invalid_arguments_json"
        assert all(e.kind != "tool_call_closed" for e in events)

    async def test_stream_buffered_fragment_replayed_when_identity_known(self):
        """M04：身份未齐时的 leading 分片在 id/name 齐备后整段补发一次，
        增量拼接 == 闭合事实（早期参数不丢）。"""

        request = _chat_request()
        chunks = [
            _tool_delta(0, None, None, '{"sym'),
            _tool_delta(0, "call_1", "get_quote", 'bol":"600519"}'),
            _finish_chunk(),
        ]
        events: list[ChatStreamEvent] = []
        with patch("services.ai_service.acompletion", AsyncMock(return_value=_stream_chunks(chunks))):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=True, on_event=_events_from(events)
            )
        deltas = [e for e in events if e.kind == "tool_call_delta"]
        assert [(e.call_id, e.name, e.arguments_fragment) for e in deltas] == [
            ("call_1", "get_quote", '{"symbol":"600519"}')
        ]
        closed = [e for e in events if e.kind == "tool_call_closed"]
        assert len(closed) == 1
        assert closed[0].closed_arguments_json == "".join(e.arguments_fragment or "" for e in deltas)
        assert result.tool_calls == (
            AssistantToolCall(call_id="call_1", name="get_quote", arguments_json='{"symbol":"600519"}'),
        )

    async def test_stream_fragmented_tool_name_accumulates(self):
        """M04：分片名称按 SDK 语义增量拼接（同名 id 重复出现不算漂移）。"""

        request = _chat_request()
        chunks = [
            _tool_delta(0, "call_1", "get_", "{"),
            _tool_delta(0, "call_1", "quote", "}"),
            _finish_chunk(),
        ]
        events: list[ChatStreamEvent] = []
        with patch("services.ai_service.acompletion", AsyncMock(return_value=_stream_chunks(chunks))):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=True, on_event=_events_from(events)
            )
        deltas = [e for e in events if e.kind == "tool_call_delta"]
        assert [e.name for e in deltas] == ["get_", "get_quote"]
        assert result.tool_calls == (AssistantToolCall(call_id="call_1", name="get_quote", arguments_json="{}"),)

    async def test_stream_interleaved_tool_call_indices(self):
        """M04：交错调用按 index 各自累积，closed 按 index 序派发，互不串流。"""

        request = _chat_request()
        chunks = [
            _tool_delta(0, "c0", "alpha", '{"a": 1'),
            _tool_delta(1, "c1", "beta", '{"b": 2}'),
            _tool_delta(0, None, None, "}"),
            _finish_chunk(),
        ]
        events: list[ChatStreamEvent] = []
        with patch("services.ai_service.acompletion", AsyncMock(return_value=_stream_chunks(chunks))):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=True, on_event=_events_from(events)
            )
        assert [e.call_index for e in events if e.kind == "tool_call_delta"] == [0, 1, 0]
        closed = [e for e in events if e.kind == "tool_call_closed"]
        assert [(e.call_index, e.call_id, e.closed_arguments_json) for e in closed] == [
            (0, "c0", '{"a": 1}'),
            (1, "c1", '{"b": 2}'),
        ]
        assert result.tool_calls == (
            AssistantToolCall(call_id="c0", name="alpha", arguments_json='{"a": 1}'),
            AssistantToolCall(call_id="c1", name="beta", arguments_json='{"b": 2}'),
        )

    async def test_stream_late_conflicting_tool_call_id_fails_closed(self):
        """M04：同 index 晚到不同 id = 身份漂移，fail-closed（不猜、不静默改写）。"""

        request = _chat_request()
        chunks = [
            _tool_delta(0, "call_1", "get_quote", "{"),
            _tool_delta(0, "call_2", None, "}"),
            _finish_chunk(),
        ]
        events: list[ChatStreamEvent] = []
        with patch("services.ai_service.acompletion", AsyncMock(return_value=_stream_chunks(chunks))):
            with pytest.raises(ModelTurnProtocolError) as excinfo:
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request,
                    _connection(),
                    request.deadline,
                    _attempt_context(),
                    stream=True,
                    on_event=_events_from(events),
                )
        assert excinfo.value.code == "invalid_field"
        assert excinfo.value.field_path == "$.stream.tool_calls[0].id"
        assert all(e.kind != "tool_call_closed" for e in events)

    async def test_stream_refusal_maps_to_refused(self):
        """流式 refusal 片段累积 + content_filter → finish refused + refusal 文本。"""

        request = _chat_request()
        refusal_chunk = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, refusal="无法协助", tool_calls=None),
                    finish_reason="content_filter",
                )
            ],
            usage=None,
        )
        events: list[ChatStreamEvent] = []
        with patch("services.ai_service.acompletion", AsyncMock(return_value=_stream_chunks([refusal_chunk]))):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=True, on_event=_events_from(events)
            )
        assert result.finish_reason == "refused"
        assert result.refusal == "无法协助"
        assert result.text is None
        result.ensure_valid()

    async def test_stream_pure_refusal_with_stop_maps_to_refused(self):
        """M05：纯拒绝（refusal 文本）以 stop 结束 → finish refused（拒绝优先于
        finish 原值），不得映射 final 被 Executor 记 succeeded。"""

        request = _chat_request()
        refusal_chunk = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, refusal="无法协助", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=None,
        )
        events: list[ChatStreamEvent] = []
        with patch("services.ai_service.acompletion", AsyncMock(return_value=_stream_chunks([refusal_chunk]))):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=True, on_event=_events_from(events)
            )
        assert result.finish_reason == "refused"
        assert result.refusal == "无法协助"
        assert result.text is None
        assert events[-1].kind == "finish"
        assert events[-1].finish_reason == "refused"
        result.ensure_valid()

    async def test_stream_mixed_text_and_refusal_with_stop_maps_to_refused(self):
        """M05：混文本 + refusal 且以 stop 结束 → finish refused（与非流同序），
        已产出文本原样保留，不得记成功、不得凭「输出非法」换候选绕过拒绝。"""

        request = _chat_request()
        chunks = [
            _text_delta("以下是部分回答"),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=None, refusal="无法协助", tool_calls=None),
                        finish_reason="stop",
                    )
                ],
                usage=None,
            ),
        ]
        events: list[ChatStreamEvent] = []
        with patch("services.ai_service.acompletion", AsyncMock(return_value=_stream_chunks(chunks))):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=True, on_event=_events_from(events)
            )
        assert result.finish_reason == "refused"
        assert result.refusal == "无法协助"
        assert result.text == "以下是部分回答"
        assert events[-1].finish_reason == "refused"
        result.ensure_valid()

    async def test_cancelled_error_propagates_during_stream(self):
        """流中取消 → CancelledError 传播（R2），不包装不吞没；审计 cancelled。"""

        request = _chat_request()

        async def _cancelled_gen() -> AsyncIterator[Any]:
            yield _text_delta("开头")
            raise asyncio.CancelledError

        audit = AsyncMock()
        with (
            patch("services.ai_service.acompletion", AsyncMock(return_value=_cancelled_gen())),
            patch("services.ai_service.litellm_client._audit_egress_outcome", audit),
        ):
            with pytest.raises(asyncio.CancelledError) as excinfo:
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request, _connection(), request.deadline, _attempt_context(), stream=True
                )
        assert excinfo.type is asyncio.CancelledError
        assert audit.await_args.kwargs["status"] == "cancelled"


# ---------------------------------------------------------------------------
# R2-06：流式 actual_model 逐块采集（容器无 .model 时的代理流）
# ---------------------------------------------------------------------------
class TestChatStreamActualModel:
    async def test_chunk_model_wins_over_container_model(self):
        """chunk 携带 model 时以 chunk 为准，末个非空值生效（容器 .model 不得覆盖）。"""

        request = _chat_request()
        chunks = [
            _text_delta_with_model("你好", "deepseek-chat"),
            _text_delta_with_model("，再见", "deepseek-reasoner", "stop"),
        ]
        stream = _TrackedStream(chunks)  # 容器 .model = "gpt-4o-mini-2024"
        with patch("services.ai_service.acompletion", AsyncMock(return_value=stream)):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=True
            )
        assert result.actual_model == "deepseek-reasoner"
        assert result.actual_model != stream.model

    async def test_unusable_chunk_model_falls_back_to_container_model(self):
        """chunk 无 model / 空串 / 非字符串一律不采信，回落流容器的 model。"""

        request = _chat_request()
        chunks = [
            _text_delta("好"),  # 无 model 属性
            _text_delta_with_model("", ""),  # 空串不采信
            _text_delta_with_model("", 123),  # 非字符串不采信
            _finish_chunk("stop"),
        ]
        stream = _TrackedStream(chunks)
        with patch("services.ai_service.acompletion", AsyncMock(return_value=stream)):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=True
            )
        assert result.actual_model == "gpt-4o-mini-2024"

    async def test_actual_model_none_when_unobservable(self):
        """chunk 与流容器都无 model → None（不伪造实际模型，R21）。"""

        request = _chat_request()
        chunks = [_text_delta("好"), _finish_chunk("stop")]
        # 异步生成器既无 .model 也无 chunk.model
        with patch("services.ai_service.acompletion", AsyncMock(return_value=_stream_chunks(chunks))):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=True
            )
        assert result.actual_model is None


# ---------------------------------------------------------------------------
# M17：同一绝对 deadline 环绕读取 / 背压 / on_event / 关流
# ---------------------------------------------------------------------------
class TestInvokeChatConnectionStreamDeadline:
    async def test_continuous_small_chunks_bounded_by_same_absolute_budget(self):
        """持续小片：逐片检查同一绝对预算，超时收尾并关闭真实流（恰一次）。"""

        request = _chat_request(deadline=asyncio.get_running_loop().time() + 0.5)
        stream = _TrackedStream([_text_delta("片")] * 200, chunk_delay=0.01)
        events: list[ChatStreamEvent] = []
        audit = AsyncMock()
        with (
            patch("services.ai_service.acompletion", AsyncMock(return_value=stream)),
            patch("services.ai_service.litellm_client._audit_egress_outcome", audit),
        ):
            with pytest.raises(TimeoutError, match="usage left unknown"):
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request,
                    _connection(),
                    request.deadline,
                    _attempt_context(),
                    stream=True,
                    on_event=_events_from(events),
                )
        assert stream.close_calls == 1
        # 费用不伪造（R21）：超时不产出 finish，也不回填任何 usage
        assert all(e.kind != "finish" for e in events)
        assert all(e.usage is None for e in events)
        assert audit.await_args.kwargs["status"] == "failed"
        assert audit.await_args.kwargs["error_category"] == "timeout"

    async def test_slow_on_event_handler_bounded_by_same_absolute_budget(self):
        """慢 on_event：处理等待同受绝对预算约束，超时收尾并关闭真实流。"""

        request = _chat_request(deadline=asyncio.get_running_loop().time() + 0.5)
        stream = _TrackedStream([_text_delta("慢")])
        events: list[ChatStreamEvent] = []

        async def _slow_handler(event: ChatStreamEvent) -> None:
            events.append(event)
            await asyncio.sleep(1.0)

        with patch("services.ai_service.acompletion", AsyncMock(return_value=stream)):
            with pytest.raises(TimeoutError, match="usage left unknown"):
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request,
                    _connection(),
                    request.deadline,
                    _attempt_context(),
                    stream=True,
                    on_event=_slow_handler,
                )
        assert stream.close_calls == 1
        assert [e.kind for e in events] == ["text"]

    async def test_full_channel_backpressure_bounded_by_same_absolute_budget(self):
        """通道满：on_event await 永不返回也不得无限挂起，超时收尾并关流。"""

        request = _chat_request(deadline=asyncio.get_running_loop().time() + 0.5)
        stream = _TrackedStream([_text_delta("满")])
        events: list[ChatStreamEvent] = []
        never_set = asyncio.Event()

        async def _blocked_handler(event: ChatStreamEvent) -> None:
            events.append(event)
            await never_set.wait()  # 有界通道满：生产侧 put 阻塞

        with patch("services.ai_service.acompletion", AsyncMock(return_value=stream)):
            with pytest.raises(TimeoutError, match="usage left unknown"):
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request,
                    _connection(),
                    request.deadline,
                    _attempt_context(),
                    stream=True,
                    on_event=_blocked_handler,
                )
        assert stream.close_calls == 1
        assert [e.kind for e in events] == ["text"]

    async def test_normal_stream_closes_once_and_keeps_usage(self):
        """正常路径不改变：完整流返回成功响应，真实流仍收尾关闭恰一次。"""

        request = _chat_request()
        chunks = [
            _text_delta("好"),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=None, refusal=None, tool_calls=None), finish_reason="stop"
                    )
                ],
                usage=None,
            ),
        ]
        stream = _TrackedStream(chunks)
        with patch("services.ai_service.acompletion", AsyncMock(return_value=stream)):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=True
            )
        assert result.finish_reason == "final"
        assert result.text == "好"
        assert stream.close_calls == 1


# ---------------------------------------------------------------------------
# 门控与预算（SEC-01 / deadline / F06 租约）
# ---------------------------------------------------------------------------
class TestInvokeChatConnectionGates:
    async def test_missing_permit_fails_closed(self):
        """D6-01：未绑定本次许可 → AIPolicyNotAcknowledgedError，零出站。

        与 invoke_single_connection 同源 fail-closed：不得回退到旧链进程级全局确认。
        """

        request = _chat_request()
        acompletion = AsyncMock(return_value=_nonstream_response())
        with (
            patch(
                "services.ai_service.litellm_client.verify_egress_ack_permit",
                wraps=verify_egress_ack_permit,
            ),
            patch("utils.egress_ack.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("services.ai_service.acompletion", acompletion),
        ):
            from core.errors import AIPolicyNotAcknowledgedError

            with pytest.raises(AIPolicyNotAcknowledgedError, match="missing or invalid permit") as excinfo:
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request, _connection(), request.deadline, _attempt_context(), stream=False
                )
        assert excinfo.value.info.code == "ai_policy_not_acknowledged"
        assert excinfo.value.message.key == "ai_external_acknowledgment_prompt"
        assert acompletion.await_count == 0

    async def test_valid_permit_dispatches_without_legacy_global_ack(self):
        """D6-01 回归：本次许可有效 + provider 已确认即出站，不再依赖旧链全局确认。

        纯统一模型管理用户从未写过旧链全局确认项（``is_egress_acknowledged()`` 恒 False）
        时，聊天回合不得被误拒。
        """

        request = _chat_request()
        connection = _connection()
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with (
            patch(
                "services.ai_service.litellm_client.verify_egress_ack_permit",
                wraps=verify_egress_ack_permit,
            ),
            patch("services.ai_service.litellm_client.is_egress_acknowledged", return_value=False),
            patch("utils.egress_ack.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("services.ai_service.acompletion", acompletion),
        ):
            result = await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, connection, request.deadline, _permit_context(connection), stream=False
            )
        assert result.finish_reason == "final"
        assert acompletion.await_count == 1

    async def test_permit_provider_not_acknowledged_denied(self):
        """本次许可绑定 provider 未确认 → 拒绝零出站（撤销即时生效）。"""

        request = _chat_request()
        connection = _connection()
        acompletion = AsyncMock(return_value=_nonstream_response())
        with (
            patch(
                "services.ai_service.litellm_client.verify_egress_ack_permit",
                wraps=verify_egress_ack_permit,
            ),
            patch("utils.egress_ack.ConfigHandler.is_ai_external_acknowledged", return_value=False),
            patch("services.ai_service.acompletion", acompletion),
        ):
            from core.errors import AIPolicyNotAcknowledgedError

            with pytest.raises(AIPolicyNotAcknowledgedError, match="not acknowledged"):
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request, connection, request.deadline, _permit_context(connection), stream=False
                )
        assert acompletion.await_count == 0

    async def test_permit_bound_to_other_target_rejected(self):
        """许可目标与本次连接不一致 → 拒绝（换目标不可复用）。"""

        request = _chat_request()
        permit_context = _permit_context(_connection())
        other_target = _connection(api_base="https://api.other.com/v1")
        acompletion = AsyncMock(return_value=_nonstream_response())
        with (
            patch(
                "services.ai_service.litellm_client.verify_egress_ack_permit",
                wraps=verify_egress_ack_permit,
            ),
            patch("utils.egress_ack.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("services.ai_service.acompletion", acompletion),
        ):
            from core.errors import AIPolicyNotAcknowledgedError

            with pytest.raises(AIPolicyNotAcknowledgedError, match="egress target mismatch"):
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request, other_target, request.deadline, permit_context, stream=False
                )
        assert acompletion.await_count == 0

    async def test_deadline_exhausted_before_dispatch(self):
        """dispatch 前 deadline 耗尽 → TimeoutError，零出站。"""

        loop = asyncio.get_running_loop()
        request = _chat_request(deadline=loop.time() - 1.0)
        acompletion = AsyncMock(return_value=_nonstream_response())
        with patch("services.ai_service.acompletion", acompletion):
            with pytest.raises(TimeoutError) as excinfo:
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request, _connection(), request.deadline, _attempt_context(), stream=False
                )
        assert "before chat turn dispatch" in str(excinfo.value)
        assert acompletion.await_count == 0

    async def test_credential_lease_mismatch_rejects_before_resolution(self):
        """F06：版本化凭据 ref 与租约不同源 → ValueError，零出站零凭据读取。"""

        request = _chat_request()
        conn = _connection(credential_ref="keyring:model-connection-6", credential_version="7")
        resolver = MagicMock()
        acompletion = AsyncMock(return_value=_nonstream_response())
        with (
            patch("services.ai_service.litellm_client.resolve_credential", resolver),
            patch("services.ai_service.acompletion", acompletion),
        ):
            with pytest.raises(ValueError, match="lease|ref"):
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request, conn, request.deadline, _attempt_context(), stream=False
                )
        assert resolver.call_count == 0
        assert acompletion.await_count == 0

    async def test_non_chat_adapter_kind_rejected(self):
        """adapter_kind 非 litellm_chat → ValueError（协议只接聊天连接）。"""

        request = _chat_request()
        with pytest.raises(ValueError, match="litellm_chat"):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(adapter_kind="gguf_sentiment"), request.deadline, _attempt_context(), stream=False
            )


# ---------------------------------------------------------------------------
# ChatInferenceAdapter 协议（云实现委托）
# ---------------------------------------------------------------------------
class TestChatInferenceAdapter:
    async def test_cloud_adapter_delegates_to_invoke_chat_connection(self):
        """云适配器 invoke_chat 委托单连接入口，参数原样透传，返回值直通。"""

        request = _chat_request()
        conn = _connection()
        deadline = request.deadline
        ctx = _attempt_context()
        on_event = _events_from([])
        client = LiteLLMClient(MagicMock())
        expected = ChatTurnResponse(
            text="ok",
            finish_reason="final",
            actual_model="m",
            usage_observed=False,
            usage=None,
            transport_state="ok",
        )
        adapter = LiteLLMChatAdapter(client)
        with patch.object(
            LiteLLMClient,
            "invoke_chat_connection",
            new=AsyncMock(return_value=expected),
        ) as delegated:
            result = await adapter.invoke_chat(request, conn, deadline, ctx, on_event=on_event)
        assert result is expected
        delegated.assert_awaited_once_with(
            request, conn, deadline, ctx, stream=True, response_format=None, on_event=on_event
        )


class TestAnthropicEffortProbeObservability:
    """R2-09：私有 API 探测失败必须可观测（去重告警），且不改变返回值语义。"""

    @pytest.fixture(autouse=True)
    def _reset_probe_warnings(self):
        """告警去重状态为模块级，逐用例清零，避免跨用例污染（R7）。"""

        _reset_anthropic_effort_probe_warnings()
        yield
        _reset_anthropic_effort_probe_warnings()

    def test_import_failure_warns_once_and_returns_false(self, caplog):
        """私有模块路径失效：降级为 False，且同一失败只告警一次。"""

        with (
            patch.dict(sys.modules, {"litellm.llms.anthropic.chat.transformation": None}),
            caplog.at_level(logging.WARNING, logger="services.ai_service.litellm_client"),
        ):
            first = _anthropic_effort_param_supported("claude-opus-4-6", "anthropic")
            second = _anthropic_effort_param_supported("claude-sonnet-4-6", "anthropic")

        assert first is False
        assert second is False
        records = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(records) == 1
        message = records[0].getMessage()
        assert "stage=import" in message
        # sys.modules 置 None 时导入器抛出 ModuleNotFoundError（ImportError 子类）。
        assert "ModuleNotFoundError" in message
        # 首次失败带出的模型名便于定位（非敏感），不打印异常正文。
        assert "claude-opus-4-6" in message

    def test_call_failure_warns_once_and_does_not_echo_exception_text(self, caplog):
        """私有方法调用抛错：降级为 False，只告警一次，且不回显异常正文（R9）。"""

        from litellm.llms.anthropic.chat.transformation import AnthropicConfig

        with (
            patch.object(
                AnthropicConfig,
                "_model_supports_effort_param",
                side_effect=RuntimeError("boom-api-key-123"),
            ),
            caplog.at_level(logging.WARNING, logger="services.ai_service.litellm_client"),
        ):
            first = _anthropic_effort_param_supported("claude-opus-4-6", "anthropic")
            second = _anthropic_effort_param_supported("claude-haiku-4-6", "anthropic")

        assert first is False
        assert second is False
        records = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(records) == 1
        message = records[0].getMessage()
        assert "stage=call" in message
        assert "RuntimeError" in message
        assert "boom-api-key-123" not in message

    def test_capability_answer_without_failure_stays_silent(self, caplog):
        """探测成功时保持静默：Haiku 4.6 的「不支持」是正常结论，不得误报告警。"""

        with caplog.at_level(logging.WARNING, logger="services.ai_service.litellm_client"):
            assert _anthropic_effort_param_supported("claude-opus-4-6", "anthropic") is True
            assert _anthropic_effort_param_supported("claude-haiku-4-6", "anthropic") is False

        assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []


class TestPromptCachingBlocksP11:
    """P1-1：聊天链多轮/工具缓存断点与 prompt_cache_key 收敛。"""

    async def test_multi_turn_and_tools_add_cache_blocks(self):
        request = _chat_request(cache_policy={"enabled": True}, tools=(_tool_spec(),))
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with (
            patch("services.ai_service.acompletion", acompletion),
            patch("services.ai_service.litellm_client._check_prompt_caching_support", return_value=True),
        ):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                _connection(provider="anthropic", model="claude-sonnet-4-5", api_base="https://api.anthropic.com"),
                request.deadline,
                _attempt_context(),
                stream=False,
            )

        points = acompletion.await_args.kwargs["cache_control_injection_points"]
        # F-09：末条 system（默认 messages 的 system 位于索引 0）+ 多轮历史 + 工具定义。
        assert points == [
            {"location": "message", "index": 0},
            {"location": "message", "index": -1},
            {"location": "tool_config"},
        ]
        assert len(points) <= 4

    async def test_no_cacheable_prefix_skips_injection_param(self):
        """F-09：单条 user、无 system/工具 → 不下发空的 cache_control_injection_points。"""

        request = _chat_request(
            (ChatMessage(role="user", content_parts=(TextContentPart(text="查询贵州茅台"),)),),
            cache_policy={"enabled": True},
        )
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with (
            patch("services.ai_service.acompletion", acompletion),
            patch("services.ai_service.litellm_client._check_prompt_caching_support", return_value=True),
        ):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request,
                _connection(provider="anthropic", model="claude-sonnet-4-5", api_base="https://api.anthropic.com"),
                request.deadline,
                _attempt_context(),
                stream=False,
            )

        assert "cache_control_injection_points" not in acompletion.await_args.kwargs

    async def test_openai_official_injects_prompt_cache_key(self):
        request = _chat_request(instructions=("你是选股助手",))
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, _connection(), request.deadline, _attempt_context(), stream=False
            )

        key = acompletion.await_args.kwargs["prompt_cache_key"]
        # F-03：键只由静态前缀派生，不得再把逐轮变化的 model_call_id 固化成前缀。
        assert key.startswith("qtrading:agent_chat:")
        # N6：键长固定，不随会话/消息体增长。
        assert len(key) <= 64

    async def test_prompt_cache_key_stable_across_turns(self):
        """F-03：同会话同 instructions+tools、不同 model_call_id、messages 逐轮增长 → 键相等。"""

        instructions = ("你是选股助手，只回答行情问题。",)
        tools = (_tool_spec(),)
        keys: list[str] = []
        for turn, model_call_id in ((1, "mc-turn-1"), (2, "mc-turn-2")):
            request = _chat_request(
                _turn_messages(turn),
                model_call_id=model_call_id,
                instructions=instructions,
                tools=tools,
            )
            acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
            with patch("services.ai_service.acompletion", acompletion):
                await LiteLLMClient(MagicMock()).invoke_chat_connection(
                    request, _connection(), request.deadline, _attempt_context(), stream=False
                )
            keys.append(acompletion.await_args.kwargs["prompt_cache_key"])

        assert keys[0] == keys[1]
        assert keys[0].startswith("qtrading:agent_chat:")
        # R9：键不得含会话/调用身份明文。
        assert "sess-1" not in keys[0]
        assert "mc-turn-1" not in keys[0]
        assert "mc-turn-2" not in keys[0]

    def test_prompt_cache_key_ignores_repeated_system_content(self):
        """F-03：会话级 system 提示随历史重复出现时，键必须保持不变。"""

        base = [
            {"role": "system", "content": "你是选股助手"},
            {"role": "user", "content": "查询贵州茅台"},
        ]
        repeated = [base[0], dict(base[0]), base[1]]

        assert _prompt_cache_key_for("agent_chat", base) == _prompt_cache_key_for("agent_chat", repeated)

    def test_prompt_cache_key_ignores_dynamic_instruction_parts(self):
        """ERR-05：静态指令参与键，逐轮变化的动态部分（如剩余预算）不参与。"""

        base = [{"role": "system", "content": "静态系统提示\n剩余预算：100 次"}]
        changed = [{"role": "system", "content": "静态系统提示\n剩余预算：97 次"}]

        first = _prompt_cache_key_for("agent_chat", base, static_instructions=("静态系统提示",))
        second = _prompt_cache_key_for("agent_chat", changed, static_instructions=("静态系统提示",))
        other = _prompt_cache_key_for("agent_chat", changed, static_instructions=("另一条静态提示",))

        assert first == second
        assert first != other
        assert len(first) <= 64

    async def test_non_official_provider_never_gets_prompt_cache_key(self):
        request = _chat_request()
        acompletion = AsyncMock(return_value=_nonstream_response(finish_reason="stop"))
        conn = _connection(provider="deepseek", model="deepseek-chat", api_base="https://api.deepseek.com")
        with patch("services.ai_service.acompletion", acompletion):
            await LiteLLMClient(MagicMock()).invoke_chat_connection(
                request, conn, request.deadline, _attempt_context(), stream=False
            )

        assert "prompt_cache_key" not in acompletion.await_args.kwargs
        assert acompletion.await_args.kwargs["drop_params"] is False


class TestBuildCacheInjectionPointsF09:
    """F-09：末条 system 单槽 + 多轮历史断点阈值。"""

    def test_three_system_messages_keep_history_breakpoint(self):
        """≥3 条 system 消息只占 1 个消息槽，历史断点不再被挤掉。"""

        messages = [
            {"role": "system", "content": "s1"},
            {"role": "system", "content": "s2"},
            {"role": "system", "content": "s3"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
        ]
        points = _build_cache_injection_points(messages, None)
        assert points == [
            {"location": "message", "index": 2},
            {"location": "message", "index": -1},
        ]
        assert sum(1 for point in points if point.get("role") == "system") == 0

    def test_single_system_message_uses_one_slot(self):
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        assert _build_cache_injection_points(messages, None) == [{"location": "message", "index": 0}]

    def test_short_conversation_skips_history_breakpoint(self):
        """非 system 消息不足 3 条 → 不追加 index=-1（首轮白付 cache write 溢价）。"""

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u"},
            {"role": "assistant", "content": "a"},
        ]
        points = _build_cache_injection_points(messages, None)
        assert points == [{"location": "message", "index": 0}]

    def test_no_system_message_is_safe(self):
        messages = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
        ]
        tools = [{"type": "function", "function": {"name": "f"}}]
        points = _build_cache_injection_points(messages, tools)
        assert points == [
            {"location": "message", "index": -1},
            {"location": "tool_config"},
        ]
        for point in points:
            index = point.get("index")
            assert index is None or -len(messages) <= index < len(messages)

    def test_empty_messages_with_tools_keeps_only_tool_config(self):
        tools = [{"type": "function", "function": {"name": "f"}}]
        assert _build_cache_injection_points([], tools) == [{"location": "tool_config"}]

    def test_trailing_system_message_not_duplicated_by_history_breakpoint(self):
        """末条消息即已标记 system 时不再追加 -1（同一目标重复断点无收益）。"""

        messages = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "system", "content": "s"},
        ]
        assert _build_cache_injection_points(messages, None) == [{"location": "message", "index": 3}]

    def test_empty_trailing_system_falls_back_to_previous_system(self):
        """空文本 system 会被 Anthropic 转译丢弃，断点须回退到上一条非空 system。"""

        messages = [
            {"role": "system", "content": "s1"},
            {"role": "system", "content": ""},
            {"role": "user", "content": "u1"},
        ]
        assert _build_cache_injection_points(messages, None) == [{"location": "message", "index": 0}]

    def test_all_system_empty_skips_system_point(self):
        messages = [{"role": "system", "content": ""}, {"role": "user", "content": "u1"}]
        assert _build_cache_injection_points(messages, None) == []
