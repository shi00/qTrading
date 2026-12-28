"""主回合原生 Agent 端口：模式装配、澄清投影与 fail-closed（S1）。

覆盖 ``run_governed_turn`` 的可观测契约：原生 ``Agent`` 由模型工厂与注入的
``invoke_agent`` 端口承担；讨论/计划零研究动作；``AskUser(answerer=None)`` 的
``DeferredToolRequests`` 投影为既有澄清提案；计划必须由原生 ``Planning`` 落版。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic_ai import Conversation, DeferredToolRequests
from pydantic_ai.messages import ToolCallPart

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    ClarificationAnswerFact,
    LeafQuestionSpec,
    Mode,
    SourceKind,
    SourceVersionRef,
)
from services.agent_service.main_turn import (
    ClarificationProposal,
    LoopIdentity,
    LoopRunState,
    MainTurnRequest,
)
from services.agent_service.main_turn_model import (
    _filter_read_tools,
    build_governed_turn_factory,
    run_governed_turn,
)
from services.agent_service.stream_events import SessionStreamEvent, SessionStreamHub

_IDENTITY = LoopIdentity(
    user_scope="u1",
    session_id="s1",
    execution_id="execution-1",
    round_id="round-1",
    node_id="root",
    input_revision=1,
    actual_input_digest="a" * 64,
    actual_model_ref="model-ref",
)


def _request(mode: Mode = Mode.DISCUSS, **overrides: Any) -> MainTurnRequest:
    return MainTurnRequest(identity=_IDENTITY, mode=mode, prompt_text="研究问题", **overrides)


class _Route:
    executor = object()
    total_timeout_seconds = 60.0
    snapshot = SimpleNamespace(
        routes=(
            {
                "scenario_id": "agent_research",
                "candidates": ({"connection_id": "conn-1"},),
            },
        ),
        connections=(
            {
                "connection_id": "conn-1",
                "context_window": 8192,
                "thinking": {"effort": "low"},
            },
        ),
    )


_MISSING = object()


class _RouteResolver:
    def __init__(self, route: Any = _MISSING) -> None:
        self.route = _Route() if route is _MISSING else route
        self.calls: list[str | None] = []

    async def __call__(self, *, preferred_connection_id: str | None = None) -> Any:
        self.calls.append(preferred_connection_id)
        return self.route


class _ModelFactory:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return object()


class _Invoker:
    def __init__(self, output: Any) -> None:
        self.output = output
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, model: Any, **kwargs: Any) -> Any:
        self.calls.append({"model": model, **kwargs})
        return self.output


class _PlanStore:
    def __init__(self, revision: int = 0, items: tuple[object, ...] | None = None) -> None:
        self.revision = revision
        self._items = items if items is not None else ((object(),) if revision >= 1 else ())

    async def get_items(self) -> tuple[object, ...]:
        return self._items

    async def set_items(self, items: tuple[object, ...]) -> None:
        self._items = tuple(items)
        self.revision = max(self.revision, 1)


def _question_output() -> DeferredToolRequests:
    call = ToolCallPart(
        tool_name="ask_user_question",
        args={
            "questions": [
                {
                    "header": "口径",
                    "question": "关注行业还是个股？",
                    "options": [{"label": "行业"}, {"label": "个股"}],
                }
            ]
        },
        tool_call_id="q1",
    )
    return DeferredToolRequests(calls=[call], _kinds={"q1": "question"})


@pytest.mark.asyncio
async def test_discuss_turn_returns_native_agent_answer() -> None:
    resolver = _RouteResolver()
    factory = _ModelFactory()
    invoker = _Invoker("直接回答")

    result = await run_governed_turn(
        _request(),
        resolve_route=resolver,
        build_model=factory,
        invoke_agent=invoker,
    )

    assert result.state is LoopRunState.ANSWERED
    assert result.text == "直接回答"
    assert resolver.calls == [None]
    # 讨论模式不注入计划存储；读工具按请求透传（无即为空）。
    assert invoker.calls[0]["plan_store"] is None


@pytest.mark.asyncio
async def test_preferred_connection_narrows_route() -> None:
    resolver = _RouteResolver()
    await run_governed_turn(
        _request(preferred_connection_id="conn-2"),
        resolve_route=resolver,
        build_model=_ModelFactory(),
        invoke_agent=_Invoker("回答"),
    )

    assert resolver.calls == ["conn-2"]


@pytest.mark.asyncio
async def test_ask_user_deferred_projects_to_clarification_proposal() -> None:
    result = await run_governed_turn(
        _request(),
        resolve_route=_RouteResolver(),
        build_model=_ModelFactory(),
        invoke_agent=_Invoker(_question_output()),
    )

    assert result.state is LoopRunState.CLARIFIED
    assert result.clarification == ClarificationProposal(
        text="口径: 关注行业还是个股？",
        options=("行业", "个股"),
        questions=(LeafQuestionSpec(header="口径", question="关注行业还是个股？", options=("行业", "个股")),),
    )


@pytest.mark.asyncio
async def test_multiple_questions_are_all_projected() -> None:
    call = ToolCallPart(
        tool_name="ask_user_question",
        args={
            "questions": [
                {
                    "header": "口径",
                    "question": "行业还是个股？",
                    "options": [{"label": "行业"}, {"label": "个股"}],
                },
                {
                    "header": "周期",
                    "question": "日线还是周线？",
                    "options": [{"label": "日线"}, {"label": "周线"}],
                },
            ]
        },
        tool_call_id="q2",
    )
    result = await run_governed_turn(
        _request(),
        resolve_route=_RouteResolver(),
        build_model=_ModelFactory(),
        invoke_agent=_Invoker(DeferredToolRequests(calls=[call], _kinds={"q2": "question"})),
    )

    assert result.clarification is not None
    assert result.clarification.text == "口径: 行业还是个股？\n周期: 日线还是周线？"
    assert result.clarification.options == ()
    assert result.clarification.questions == (
        LeafQuestionSpec(header="口径", question="行业还是个股？", options=("行业", "个股")),
        LeafQuestionSpec(header="周期", question="日线还是周线？", options=("日线", "周线")),
    )


@pytest.mark.asyncio
async def test_three_multi_select_questions_keep_every_option() -> None:
    call = ToolCallPart(
        tool_name="ask_user_question",
        args={
            "questions": [
                {
                    "header": "口径",
                    "question": "行业还是个股？",
                    "options": [{"label": "行业"}, {"label": "个股"}],
                },
                {
                    "header": "周期",
                    "question": "选哪些周期？",
                    "options": [{"label": "日线"}, {"label": "周线"}, {"label": "月线"}],
                    "multi_select": True,
                },
                {
                    "header": "范围",
                    "question": "包含哪些板块？",
                    "options": [{"label": "主板"}, {"label": "创业板"}],
                    "multi_select": True,
                },
            ]
        },
        tool_call_id="q3",
    )
    result = await run_governed_turn(
        _request(),
        resolve_route=_RouteResolver(),
        build_model=_ModelFactory(),
        invoke_agent=_Invoker(DeferredToolRequests(calls=[call], _kinds={"q3": "question"})),
    )

    assert result.clarification is not None
    assert result.clarification.options == ()
    assert [question.header for question in result.clarification.questions] == ["口径", "周期", "范围"]
    assert result.clarification.questions[1].options == ("日线", "周线", "月线")
    assert result.clarification.questions[1].multi_select is True
    assert result.clarification.questions[2].options == ("主板", "创业板")
    assert result.clarification.questions[2].multi_select is True


def test_read_tool_whitelist_is_enforced() -> None:
    tools = [SimpleNamespace(name="read_file"), SimpleNamespace(name="delete_file")]

    assert [tool.name for tool in _filter_read_tools(_request(read_tool_names=frozenset({"read_file"})), tools)] == [
        "read_file"
    ]
    assert _filter_read_tools(_request(), tools) == ()


@pytest.mark.asyncio
async def test_empty_answer_is_rejected() -> None:
    with pytest.raises(AgentServiceError) as excinfo:
        await run_governed_turn(
            _request(),
            resolve_route=_RouteResolver(),
            build_model=_ModelFactory(),
            invoke_agent=_Invoker("   "),
        )

    assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN


@pytest.mark.asyncio
async def test_plan_turn_requires_saved_plan_revision() -> None:
    store = _PlanStore(revision=0)
    with pytest.raises(AgentServiceError) as excinfo:
        await run_governed_turn(
            _request(Mode.PLAN),
            plan_store=store,  # type: ignore[arg-type]  # 测试替身只需 revision/get_items
            resolve_route=_RouteResolver(),
            build_model=_ModelFactory(),
            invoke_agent=_Invoker("计划正文"),
        )

    assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN


@pytest.mark.asyncio
async def test_non_empty_revision_with_empty_plan_is_rejected() -> None:
    """revision 已增但计划项为空仍不算确认（R21）。"""

    store = _PlanStore(revision=1, items=())
    with pytest.raises(AgentServiceError) as excinfo:
        await run_governed_turn(
            _request(Mode.PLAN),
            plan_store=store,  # type: ignore[arg-type]  # 测试替身只需 revision/get_items
            resolve_route=_RouteResolver(),
            build_model=_ModelFactory(),
            invoke_agent=_Invoker("计划正文"),
        )

    assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN


@pytest.mark.asyncio
async def test_plan_turn_passes_store_and_returns_planned() -> None:
    store = _PlanStore(revision=1)
    invoker = _Invoker("计划正文")
    result = await run_governed_turn(
        _request(Mode.PLAN),
        plan_store=store,  # type: ignore[arg-type]  # 测试替身只需 revision/get_items
        resolve_route=_RouteResolver(),
        build_model=_ModelFactory(),
        invoke_agent=invoker,
    )

    assert result.state is LoopRunState.PLANNED
    assert invoker.calls[0]["plan_store"] is store


@pytest.mark.asyncio
async def test_plan_turn_without_store_zero_dispatch() -> None:
    invoker = _Invoker("计划正文")
    with pytest.raises(AgentServiceError) as excinfo:
        await run_governed_turn(
            _request(Mode.PLAN),
            resolve_route=_RouteResolver(),
            build_model=_ModelFactory(),
            invoke_agent=invoker,
        )

    assert excinfo.value.code is AgentErrorCode.CONFIG_UNAVAILABLE
    assert invoker.calls == []


@pytest.mark.asyncio
async def test_attached_sources_zero_model_dispatch() -> None:
    invoker = _Invoker("回答")
    ref = SourceVersionRef(
        source_kind=SourceKind.BUSINESS_SNAPSHOT,
        source_id="src-1",
        source_version="1",
        source_digest="a" * 64,
    )
    with pytest.raises(AgentServiceError) as excinfo:
        await run_governed_turn(
            _request(source_refs=(ref,)),
            resolve_route=_RouteResolver(),
            build_model=_ModelFactory(),
            invoke_agent=invoker,
        )

    assert excinfo.value.code is AgentErrorCode.CONFIG_UNAVAILABLE
    assert invoker.calls == []


@pytest.mark.asyncio
async def test_route_unavailable_zero_model_dispatch() -> None:
    invoker = _Invoker("回答")
    with pytest.raises(AgentServiceError) as excinfo:
        await run_governed_turn(
            _request(),
            resolve_route=_RouteResolver(route=None),
            build_model=_ModelFactory(),
            invoke_agent=invoker,
        )

    assert excinfo.value.code is AgentErrorCode.CONFIG_UNAVAILABLE
    assert invoker.calls == []


@pytest.mark.asyncio
async def test_turn_factory_wires_request_plan_store_and_tools() -> None:
    invoker = _Invoker("直接回答")
    factory = build_governed_turn_factory(
        resolve_route=_RouteResolver(),
        build_model=_ModelFactory(),
        invoke_agent=invoker,
    )
    tools: list[Any] = []
    turn = factory(_request(), None, tools)

    result = await turn()

    assert result.state is LoopRunState.ANSWERED
    assert invoker.calls[0]["read_tools"] is tools


@pytest.mark.asyncio
async def test_governed_turn_forwards_on_event_to_invoker() -> None:
    invoker = _Invoker("直接回答")
    seen: list[SessionStreamEvent] = []

    def _sink(event: SessionStreamEvent) -> None:
        seen.append(event)

    await run_governed_turn(
        _request(),
        resolve_route=_RouteResolver(),
        build_model=_ModelFactory(),
        invoke_agent=invoker,
        on_event=_sink,
    )

    assert invoker.calls[0]["on_event"] is _sink


@pytest.mark.asyncio
async def test_turn_factory_publishes_to_stream_hub_with_identity() -> None:
    hub = SessionStreamHub()
    subscription = hub.subscribe("s1")
    invoker = _Invoker("直接回答")
    factory = build_governed_turn_factory(
        resolve_route=_RouteResolver(),
        build_model=_ModelFactory(),
        invoke_agent=invoker,
        stream_hub=hub,
    )

    await factory(_request(), None, None)()

    on_event = invoker.calls[0]["on_event"]
    assert callable(on_event)
    on_event(SessionStreamEvent(kind="text_delta", text_delta="流"))

    event = await asyncio.wait_for(subscription.get(), timeout=0.2)
    assert event is not None
    assert event.text_delta == "流"
    assert event.session_id == "s1"
    assert event.execution_id == "execution-1"
    assert event.node_id == "root"
    assert event.source == "main_turn"


def _capability_names(agent: Any) -> list[str]:
    return [type(capability).__name__ for capability in getattr(agent.root_capability, "capabilities", [])]


def test_build_agent_constructs_native_agent_for_both_modes() -> None:
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel

    from services.agent_service.main_turn_model import _build_agent

    discuss = _build_agent(TestModel(), request=_request(), plan_store=None, read_tools=None)
    assert isinstance(discuss, Agent)
    assert getattr(discuss, "_max_tool_concurrency", None) == 4
    assert "AskUser" in _capability_names(discuss)
    plan = _build_agent(
        TestModel(),
        request=_request(Mode.PLAN),
        plan_store=_PlanStore(revision=1),
        read_tools=None,  # type: ignore[arg-type]
    )
    assert isinstance(plan, Agent)
    assert getattr(plan, "_max_tool_concurrency", None) == 4
    assert {"AskUser", "Planning"} <= set(_capability_names(plan))


def test_unattended_agent_attaches_deny_unanswered() -> None:
    from pydantic_ai.models.test import TestModel

    from services.agent_service.main_turn_model import _build_agent

    attended = _build_agent(TestModel(), request=_request(), plan_store=None, read_tools=None)
    unattended = _build_agent(TestModel(), request=_request(), plan_store=None, read_tools=None, unattended=True)

    assert "DenyUnanswered" not in _capability_names(attended)
    assert "DenyUnanswered" in _capability_names(unattended)


def test_plan_mode_without_tool_support_zero_dispatch() -> None:
    """BRK-02：计划模式依赖函数工具，冻结证据显式不支持时零派发拒绝。"""

    from pydantic_ai.models.test import TestModel

    from services.agent_service.main_turn_model import _build_agent

    with pytest.raises(AgentServiceError) as excinfo:
        _build_agent(
            TestModel(),
            request=_request(Mode.PLAN),
            plan_store=_PlanStore(revision=1),  # type: ignore[arg-type]
            read_tools=None,
            tool_support=False,
        )

    assert excinfo.value.code is AgentErrorCode.CONFIG_UNAVAILABLE


def test_discuss_mode_without_tool_support_is_pure_conversation() -> None:
    """BRK-02：讨论模式降级为纯对话，不挂只读工具 / AskUser / 记忆召回。"""

    from pydantic_ai.models.test import TestModel
    from pydantic_ai_harness.memory import Memory

    from services.agent_service.main_turn_model import _build_agent

    agent = _build_agent(
        TestModel(),
        request=_request(),
        plan_store=None,
        read_tools=None,
        extra_capabilities=(Memory(),),
        tool_support=False,
    )

    names = _capability_names(agent)
    assert "AskUser" not in names
    assert "Memory" not in names
    toolset = getattr(agent, "_function_toolset", None)
    assert toolset is not None
    assert toolset.tools == {}


def test_extra_capabilities_are_appended_to_mode_capabilities() -> None:
    from pydantic_ai.models.test import TestModel
    from pydantic_ai_harness.memory import Memory

    from services.agent_service.main_turn_model import _build_agent

    agent = _build_agent(
        TestModel(),
        request=_request(),
        plan_store=None,
        read_tools=None,
        extra_capabilities=(Memory(),),
    )

    names = _capability_names(agent)
    assert "Memory" in names
    assert "AskUser" in names


async def test_turn_factory_resolves_extra_capabilities_per_request() -> None:
    invoker = _Invoker("直接回答")
    scopes: list[str] = []
    sentinel = object()

    def _extra(request: Any) -> tuple[Any, ...]:
        scopes.append(request.identity.user_scope)
        return (sentinel,)

    factory = build_governed_turn_factory(
        resolve_route=_RouteResolver(),
        build_model=_ModelFactory(),
        invoke_agent=invoker,
        extra_capabilities=_extra,
    )

    await factory(_request(), None, None)()

    assert scopes == ["u1"]
    assert invoker.calls[0]["extra_capabilities"] == (sentinel,)


async def test_turn_factory_omits_empty_extra_capabilities() -> None:
    invoker = _Invoker("直接回答")
    factory = build_governed_turn_factory(
        resolve_route=_RouteResolver(),
        build_model=_ModelFactory(),
        invoke_agent=invoker,
        extra_capabilities=lambda _request: (),
    )

    await factory(_request(), None, None)()

    assert "extra_capabilities" not in invoker.calls[0]


def test_turn_prompt_injects_consumed_clarification_answers() -> None:
    from services.agent_service.main_turn_model import _turn_prompt

    fact = ClarificationAnswerFact(
        decision_id="d1", question_text="口径?", answer_text="行业", consumed_at="2026-11-29T00:00:00Z"
    )
    prompt = _turn_prompt(_request(clarification_answers=(fact,)))

    assert prompt == "研究问题\n\n已澄清信息（以此为准）：\n用户已澄清：口径? → 行业"


def test_turn_prompt_rejects_invalid_mode() -> None:
    from services.agent_service.main_turn_model import _turn_prompt

    with pytest.raises(AgentServiceError, match="invalid turn mode") as excinfo:
        _turn_prompt(
            cast(
                Any,
                SimpleNamespace(mode="not-a-mode", prompt_text="p", clarification_answers=(), identity=_IDENTITY),
            )
        )

    assert excinfo.value.code is AgentErrorCode.INPUT_INVALID


def test_resolve_route_passes_preferred_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.agent_service.leaf_runtime import AGENT_RESEARCH_SCENARIO_ID
    from services.agent_service.main_turn_model import _resolve_route

    calls: list[tuple[str, str | None]] = []

    async def _fake_resolve(scenario_id: str, *, preferred_connection_id: str | None = None) -> Any:
        calls.append((scenario_id, preferred_connection_id))
        return "route"

    import services.ai_service.scenario_dispatch as scenario_dispatch

    monkeypatch.setattr(scenario_dispatch, "resolve_executor", _fake_resolve)

    assert asyncio.run(_resolve_route()) == "route"
    assert asyncio.run(_resolve_route("conn-2")) == "route"
    assert calls == [(AGENT_RESEARCH_SCENARIO_ID, None), (AGENT_RESEARCH_SCENARIO_ID, "conn-2")]


def test_build_agent_plan_without_store_is_rejected() -> None:
    from pydantic_ai.models.test import TestModel

    from services.agent_service.main_turn_model import _build_agent

    with pytest.raises(AgentServiceError, match="plan store not wired") as excinfo:
        _build_agent(TestModel(), request=_request(Mode.PLAN), plan_store=None, read_tools=None)

    assert excinfo.value.code is AgentErrorCode.CONFIG_UNAVAILABLE


def test_build_agent_plan_narrows_write_plan_tool() -> None:
    from pydantic_ai.models.test import TestModel

    from services.agent_service.main_turn_model import _build_agent

    agent = _build_agent(
        TestModel(),
        request=_request(Mode.PLAN, plan_tool_names=frozenset({"write_plan"})),
        plan_store=_PlanStore(revision=1),
        read_tools=None,
    )
    capabilities = getattr(agent.root_capability, "capabilities", [])
    planning = cast(Any, next(capability for capability in capabilities if type(capability).__name__ == "Planning"))

    assert list(planning.tools) == ["write_plan"]


_MAIN_TURN_CAPABILITY_NAMES: frozenset[str] = frozenset(
    {
        "AnnounceCurrentTime",
        "RepairToolArguments",
        "ReportToolErrors",
        "DetectLoops",
        "WrapUpAtLimits",
        "LabelCrossModelHistory",
        "Thinking",
        "ToolGuardrail",
        "OutputGuardrail",
        "FileUnderstanding",
        "CompactionThreshold",
        "ManualInContextCompaction",
        "TieredCompaction",
        "ContextWindowGate",
    }
)


def _main_turn_capabilities() -> tuple[Any, ...]:
    from pydantic_ai.models.test import TestModel

    from services.agent_service.capability_wiring import build_main_turn_capabilities
    from services.agent_service.leaf_runtime import AGENT_RESEARCH_SCENARIO_ID

    return build_main_turn_capabilities(_Route.snapshot, scenario_id=AGENT_RESEARCH_SCENARIO_ID, model=TestModel())


def test_main_turn_capabilities_cover_full_stack() -> None:
    from pydantic_ai.models.test import TestModel

    from services.agent_service.main_turn_model import _build_agent

    agent = _build_agent(
        TestModel(),
        request=_request(Mode.PLAN),
        plan_store=_PlanStore(revision=1),
        read_tools=None,
        base_capabilities=_main_turn_capabilities(),
    )

    names = set(_capability_names(agent))
    assert names >= _MAIN_TURN_CAPABILITY_NAMES
    assert {"Planning", "AskUser"} <= names


@pytest.mark.asyncio
async def test_governed_turn_wires_deadline_to_model_and_invoker() -> None:
    factory = _ModelFactory()
    invoker = _Invoker("回答")

    await run_governed_turn(
        _request(),
        resolve_route=_RouteResolver(),
        build_model=factory,
        invoke_agent=invoker,
    )

    provider = factory.calls[0][1]["default_timeout_provider"]
    assert callable(provider)
    remaining = cast(float, provider())
    assert 0 < remaining <= _Route.total_timeout_seconds
    deadline = invoker.calls[0]["deadline"]
    assert isinstance(deadline, float)
    assert deadline > asyncio.get_running_loop().time()
    assert {
        type(capability).__name__ for capability in invoker.calls[0]["base_capabilities"]
    } >= _MAIN_TURN_CAPABILITY_NAMES
    # ERR-11a：能力栈在模型之后构建，FileUnderstanding 拿到的是同一个已绑定模型。
    from pydantic_ai.capabilities import FileUnderstanding

    understanding = next(
        capability for capability in invoker.calls[0]["base_capabilities"] if isinstance(capability, FileUnderstanding)
    )
    assert understanding.fallback_subagent_model is invoker.calls[0]["model"]


def test_invoke_agent_passes_timeout_to_agent_run(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.agent_service.main_turn_model as main_turn_model

    calls: list[tuple[Any, dict[str, Any] | None, float | None]] = []

    class _Agent:
        async def run(
            self,
            prompt: str,
            *,
            usage_limits: Any,
            message_history: list[Any] | None = None,
            model_settings: dict[str, Any] | None = None,
            timeout: float | None = None,
            deps: Any = None,
            event_stream_handler: Any = None,
            user_id: str | None = None,
        ) -> Any:
            calls.append((usage_limits, model_settings, timeout))
            return SimpleNamespace(output="回答")

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())

    async def _run() -> Any:
        deadline = asyncio.get_running_loop().time() + 30
        return await main_turn_model._invoke_agent(object(), request=_request(), deadline=deadline)

    assert asyncio.run(_run()) == "回答"
    usage_limits, model_settings, timeout = calls[0]
    assert usage_limits.request_limit == 24
    assert usage_limits.tool_calls_limit == 20
    assert model_settings == {"timeout": timeout}
    assert timeout is not None and 0 < timeout <= 30


def test_invoke_agent_carries_cache_setting_without_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """ERR-05：缓存开关在无期限时同样生效（不得只在 `deadline is not None` 块内构造）。"""
    import services.agent_service.main_turn_model as main_turn_model

    captured: list[dict[str, Any] | None] = []

    class _Agent:
        async def run(self, prompt: str, **kwargs: Any) -> Any:
            captured.append(kwargs.get("model_settings"))
            return SimpleNamespace(output="回答")

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())

    assert (
        asyncio.run(main_turn_model._invoke_agent(object(), request=_request(), base_model_settings={"cache": True}))
        == "回答"
    )
    assert captured == [{"cache": True}]


def test_invoke_agent_without_cache_setting_omits_model_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """未注入基础设置且无期限 ⇒ 不传 model_settings（不为缺少事实伪造空配置）。"""
    import services.agent_service.main_turn_model as main_turn_model

    captured: list[dict[str, Any] | None] = []

    class _Agent:
        async def run(self, prompt: str, **kwargs: Any) -> Any:
            captured.append(kwargs.get("model_settings"))
            return SimpleNamespace(output="回答")

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())

    asyncio.run(main_turn_model._invoke_agent(object(), request=_request()))
    assert captured == [None]


def test_invoke_agent_rejects_plan_truncated_by_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """K-U02/R21：主回合计划被期限收尾截断时不得当作完整 PLANNED 返回。"""

    import services.agent_service.main_turn_model as main_turn_model

    class _Agent:
        async def run(self, prompt: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(output="半截计划", new_messages=lambda: [object()])

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())
    monkeypatch.setattr(main_turn_model, "wrapped_up_by", lambda _messages: "timeout")

    async def _run() -> Any:
        deadline = asyncio.get_running_loop().time() + 30
        return await main_turn_model._invoke_agent(object(), request=_request(Mode.PLAN), deadline=deadline)

    with pytest.raises(AgentServiceError) as excinfo:
        asyncio.run(_run())

    assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN
    assert "timeout" in str(excinfo.value)


def test_invoke_agent_keeps_plan_on_budget_wrap_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """K-U02：轮次/费用收尾是「先给最终答复」，计划完整性由计划确认校验，不误杀。"""

    import services.agent_service.main_turn_model as main_turn_model

    class _Agent:
        async def run(self, prompt: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(output="完整计划", new_messages=lambda: [object()])

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())
    monkeypatch.setattr(main_turn_model, "wrapped_up_by", lambda _messages: "request_limit")

    async def _run() -> Any:
        deadline = asyncio.get_running_loop().time() + 30
        return await main_turn_model._invoke_agent(object(), request=_request(Mode.PLAN), deadline=deadline)

    assert asyncio.run(_run()) == "完整计划"


def test_invoke_agent_keeps_answer_when_wrapped_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """K-U02：非计划回合被期限收尾时保留已有答复（不制造硬失败）。"""

    import services.agent_service.main_turn_model as main_turn_model

    class _Agent:
        async def run(self, prompt: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(output="阶段答复", new_messages=lambda: [object()])

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())
    monkeypatch.setattr(main_turn_model, "wrapped_up_by", lambda _messages: "timeout")

    async def _run() -> Any:
        deadline = asyncio.get_running_loop().time() + 30
        return await main_turn_model._invoke_agent(object(), request=_request(), deadline=deadline)

    assert asyncio.run(_run()) == "阶段答复"


def test_invoke_agent_passes_event_stream_handler_when_on_event(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.agent_service.main_turn_model as main_turn_model

    captured: dict[str, Any] = {}

    class _Agent:
        async def run(self, prompt: str, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(output="回答")

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())

    def _sink(_event: SessionStreamEvent) -> None:
        return None

    output = asyncio.run(main_turn_model._invoke_agent(object(), request=_request(), on_event=_sink))

    assert output == "回答"
    handler = captured["event_stream_handler"]
    assert callable(handler)
    assert handler.__name__ == "_handler"


def test_invoke_agent_attaches_handler_without_subscriber_for_cache_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-06b：非流式主回合也挂只落日志的处理器，缓存崩塌事件不再断档。"""

    import services.agent_service.main_turn_model as main_turn_model

    captured: dict[str, Any] = {}

    class _Agent:
        async def run(self, prompt: str, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(output="回答")

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())

    output = asyncio.run(main_turn_model._invoke_agent(object(), request=_request()))

    assert output == "回答"
    assert callable(captured["event_stream_handler"])


