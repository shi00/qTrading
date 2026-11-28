"""主回合原生 Agent 端口：模式装配、澄清投影与 fail-closed（S1）。

覆盖 ``run_governed_turn`` 的可观测契约：原生 ``Agent`` 由模型工厂与注入的
``invoke_agent`` 端口承担；讨论/计划零研究动作；``AskUser(answerer=None)`` 的
``DeferredToolRequests`` 投影为既有澄清提案；计划必须由原生 ``Planning`` 落版。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai import DeferredToolRequests
from pydantic_ai.messages import ToolCallPart

from core.agent_types import AgentErrorCode, AgentServiceError, Mode, SourceKind, SourceVersionRef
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
    snapshot = SimpleNamespace(routes=())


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
    assert result.clarification == ClarificationProposal(text="口径: 关注行业还是个股？", options=("行业", "个股"))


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


def _capability_names(agent: Any) -> list[str]:
    return [type(capability).__name__ for capability in getattr(agent.root_capability, "capabilities", [])]


def test_build_agent_constructs_native_agent_for_both_modes() -> None:
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel

    from services.agent_service.main_turn_model import _build_agent

    discuss = _build_agent(TestModel(), request=_request(), plan_store=None, read_tools=None)
    assert isinstance(discuss, Agent)
    assert "AskUser" in _capability_names(discuss)
    plan = _build_agent(
        TestModel(),
        request=_request(Mode.PLAN),
        plan_store=_PlanStore(revision=1),
        read_tools=None,  # type: ignore[arg-type]
    )
    assert isinstance(plan, Agent)
    assert {"AskUser", "Planning"} <= set(_capability_names(plan))


def test_unattended_agent_attaches_deny_unanswered() -> None:
    from pydantic_ai.models.test import TestModel

    from services.agent_service.main_turn_model import _build_agent

    attended = _build_agent(TestModel(), request=_request(), plan_store=None, read_tools=None)
    unattended = _build_agent(TestModel(), request=_request(), plan_store=None, read_tools=None, unattended=True)

    assert "DenyUnanswered" not in _capability_names(attended)
    assert "DenyUnanswered" in _capability_names(unattended)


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
