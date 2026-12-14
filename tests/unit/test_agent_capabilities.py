"""能力装配与原生窗口门（S3）。

验证本仓库装配冻结的语义，不重复测试 harness 内部实现：

- Planning 经 deps 取 store，缺 deps 字段即拒绝（不造隐式全局 store）；
- 摘要压缩必须继承运行自己的绑定模型（显式模型/模型 id 一律拒绝）、参数冻结；
- ``ResearchAdmissionGuard`` 只做禁用来源零外发与窗口已知校验（不再筛工具、
  不再因超窗阻断）；
- ``ContextWindowGate``：超窗且可切分时只请求压缩并正常返回；单条超窗、
  压缩后仍超窗（最终载荷）即 ``POLICY_DENIED``（零外发）；
- ``OverflowCompactionBridge``：无切点返回 ``None``，``keep_tokens`` 必须为正。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import (
    BinaryContent,
    ImageUrl,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextContent,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RequestUsage

from core.agent_types import AgentErrorCode, AgentServiceError, Mode
from core.prompt_base import (
    RESEARCH_SUMMARY_INCREMENTAL_INSTRUCTION,
    RESEARCH_SUMMARY_INSTRUCTIONS_DEFAULT,
    RESEARCH_SUMMARY_PROMPT_DEFAULT,
)
from services.agent_service.capabilities import (
    ContextWindowGate,
    OverflowCompactionBridge,
    ResearchAdmissionGuard,
    ResearchBoundaryPolicy,
    SummaryRequestWindowGuard,
    build_planning_capability,
    build_summarizing_compaction,
    resolve_plan_store,
)

pytestmark = pytest.mark.unit


def _policy(**overrides: Any) -> ResearchBoundaryPolicy:
    base: dict[str, Any] = {
        "mode": Mode.EXECUTE,
        "allowed_tool_names": frozenset(),
        "active_source_keys": frozenset(),
        "disabled_source_keys": frozenset(),
        "context_window_tokens": 8_192,
        "estimated_input_tokens": None,
        "candidate_context_windows": (),
        "output_reserve_tokens": 256,
        "tokenizer_model": None,
    }
    base.update(overrides)
    return ResearchBoundaryPolicy(**base)


def _guard(policy: ResearchBoundaryPolicy) -> ResearchAdmissionGuard:
    async def _resolve(_ctx: Any) -> ResearchBoundaryPolicy:
        return policy

    return ResearchAdmissionGuard(policy_provider=_resolve)


def _messages(count: int, *, text: str = "hello") -> list[Any]:
    return [ModelRequest(parts=[UserPromptPart(content=text)]) for _ in range(count)]


def _context(messages: list[Any]) -> ModelRequestContext:
    return ModelRequestContext(
        model=TestModel(),
        messages=messages,
        model_settings=None,
        model_request_parameters=ModelRequestParameters(function_tools=[], output_tools=[]),
    )


def _ctx_with_compaction(recorded: list[str]) -> Any:
    return SimpleNamespace(request_compaction=lambda *, reason: recorded.append(reason))


# ---------------------------------------------------------------------------
# Planning / 摘要装配
# ---------------------------------------------------------------------------


def test_planning_requires_store_in_deps() -> None:
    with pytest.raises(ValueError, match="plan_store"):
        resolve_plan_store(cast(Any, SimpleNamespace(deps=None)))


def test_planning_resolves_store_from_deps() -> None:
    store = object()
    assert resolve_plan_store(cast(Any, SimpleNamespace(deps=SimpleNamespace(plan_store=store)))) is store


def test_build_planning_capability_uses_store_resolver() -> None:
    from pydantic_ai_harness.planning import Planning

    capability = build_planning_capability()

    assert isinstance(capability, Planning)
    assert capability.enable_subtasks is True


def test_summarizing_compaction_rejects_explicit_model() -> None:
    with pytest.raises(ValueError, match="model must be None"):
        build_summarizing_compaction(model=TestModel(), max_tokens=100, keep_messages=1)


def test_summarizing_compaction_freezes_parameters() -> None:
    capability = build_summarizing_compaction(max_tokens=100, keep_messages=2)

    assert capability.model is None
    assert capability.retries == 0
    assert capability.receipts is True
    assert capability.tool_return_max_chars is None
    assert capability.incremental is True
    # 2.81.0：触发条件已上交（CompactionThreshold / compact=），策略不再持有
    # max_tokens / preserve_first_user_message；max_tokens 仅用于推导摘要输出上限。
    assert not hasattr(capability, "max_tokens")
    assert not hasattr(capability, "preserve_first_user_message")
    # 摘要输出上限：max_tokens // 4（100 → 25），并注入投研增量合并指令。
    assert capability.max_summary_tokens == 25
    assert capability.incremental_instruction == RESEARCH_SUMMARY_INCREMENTAL_INSTRUCTION


def test_summarizing_compaction_caps_summary_tokens_at_4096() -> None:
    capability = build_summarizing_compaction(max_tokens=1_000_000, keep_messages=2)

    assert capability.max_summary_tokens == 4096


def test_summarizing_compaction_rejects_invalid_summary_budget() -> None:
    with pytest.raises(ValueError, match="max_summary_tokens"):
        build_summarizing_compaction(max_tokens=100, keep_messages=2, max_summary_tokens=0)


def test_summarizing_compaction_uses_project_summary_assets() -> None:
    """S3：摘要 prompt/instructions 来自项目资产，而非 harness 默认英文模板。"""

    capability = build_summarizing_compaction(max_tokens=100, keep_messages=2)

    assert capability.summary_prompt == RESEARCH_SUMMARY_PROMPT_DEFAULT
    assert capability.instructions == RESEARCH_SUMMARY_INSTRUCTIONS_DEFAULT


def test_summarizing_compaction_rejects_invalid_prompt() -> None:
    with pytest.raises(ValueError, match="summary_prompt"):
        build_summarizing_compaction(max_tokens=100, keep_messages=2, summary_prompt="no placeholder")


def test_summarizing_compaction_attaches_summary_window_guard() -> None:
    capability = build_summarizing_compaction(
        max_tokens=100, keep_messages=2, summary_window_tokens=1_000, summary_output_reserve_tokens=64
    )
    guards = [item for item in capability.summarization_capabilities if isinstance(item, SummaryRequestWindowGuard)]

    assert len(guards) == 1
    assert guards[0].window_tokens == 1_000
    assert guards[0].output_reserve_tokens == 64


@pytest.mark.asyncio
async def test_summary_window_guard_allows_within_window(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.agent_service.capabilities as capabilities

    monkeypatch.setattr(capabilities, "_estimate_request_input_tokens", lambda *a, **k: (900, True))
    guard = SummaryRequestWindowGuard(window_tokens=1_000, output_reserve_tokens=100)
    context = _context(_messages(1))

    assert await guard.prepare_model_request(cast(Any, None), context) is context


@pytest.mark.asyncio
async def test_summary_window_guard_denies_over_window(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.agent_service.capabilities as capabilities

    monkeypatch.setattr(capabilities, "_estimate_request_input_tokens", lambda *a, **k: (901, True))
    guard = SummaryRequestWindowGuard(window_tokens=1_000, output_reserve_tokens=100)

    # 以 harness 的「摘要失败」信号中止（不发出超窗请求），让 tier/桥接器按失败回退。
    with pytest.raises(UnexpectedModelBehavior, match="exceeds its model window"):
        await guard.prepare_model_request(cast(Any, None), _context(_messages(1)))


@pytest.mark.asyncio
async def test_summary_window_guard_denies_unestimable(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.agent_service.capabilities as capabilities

    monkeypatch.setattr(capabilities, "_estimate_request_input_tokens", lambda *a, **k: (None, False))
    guard = SummaryRequestWindowGuard(window_tokens=1_000)

    with pytest.raises(UnexpectedModelBehavior, match="unestimable"):
        await guard.prepare_model_request(cast(Any, None), _context(_messages(1)))


@pytest.fixture
def fixed_tokens(monkeypatch: pytest.MonkeyPatch) -> Any:
    """固定 token 估算（单元测试 mock 了 litellm，真实计数恒为 1，不能代表体积）。"""

    import services.agent_service.capabilities as capabilities

    def _set(value: int) -> None:
        monkeypatch.setattr(capabilities, "_estimate_request_input_tokens", lambda *a, **k: (value, True))
        monkeypatch.setattr(capabilities, "_estimate_messages_tokens", lambda *a, **k: (value, True))
        monkeypatch.setattr(capabilities, "_estimate_payload_input_tokens", lambda *a, **k: (value, True))

    return _set


# ---------------------------------------------------------------------------
# ResearchAdmissionGuard（准入只阻断，不筛工具/不判超窗）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guard_blocks_source_disabled() -> None:
    key = ("board", "2024")
    guard = _guard(_policy(active_source_keys=frozenset({key}), disabled_source_keys=frozenset({key})))

    with pytest.raises(AgentServiceError) as excinfo:
        await guard.before_model_request(cast(Any, None), _context(_messages(1)))

    assert excinfo.value.code is AgentErrorCode.POLICY_DENIED


@pytest.mark.asyncio
async def test_guard_blocks_unknown_context_window() -> None:
    guard = _guard(_policy(context_window_tokens=None))

    with pytest.raises(AgentServiceError) as excinfo:
        await guard.before_model_request(cast(Any, None), _context(_messages(1)))

    assert excinfo.value.code is AgentErrorCode.POLICY_DENIED


@pytest.mark.asyncio
async def test_guard_defers_binary_input_to_file_understanding_and_gate() -> None:
    """二进制不能在准入钩子提前拒绝：FileUnderstanding 在更内层展开后才可计窗。"""

    guard = _guard(_policy())
    message = ModelRequest(parts=[UserPromptPart(content=[BinaryContent(data=b"\x89PNG", media_type="image/png")])])
    ctx = _context([message])

    assert await guard.before_model_request(cast(Any, None), ctx) is ctx


@pytest.mark.asyncio
async def test_guard_passes_through_and_does_not_block_oversize() -> None:
    """超窗由窗口门请求压缩；准入不得提前阻断（否则压缩永远救不回，[D7-02]）。"""

    guard = _guard(_policy(context_window_tokens=1, output_reserve_tokens=0))
    ctx = _context(_messages(2, text="a very long message " * 50))

    returned = await guard.before_model_request(cast(Any, None), ctx)

    assert returned is ctx


# ---------------------------------------------------------------------------
# ContextWindowGate（请求压缩 + 最终载荷终审）
# ---------------------------------------------------------------------------


def test_final_payload_counts_tools_and_instructions(monkeypatch: pytest.MonkeyPatch) -> None:
    """终审不得只算 messages：工具描述本身接近窗口时也必须拒绝。"""

    monkeypatch.setattr(
        "services.ai_service.token_budget.count_tokens_with_basis",
        lambda text, model: (len(text), True),
    )
    tool = SimpleNamespace(name="huge", description="x" * 200, parameters_json_schema={})
    parameters = ModelRequestParameters(function_tools=[tool], output_tools=[])
    gate = ContextWindowGate(window_tokens=100, output_reserve_tokens=1)

    with pytest.raises(AgentServiceError) as excinfo:
        gate.enforce_final_payload(_messages(1), parameters)

    assert excinfo.value.code is AgentErrorCode.POLICY_DENIED


def test_orphan_tool_parts_are_detected() -> None:
    from services.agent_service.capabilities import _has_orphan_tool_parts

    paired = ModelRequest(
        parts=[
            ToolCallPart(tool_name="read", args={}, tool_call_id="c1"),
            ToolReturnPart(tool_name="read", content="ok", tool_call_id="c1"),
        ]
    )
    orphan_return = ModelRequest(parts=[ToolReturnPart(tool_name="read", content="ok", tool_call_id="c2")])
    orphan_call = ModelRequest(parts=[ToolCallPart(tool_name="read", args={}, tool_call_id="c3")])

    assert not _has_orphan_tool_parts([paired])
    assert _has_orphan_tool_parts([orphan_return])
    assert _has_orphan_tool_parts([orphan_call])


def test_gate_ordering_is_wrapped_by_file_understanding() -> None:
    gate = ContextWindowGate(window_tokens=100, output_reserve_tokens=10)
    ordering = gate.get_ordering()
    # requires 只校验存在、不排序；wrapped_by 才表达「FileUnderstanding 在外层先执行」。
    assert [ref.__name__ for ref in ordering.wrapped_by] == ["FileUnderstanding"]


def test_gate_rejects_non_positive_window() -> None:
    with pytest.raises(ValueError, match="window_tokens"):
        ContextWindowGate(window_tokens=0, output_reserve_tokens=10)


@pytest.mark.asyncio
async def test_gate_under_window_passes_through() -> None:
    gate = ContextWindowGate(window_tokens=10_000_000, output_reserve_tokens=10)
    ctx = _context(_messages(2))

    assert await gate.prepare_model_request(cast(Any, None), ctx) is ctx


@pytest.mark.asyncio
async def test_gate_over_window_requests_compaction_and_returns(fixed_tokens: Any) -> None:
    fixed_tokens(999)
    gate = ContextWindowGate(window_tokens=10, output_reserve_tokens=0)
    recorded: list[str] = []
    ctx = _context(_messages(2))

    returned = await gate.prepare_model_request(_ctx_with_compaction(recorded), ctx)

    assert returned is ctx
    assert recorded == ["threshold"]


@pytest.mark.asyncio
async def test_gate_single_message_over_window_denies(fixed_tokens: Any) -> None:
    fixed_tokens(999)
    gate = ContextWindowGate(window_tokens=10, output_reserve_tokens=0)
    recorded: list[str] = []

    with pytest.raises(AgentServiceError) as excinfo:
        await gate.prepare_model_request(_ctx_with_compaction(recorded), _context(_messages(1)))

    assert excinfo.value.code is AgentErrorCode.POLICY_DENIED
    assert recorded == []


def test_gate_final_payload_over_window_denies(fixed_tokens: Any) -> None:
    fixed_tokens(999)
    gate = ContextWindowGate(window_tokens=10, output_reserve_tokens=0)

    with pytest.raises(AgentServiceError) as excinfo:
        gate.enforce_final_payload(_messages(1), ModelRequestParameters())

    assert excinfo.value.code is AgentErrorCode.POLICY_DENIED


@pytest.mark.asyncio
async def test_gate_wrapper_model_denies_before_dispatch(fixed_tokens: Any) -> None:
    fixed_tokens(999)
    gate = ContextWindowGate(window_tokens=10, output_reserve_tokens=0)
    wrapper = gate.get_wrapper_model(TestModel())

    with pytest.raises(AgentServiceError) as excinfo:
        await wrapper.request(_messages(1), None, ModelRequestParameters())

    assert excinfo.value.code is AgentErrorCode.POLICY_DENIED


@pytest.mark.asyncio
async def test_gate_wrapper_model_does_not_reprepare_messages(fixed_tokens: Any) -> None:
    """终审与框架同口径：``_prepare_attempt`` 已预处理，包装模型不得重复 ``prepare_messages``。"""

    class _CountingTestModel(TestModel):
        def __init__(self) -> None:
            super().__init__()
            self.prepare_calls = 0

        def prepare_messages(self, messages: list[Any], parameters: Any) -> list[Any]:
            self.prepare_calls += 1
            return super().prepare_messages(messages, parameters)

    fixed_tokens(1)
    gate = ContextWindowGate(window_tokens=10_000_000, output_reserve_tokens=0)
    model = _CountingTestModel()
    wrapper = gate.get_wrapper_model(model)

    await wrapper.request(_messages(1), None, ModelRequestParameters())

    assert model.prepare_calls == 0


@pytest.mark.asyncio
async def test_gate_wrapper_model_request_delegates_payload_unchanged(fixed_tokens: Any) -> None:
    """``request`` 只做终审：通过后把同一份 messages/settings/parameters 原样委托被包装模型。"""

    class _RecordingModel(TestModel):
        def __init__(self) -> None:
            super().__init__()
            self.request_calls: list[tuple[Any, Any, Any]] = []

        async def request(
            self,
            messages: list[Any],
            model_settings: Any,
            model_request_parameters: Any,
        ) -> Any:
            self.request_calls.append((messages, model_settings, model_request_parameters))
            return await super().request(messages, model_settings, model_request_parameters)

    fixed_tokens(1)
    gate = ContextWindowGate(window_tokens=10_000_000, output_reserve_tokens=0)
    model = _RecordingModel()
    wrapper = gate.get_wrapper_model(model)
    messages = _messages(1)
    parameters = ModelRequestParameters()

    response = await wrapper.request(messages, None, parameters)

    assert response.parts
    assert len(model.request_calls) == 1
    assert model.request_calls[0][0] is messages
    assert model.request_calls[0][1] is None
    assert model.request_calls[0][2] is parameters


@pytest.mark.asyncio
async def test_gate_wrapper_model_stream_forwards_run_context(fixed_tokens: Any) -> None:
    """``request_stream`` 必须透传 ``run_context``（2.80 仅流式入口有该可选参数）。"""

    class _RecordingStreamModel(TestModel):
        def __init__(self) -> None:
            super().__init__()
            self.run_contexts: list[Any] = []

        @asynccontextmanager
        async def request_stream(
            self,
            messages: list[Any],
            model_settings: Any,
            model_request_parameters: Any,
            run_context: Any = None,
        ) -> AsyncIterator[Any]:
            self.run_contexts.append(run_context)
            async with super().request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as stream:
                yield stream

    fixed_tokens(1)
    gate = ContextWindowGate(window_tokens=10_000_000, output_reserve_tokens=0)
    model = _RecordingStreamModel()
    wrapper = gate.get_wrapper_model(model)
    sentinel = cast(Any, object())

    async with wrapper.request_stream(_messages(1), None, ModelRequestParameters(), sentinel) as stream:
        received = stream

    assert model.run_contexts == [sentinel]
    assert isinstance(received, StreamedResponse)


def test_gate_final_payload_accepts_text_url() -> None:
    gate = ContextWindowGate(window_tokens=10_000_000, output_reserve_tokens=0)
    message = ModelRequest(parts=[UserPromptPart(content=[ImageUrl(url="https://example.com/x.png")])])

    # ImageUrl 是文本 URL，不含二进制：可估即放行（不把文本 URL 当图片拒发）。
    gate.enforce_final_payload([message], ModelRequestParameters())


def _png_bytes(width: int, height: int) -> bytes:
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (width, height)).save(buffer, format="PNG")
    return buffer.getvalue()


def _png_binary(width: int, height: int) -> BinaryContent:
    return BinaryContent(data=_png_bytes(width, height), media_type="image/png")


def test_vision_image_is_estimated_by_tiles_when_declared(monkeypatch: Any) -> None:
    from services.agent_service.capabilities import _estimate_payload_input_tokens

    monkeypatch.setattr(
        "services.ai_service.token_budget.count_tokens_with_basis",
        lambda text, model: (0, True),
    )
    message = ModelRequest(parts=[UserPromptPart(content=[_png_binary(512, 1024)])])

    total, verified = _estimate_payload_input_tokens(
        [message],
        ModelRequestParameters(function_tools=[], output_tools=[]),
        supports_image_input=True,
    )

    # 512x1024 → 1x2 分块 → 2*170+85；图片估窗不冒充已核验。
    assert total == 425
    assert verified is False


def test_vision_image_base64_is_not_counted_as_text(monkeypatch: Any) -> None:
    """回归：UserPromptPart.content 内的图片载荷必须被替换，base64 不得计入文本 token。"""

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    from PIL import Image

    noise = Image.frombytes("RGB", (64, 64), __import__("os").urandom(64 * 64 * 3))
    buffer = __import__("io").BytesIO()
    noise.save(buffer, format="PNG")
    monkeypatch.setattr(
        "services.ai_service.token_budget.count_tokens_with_basis",
        lambda text, model: (len(text), True),
    )
    message = ModelRequest(
        parts=[UserPromptPart(content=[BinaryContent(data=buffer.getvalue(), media_type="image/png")])]
    )

    total, _verified = _estimate_payload_input_tokens(
        [message],
        ModelRequestParameters(function_tools=[], output_tools=[]),
        supports_image_input=True,
    )

    # 图像 1 分块 + 极小的空分片序列化开销；若 base64 未剔除会达到上万 token。
    assert isinstance(total, int) and total < 255 + 3000


def test_gate_rejects_image_when_vision_not_declared() -> None:
    gate = ContextWindowGate(window_tokens=10_000_000, output_reserve_tokens=0)
    message = ModelRequest(parts=[BinaryContent(data=_png_bytes(1, 1), media_type="image/png")])

    with pytest.raises(AgentServiceError) as excinfo:
        gate.enforce_final_payload([message], ModelRequestParameters(function_tools=[], output_tools=[]))

    assert excinfo.value.code is AgentErrorCode.POLICY_DENIED


@pytest.mark.parametrize(
    "content",
    [
        BinaryContent(data=b"RIFF0000WEBP", media_type="image/webp"),
        BinaryContent(data=b"not really a png", media_type="image/png"),
    ],
)
def test_gate_rejects_unsupported_or_undecodable_image(content: BinaryContent) -> None:
    gate = ContextWindowGate(window_tokens=10_000_000, output_reserve_tokens=0, supports_image_input=True)
    message = ModelRequest(parts=[content])

    with pytest.raises(AgentServiceError) as excinfo:
        gate.enforce_final_payload([message], ModelRequestParameters(function_tools=[], output_tools=[]))

    assert excinfo.value.code is AgentErrorCode.POLICY_DENIED


# ---------------------------------------------------------------------------
# 二进制收集 / 图像估窗 / 脱敏的边界分支
# ---------------------------------------------------------------------------


def _jpeg_binary(width: int, height: int) -> BinaryContent:
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (width, height)).save(buffer, format="JPEG")
    return BinaryContent(data=buffer.getvalue(), media_type="image/jpeg")


def _deeply_nested(value: Any, depth: int = 10) -> Any:
    for _ in range(depth):
        value = [value]
    return value


def test_estimate_image_tokens_jpeg_uses_tiles() -> None:
    from services.agent_service.capabilities import _estimate_image_tokens

    # 1024x512 → 2x1 分块 → 2*170+85。
    assert _estimate_image_tokens(_jpeg_binary(1024, 512)) == 2 * 170 + 85


def test_estimate_image_tokens_rejects_unsupported_or_corrupt() -> None:
    from services.agent_service.capabilities import _estimate_image_tokens

    assert _estimate_image_tokens(BinaryContent(data=b"RIFF", media_type="image/webp")) is None
    assert _estimate_image_tokens(BinaryContent(data=b"broken", media_type="image/png")) is None


def test_collect_binary_contents_walks_nested_structures() -> None:
    from services.agent_service.capabilities import _collect_binary_contents

    image = _png_binary(8, 8)
    messages = [
        ModelRequest(parts=[UserPromptPart(content=[image])]),
        ModelRequest(parts=[ToolReturnPart(tool_name="load", content=[image], tool_call_id="call-1")]),
    ]

    found, overflow = _collect_binary_contents(messages)

    assert len(found) == 2
    assert overflow is False


def test_collect_binary_contents_flags_excessive_nesting() -> None:
    from services.agent_service.capabilities import _collect_binary_contents

    message = ModelRequest(
        parts=[ToolReturnPart(tool_name="load", content=_deeply_nested(_png_binary(1, 1)), tool_call_id="call-1")]
    )

    found, overflow = _collect_binary_contents([message])

    assert found == []
    assert overflow is True


def test_redact_binary_parts_rejects_excessive_nesting() -> None:
    from services.agent_service.capabilities import _redact_binary_parts

    with pytest.raises(ValueError, match="nested too deeply"):
        _redact_binary_parts(_deeply_nested(TextContent(content="leaf")))


def test_redact_binary_parts_replaces_image_with_empty_text() -> None:
    from services.agent_service.capabilities import _redact_binary_parts

    image = _png_binary(2, 2)
    original = UserPromptPart(content=[image])

    redacted = _redact_binary_parts(original)

    redacted_parts = cast(Any, redacted).content
    assert isinstance(redacted_parts[0], TextContent)
    assert redacted_parts[0].content == ""
    assert isinstance(cast(Any, original).content[0], BinaryContent), "原消息不得被就地修改"


def test_payload_estimation_flags_binary_overflow() -> None:
    from services.agent_service.capabilities import _estimate_payload_input_tokens

    message = ModelRequest(
        parts=[ToolReturnPart(tool_name="load", content=_deeply_nested(_png_binary(1, 1)), tool_call_id="call-1")]
    )

    total, verified = _estimate_payload_input_tokens(
        [message],
        ModelRequestParameters(function_tools=[], output_tools=[]),
        supports_image_input=True,
    )

    assert (total, verified) == (None, False)


def test_payload_estimation_fails_closed_when_redaction_fails(monkeypatch: Any) -> None:
    import services.agent_service.capabilities as capabilities

    monkeypatch.setattr(
        capabilities,
        "_redact_binary_parts",
        lambda *_a, **_k: (_ for _ in ()).throw(ValueError("boom")),
    )
    message = ModelRequest(parts=[UserPromptPart(content=[_png_binary(2, 2)])])

    total, verified = capabilities._estimate_payload_input_tokens(
        [message],
        ModelRequestParameters(function_tools=[], output_tools=[]),
        supports_image_input=True,
    )

    assert (total, verified) == (None, False)


def test_payload_estimation_counts_output_object_schema(monkeypatch: Any) -> None:
    from pydantic_ai.output import OutputObjectDefinition

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    monkeypatch.setattr(
        "services.ai_service.token_budget.count_tokens_with_basis",
        lambda text, model: (len(text), True),
    )
    parameters = ModelRequestParameters(
        function_tools=[],
        output_tools=[],
        output_object=OutputObjectDefinition(
            json_schema={"type": "object", "properties": {"answer": {"type": "string"}}}
        ),
    )

    total, verified = _estimate_payload_input_tokens([ModelRequest(parts=[UserPromptPart(content="hi")])], parameters)

    assert isinstance(total, int) and total > 0
    assert verified is True


def test_contains_binary_content_detects_nested_binary() -> None:
    from services.agent_service.capabilities import _contains_binary_content

    image = _png_binary(1, 1)
    assert _contains_binary_content([ModelRequest(parts=[UserPromptPart(content=[image])])]) is True
    assert _contains_binary_content([ModelRequest(parts=[UserPromptPart(content="text")])]) is False
    assert (
        _contains_binary_content(
            [ModelRequest(parts=[ToolReturnPart(tool_name="t", content=[image], tool_call_id="c")])]
        )
        is True
    )


def test_contains_binary_content_treats_excessive_nesting_as_binary() -> None:
    from services.agent_service.capabilities import _contains_binary_content

    message = ModelRequest(parts=[ToolReturnPart(tool_name="t", content=_deeply_nested("text"), tool_call_id="c")])

    assert _contains_binary_content([message]) is True


def test_payload_estimation_fails_closed_when_serialization_fails(monkeypatch: Any) -> None:
    from pydantic_ai.messages import ModelMessagesTypeAdapter

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    monkeypatch.setattr(
        ModelMessagesTypeAdapter,
        "dump_json",
        lambda *_a, **_k: (_ for _ in ()).throw(TypeError("boom")),
    )

    total, verified = _estimate_payload_input_tokens(
        [ModelRequest(parts=[UserPromptPart(content="hi")])],
        ModelRequestParameters(function_tools=[], output_tools=[]),
    )

    assert (total, verified) == (None, False)


def test_summarizing_compaction_forwards_image_support_to_guard() -> None:
    capability = build_summarizing_compaction(
        max_tokens=100,
        keep_messages=2,
        summary_window_tokens=1_000,
        summary_output_reserve_tokens=0,
        supports_image_input=True,
    )
    guards = [item for item in capability.summarization_capabilities if isinstance(item, SummaryRequestWindowGuard)]

    assert len(guards) == 1
    assert guards[0].supports_image_input is True


def test_summarizing_compaction_rejects_non_bool_image_support() -> None:
    with pytest.raises(ValueError, match="supports_image_input"):
        build_summarizing_compaction(max_tokens=100, keep_messages=2, supports_image_input=cast(Any, "yes"))


# ---------------------------------------------------------------------------
# OverflowCompactionBridge
# ---------------------------------------------------------------------------


def test_bridge_rejects_non_positive_keep_tokens() -> None:
    with pytest.raises(ValueError, match="keep_tokens"):
        OverflowCompactionBridge(keep_tokens=0)


@pytest.mark.asyncio
async def test_bridge_without_cut_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """单条请求消息无可切分历史：摘要策略返回 ``None`` 时桥不伪造压缩。"""

    import services.agent_service.capabilities as capabilities

    bridge = OverflowCompactionBridge(keep_tokens=4)
    request = SimpleNamespace(messages=_messages(1, text="hi"))

    async def _no_cut(*_args: Any, **_kwargs: Any) -> Any:
        return None

    monkeypatch.setattr(capabilities.SummarizingCompaction, "compact_history", _no_cut)

    assert await bridge.compact_history(cast(Any, SimpleNamespace(model=TestModel())), cast(Any, request)) is None


@pytest.mark.asyncio
async def test_bridge_compacts_with_native_summary_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """有切点且摘要成功：产出原生 ``CompactionResult``（带摘要部件与稳定 handler）。"""

    import services.agent_service.capabilities as capabilities
    from pydantic_ai.capabilities import CompactionResult
    from pydantic_ai.messages import CompactionPart
    from pydantic_ai.tools import RunContext
    from pydantic_ai.usage import RunUsage, UsageLimits

    bridge = OverflowCompactionBridge(keep_tokens=4, keep_messages=1)
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), usage_limits=UsageLimits())
    request = SimpleNamespace(messages=_messages(10, text="history"))
    part = CompactionPart(content="历史摘要")
    compacted = [*_messages(2, text="history"), ModelRequest(parts=[part])]

    async def _summarized(*_args: Any, **_kwargs: Any) -> Any:
        return CompactionResult(messages=compacted, part=part, handler="summarizing")

    monkeypatch.setattr(capabilities.SummarizingCompaction, "compact_history", _summarized)

    result = await bridge.compact_history(cast(Any, ctx), cast(Any, request))

    assert isinstance(result, CompactionResult)
    assert result.handler == "overflow_summarizing"
    assert any(isinstance(part, CompactionPart) for message in result.messages for part in message.parts)


@pytest.mark.asyncio
async def test_bridge_returns_none_when_summary_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """摘要请求被守窗拒绝：放弃本次压缩（历史原样，不抛给调用方）。"""

    import services.agent_service.capabilities as capabilities

    bridge = OverflowCompactionBridge(keep_tokens=4, keep_messages=1, summary_window_tokens=1)
    ctx = SimpleNamespace(model=TestModel())
    request = SimpleNamespace(messages=_messages(10, text="history"))

    async def _refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise UnexpectedModelBehavior("summary too large")

    monkeypatch.setattr(capabilities.SummarizingCompaction, "compact_history", _refuse)

    assert await bridge.compact_history(cast(Any, ctx), cast(Any, request)) is None


@pytest.mark.asyncio
async def test_bridge_returns_none_when_usage_limit_exceeded(monkeypatch: pytest.MonkeyPatch) -> None:
    """ERR-07：预算已尽（``UsageLimitExceeded``）不炸毁整叶，放弃本次压缩。"""

    import services.agent_service.capabilities as capabilities

    bridge = OverflowCompactionBridge(keep_tokens=4, keep_messages=1)
    ctx = SimpleNamespace(model=TestModel())
    request = SimpleNamespace(messages=_messages(10, text="history"))

    async def _exhausted(*_args: Any, **_kwargs: Any) -> Any:
        raise UsageLimitExceeded("request limit reached")

    monkeypatch.setattr(capabilities.SummarizingCompaction, "compact_history", _exhausted)

    assert await bridge.compact_history(cast(Any, ctx), cast(Any, request)) is None


# ---------------------------------------------------------------------------
# R2-04：窗口估算按真实出站载荷（最小 OpenAI chat 投影）计数
# ---------------------------------------------------------------------------


def _quote_tool(name: str = "get_quote") -> Any:
    from pydantic_ai.tools import ToolDefinition

    return ToolDefinition(
        name=name,
        description="get quote",
        parameters_json_schema={"type": "object", "properties": {"code": {"type": "string"}}},
    )


def _tool_round_history() -> list[Any]:
    """一轮工具调用历史（响应带框架元数据与 Thinking：均不得计入输入 token）。"""

    return [
        ModelRequest(parts=[SystemPromptPart(content="You are a research analyst.")]),
        ModelRequest(parts=[UserPromptPart(content="分析 000001.SZ")]),
        ModelResponse(
            parts=[
                ThinkingPart(content="internal reasoning that is never sent"),
                TextPart(content="Let me query the quote tool."),
                ToolCallPart(tool_name="get_quote", args={"code": "000001.SZ"}, tool_call_id="call-1"),
            ],
            usage=RequestUsage(input_tokens=1200, output_tokens=80),
            model_name="gpt-4o-2024-08-06",
            provider_name="openai",
            provider_response_id="resp-1",
            finish_reason="tool_call",
        ),
        ModelRequest(parts=[ToolReturnPart(tool_name="get_quote", content={"close": 11.2}, tool_call_id="call-1")]),
    ]


def _capture_counter(monkeypatch: pytest.MonkeyPatch, *, count: int | None) -> dict[str, Any]:
    """把 ``count_messages_tokens`` 替换为记录入参的替身。"""

    captured: dict[str, Any] = {"calls": 0}

    def _fake(messages: Any, model: Any, tools: Any = None) -> int | None:
        captured["calls"] += 1
        captured["messages"] = messages
        captured["model"] = model
        captured["tools"] = tools
        return count

    monkeypatch.setattr("services.ai_service.token_budget.count_messages_tokens", _fake)
    monkeypatch.setattr("services.ai_service.token_budget._model_has_verified_encoder", lambda _model: True)
    return captured


def _params(*, output_object: Any = None, output_tools: list[Any] | None = None) -> ModelRequestParameters:
    from pydantic_ai.messages import InstructionPart

    return ModelRequestParameters(
        function_tools=[_quote_tool()],
        output_tools=output_tools or [],
        output_object=output_object,
        instruction_parts=[InstructionPart(content="Static role: research analyst.")],
    )


def test_payload_projection_excludes_framework_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2-04：投影只保留 role/content/tool_calls/tool_call_id，框架元数据与 Thinking 不进入计数。"""

    import json

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    captured = _capture_counter(monkeypatch, count=42)

    total, verified = _estimate_payload_input_tokens(_tool_round_history(), _params(), tokenizer_model="openai/gpt-4o")

    assert (total, verified) == (42, True)
    serialized = json.dumps(captured["messages"], ensure_ascii=False)
    for forbidden in (
        "part_kind",
        "timestamp",
        "usage",
        "model_name",
        "provider_name",
        "provider_response_id",
        "finish_reason",
        "internal reasoning that is never sent",
    ):
        assert forbidden not in serialized
    # 指令进 system，历史 SystemPromptPart 与 instruction_parts 合并为首条 system 消息。
    assert captured["messages"][0]["role"] == "system"
    assert "You are a research analyst." in captured["messages"][0]["content"]
    assert "Static role: research analyst." in captured["messages"][0]["content"]
    assistant = next(message for message in captured["messages"] if message["role"] == "assistant")
    assert assistant["content"] == "Let me query the quote tool."
    assert assistant["tool_calls"][0]["id"] == "call-1"
    assert assistant["tool_calls"][0]["function"]["name"] == "get_quote"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"code": "000001.SZ"}
    tool_message = next(message for message in captured["messages"] if message["role"] == "tool")
    assert tool_message["tool_call_id"] == "call-1"
    assert json.loads(tool_message["content"]) == {"close": 11.2}