def test_invoke_agent_passes_native_compaction_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """B-3：用户显式整理上下文时把 focus 透传给 SDK 原生压缩入口。"""

    import services.agent_service.main_turn_model as main_turn_model

    captured: dict[str, Any] = {}

    class _Agent:
        async def run(self, prompt: str, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(output="回答")

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())

    output = asyncio.run(
        main_turn_model._invoke_agent(
            object(),
            request=_request(compact=True, compact_focus="  保留风险偏好  "),
        )
    )

    assert output == "回答"
    assert captured["compact"] == {"focus": "保留风险偏好"}

    captured.clear()
    asyncio.run(main_turn_model._invoke_agent(object(), request=_request(compact=True)))
    assert captured["compact"] is True

    captured.clear()
    asyncio.run(main_turn_model._invoke_agent(object(), request=_request()))
    assert "compact" not in captured


def test_malformed_write_plan_arguments_are_repaired() -> None:
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel

    from services.agent_service.main_turn_model import _build_agent

    store = _PlanStore(revision=0)

    def _model(messages: list[Any], _info: Any) -> ModelResponse:
        seen_tool_return = any(
            isinstance(part, ToolReturnPart) for message in messages for part in getattr(message, "parts", ())
        )
        if not seen_tool_return:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="write_plan",
                        args='{"items": [{"content": "步骤一",}]}',
                        tool_call_id="w1",
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="计划正文")])

    agent = _build_agent(
        FunctionModel(_model),
        request=_request(Mode.PLAN),
        plan_store=store,  # type: ignore[arg-type]  # 测试替身只需 get_items/set_items
        read_tools=None,
        base_capabilities=_main_turn_capabilities(),
    )

    result = asyncio.run(agent.run("写计划"))

    assert result.output == "计划正文"
    items = asyncio.run(store.get_items())
    assert [cast(Any, item).content for item in items] == ["步骤一"]