def test_payload_exact_count_keeps_encoder_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    """精确计数只在编码器确有证据时标已核；未知编码器不得伪造 verified（R21）。"""

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    _capture_counter(monkeypatch, count=100)
    monkeypatch.setattr("services.ai_service.token_budget._model_has_verified_encoder", lambda _model: False)

    total, verified = _estimate_payload_input_tokens(
        [ModelRequest(parts=[UserPromptPart(content="hi")])], _params(), tokenizer_model="custom/mystery-xyz"
    )

    assert (total, verified) == (100, False)


def test_payload_falls_back_to_serialized_estimate_when_counter_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """计数不可用（None）时回退全文序列化估算：门控保持可判，且不伪造已核。"""

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    captured = _capture_counter(monkeypatch, count=None)
    monkeypatch.setattr(
        "services.ai_service.token_budget.count_tokens_with_basis", lambda text, model: (len(text), False)
    )

    total, verified = _estimate_payload_input_tokens(_tool_round_history(), _params(), tokenizer_model="openai/gpt-4o")

    assert captured["calls"] == 1
    assert total is not None and total > 0
    assert verified is False


def test_payload_zero_count_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """计数为 0 不可作为「窗口无占用」放行（R21），回退全文估算。"""

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    _capture_counter(monkeypatch, count=0)
    monkeypatch.setattr("services.ai_service.token_budget.count_tokens_with_basis", lambda text, model: (7, True))

    total, verified = _estimate_payload_input_tokens(
        [ModelRequest(parts=[UserPromptPart(content="hi")])], _params(), tokenizer_model="openai/gpt-4o"
    )

    assert total is not None and total > 0
    assert verified is True


def test_payload_exact_count_with_image_stays_unverified(monkeypatch: pytest.MonkeyPatch) -> None:
    """二进制载荷：图片按分块估窗叠加到精确计数，verified 仍为 False（图片未核）。"""

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    _capture_counter(monkeypatch, count=100)
    message = ModelRequest(parts=[UserPromptPart(content=[_png_binary(512, 1024)])])

    total, verified = _estimate_payload_input_tokens(
        [message],
        ModelRequestParameters(function_tools=[], output_tools=[]),
        tokenizer_model="openai/gpt-4o",
        supports_image_input=True,
    )

    assert total == 100 + 425
    assert verified is False


def test_payload_projection_includes_function_and_output_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """工具定义按 OpenAI function 形态计入（function_tools 与 output_tools 双路径）。"""

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    captured = _capture_counter(monkeypatch, count=51)
    params = _params(output_tools=[_quote_tool("submit_report")])

    total, _verified = _estimate_payload_input_tokens(
        [ModelRequest(parts=[UserPromptPart(content="hi")])], params, tokenizer_model="openai/gpt-4o"
    )

    assert total == 51
    tools = captured["tools"]
    assert [tool["function"]["name"] for tool in tools] == ["get_quote", "submit_report"]
    assert tools[0]["type"] == "function"
    assert tools[0]["function"]["parameters"]["type"] == "object"