def test_invoke_agent_uses_main_turn_usage_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.agent_service.main_turn_model as main_turn_model

    calls: list[tuple[str, Any]] = []

    class _Agent:
        async def run(
            self,
            prompt: str,
            *,
            usage_limits: Any,
            message_history: Any = None,
            deps: Any = None,
            event_stream_handler: Any = None,
            user_id: str | None = None,
        ) -> Any:
            calls.append((prompt, usage_limits))
            return SimpleNamespace(output="回答")

    def _build(*_args: Any, **_kwargs: Any) -> Any:
        return _Agent()

    monkeypatch.setattr(main_turn_model, "_build_agent", _build)

    output = asyncio.run(main_turn_model._invoke_agent(object(), request=_request()))

    assert output == "回答"
    assert calls[0][0] == "研究问题"
    assert calls[0][1].request_limit == 24
    assert calls[0][1].tool_calls_limit == 20


def test_invoke_agent_applies_configured_cost_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """C-2：主回合与研究上限同源，配置上限时进入 ``UsageLimits.cost_limit``。"""

    from decimal import Decimal

    import services.agent_service.main_turn_model as main_turn_model

    captured: list[Any] = []

    class _Agent:
        async def run(
            self,
            prompt: str,
            *,
            usage_limits: Any,
            message_history: Any = None,
            deps: Any = None,
            event_stream_handler: Any = None,
            user_id: str | None = None,
        ) -> Any:
            captured.append(usage_limits)
            return SimpleNamespace(output="回答")

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())
    monkeypatch.setattr(main_turn_model, "research_cost_limit_usd", lambda: Decimal("0.25"))

    asyncio.run(main_turn_model._invoke_agent(object(), request=_request()))

    assert captured[0].cost_limit == Decimal("0.25")