def test_payload_projection_falls_back_for_unsupported_part(monkeypatch: pytest.MonkeyPatch) -> None:
    """存在无法忠实投影的分型时不得精确计数（漏投影即低估，会放行超窗请求）。"""

    from pydantic_ai.messages import NativeToolCallPart

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    captured = _capture_counter(monkeypatch, count=10)
    monkeypatch.setattr(
        "services.ai_service.token_budget.count_tokens_with_basis", lambda text, model: (len(text), True)
    )
    history = [
        ModelResponse(
            parts=[NativeToolCallPart(tool_name="web_search", args={}, tool_call_id="call-1")],
            usage=RequestUsage(),
        )
    ]

    total, verified = _estimate_payload_input_tokens(history, _params(), tokenizer_model="openai/gpt-4o")

    assert captured["calls"] == 0
    assert total is not None and total > 0
    assert verified is True


def test_payload_projection_uses_history_instructions_without_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    """无 instruction_parts 时回退历史记录的 instructions（与出站桥回退口径一致）。"""

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    captured = _capture_counter(monkeypatch, count=12)
    history = [ModelRequest(parts=[UserPromptPart(content="hi")], instructions="recorded system role")]

    _estimate_payload_input_tokens(
        history, ModelRequestParameters(function_tools=[], output_tools=[]), tokenizer_model="openai/gpt-4o"
    )

    assert captured["messages"][0] == {"role": "system", "content": "recorded system role"}


def test_payload_projection_counts_output_object_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """output_object schema 仍单独计数并叠加（不因精确计数而丢失）。"""

    from pydantic_ai.output import OutputObjectDefinition

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    _capture_counter(monkeypatch, count=100)
    monkeypatch.setattr(
        "services.ai_service.token_budget.count_tokens_with_basis", lambda text, model: (len(text), True)
    )
    params = _params(
        output_object=OutputObjectDefinition(
            json_schema={"type": "object", "properties": {"answer": {"type": "string"}}}
        )
    )

    total, verified = _estimate_payload_input_tokens(
        [ModelRequest(parts=[UserPromptPart(content="hi")])], params, tokenizer_model="openai/gpt-4o"
    )

    assert total is not None and total > 100
    assert verified is True


def test_payload_projection_renders_local_compaction_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """本地摘要部件按出站桥口径渲染为用户文本（含框架来源标签，不漏该段内容）。"""

    from pydantic_ai.messages import CompactionPart

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    captured = _capture_counter(monkeypatch, count=30)
    history = [
        ModelRequest(parts=[CompactionPart(content="earlier turns were summarized")]),
        ModelRequest(parts=[UserPromptPart(content="continue")]),
    ]

    _estimate_payload_input_tokens(history, _params(), tokenizer_model="openai/gpt-4o")

    user_texts = [message["content"] for message in captured["messages"] if message["role"] == "user"]
    assert any("earlier turns were summarized" in text for text in user_texts)


def test_payload_projection_falls_back_for_unsupported_user_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """``UserPromptPart`` 内未知内容分型（如 ImageUrl）不得被当作纯文本计数。"""

    from services.agent_service.capabilities import _estimate_payload_input_tokens

    captured = _capture_counter(monkeypatch, count=10)
    monkeypatch.setattr(
        "services.ai_service.token_budget.count_tokens_with_basis", lambda text, model: (len(text), True)
    )
    history = [ModelRequest(parts=[UserPromptPart(content=[ImageUrl(url="https://example.com/a.png")])])]

    total, verified = _estimate_payload_input_tokens(history, _params(), tokenizer_model="openai/gpt-4o")

    assert captured["calls"] == 0
    assert total is not None and total > 0
    assert verified is True