def test_invoke_agent_passes_frozen_history_to_agent_run(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.agent_service.main_turn_model as main_turn_model
    from pydantic_ai.messages import ModelRequest, UserPromptPart

    captured: list[Any] = []
    captured_deps: list[Any] = []

    class _Agent:
        async def run(
            self,
            prompt: str,
            *,
            usage_limits: Any,
            message_history: list[Any] | None = None,
            deps: Any = None,
            event_stream_handler: Any = None,
            user_id: str | None = None,
        ) -> Any:
            captured.append(message_history)
            captured_deps.append(deps)
            return SimpleNamespace(output="回答")

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())
    history = (ModelRequest(parts=[UserPromptPart(content="上一问")]),)

    output = asyncio.run(main_turn_model._invoke_agent(object(), request=_request(history_messages=history)))

    assert output == "回答"
    assert captured == [list(history)]
    # A-5a：归属身份经 deps 注入，模型不可自行指定。
    assert (captured_deps[0].user_scope, captured_deps[0].execution_id) == ("u1", "execution-1")


def test_invoke_agent_passes_conversation_instead_of_message_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-0020 S2：store 为正本时以 ``conversation=`` 传入，不再另传 message_history。"""

    import services.agent_service.main_turn_model as main_turn_model

    captured: dict[str, Any] = {}
    conversation = Conversation(conversation_id="s1")

    class _Agent:
        async def run(self, prompt: str, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(output="回答", conversation=conversation)

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())
    out: list[Conversation] = []

    result = asyncio.run(
        main_turn_model._invoke_agent(
            object(),
            request=_request(conversation=conversation),
            conversation_out=out,
        )
    )

    assert result == "回答"
    assert captured["conversation"] is conversation
    assert "message_history" not in captured
    assert out == [conversation]


def test_invoke_agent_carries_only_redacted_user_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """OPT-06：主回合把用户域以不可逆哈希交给原生 ``user_id``，明文用户域不外发（R9）。"""

    import services.agent_service.main_turn_model as main_turn_model
    from core.agent_types import redacted_user_id

    captured: dict[str, Any] = {}

    class _Agent:
        async def run(self, prompt: str, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(output="回答")

    monkeypatch.setattr(main_turn_model, "_build_agent", lambda *_args, **_kwargs: _Agent())

    assert asyncio.run(main_turn_model._invoke_agent(object(), request=_request())) == "回答"

    user_id = captured["user_id"]
    assert user_id == redacted_user_id(_IDENTITY.user_scope) == redacted_user_id("u1")
    assert user_id != _IDENTITY.user_scope
    assert "u1" not in user_id
    assert len(user_id) == 16


@pytest.mark.asyncio
async def test_governed_turn_returns_run_conversation() -> None:
    conversation = Conversation(conversation_id="s1")

    class _ConversationInvoker:
        async def __call__(self, model: Any, **kwargs: Any) -> Any:
            kwargs["conversation_out"].append(conversation)
            return "回答"

    result = await run_governed_turn(
        _request(conversation=conversation),
        resolve_route=_RouteResolver(),
        build_model=_ModelFactory(),
        invoke_agent=_ConversationInvoker(),
    )

    assert result.conversation is conversation


def test_clarification_rejects_deferred_without_questions() -> None:
    from services.agent_service.main_turn_model import _clarification_from_deferred

    call = ToolCallPart(tool_name="ask_user_question", args={}, tool_call_id="a1")
    output = DeferredToolRequests(calls=[call], _kinds={"a1": "approval"})

    with pytest.raises(AgentServiceError, match="without questions") as excinfo:
        _clarification_from_deferred(output, "execution-1")

    assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN


def test_clarification_rejects_malformed_question() -> None:
    from services.agent_service.main_turn_model import _clarification_from_deferred

    call = ToolCallPart(tool_name="ask_user_question", args={}, tool_call_id="q3")
    output = DeferredToolRequests(calls=[call], _kinds={"q3": "question"})

    with pytest.raises(AgentServiceError, match="invalid clarification question") as excinfo:
        _clarification_from_deferred(output, "execution-1")

    assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN


def test_confirmed_plan_revision_requires_store() -> None:
    from services.agent_service.main_turn_model import _confirmed_plan_revision

    with pytest.raises(AgentServiceError, match="plan store not wired") as excinfo:
        asyncio.run(_confirmed_plan_revision(None, "execution-1"))

    assert excinfo.value.code is AgentErrorCode.CONFIG_UNAVAILABLE


@pytest.mark.asyncio
async def test_cancelled_error_is_propagated() -> None:
    class _Cancel:
        async def __call__(self, *args: Any, **kwargs: Any) -> Any:
            raise asyncio.CancelledError()

    raised = False
    try:
        await run_governed_turn(
            _request(),
            resolve_route=_RouteResolver(),
            build_model=_ModelFactory(),
            invoke_agent=_Cancel(),
        )
    except asyncio.CancelledError:
        raised = True

    assert raised is True


@pytest.mark.asyncio
async def test_agent_service_error_is_propagated_unchanged() -> None:
    class _Reject:
        async def __call__(self, *args: Any, **kwargs: Any) -> Any:
            raise AgentServiceError(AgentErrorCode.POLICY_DENIED, "blocked", "execution-1")

    with pytest.raises(AgentServiceError, match="blocked") as excinfo:
        await run_governed_turn(
            _request(),
            resolve_route=_RouteResolver(),
            build_model=_ModelFactory(),
            invoke_agent=_Reject(),
        )

    assert excinfo.value.code is AgentErrorCode.POLICY_DENIED


def test_default_model_factory_builds_gateway_model(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.agent_service.model as model_module
    from services.agent_service.main_turn_model import _default_model_factory

    captured: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _FakeGateway:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured.append((args, kwargs))

    monkeypatch.setattr(model_module, "GatewayModel", _FakeGateway)

    built = _default_model_factory("executor", {"task_id": "t"})

    assert isinstance(built, _FakeGateway)
    assert captured[0][0] == ("executor", {"task_id": "t"})


def test_model_failure_is_wrapped_and_not_fabricated() -> None:
    class _Boom:
        async def __call__(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("boom")

    with pytest.raises(AgentServiceError) as excinfo:
        import asyncio

        asyncio.run(
            run_governed_turn(
                _request(),
                resolve_route=_RouteResolver(),
                build_model=_ModelFactory(),
                invoke_agent=_Boom(),
            )
        )

    assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN
