"""ResearchObserverViewModel 单测（检视 P02：共享研究观察层 + 统一决定）。"""

import asyncio
import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core.agent_types import (
    DraftPayload,
    DraftRead,
    MCPServiceIdentity,
    Mode,
    Purpose,
    RoleMCPAssignment,
    RoleMCPServiceBinding,
    RoleSkillAssignment,
    SessionAction,
    SkillVersionRef,
    SourceKind,
    SourceVersionRef,
)
from pydantic_ai.messages import PartDeltaEvent, TextPartDelta
from services.agent_service.stream_events import (
    SessionStreamEvent,
    SessionStreamHub,
    build_sdk_event_stream_handler,
)
from ui.viewmodels.research_observer_view_model import (
    CATCH_UP_INCOMPLETE,
    LOCAL_DESKTOP_USER_SCOPE,
    PlanItemSnapshot,
    MESSAGE_BRANCH_UNAVAILABLE_KEY,
    MESSAGE_COPY_DONE_KEY,
    MESSAGE_COPY_EMPTY_KEY,
    MESSAGE_COPY_FAILED_KEY,
    MESSAGE_COPY_SUMMARY_LIMIT,
    MESSAGE_EDIT_NOT_USER_KEY,
    MESSAGE_EDIT_UNAVAILABLE_KEY,
    MESSAGE_TOOLS_UNAVAILABLE_KEY,
    PROGRESS_DOING_RUNNING,
    PROGRESS_DOING_STREAMING,
    PROGRESS_NEXT_ANSWER,
    PROGRESS_NEXT_WAIT,
    PROGRESS_SAVED_ARTIFACTS,
    PROGRESS_SAVED_NONE,
    PROGRESS_UNKNOWN_KEY,
    PROGRESS_WAITING_NONE,
    PROGRESS_WAITING_USER,
    SESSION_STATUS_ACTIVE,
    SESSION_STATUS_ARCHIVED,
    SESSION_STATUS_CLEANED,
    SESSION_STATUS_UNKNOWN,
    UNAVAILABLE_NOT_READY,
    UNAVAILABLE_NOT_WIRED,
    DispatchReasonView,
    InMemoryObservationViewStateStore,
    ObservationViewState,
    ProgressSummaryView,
    ResearchObserverState,
    ResearchObserverViewModel,
    build_role_options,
    reset_shared_research_observer,
    resolve_agent_research_service,
    SessionOriginView,
    shared_research_observer,
)

pytestmark = pytest.mark.unit


class _FakeError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = SimpleNamespace(value=code)


def _decision(
    decision_id: str = "d-1",
    *,
    kind: str = "user_choice",
    revision: int = 3,
    answered: bool = False,
    question_payload: str | None = '{"question": "选哪个候选？"}',
    execution_id: str = "e-1",
    round_id: str | None = "r-1",
    expires_at: str | None = None,
) -> Any:
    return SimpleNamespace(
        decision_id=decision_id,
        execution_id=execution_id,
        round_id=round_id,
        decision_kind=kind,
        revision=revision,
        created_at="2026-11-17T01:02:03.000000Z",
        expires_at=expires_at,
        question_payload=question_payload,
        answer_command_id="cmd-1" if answered else None,
    )


def _message(
    message_id: str = "m-1",
    *,
    role: str | None = "assistant",
    text: str | None = "研究结论：候选 A",
    execution_id: str | None = "e-1",
    session_seq: int = 1,
    subject_revision: int = 1,
) -> Any:
    return SimpleNamespace(
        message_id=message_id,
        role=role,
        body_text=text,
        body_ref=None if text is not None else "chunk-ref",
        execution_id=execution_id,
        occurred_at="2026-11-17T01:30:00.000000Z",
        session_seq=session_seq,
        subject_revision=subject_revision,
    )


def _artifact(
    artifact_id: str = "a-1",
    *,
    execution_id: str = "e-1",
    round_id: str = "r-1",
    version: int = 1,
    summary: str | None = "候选 A 评分",
    body_text: str | None = None,
    cleaned_at: str | None = None,
) -> Any:
    return SimpleNamespace(
        artifact_id=artifact_id,
        artifact_version=version,
        execution_id=execution_id,
        round_id=round_id,
        round=round_id,
        artifact_kind="report",
        summary=summary,
        body_text=body_text,
        body_ref=None if body_text is not None else "chunk-ref",
        result_payload=None,
        published_at="2026-11-17T01:40:00.000000Z",
        cleaned_at=cleaned_at,
    )


def _execution(
    execution_id: str = "e-1",
    *,
    display_state: str = "running",
    parent_execution_id: str | None = None,
    model_attempt_count: int = 1,
    tool_call_count: int = 2,
    active_ms: int = 1500,
    goal_coverage: str = "partial",
) -> Any:
    return SimpleNamespace(
        execution_id=execution_id,
        display_state=display_state,
        parent_execution_id=parent_execution_id,
        model_attempt_count=model_attempt_count,
        tool_call_count=tool_call_count,
        active_ms=active_ms,
        goal_coverage=goal_coverage,
        ended_at=None,
    )


def _session_read(
    *,
    decisions: tuple[Any, ...] = (),
    title: str = "研究 A",
    executions: tuple[Any, ...] | None = None,
    messages: tuple[Any, ...] = (),
    artifacts: tuple[Any, ...] = (),
    messages_has_more: bool = False,
    artifacts_has_more: bool = False,
    draft_revision: int = 0,
    cleaned_at: str | None = None,
    revision: int = 3,
    pinned: bool = False,
    archived: bool = False,
    origin_ref: str | None = None,
) -> Any:
    return SimpleNamespace(
        summary=SimpleNamespace(
            title=title,
            updated_at="2026-11-17T02:00:00.000000Z",
            draft_revision=draft_revision,
            cleaned_at=cleaned_at,
            revision=revision,
            pinned=pinned,
            archived=archived,
            origin_ref=origin_ref,
        ),
        executions=(_execution(),) if executions is None else executions,
        messages=SimpleNamespace(items=messages, has_more=messages_has_more, next_cursor=None),
        artifacts=SimpleNamespace(items=artifacts, has_more=artifacts_has_more, next_cursor=None),
        decisions=decisions,
    )


_UNSET = object()


def _draft_read(
    *,
    session_id: str = "s-1",
    draft_revision: int = 2,
    payload: DraftPayload | object | None = _UNSET,
    is_empty: bool = False,
    cleaned: bool = False,
    archived: bool = False,
    transferred: bool = False,
    object_context: str | None = None,
) -> DraftRead:
    if payload is _UNSET:
        payload = DraftPayload(
            schema_version=2,
            text="继续编辑的草稿正文",
            mode=Mode.DISCUSS,
            model_selection='{"scenario_id": "agent_research"}',
            source_refs=(),
            skill_versions=(),
            mcp_selection=(),
            purpose=Purpose.CONCEPT,
            research_date="2026-11-13",
            cutoff=None,
            send_target=None,
            object_context=object_context,
            role_prompt_selection=None,
            customized_fields=("mode",),
            defaults_baseline_digest="b" * 64,
        )
    return DraftRead(
        session_id=session_id,
        draft_revision=draft_revision,
        payload=payload if isinstance(payload, DraftPayload) else None,
        is_empty=is_empty,
        cleaned=cleaned,
        archived=archived,
        transferred=transferred,
        read_at="2026-11-17T04:00:00.000000Z",
    )


def _pending_fact(
    decision: Any,
    *,
    stage: str = "answer",
    session_id: str = "s-1",
    session_title: str | None = "研究 A",
    command_record_id: str | None = None,
    delivery_state: str | None = None,
    consumption_state: str | None = None,
) -> Any:
    return SimpleNamespace(
        session_id=session_id,
        session_title=session_title,
        decision_id=decision.decision_id,
        execution_id=decision.execution_id,
        round_id=decision.round_id,
        decision_kind=decision.decision_kind,
        revision=decision.revision,
        created_at=decision.created_at,
        expires_at=decision.expires_at,
        question_payload=decision.question_payload,
        stage=stage,
        command_record_id=command_record_id,
        delivery_state=delivery_state,
        consumption_state=consumption_state,
    )


def _pending_page(items: tuple[Any, ...], *, truncated: bool = False) -> Any:
    return SimpleNamespace(
        items=items,
        read_moment="2026-11-17T05:00:00.000000Z",
        truncated=truncated,
        answer_count=sum(1 for item in items if item.stage == "answer"),
        delivery_count=sum(1 for item in items if item.stage == "delivery"),
        consumption_count=sum(1 for item in items if item.stage == "consumption"),
    )


class _FakeService:
    def __init__(
        self,
        *,
        hits: tuple[Any, ...] = (SimpleNamespace(session_id="s-1"),),
        read: Any | None = None,
        search_error: Exception | None = None,
        answer_error: Exception | None = None,
        artifact_read: Any | None = None,
        artifact_error: Exception | None = None,
        draft_read: Any | None = None,
        draft_error: Exception | None = None,
        pending_page: Any | None = None,
        pending_error: Exception | None = None,
        deliver_error: Exception | None = None,
        delivery_state: str = "delivered",
        session_reads: dict[str, Any] | None = None,
        read_errors: dict[str, Exception] | None = None,
        change_error: Exception | None = None,
    ) -> None:
        self.hits = hits
        self.read = read if read is not None else _session_read()
        self.search_error = search_error
        self.answer_error = answer_error
        self.artifact_read = (
            artifact_read
            if artifact_read is not None
            else SimpleNamespace(
                body_text="完整成果正文",
                next_cursor=None,
                body_available=True,
                unavailable_reason=None,
            )
        )
        self.artifact_error = artifact_error
        self.draft_read = draft_read if draft_read is not None else _draft_read()
        self.draft_error = draft_error
        self.pending_page = pending_page
        self.pending_error = pending_error
        self.deliver_error = deliver_error
        self.delivery_state = delivery_state
        self.session_reads = session_reads or {}
        self.read_errors = read_errors or {}
        self.change_error = change_error
        self.search_calls: list[Any] = []
        self.read_calls: list[Any] = []
        self.answer_calls: list[Any] = []
        self.artifact_calls: list[Any] = []
        self.draft_calls: list[Any] = []
        self.pending_calls: list[Any] = []
        self.deliver_calls: list[Any] = []
        self.change_calls: list[Any] = []

    async def search(self, query: Any, *, user_scope: str) -> Any:
        self.search_calls.append((query, user_scope))
        if self.search_error is not None:
            raise self.search_error
        return SimpleNamespace(hits=self.hits, read_moment="2026-11-17T03:00:00.000000Z")

    async def read_session(self, query: Any, *, user_scope: str) -> Any:
        self.read_calls.append((query, user_scope))
        error = self.read_errors.get(query.session_id)
        if error is not None:
            raise error
        return self.session_reads.get(query.session_id, self.read)

    async def change_session(self, command: Any) -> Any:
        self.change_calls.append(command)
        if self.change_error is not None:
            raise self.change_error
        return SimpleNamespace(
            command_record_id="cmd-session",
            current_revision=int(getattr(command, "expected_session_revision", 0)) + 1,
        )

    async def read_artifact(self, query: Any, *, user_scope: str) -> Any:
        self.artifact_calls.append((query, user_scope))
        if self.artifact_error is not None:
            raise self.artifact_error
        return self.artifact_read

    async def answer(self, request: Any) -> Any:
        self.answer_calls.append(request)
        if self.answer_error is not None:
            raise self.answer_error
        return SimpleNamespace(
            command_record_id="cmd-1",
            delivery_state=SimpleNamespace(value="not_delivered"),
        )

    async def read_pending_answers(self, *, user_scope: str, limit: int = 200) -> Any:
        self.pending_calls.append((user_scope, limit))
        if self.pending_error is not None:
            raise self.pending_error
        if self.pending_page is not None:
            return self.pending_page
        decisions = tuple(
            decision
            for decision in getattr(self.read, "decisions", ()) or ()
            if getattr(decision, "answer_command_id", None) is None
        )
        return _pending_page(tuple(_pending_fact(decision) for decision in decisions))

    async def deliver_answer(self, request: Any) -> Any:
        self.deliver_calls.append(request)
        if self.deliver_error is not None:
            raise self.deliver_error
        return SimpleNamespace(
            decision_id="d-1",
            command_record_id=request.command_record_id,
            delivery_state=SimpleNamespace(value=self.delivery_state),
            consumption_state=SimpleNamespace(value="not_consumed"),
            reason=None,
            verified_at="2026-11-17T05:00:00.000000Z",
        )

    async def read_draft(self, query: Any, *, user_scope: str) -> Any:
        self.draft_calls.append((query, user_scope))
        if self.draft_error is not None:
            raise self.draft_error
        return self.draft_read


class _BlockingSearchService(_FakeService):
    """search 阻塞直到被取消（验证取消传播与 loading 释放）。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def search(self, query: Any, *, user_scope: str) -> Any:
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class _BlockingArtifactService(_FakeService):
    """read_artifact 阻塞直到被取消（验证在途标记释放）。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def read_artifact(self, query: Any, *, user_scope: str) -> Any:
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class _BlockingDraftService(_FakeService):
    """read_draft 阻塞直到被取消（验证在途标记释放）。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def read_draft(self, query: Any, *, user_scope: str) -> Any:
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class _DraftIntakeRecorder:
    """受理端口替身：记录首问调用参数（不产生业务结果）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def start_question(self, text: str, **kwargs: Any) -> Any:
        self.calls.append((text, kwargs))
        return SimpleNamespace(main_turn=None)


@pytest.fixture(autouse=True)
def _reset_shared() -> Any:
    reset_shared_research_observer()
    yield
    reset_shared_research_observer()


class TestUnavailableState:
    def test_no_service_is_unavailable_and_never_raises(self) -> None:
        vm = ResearchObserverViewModel(None)
        assert vm.state.available is False
        assert vm.state.unavailable_reason_key == UNAVAILABLE_NOT_WIRED

    @pytest.mark.asyncio
    async def test_refresh_without_service_is_noop(self) -> None:
        vm = ResearchObserverViewModel(None)
        await vm.refresh()
        assert vm.state.available is False
        assert vm.state.session_id is None

    @pytest.mark.asyncio
    async def test_submit_without_service_reports_reason(self) -> None:
        vm = ResearchObserverViewModel(None, unavailable_reason_key=UNAVAILABLE_NOT_READY)
        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")
        assert vm.state.error_key == UNAVAILABLE_NOT_READY


class TestResolveService:
    def test_none_wiring(self) -> None:
        assert resolve_agent_research_service(None) == (None, UNAVAILABLE_NOT_WIRED)

    def test_service_but_not_ready(self) -> None:
        wiring = SimpleNamespace(service=object(), ready=False)
        assert resolve_agent_research_service(wiring) == (None, UNAVAILABLE_NOT_READY)

    def test_ready_wiring_returns_service(self) -> None:
        service = _FakeService()
        wiring = SimpleNamespace(service=service, ready=True)
        assert resolve_agent_research_service(wiring) == (service, "")


class TestRefresh:
    @pytest.mark.asyncio
    async def test_refresh_projects_session_and_pending_decisions(self) -> None:
        service = _FakeService(
            read=_session_read(
                decisions=(
                    _decision("d-1"),
                    _decision("d-2", kind="tool_grant", question_payload=None),
                    _decision("d-3", answered=True),
                )
            )
        )
        vm = ResearchObserverViewModel(service)

        await vm.refresh()

        state = vm.state
        assert state.available is True
        assert state.session_id == "s-1"
        assert state.session_title == "研究 A"
        assert state.executions == (("e-1", "running"),)
        assert state.pending_count == 2
        assert [d.decision_id for d in state.decisions] == ["d-1", "d-2"]
        assert state.decisions[0].question_text == "选哪个候选？"
        assert state.decisions[0].answerable is True
        assert state.decisions[1].answerable is False
        assert state.last_updated_at == "2026-11-17T02:00:00.000000Z"
        # 只读查询：不触碰任何控制入口
        assert len(service.search_calls) == 1
        assert len(service.read_calls) == 1

    @pytest.mark.asyncio
    async def test_refresh_without_hits_reports_no_session(self) -> None:
        service = _FakeService(hits=())
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        assert vm.state.session_id is None
        assert vm.state.pending_count == 0
        assert service.read_calls == []

    @pytest.mark.asyncio
    async def test_refresh_failure_reports_code_not_empty_results(self) -> None:
        service = _FakeService(search_error=_FakeError("PERSISTENCE_UNAVAILABLE"))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        assert vm.state.last_error_code == "PERSISTENCE_UNAVAILABLE"
        assert vm.state.loading is False
        assert vm.state.session_id is None

    @pytest.mark.asyncio
    async def test_refresh_cancellation_propagates_and_releases_loading(self) -> None:
        service = _BlockingSearchService()
        vm = ResearchObserverViewModel(service)
        task = asyncio.create_task(vm.refresh())
        await asyncio.wait_for(service.started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert exc_info.type is asyncio.CancelledError
        assert vm.state.loading is False, "取消后不得永久停在加载态（否则后续刷新被拦截）"


class TestPreciseSessionNavigation:
    """T-09: 建稿回执驱动精确会话导航，壳层不得以「历史首条」代替。"""

    @pytest.mark.asyncio
    async def test_open_session_reads_exact_receipt_session_even_if_history_is_newer(self) -> None:
        service = _FakeService(hits=(SimpleNamespace(session_id="s-newer"),))
        vm = ResearchObserverViewModel(service)
        await vm.open_session("s-receipt")
        assert vm.state.session_id == "s-receipt"
        assert [call[0].session_id for call in service.read_calls] == ["s-receipt"]

    @pytest.mark.asyncio
    async def test_refresh_keeps_current_session_instead_of_jumping_to_history_first(self) -> None:
        service = _FakeService(hits=(SimpleNamespace(session_id="s-1"),))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        assert vm.state.session_id == "s-1"
        # 历史首条变为更新的会话后，只读刷新仍停留在当前观察会话
        service.hits = (SimpleNamespace(session_id="s-2"),)
        await vm.refresh()
        assert vm.state.session_id == "s-1"
        assert [call[0].session_id for call in service.read_calls] == ["s-1", "s-1"]

    @pytest.mark.asyncio
    async def test_open_session_without_service_reports_unavailable(self) -> None:
        vm = ResearchObserverViewModel(None)
        await vm.open_session("s-1")
        assert vm.state.error_key == UNAVAILABLE_NOT_WIRED


class _CancelOnceService(_FakeService):
    """首次答复/投递抛 ``CancelledError``，之后按正常路径返回（验证提交锁复位后可再提交）。"""

    def __init__(
        self,
        *,
        cancel_answer: bool = False,
        cancel_delivery: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._cancel_answer = cancel_answer
        self._cancel_delivery = cancel_delivery

    async def answer(self, request: Any) -> Any:
        if self._cancel_answer:
            self._cancel_answer = False
            self.answer_calls.append(request)
            raise asyncio.CancelledError
        return await super().answer(request)

    async def deliver_answer(self, request: Any) -> Any:
        if self._cancel_delivery:
            self._cancel_delivery = False
            self.deliver_calls.append(request)
            raise asyncio.CancelledError
        return await super().deliver_answer(request)


class TestDraftAndSubmit:
    @pytest.mark.asyncio
    async def test_draft_survives_refresh_and_state_updates(self) -> None:
        service = _FakeService(read=_session_read(decisions=(_decision("d-1"),)))
        vm = ResearchObserverViewModel(service)
        vm.set_answer_draft("d-1", "选择第一家")
        await vm.refresh()
        assert vm.state.draft_for("d-1") == "选择第一家"

    @pytest.mark.asyncio
    async def test_submit_rejects_non_answerable_decision(self) -> None:
        service = _FakeService(read=_session_read(decisions=(_decision("d-1", kind="data_consent"),)))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "同意")
        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")
        assert vm.state.error_key == "agent_research_decision_dedicated"
        assert service.answer_calls == []

    @pytest.mark.asyncio
    async def test_submit_rejects_empty_draft(self) -> None:
        service = _FakeService(read=_session_read(decisions=(_decision("d-1"),)))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")
        assert vm.state.error_key == "agent_research_empty_draft"
        assert service.answer_calls == []

    @pytest.mark.asyncio
    async def test_submit_goes_through_facade_with_expected_revision(self) -> None:
        service = _FakeService(read=_session_read(decisions=(_decision("d-1", revision=7),)))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "  选择第一家  ")

        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert len(service.answer_calls) == 1
        request = service.answer_calls[0]
        assert request.decision_id == "d-1"
        assert request.expected_decision_revision == 7
        assert request.expected_execution_id == "e-1"
        assert request.expected_round_id == "r-1"
        assert request.user_scope == "local-desktop"
        assert '"选择第一家"' in request.answer_payload
        assert vm.state.submitting is False
        assert vm.state.last_answer_delivery_state == "delivered"
        assert request.client_command_id == "ui-answer:d-1"
        # 交付一次后才有确认，草稿此时才清理（保存成功 ≠ 已交付）
        assert len(service.deliver_calls) == 1
        assert service.deliver_calls[0].command_record_id == "cmd-1"
        # 提交成功后刷新当前会话（不再重查历史首条）；草稿按已交付决定清理
        assert len(service.search_calls) == 1
        assert len(service.read_calls) == 2
        assert vm.state.draft_for("d-1") == ""

    @pytest.mark.asyncio
    async def test_leaf_questions_are_answerable_and_multi_select_keeps_all_choices(self) -> None:
        payload = json.dumps(
            {
                "question": "两问",
                "questions": [
                    {
                        "header": "口径",
                        "question": "用哪个口径？",
                        "options": ["前复权", "不复权"],
                        "multi_select": False,
                    },
                    {
                        "header": "范围",
                        "question": "包含哪些？",
                        "options": ["A", "B", "C"],
                        "multi_select": True,
                    },
                ],
            },
            ensure_ascii=False,
        )
        service = _FakeService(
            read=_session_read(decisions=(_decision("d-1", kind="leaf_clarification", question_payload=payload),))
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        decision = vm.state.decisions[0]

        assert decision.answerable is True
        assert [question.header for question in decision.questions] == ["口径", "范围"]
        vm.set_decision_option("d-1", "口径", "前复权")
        vm.set_decision_option("d-1", "口径", "不复权")
        assert vm.state.selected_options("d-1", "口径") == ("不复权",)
        vm.set_decision_option("d-1", "范围", "A")
        vm.set_decision_option("d-1", "范围", "C")
        assert vm.state.selected_options("d-1", "范围") == ("A", "C")

        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert len(service.answer_calls) == 1
        sent = json.loads(service.answer_calls[0].answer_payload)
        assert sent == {
            "answers": [
                {"header": "口径", "selected": ["不复权"]},
                {"header": "范围", "selected": ["A", "C"]},
            ]
        }

    @pytest.mark.asyncio
    async def test_leaf_custom_draft_and_invalid_option_paths(self) -> None:
        payload = json.dumps(
            {
                "question": "两问",
                "questions": [
                    {"header": "口径", "question": "用哪个口径？", "options": ["前复权", "不复权"]},
                    {"header": "补充", "question": "补充说明", "options": []},
                ],
            },
            ensure_ascii=False,
        )
        service = _FakeService(
            read=_session_read(decisions=(_decision("d-1", kind="leaf_clarification", question_payload=payload),))
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        vm.set_decision_option("d-1", "不存在", "x")
        vm.set_decision_option("d-1", "补充", "不存在的选项")
        assert vm.state.selected_options("d-1", "补充") == ()

        vm.set_decision_option("d-1", "口径", "前复权")
        vm.set_decision_option("d-1", "口径", "不复权")
        assert vm.state.selected_options("d-1", "口径") == ("不复权",)

        vm.set_decision_question_draft("d-1", "补充", "  自定义理由  ")
        assert vm.state.question_draft_for("d-1", "补充").strip() == "自定义理由"
        assert vm.state.selected_options("d-1", "补充") == ()

        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert json.loads(service.answer_calls[0].answer_payload) == {
            "answers": [
                {"header": "口径", "selected": ["不复权"]},
                {"header": "补充", "custom_answer": "自定义理由"},
            ]
        }

    @pytest.mark.asyncio
    async def test_leaf_incomplete_questions_block_submit(self) -> None:
        payload = json.dumps(
            {
                "question": "两问",
                "questions": [
                    {"header": "口径", "question": "用哪个口径？", "options": ["前复权", "不复权"]},
                    {"header": "范围", "question": "包含哪些？", "options": ["A", "B"]},
                ],
            },
            ensure_ascii=False,
        )
        service = _FakeService(
            read=_session_read(decisions=(_decision("d-1", kind="leaf_clarification", question_payload=payload),))
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_decision_option("d-1", "口径", "前复权")

        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert vm.state.error_key == "agent_research_leaf_answer_incomplete"
        assert service.answer_calls == []

    @pytest.mark.asyncio
    async def test_user_choice_structured_questions_keep_all_options_and_submit_answers(self) -> None:
        payload = json.dumps(
            {
                "question": "三问",
                "questions": [
                    {
                        "header": "口径",
                        "question": "行业还是个股？",
                        "options": ["行业", "个股"],
                    },
                    {
                        "header": "周期",
                        "question": "选哪些周期？",
                        "options": ["日线", "周线", "月线"],
                        "multi_select": True,
                    },
                    {
                        "header": "范围",
                        "question": "包含哪些板块？",
                        "options": ["主板", "创业板"],
                        "multi_select": True,
                    },
                ],
            },
            ensure_ascii=False,
        )
        service = _FakeService(
            read=_session_read(decisions=(_decision("d-1", kind="user_choice", question_payload=payload),))
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        decision = vm.state.decisions[0]

        assert decision.answerable is True
        assert [question.header for question in decision.questions] == ["口径", "周期", "范围"]
        assert decision.questions[1].options == ("日线", "周线", "月线")
        assert decision.questions[2].options == ("主板", "创业板")

        vm.set_decision_option("d-1", "口径", "个股")
        vm.set_decision_option("d-1", "周期", "日线")
        vm.set_decision_option("d-1", "周期", "月线")
        vm.set_decision_option("d-1", "范围", "创业板")
        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert len(service.answer_calls) == 1
        assert json.loads(service.answer_calls[0].answer_payload) == {
            "answers": [
                {"header": "口径", "selected": ["个股"]},
                {"header": "周期", "selected": ["日线", "月线"]},
                {"header": "范围", "selected": ["创业板"]},
            ]
        }

    @pytest.mark.asyncio
    async def test_submit_without_round_skips_delivery_and_hints_next_turn(self) -> None:
        """派发前澄清答复没有可投递轮次：保存即完成，明确提示下一轮带上。"""

        service = _FakeService(read=_session_read(decisions=(_decision("d-1", round_id=None),)))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "选择第一家")

        await vm.submit_answer("d-1", execution_id="e-1", round_id=None)

        assert len(service.answer_calls) == 1
        assert service.answer_calls[0].expected_round_id is None
        assert service.deliver_calls == []
        assert vm.state.answer_notice_key == "agent_research_clarification_next_turn"
        assert vm.state.last_answer_delivery_state is None
        assert vm.state.draft_for("d-1") == ""
        assert vm.state.submitting is False

    @pytest.mark.asyncio
    async def test_submit_failure_keeps_draft_and_reports_code(self) -> None:
        service = _FakeService(
            read=_session_read(decisions=(_decision("d-1"),)),
            answer_error=_FakeError("REVISION_CONFLICT"),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "选择第一家")
        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")
        assert vm.state.last_error_code == "REVISION_CONFLICT"
        assert vm.state.draft_for("d-1") == "选择第一家"

    @pytest.mark.asyncio
    async def test_submit_rejects_execution_round_mismatch_without_writing(self) -> None:
        """异轮/异执行视图不得按同 decision_id 作答（R2-I04 归属绑定）。"""
        service = _FakeService(read=_session_read(decisions=(_decision("d-1"),)))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "选择第一家")

        await vm.submit_answer("d-1", execution_id="e-2", round_id="r-1")

        assert vm.state.error_key == "agent_research_decision_stale"
        assert service.answer_calls == []
        assert vm.state.draft_for("d-1") == "选择第一家"

    @pytest.mark.asyncio
    async def test_submit_rejects_expired_decision_without_writing(self) -> None:
        service = _FakeService(
            read=_session_read(decisions=(_decision("d-1", expires_at="2020-01-01T00:00:00.000000Z"),))
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "选择第一家")

        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert vm.state.error_key == "agent_research_decision_expired"
        assert service.answer_calls == []

    @pytest.mark.asyncio
    async def test_submit_answer_cancellation_resets_lock_and_allows_resubmit(self) -> None:
        service = _CancelOnceService(cancel_answer=True, read=_session_read(decisions=(_decision("d-1"),)))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "选择第一家")

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert isinstance(exc_info.value, asyncio.CancelledError), "取消必须原样传播（R2）"
        assert vm.state.submitting is False, "取消传播前必须复位提交锁（R2 + 可恢复性）"
        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")
        assert len(service.answer_calls) == 2, "锁复位后必须允许再次提交"
        assert vm.state.submitting is False

    @pytest.mark.asyncio
    async def test_attempt_delivery_cancellation_resets_lock_and_pending(self) -> None:
        service = _CancelOnceService(cancel_delivery=True, read=_session_read(decisions=(_decision("d-1"),)))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "选择第一家")

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert isinstance(exc_info.value, asyncio.CancelledError), "取消必须原样传播（R2）"
        assert vm.state.submitting is False
        assert vm.state.answer_delivery_pending_command is None
        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")
        assert len(service.deliver_calls) == 2, "投递阶段取消后必须允许再次提交"
        assert vm.state.submitting is False


class _SessionOnlyService:
    """旧服务桩：未接线跨会话聚合，验证徽标范围如实退回本会话（P1-05）。"""

    def __init__(self, read: Any) -> None:
        self.read = read

    async def search(self, query: Any, *, user_scope: str) -> Any:
        return SimpleNamespace(hits=(SimpleNamespace(session_id="s-1"),), read_moment="2026-11-17T03:00:00.000000Z")

    async def read_session(self, query: Any, *, user_scope: str) -> Any:
        return self.read


class TestPendingAggregationAndDeliveryRetry:
    @pytest.mark.asyncio
    async def test_badge_aggregates_all_sessions_instead_of_first_hit(self) -> None:
        """B 会话的新决定进入徽标：不再只由「历史首条命中会话」决定（P1-05）。"""

        current = _session_read(decisions=(_decision("d-1"),))
        other = _decision("d-9", execution_id="e-9", round_id="r-9")
        page = _pending_page(
            (
                _pending_fact(_decision("d-1")),
                _pending_fact(other, session_id="s-9", session_title="研究 B"),
            )
        )
        service = _FakeService(read=current, pending_page=page)
        vm = ResearchObserverViewModel(service)

        await vm.refresh()

        assert vm.state.pending_count == 2
        assert vm.state.pending_scope == "all_sessions"
        assert [item.decision_id for item in vm.state.pending_for_other_sessions()] == ["d-9"]
        assert service.pending_calls[0][0] == "local-desktop"

    @pytest.mark.asyncio
    async def test_badge_includes_delivery_stage_and_marks_truncation(self) -> None:
        page = _pending_page(
            (
                _pending_fact(_decision("d-1")),
                _pending_fact(
                    _decision("d-2", answered=True),
                    stage="delivery",
                    command_record_id="cmd-2",
                    delivery_state="not_delivered",
                ),
                _pending_fact(
                    _decision("d-3", answered=True),
                    stage="consumption",
                    command_record_id="cmd-3",
                    delivery_state="delivered",
                    consumption_state="not_consumed",
                ),
            ),
            truncated=True,
        )
        service = _FakeService(read=_session_read(decisions=(_decision("d-1"),)), pending_page=page)
        vm = ResearchObserverViewModel(service)

        await vm.refresh()

        assert vm.state.pending_count == 2  # 待答复 + 待投递需处理；待消费不计入徽标
        assert vm.state.pending_items_truncated is True
        assert [item.stage for item in vm.state.pending_for("consumption")] == ["consumption"]
        assert vm.state.pending_for("delivery")[0].command_record_id == "cmd-2"

    @pytest.mark.asyncio
    async def test_badge_falls_back_to_session_scope_when_aggregate_not_wired(self) -> None:
        service = _SessionOnlyService(_session_read(decisions=(_decision("d-1"), _decision("d-2"))))
        vm = ResearchObserverViewModel(cast(Any, service))

        await vm.refresh()

        assert vm.state.pending_count == 2
        assert vm.state.pending_scope == "session_only"
        assert [item.stage for item in vm.state.pending_items] == ["answer", "answer"]

    @pytest.mark.asyncio
    async def test_badge_read_failure_is_reported_not_read_as_zero(self) -> None:
        service = _FakeService(
            read=_session_read(decisions=(_decision("d-1"),)),
            pending_error=_FakeError("PERSISTENCE_UNAVAILABLE"),
        )
        vm = ResearchObserverViewModel(service)

        await vm.refresh()

        assert vm.state.pending_scope == "session_only"
        assert vm.state.pending_count == 1
        assert vm.state.last_error_code == "PERSISTENCE_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_repeated_submit_reuses_same_command_key(self) -> None:
        service = _FakeService(
            read=_session_read(decisions=(_decision("d-1"),)),
            answer_error=_FakeError("PERSISTENCE_UNAVAILABLE"),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "选择第一家")
        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")
        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert [call.client_command_id for call in service.answer_calls] == [
            "ui-answer:d-1",
            "ui-answer:d-1",
        ]

    @pytest.mark.asyncio
    async def test_delivery_failure_keeps_draft_and_reports_reason(self) -> None:
        service = _FakeService(
            read=_session_read(decisions=(_decision("d-1"),)),
            deliver_error=_FakeError("PERSISTENCE_UNAVAILABLE"),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "选择第一家")

        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert vm.state.last_answer_delivery_state == "not_delivered"
        assert vm.state.last_answer_delivery_reason == "PERSISTENCE_UNAVAILABLE"
        assert vm.state.draft_for("d-1") == "选择第一家"

    @pytest.mark.asyncio
    async def test_delivery_not_wired_is_fail_closed(self) -> None:
        class _NoDeliveryService:
            """已保存但组合根未注入发送器：交付入口不存在（fail-closed）。"""

            def __init__(self, read: Any) -> None:
                self.read = read

            async def search(self, query: Any, *, user_scope: str) -> Any:
                return SimpleNamespace(hits=(SimpleNamespace(session_id="s-1"),), read_moment="")

            async def read_session(self, query: Any, *, user_scope: str) -> Any:
                return self.read

            async def answer(self, request: Any) -> Any:
                return SimpleNamespace(command_record_id="cmd-1", delivery_state=None)

        service = _NoDeliveryService(_session_read(decisions=(_decision("d-1"),)))
        vm = ResearchObserverViewModel(cast(Any, service))
        await vm.refresh()
        vm.set_answer_draft("d-1", "选择第一家")

        await vm.submit_answer("d-1", execution_id="e-1", round_id="r-1")

        assert vm.state.last_answer_delivery_state == "not_delivered"
        assert vm.state.last_answer_delivery_reason == "delivery_not_wired"
        assert vm.state.draft_for("d-1") == "选择第一家"

    @pytest.mark.asyncio
    async def test_retry_delivery_uses_original_command_without_new_answer(self) -> None:
        other = _decision("d-2", answered=True)
        page = _pending_page(
            (
                _pending_fact(
                    other,
                    stage="delivery",
                    command_record_id="cmd-2",
                    delivery_state="not_delivered",
                ),
            )
        )
        service = _FakeService(read=_session_read(), pending_page=page)
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.retry_delivery("d-2")

        assert service.answer_calls == []
        assert [call.command_record_id for call in service.deliver_calls] == ["cmd-2"]
        assert vm.state.last_answer_delivery_state == "delivered"

    @pytest.mark.asyncio
    async def test_retry_delivery_refuses_unknown_state(self) -> None:
        page = _pending_page(
            (
                _pending_fact(
                    _decision("d-2", answered=True),
                    stage="delivery",
                    command_record_id="cmd-2",
                    delivery_state="delivery_unknown",
                ),
            )
        )
        service = _FakeService(read=_session_read(), pending_page=page)
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.retry_delivery("d-2")

        assert vm.state.error_key == "agent_research_delivery_unknown"
        assert service.deliver_calls == []


class TestMainSessionReadOnlyProjection:
    @pytest.mark.asyncio
    async def test_messages_and_artifacts_are_projected_honestly(self) -> None:
        service = _FakeService(
            read=_session_read(
                messages=(
                    _message("m-1", text="短正文", execution_id="e-1"),
                    _message("m-2", text=None, role="tool", execution_id="e-2"),
                ),
                artifacts=(
                    _artifact("a-1", summary="候选 A"),
                    _artifact("a-2", summary=None, body_text="内联正文"),
                ),
                messages_has_more=True,
                artifacts_has_more=True,
                draft_revision=4,
            )
        )
        vm = ResearchObserverViewModel(service)

        await vm.refresh()

        state = vm.state
        assert [m.message_id for m in state.messages] == ["m-1", "m-2"]
        assert state.messages[0].body_text == "短正文"
        assert state.messages[0].body_available is True
        # body_ref 未携带正文：如实标记不可读，不伪造空正文（R21）
        assert state.messages[1].body_text is None
        assert state.messages[1].body_available is False
        assert [a.artifact_id for a in state.artifacts] == ["a-1", "a-2"]
        assert state.artifacts[1].body_text == "内联正文"
        assert state.messages_has_more is True
        assert state.artifacts_has_more is True
        assert state.session_draft_revision == 4

    @pytest.mark.asyncio
    async def test_missing_messages_marker_does_not_claim_empty_body(self) -> None:
        service = _FakeService(read=_session_read(messages=(_message("m-9", text=None),)))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        assert vm.state.messages[0].body_available is False
        assert vm.state.messages[0].body_text is None


class TestExecutionTree:
    @pytest.mark.asyncio
    async def test_tree_builds_parent_child_depth_and_orphans_as_roots(self) -> None:
        service = _FakeService(
            read=_session_read(
                executions=(
                    _execution("e-1", display_state="running"),
                    _execution("e-2", parent_execution_id="e-1", display_state="complete"),
                    _execution("e-3", parent_execution_id="e-2", display_state="queued"),
                    _execution("e-orphan", parent_execution_id="e-missing"),
                )
            )
        )
        vm = ResearchObserverViewModel(service)

        await vm.refresh()

        nodes = vm.state.execution_nodes
        assert [(n.execution_id, n.depth) for n in nodes] == [
            ("e-1", 0),
            ("e-2", 1),
            ("e-3", 2),
            ("e-orphan", 0),
        ]
        assert nodes[0].has_children is True
        assert nodes[1].has_children is True
        assert nodes[2].has_children is False
        assert nodes[0].display_state == "running"
        assert nodes[0].tool_call_count == 2
        assert nodes[0].active_ms == 1500

    @pytest.mark.asyncio
    async def test_toggle_execution_collapses_and_restores_without_service_calls(self) -> None:
        service = _FakeService(
            read=_session_read(
                executions=(
                    _execution("e-1"),
                    _execution("e-2", parent_execution_id="e-1"),
                )
            )
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        search_calls = len(service.search_calls)

        vm.toggle_execution("e-1")
        assert [n.execution_id for n in vm.state.execution_nodes] == ["e-1"]
        assert "e-1" in vm.state.collapsed_execution_ids

        vm.toggle_execution("e-1")
        assert [n.execution_id for n in vm.state.execution_nodes] == ["e-1", "e-2"]
        assert vm.state.collapsed_execution_ids == ()
        assert len(service.search_calls) == search_calls, "展开/收起只读，不重新查询、不控制执行"

    @pytest.mark.asyncio
    async def test_toggle_unknown_execution_is_ignored(self) -> None:
        vm = ResearchObserverViewModel(_FakeService())
        await vm.refresh()
        vm.toggle_execution("e-missing")
        assert vm.state.collapsed_execution_ids == ()


class TestObservationPosition:
    @pytest.mark.asyncio
    async def test_select_execution_filters_messages_artifacts_and_tree(self) -> None:
        service = _FakeService(
            read=_session_read(
                executions=(
                    _execution("e-1"),
                    _execution("e-2", parent_execution_id="e-1"),
                    _execution("e-9"),
                ),
                messages=(
                    _message("m-1", execution_id="e-1"),
                    _message("m-2", execution_id="e-2"),
                    _message("m-9", execution_id="e-9"),
                ),
                artifacts=(
                    _artifact("a-1", execution_id="e-1"),
                    _artifact("a-2", execution_id="e-2"),
                    _artifact("a-9", execution_id="e-9"),
                ),
            )
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        vm.select_execution("e-2")

        state = vm.state
        assert state.selected_execution_id == "e-2"
        assert [m.message_id for m in state.messages] == ["m-2"]
        assert [a.artifact_id for a in state.artifacts] == ["a-2"]
        assert [(n.execution_id, n.depth) for n in state.execution_nodes] == [("e-2", 0)]

        vm.select_execution(None)
        assert vm.state.selected_execution_id is None
        assert [m.message_id for m in vm.state.messages] == ["m-1", "m-2", "m-9"]

    @pytest.mark.asyncio
    async def test_select_unknown_execution_falls_back_to_session_view(self) -> None:
        vm = ResearchObserverViewModel(_FakeService())
        await vm.refresh()
        vm.select_execution("e-missing")
        assert vm.state.selected_execution_id is None

    @pytest.mark.asyncio
    async def test_selection_draft_and_collapsed_state_survive_refresh(self) -> None:
        service = _FakeService(
            read=_session_read(
                decisions=(_decision("d-1"),),
                executions=(
                    _execution("e-1"),
                    _execution("e-2", parent_execution_id="e-1"),
                ),
                messages=(_message("m-1", execution_id="e-1"), _message("m-2", execution_id="e-2")),
            )
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_answer_draft("d-1", "保留的草稿")
        vm.toggle_execution("e-1")
        vm.select_execution("e-2")

        await vm.refresh()

        assert vm.state.selected_execution_id == "e-2"
        assert vm.state.collapsed_execution_ids == ("e-1",)
        assert vm.state.draft_for("d-1") == "保留的草稿"


class TestArtifactBodyRead:
    @pytest.mark.asyncio
    async def test_load_artifact_uses_read_only_query_and_caches_body(self) -> None:
        service = _FakeService()
        vm = ResearchObserverViewModel(service)

        await vm.load_artifact(artifact_id="a-1", artifact_version=3, execution_id="e-1", round_id="r-1")

        assert len(service.artifact_calls) == 1
        query, user_scope = service.artifact_calls[0]
        assert query.artifact_id == "a-1"
        assert query.artifact_version == 3
        assert query.execution_id == "e-1"
        assert query.round_id == "r-1"
        assert user_scope == "local-desktop"
        body = vm.state.artifact_body_for("a-1", 3)
        assert body is not None
        assert body.body_text == "完整成果正文"
        assert body.truncated is False
        # 只读：答复写入口一次都不应被触发
        assert service.answer_calls == []

        await vm.load_artifact(artifact_id="a-1", artifact_version=3, execution_id="e-1", round_id="r-1")
        assert len(service.artifact_calls) == 1, "已载入正文不重复读取"

    @pytest.mark.asyncio
    async def test_load_artifact_reports_unavailable_body_and_truncation(self) -> None:
        unavailable_read = SimpleNamespace(
            body_text=None,
            next_cursor=None,
            body_available=False,
            unavailable_reason="body_not_saved",
        )
        service = _FakeService(artifact_read=unavailable_read)
        vm = ResearchObserverViewModel(service)

        await vm.load_artifact(artifact_id="a-2", artifact_version=1, execution_id="e-1", round_id="r-1")

        body = vm.state.artifact_body_for("a-2", 1)
        assert body is not None
        assert body.body_available is False
        assert body.unavailable_reason == "body_not_saved"
        assert body.body_text is None

    @pytest.mark.asyncio
    async def test_load_artifact_failure_reports_code_and_clears_pending(self) -> None:
        service = _FakeService(artifact_error=_FakeError("PERSISTENCE_UNAVAILABLE"))
        vm = ResearchObserverViewModel(service)

        await vm.load_artifact(artifact_id="a-1", artifact_version=1, execution_id="e-1", round_id="r-1")

        assert vm.state.last_error_code == "PERSISTENCE_UNAVAILABLE"
        assert vm.state.artifact_body_pending_keys == ()
        assert vm.state.artifact_body_for("a-1", 1) is None

    @pytest.mark.asyncio
    async def test_loaded_body_survives_same_session_refresh_but_not_session_switch(self) -> None:
        service = _FakeService()
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        await vm.load_artifact("a-1", 1, "e-1", "r-1")
        assert [(body.key, body.body_text) for body in vm.state.artifact_bodies] == [("a-1:1", "完整成果正文")]

        await vm.refresh()
        assert [(body.key, body.body_text) for body in vm.state.artifact_bodies] == [("a-1:1", "完整成果正文")], (
            "同会话刷新应保留已读正文（切页继续阅读）"
        )

        service.hits = (SimpleNamespace(session_id="s-2"),)
        await vm.open_session("s-2")
        assert vm.state.artifact_bodies == (), "换会话不得复用上一会话正文缓存"

    @pytest.mark.asyncio
    async def test_load_artifact_cancellation_releases_pending_marker(self) -> None:
        service = _BlockingArtifactService()
        vm = ResearchObserverViewModel(service)
        task = asyncio.create_task(vm.load_artifact("a-1", 1, "e-1", "r-1"))
        await asyncio.wait_for(service.started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert exc_info.type is asyncio.CancelledError
        assert vm.state.artifact_body_pending_keys == ()

    @pytest.mark.asyncio
    async def test_load_artifact_without_service_is_noop(self) -> None:
        vm = ResearchObserverViewModel(None)
        await vm.load_artifact(artifact_id="a-1", artifact_version=1, execution_id="e-1", round_id="r-1")
        assert vm.state.available is False
        assert vm.state.artifact_body_for("a-1", 1) is None


class TestSessionDraftRead:
    """R2-I23：草稿正文读回只读投影（不发送、不创建研究）。"""

    @pytest.mark.asyncio
    async def test_load_draft_projects_body_and_selection(self) -> None:
        service = _FakeService(read=_session_read(draft_revision=2))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.load_draft("s-1", 2)

        query, user_scope = service.draft_calls[0]
        assert (query.session_id, query.draft_revision) == ("s-1", 2)
        assert user_scope == "local-desktop"
        draft = vm.state.session_draft
        assert draft is not None
        assert draft.text == "继续编辑的草稿正文"
        assert draft.mode == "discuss"
        assert draft.purpose == "concept"
        assert draft.customized_fields == ("mode",)
        assert draft.draft_revision == 2
        assert vm.state.draft_pending is False
        # 只读：答复/保存类写入口一次都不应被触发
        assert service.answer_calls == []

    @pytest.mark.asyncio
    async def test_prepare_draft_send_loads_text_mode_and_source_refs(self) -> None:
        ref = SourceVersionRef(
            source_kind=SourceKind.ATTACHMENT, source_id="file-a", source_version="v1", source_digest="d" * 64
        )
        payload = DraftPayload(
            schema_version=2,
            text="继续编辑的草稿正文",
            mode=Mode.PLAN,
            model_selection=None,
            source_refs=(ref,),
            skill_versions=(),
            mcp_selection=(),
            purpose=Purpose.CONCEPT,
            research_date="2026-11-13",
            cutoff=None,
            send_target=None,
            object_context=None,
            role_prompt_selection=None,
            customized_fields=(),
            defaults_baseline_digest=None,
        )
        service = _FakeService(read=_session_read(draft_revision=2), draft_read=_draft_read(payload=payload))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.prepare_draft_send("s-1", 2)

        assert vm.state.composer_text == "继续编辑的草稿正文"
        assert vm.state.composer_mode == "plan"
        assert vm.state.composer_source_refs == (ref,)
        assert vm.state.composer_source_draft_revision == 2
        assert vm.state.composer_error_key is None
        assert service.draft_calls, "载入草稿必须经只读 read_draft，不得伪造正文"
        assert service.answer_calls == []

    @pytest.mark.asyncio
    async def test_prepare_draft_send_rejects_cleaned_or_empty_draft(self) -> None:
        service = _FakeService(read=_session_read(draft_revision=2), draft_read=_draft_read(cleaned=True))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        await vm.load_draft("s-1", 2)

        await vm.prepare_draft_send("s-1", 2)

        assert vm.state.composer_text == ""
        assert vm.state.composer_source_refs == ()
        assert vm.state.composer_error_key == "agent_research_draft_send_unavailable"

    @pytest.mark.asyncio
    async def test_send_first_question_forwards_loaded_draft_source_refs(self) -> None:
        ref = SourceVersionRef(
            source_kind=SourceKind.ATTACHMENT, source_id="file-a", source_version="v1", source_digest="d" * 64
        )
        payload = DraftPayload(
            schema_version=2,
            text="解读这份资料",
            mode=Mode.DISCUSS,
            model_selection=None,
            source_refs=(ref,),
            skill_versions=(),
            mcp_selection=(),
            purpose=Purpose.CONCEPT,
            research_date="2026-11-13",
            cutoff=None,
            send_target=None,
            object_context=None,
            role_prompt_selection=None,
            customized_fields=(),
            defaults_baseline_digest=None,
        )
        service = _FakeService(read=_session_read(draft_revision=2), draft_read=_draft_read(payload=payload))
        intake = _DraftIntakeRecorder()
        vm = ResearchObserverViewModel(service, intake=cast(Any, intake))
        await vm.refresh()
        await vm.prepare_draft_send("s-1", 2)

        await vm.send_first_question()

        assert len(intake.calls) == 1
        assert intake.calls[0][1]["source_refs"] == (ref,)
        # 受理成功后发送区不再保留旧资料范围，避免下一问静默沿用。
        assert vm.state.composer_source_refs == ()

    @pytest.mark.asyncio
    async def test_revision_conflict_reports_code_and_clears_previous_body(self) -> None:
        service = _FakeService(read=_session_read(draft_revision=2))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        await vm.load_draft("s-1", 2)
        assert vm.state.session_draft is not None

        service.draft_error = _FakeError("REVISION_CONFLICT")
        await vm.load_draft("s-1", 1)

        assert vm.state.draft_error_code == "REVISION_CONFLICT"
        assert vm.state.session_draft is None, "旧稿正文不得继续显示为当前可恢复内容"
        assert vm.state.draft_pending is False

    @pytest.mark.asyncio
    async def test_refresh_drops_loaded_draft_when_revision_advances(self) -> None:
        service = _FakeService(read=_session_read(draft_revision=2))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        await vm.load_draft("s-1", 2)
        assert vm.state.session_draft is not None

        service.read = _session_read(draft_revision=3)
        await vm.refresh()

        assert vm.state.session_draft is None, "稿版已推进，旧稿不得继续显示"
        assert vm.state.session_draft_revision == 3

    @pytest.mark.asyncio
    async def test_refresh_after_cleanup_drops_cached_bodies_and_draft(self) -> None:
        service = _FakeService(read=_session_read(draft_revision=2))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        await vm.load_artifact(artifact_id="a-1", artifact_version=1, execution_id="e-1", round_id="r-1")
        await vm.load_draft("s-1", 2)
        assert vm.state.artifact_bodies
        assert vm.state.session_draft is not None

        cleaned = "2026-11-17T06:00:00.000000Z"
        service.read = _session_read(
            artifacts=(_artifact("a-1", body_text=None, cleaned_at=cleaned),), draft_revision=2, cleaned_at=cleaned
        )
        await vm.refresh()

        assert vm.state.artifact_bodies == (), "同会话读到清理状态后不得重画旧正文缓存"
        assert vm.state.session_draft is None, "已清理会话的旧稿正文不得继续显示"
        assert vm.state.artifact_body_pending_keys == ()

    @pytest.mark.asyncio
    async def test_refresh_drops_body_only_for_cleaned_artifact(self) -> None:
        service = _FakeService(
            read=_session_read(artifacts=(_artifact("a-1"), _artifact("a-2", version=2)), draft_revision=2)
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        await vm.load_artifact(artifact_id="a-1", artifact_version=1, execution_id="e-1", round_id="r-1")
        await vm.load_artifact(artifact_id="a-2", artifact_version=2, execution_id="e-1", round_id="r-1")
        assert {body.key for body in vm.state.artifact_bodies} == {"a-1:1", "a-2:2"}

        service.read = _session_read(
            artifacts=(
                _artifact("a-1", cleaned_at="2026-11-17T06:00:00.000000Z"),
                _artifact("a-2", version=2),
            ),
            draft_revision=2,
        )
        await vm.refresh()

        assert {body.key for body in vm.state.artifact_bodies} == {"a-2:2"}, "仅被清理成果的正文缓存失效"

    @pytest.mark.asyncio
    async def test_late_artifact_read_after_cleanup_is_not_rendered(self) -> None:
        cleaned = "2026-11-17T06:00:00.000000Z"
        body_read = SimpleNamespace(
            body_text="清理前正文", body_available=True, unavailable_reason=None, next_cursor=None
        )
        service = _FakeService(
            read=_session_read(artifacts=(_artifact("a-1", body_text=None, cleaned_at=cleaned),), cleaned_at=cleaned),
            artifact_read=body_read,
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        # 清理事实先到，本次读取返回的清理前正文不得落 state（并发刷新竞态）
        await vm.load_artifact(artifact_id="a-1", artifact_version=1, execution_id="e-1", round_id="r-1")

        assert vm.state.artifact_bodies == ()
        assert vm.state.artifact_body_pending_keys == ()

    @pytest.mark.asyncio
    async def test_late_draft_read_after_cleanup_is_not_rendered(self) -> None:
        cleaned = "2026-11-17T06:00:00.000000Z"
        service = _FakeService(
            read=_session_read(draft_revision=2, cleaned_at=cleaned),
            draft_read=_draft_read(draft_revision=2),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.load_draft("s-1", 2)

        assert vm.state.session_draft is None
        assert vm.state.draft_pending is False

    @pytest.mark.asyncio
    async def test_refresh_drops_loaded_draft_when_session_switches(self) -> None:
        service = _FakeService(read=_session_read(draft_revision=2))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        await vm.load_draft("s-1", 2)

        service.hits = (SimpleNamespace(session_id="s-2"),)
        service.read = _session_read(draft_revision=2)
        await vm.open_session("s-2")

        assert vm.state.session_draft is None

    @pytest.mark.asyncio
    async def test_load_draft_for_other_session_leaves_current_card_intact(self) -> None:
        service = _FakeService(read=_session_read(draft_revision=2))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        await vm.load_draft("s-1", 2)
        assert vm.state.session_draft is not None

        # 旧卡片在观察位置被切走后才被点击：不得清空/读入当前卡（N16）
        await vm.load_draft("s-2", 5)

        assert vm.state.session_draft is not None, "其他会话的读回不影响当前卡"
        assert vm.state.draft_pending is False
        assert vm.state.draft_error_code is None
        assert len(service.draft_calls) == 1, "非当前会话不发起读取"

    @pytest.mark.asyncio
    async def test_cleaned_draft_is_exposed_not_as_empty(self) -> None:
        service = _FakeService(
            read=_session_read(draft_revision=4),
            draft_read=_draft_read(payload=None, draft_revision=4, cleaned=True),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.load_draft("s-1", 4)

        draft = vm.state.session_draft
        assert draft is not None
        assert draft.cleaned is True
        assert draft.text is None
        assert draft.is_empty is False

    @pytest.mark.asyncio
    async def test_load_draft_cancellation_releases_pending_marker(self) -> None:
        service = _BlockingDraftService()
        vm = ResearchObserverViewModel(service)
        task = asyncio.create_task(vm.load_draft("s-1", 2))
        await asyncio.wait_for(service.started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert exc_info.type is asyncio.CancelledError
        assert vm.state.draft_pending is False


class TestSharedInstance:
    def test_same_service_shares_one_instance(self) -> None:
        service = _FakeService()
        first = shared_research_observer(service)
        second = shared_research_observer(service)
        assert first is second

    def test_different_service_recreates(self) -> None:
        first = shared_research_observer(_FakeService())
        second = shared_research_observer(_FakeService())
        assert first is not second
        assert first.disposed is True

    def test_reset_disposes_shared_instance(self) -> None:
        vm = shared_research_observer(_FakeService())
        reset_shared_research_observer()
        assert vm.disposed is True

    def test_state_reason_key_defaults(self) -> None:
        assert ResearchObserverState().unavailable_reason_key == UNAVAILABLE_NOT_WIRED


class _FakeIntake:
    def __init__(
        self,
        *,
        dispatch: Any | None = None,
        error: Exception | None = None,
    ) -> None:
        self.dispatch = dispatch
        self.error = error
        self.question_calls: list[tuple[str, Any, str | None, int | None, tuple[Any, ...]]] = []
        self.plan_calls: list[tuple[Any, str, int]] = []
        self.revise_calls: list[tuple[str | None, str | None]] = []
        self.model_connection_calls: list[str | None] = []
        self.deep_review_calls: list[bool] = []
        self.compact_calls: list[tuple[bool, str | None]] = []

    async def start_question(
        self,
        text: str,
        *,
        mode: Any,
        session_id: str | None = None,
        session_title: str | None = None,
        expected_revision: int | None = None,
        role_prompt_refs: Any = (),
        skill_refs: Any = (),
        mcp_selection: tuple[Any, ...] = (),
        deep_review: bool = False,
        revise_source_message_id: str | None = None,
        revise_causal_cutoff_message_id: str | None = None,
        model_connection_id: str | None = None,
        source_refs: Any = (),
        compact: bool = False,
        compact_focus: str | None = None,
    ) -> Any:
        self.deep_review_calls.append(deep_review)
        self.compact_calls.append((compact, compact_focus))
        self.question_calls.append((text, mode, session_id, expected_revision, mcp_selection))
        self.revise_calls.append((revise_source_message_id, revise_causal_cutoff_message_id))
        self.model_connection_calls.append(model_connection_id)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(receipt=object(), dispatch=self.dispatch, plan_reference=None)

    async def start_plan(self, reference: Any, *, session_id: str, expected_revision: int) -> Any:
        self.plan_calls.append((reference, session_id, expected_revision))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(receipt=object(), dispatch=self.dispatch, plan_reference=reference)


class _PlanService(_FakeService):
    def __init__(self, proposal: Any, *, error: Exception | None = None) -> None:
        super().__init__()
        self.proposal = proposal
        self.plan_error = error
        self.plan_calls: list[tuple[str, str, int]] = []

    async def read_plan(self, *, user_scope: str, execution_id: str, plan_revision: int) -> Any:
        self.plan_calls.append((user_scope, execution_id, plan_revision))
        if self.plan_error is not None:
            raise self.plan_error
        return self.proposal


class _PlanEditService(_PlanService):
    def __init__(self, proposal: Any, *, saved: Any = None, error: Exception | None = None) -> None:
        super().__init__(proposal, error=error)
        self.saved = saved
        self.save_calls: list[dict[str, Any]] = []

    async def save_plan_items(self, *, user_scope: str, execution_id: str, expected_revision: int, items: Any) -> Any:
        self.save_calls.append(
            {
                "user_scope": user_scope,
                "execution_id": execution_id,
                "expected_revision": expected_revision,
                "items": tuple(items),
            }
        )
        if self.plan_error is not None:
            raise self.plan_error
        return self.saved


class TestComposer:
    @pytest.mark.asyncio
    async def test_send_without_intake_reports_unavailable(self) -> None:
        service = _FakeService()
        vm = ResearchObserverViewModel(service)

        assert vm.state.composer_available is False
        vm.set_composer_text("研究问题")
        await vm.send_first_question()

        assert vm.state.composer_error_key == UNAVAILABLE_NOT_WIRED
        assert vm.state.composer_text == "研究问题"

    @pytest.mark.asyncio
    async def test_send_passes_compact_focus_once_and_clears_toggle(self) -> None:
        service = _FakeService()
        intake = _FakeIntake()
        vm = ResearchObserverViewModel(service, intake=intake)
        vm.set_composer_text("研究银行股")
        vm.set_composer_compact(True)
        vm.set_composer_compact_focus("  保留风险偏好  ")

        await vm.send_first_question()

        assert intake.compact_calls == [(True, "保留风险偏好")]
        assert vm.state.composer_compact_next is False, "整理上下文仅对本轮生效"
        assert vm.state.composer_compact_focus == ""

    @pytest.mark.asyncio
    async def test_send_first_question_uses_selected_mode_and_clears_text(self) -> None:
        service = _FakeService()
        intake = _FakeIntake(
            dispatch=SimpleNamespace(submitted=False, reason_code="mode_research_disabled", reason_params=())
        )
        vm = ResearchObserverViewModel(service, intake=intake)
        vm.set_composer_text("  研究银行股  ")
        vm.set_composer_mode("discuss")

        await vm.send_first_question()

        assert intake.question_calls == [("研究银行股", Mode.DISCUSS, None, 0, ())]
        assert vm.state.composer_text == ""
        assert vm.state.composer_pending is False
        assert vm.state.last_dispatch_reason == DispatchReasonView(code="mode_research_disabled")

    @pytest.mark.asyncio
    async def test_deep_review_toggle_is_frozen_with_first_question(self) -> None:
        intake = _FakeIntake(
            dispatch=SimpleNamespace(submitted=False, reason_code="mode_research_disabled", reason_params=())
        )
        vm = ResearchObserverViewModel(_FakeService(), intake=intake)
        vm.set_composer_text("研究银行股")
        vm.set_composer_mode("discuss")

        vm.toggle_deep_review()
        await vm.send_first_question()

        assert intake.deep_review_calls == [True]
        assert vm.state.deep_review_enabled is True
        assert vm.state.deep_review_frozen is True

    def test_deep_review_toggle_ignored_while_composer_pending(self) -> None:
        """首问发送中不再接受开关变更（避免状态与实际冻结不一致）。"""

        vm = ResearchObserverViewModel(_FakeService(), intake=_FakeIntake())
        vm._set_state(composer_pending=True)

        vm.toggle_deep_review()

        assert vm.state.deep_review_enabled is False

    @pytest.mark.asyncio
    async def test_default_closed_dispatch_reason_is_explainable(self) -> None:
        """门闩默认关闭：零派发但原因是可 i18n 的结构化状态（非自由文本）。"""

        intake = _FakeIntake(dispatch=SimpleNamespace(submitted=False, reason_code="dispatch_closed", reason_params=()))
        vm = ResearchObserverViewModel(_FakeService(), intake=intake)
        vm.set_composer_text("研究银行股")

        await vm.send_first_question()

        reason = vm.state.last_dispatch_reason
        assert reason == DispatchReasonView(code="dispatch_closed")
        assert reason is not None
        assert reason.params == ()

    @pytest.mark.asyncio
    async def test_plan_unavailable_reason_keeps_structured_params(self) -> None:
        intake = _FakeIntake(
            dispatch=SimpleNamespace(
                submitted=False,
                reason_code="plan_unavailable",
                reason_params=(("cause", "plan_not_produced"),),
            )
        )
        vm = ResearchObserverViewModel(_FakeService(), intake=intake)
        vm.set_composer_text("研究银行股")
        vm.set_composer_mode("execute")

        await vm.send_first_question()

        assert vm.state.last_dispatch_reason == DispatchReasonView(
            code="plan_unavailable",
            params=(("cause", "plan_not_produced"),),
        )

    @pytest.mark.asyncio
    async def test_empty_question_is_not_submitted(self) -> None:
        intake = _FakeIntake()
        vm = ResearchObserverViewModel(_FakeService(), intake=intake)
        vm.set_composer_text("   ")

        await vm.send_first_question()

        assert intake.question_calls == []
        assert vm.state.composer_error_key == "agent_research_empty_draft"

    def test_unknown_mode_is_ignored(self) -> None:
        vm = ResearchObserverViewModel(_FakeService(), intake=_FakeIntake())

        vm.set_composer_mode("autopilot")

        assert vm.state.composer_mode == "execute"

    @pytest.mark.asyncio
    async def test_start_plan_requires_visible_reference(self) -> None:
        intake = _FakeIntake()
        vm = ResearchObserverViewModel(_FakeService(), intake=intake)

        await vm.start_confirmed_plan()

        assert intake.plan_calls == []
        assert vm.state.composer_error_key == "agent_research_plan_missing"

    @pytest.mark.asyncio
    async def test_start_plan_uses_visible_reference_and_revision(self) -> None:
        intake = _FakeIntake(dispatch=SimpleNamespace(submitted=True, reason=None))
        vm = ResearchObserverViewModel(_FakeService(), intake=intake)
        vm._set_state(plan_reference=("execution-0", 2), session_id="s-1", session_draft_revision=4)

        await vm.start_confirmed_plan()

        reference, session_id, revision = intake.plan_calls[0]
        assert (reference.execution_id, reference.plan_revision) == ("execution-0", 2)
        assert (session_id, revision) == ("s-1", 4)
        assert vm.state.last_dispatch_reason is None

    @pytest.mark.asyncio
    async def test_load_plan_preview_projects_steps(self) -> None:
        proposal = SimpleNamespace(
            items=(
                SimpleNamespace(id="s1", content="步骤一", depends_on=()),
                SimpleNamespace(id="s2", content="步骤二", depends_on=("s1",)),
            )
        )
        service = _PlanService(proposal)
        vm = ResearchObserverViewModel(service)

        await vm.load_plan_preview("execution-0", 1)

        assert [(step.step_id, step.content) for step in vm.state.plan_steps] == [
            ("s1", "步骤一"),
            ("s2", "步骤二"),
        ]
        assert vm.state.plan_reference == ("execution-0", 1)

    @pytest.mark.asyncio
    async def test_save_plan_edit_cas_saves_and_projects_saved_revision(self) -> None:
        proposal = SimpleNamespace(items=(SimpleNamespace(id="s1", content="旧步骤", depends_on=()),))
        saved = SimpleNamespace(
            items=(SimpleNamespace(id="s1", content="新步骤", depends_on=(), status="pending"),),
            plan_revision=3,
        )
        service = _PlanEditService(proposal, saved=saved)
        vm = ResearchObserverViewModel(service)
        await vm.load_plan_preview("execution-0", 2)

        vm.begin_plan_edit()
        vm.update_plan_edit_step(0, content="新步骤")
        await vm.save_plan_edit()

        assert service.save_calls == [
            {
                "user_scope": LOCAL_DESKTOP_USER_SCOPE,
                "execution_id": "execution-0",
                "expected_revision": 2,
                "items": (
                    PlanItemSnapshot(
                        id="s1",
                        content="新步骤",
                        status="pending",
                        active_form="",
                        parent_id=None,
                        depends_on=(),
                    ),
                ),
            }
        ]
        assert vm.state.plan_reference == ("execution-0", 3)
        assert vm.state.plan_editing is False
        assert vm.state.plan_steps[0].content == "新步骤"

    @pytest.mark.asyncio
    async def test_save_plan_edit_rejects_blank_content_and_unknown_dependency(self) -> None:
        proposal = SimpleNamespace(
            items=(
                SimpleNamespace(id="s1", content="步骤一", depends_on=()),
                SimpleNamespace(id="s2", content="步骤二", depends_on=("s1",)),
            )
        )
        service = _PlanEditService(proposal, saved=proposal)
        vm = ResearchObserverViewModel(service)
        await vm.load_plan_preview("execution-0", 1)
        vm.begin_plan_edit()

        vm.update_plan_edit_step(0, content="  ")
        await vm.save_plan_edit()
        assert vm.state.plan_edit_error_key == "agent_research_plan_edit_empty"

        vm.update_plan_edit_step(0, content="步骤一")
        vm.update_plan_edit_step(1, depends_text="s1, missing")
        await vm.save_plan_edit()
        assert vm.state.plan_edit_error_key == "agent_research_plan_edit_dep_unknown"
        assert service.save_calls == []

    @pytest.mark.asyncio
    async def test_save_plan_edit_surfaces_conflict_code(self) -> None:
        proposal = SimpleNamespace(items=(SimpleNamespace(id="s1", content="步骤一", depends_on=()),))
        service = _PlanEditService(proposal, saved=proposal)
        vm = ResearchObserverViewModel(service)
        await vm.load_plan_preview("execution-0", 1)
        service.plan_error = _FakeError("REVISION_CONFLICT")
        vm.begin_plan_edit()

        await vm.save_plan_edit()

        assert vm.state.plan_edit_error_code == "REVISION_CONFLICT"
        assert vm.state.plan_save_pending is False
        assert vm.state.plan_editing is True, "冲突不得静默丢弃用户编辑"

    @pytest.mark.asyncio
    async def test_save_plan_edit_rejects_dependency_cycle(self) -> None:
        proposal = SimpleNamespace(
            items=(
                SimpleNamespace(id="s1", content="步骤一", depends_on=()),
                SimpleNamespace(id="s2", content="步骤二", depends_on=("s1",)),
            )
        )
        service = _PlanEditService(proposal, saved=proposal)
        vm = ResearchObserverViewModel(service)
        await vm.load_plan_preview("execution-0", 1)
        vm.begin_plan_edit()

        vm.update_plan_edit_step(0, depends_text="s2")
        await vm.save_plan_edit()

        assert vm.state.plan_edit_error_key == "agent_research_plan_edit_cycle"
        assert service.save_calls == [], "成环计划不得发往服务端"

    @pytest.mark.asyncio
    async def test_save_plan_edit_rejects_when_preview_changed_since_begin(self) -> None:
        proposal = SimpleNamespace(items=(SimpleNamespace(id="s1", content="步骤一", depends_on=()),))
        service = _PlanEditService(proposal, saved=proposal)
        vm = ResearchObserverViewModel(service)
        await vm.load_plan_preview("execution-0", 1)
        vm.begin_plan_edit()

        # 编辑期间预览被并发刷新为更新的计划版：不得以旧内容覆盖新计划。
        vm._set_state(plan_reference=("execution-0", 2))
        await vm.save_plan_edit()

        assert vm.state.plan_edit_error_key == "agent_research_plan_edit_stale"
        assert service.save_calls == []
        assert vm.state.plan_editing is True, "拒绝后保留编辑内容，交由用户重载"

    @pytest.mark.asyncio
    async def test_refresh_session_switch_clears_plan_edit_state(self) -> None:
        proposal = SimpleNamespace(items=(SimpleNamespace(id="s1", content="步骤一", depends_on=()),))
        service = _PlanEditService(proposal, saved=proposal)
        vm = ResearchObserverViewModel(service)
        await vm.refresh(session_id="s-1")
        await vm.load_plan_preview("execution-0", 1)
        vm.begin_plan_edit()
        assert vm.state.plan_editing is True

        await vm.refresh(session_id="s-2")

        assert vm.state.plan_editing is False
        assert vm.state.plan_edit_steps == ()
        assert vm.state.plan_edit_base is None
        assert vm.state.plan_reference is None

    @pytest.mark.asyncio
    async def test_load_plan_preview_keeps_error_and_empty_steps(self) -> None:
        service = _PlanService(None, error=_FakeError("PERSISTENCE_UNAVAILABLE"))
        vm = ResearchObserverViewModel(service)

        await vm.load_plan_preview("execution-0", 1)

        assert vm.state.plan_steps == ()
        assert vm.state.plan_reference is None
        assert vm.state.plan_error_key == "PERSISTENCE_UNAVAILABLE"


class _FakeCatalog:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.identity = MCPServiceIdentity(service_id="svc-quote", config_version=1)
        self.other = MCPServiceIdentity(service_id="svc-news", config_version=2)

    async def list_services(self) -> tuple[Any, ...]:
        if self.error is not None:
            raise self.error
        return (
            SimpleNamespace(identity=self.identity, display_name="行情服务"),
            SimpleNamespace(identity=self.other, display_name="新闻服务"),
        )


class TestMCPResearchScope:
    @pytest.mark.asyncio
    async def test_scope_options_loaded_and_selection_forwarded(self) -> None:
        catalog = _FakeCatalog()
        intake = _FakeIntake()
        vm = ResearchObserverViewModel(_FakeService(), intake=intake, mcp_catalog=catalog)
        await vm.load_mcp_scope()

        assert vm.state.mcp_scope_available is True
        assert vm.state.mcp_scope_options == (
            (catalog.identity.stable_key(), "行情服务"),
            (catalog.other.stable_key(), "新闻服务"),
        )

        vm.toggle_mcp_scope(catalog.identity.stable_key())
        vm.set_composer_text("研究问题")
        await vm.send_first_question()

        assert intake.question_calls[0][4] == (catalog.identity,)

    @pytest.mark.asyncio
    async def test_catalog_failure_is_reported_not_empty_success(self) -> None:
        vm = ResearchObserverViewModel(
            _FakeService(), intake=_FakeIntake(), mcp_catalog=_FakeCatalog(error=RuntimeError("boom"))
        )

        await vm.load_mcp_scope()

        assert vm.state.mcp_scope_error_key == "agent_research_mcp_scope_error"
        assert vm.state.mcp_scope_options == ()

    @pytest.mark.asyncio
    async def test_selection_dropped_when_catalog_changes(self) -> None:
        catalog = _FakeCatalog()
        vm = ResearchObserverViewModel(_FakeService(), intake=_FakeIntake(), mcp_catalog=catalog)
        await vm.load_mcp_scope()
        vm.toggle_mcp_scope(catalog.identity.stable_key())

        catalog.identity = MCPServiceIdentity(service_id="svc-new", config_version=1)
        await vm.load_mcp_scope()

        assert vm.state.mcp_scope_selected == ()


class _MainTurnIntake:
    def __init__(
        self,
        *,
        answer: str = "直答",
        plan_reference: Any = None,
        has_result: bool = True,
        discussion_answer_text: str | None = None,
        error: Exception | None = None,
    ) -> None:
        self._answer = answer
        self._plan_reference = plan_reference
        self._has_result = has_result
        self._discussion_answer_text = discussion_answer_text
        self._error = error

    async def start_question(self, text: str, **kwargs: Any) -> Any:
        if self._error is not None:
            raise self._error
        return SimpleNamespace(
            receipt=object(),
            dispatch=SimpleNamespace(submitted=False, reason="mode_research_disabled"),
            plan_reference=None,
            main_turn=SimpleNamespace(
                outcome=SimpleNamespace(
                    result=SimpleNamespace(body_text=self._answer) if self._has_result else None,
                    discussion_answer_text=self._discussion_answer_text,
                ),
                plan_reference=self._plan_reference,
            ),
        )

    async def start_plan(self, reference: Any, **kwargs: Any) -> Any:
        raise AssertionError("not used")


class TestMainTurnComposer:
    @pytest.mark.asyncio
    async def test_send_surfaces_main_turn_answer(self) -> None:
        vm = ResearchObserverViewModel(_FakeService(), intake=_MainTurnIntake())
        vm.set_composer_text("解释量价背离")

        await vm.send_first_question()

        assert vm.state.last_answer_text == "直答"
        assert vm.state.last_dispatch_reason is None
        assert vm.state.composer_text == ""

    @pytest.mark.asyncio
    async def test_send_surfaces_plan_reference_from_main_turn(self) -> None:
        reference = SimpleNamespace(execution_id="execution-0", plan_revision=2)
        vm = ResearchObserverViewModel(_FakeService(), intake=_MainTurnIntake(plan_reference=reference))
        vm.set_composer_text("出计划")
        vm.set_composer_mode("plan")

        await vm.send_first_question()

        assert vm.state.plan_reference == ("execution-0", 2)

    @pytest.mark.asyncio
    async def test_discuss_answer_without_round_result_surfaces_persisted_text(self) -> None:
        """讨论直答不产出轮绑定成果：结论区取循环已确认落库的答复文本。"""

        vm = ResearchObserverViewModel(
            _FakeService(),
            intake=_MainTurnIntake(has_result=False, discussion_answer_text="讨论结论正文"),
        )
        vm.set_composer_text("解释量价背离")
        vm.set_composer_mode("discuss")

        await vm.send_first_question()

        assert vm.state.last_answer_text == "讨论结论正文"
        assert vm.state.composer_error_key is None

    @pytest.mark.asyncio
    async def test_non_answer_outcome_keeps_answer_empty(self) -> None:
        """澄清/计划等无答复终态不伪造结论文本。"""

        vm = ResearchObserverViewModel(_FakeService(), intake=_MainTurnIntake(has_result=False))
        vm.set_composer_text("量化一下")

        await vm.send_first_question()

        assert vm.state.last_answer_text == ""

    @pytest.mark.asyncio
    async def test_send_failure_keeps_answer_empty_and_reports_error(self) -> None:
        vm = ResearchObserverViewModel(
            _FakeService(),
            intake=_MainTurnIntake(error=RuntimeError("boom")),
        )
        vm.set_composer_text("解释量价背离")

        await vm.send_first_question()

        assert vm.state.last_answer_text == ""
        assert vm.state.composer_error_key == "RuntimeError"


def _hit(session_id: str) -> Any:
    """历史命中替身：列表只依赖 session_id。"""

    return SimpleNamespace(session_id=session_id)


class TestSessionListAndMetadata:
    """W-14: 会话列表（标题/时间/状态）与元数据动作入口（只读列表 + CAS 写入）。"""

    @pytest.mark.asyncio
    async def test_load_sessions_dedupes_newest_first_and_projects_metadata(self) -> None:
        service = _FakeService(
            hits=(_hit("s-2"), _hit("s-1"), _hit("s-2")),
            session_reads={
                "s-2": _session_read(title="研究 B", revision=5, archived=True),
                "s-1": _session_read(title="研究 A", revision=4, cleaned_at="2026-11-17T06:00:00.000000Z"),
            },
        )
        vm = ResearchObserverViewModel(service)

        await vm.load_sessions()

        state = vm.state
        assert [item.session_id for item in state.sessions] == ["s-2", "s-1"]
        assert [item.title for item in state.sessions] == ["研究 B", "研究 A"]
        assert state.sessions[0].revision == 5
        assert state.sessions[0].status_key == SESSION_STATUS_ARCHIVED
        assert state.sessions[1].status_key == SESSION_STATUS_CLEANED
        assert state.sessions_loading is False
        assert state.sessions_error_code is None
        # 列表按历史最新优先、扫描上限封顶；逐会话仅 limit=1 的轻量摘要读取。
        assert service.search_calls[0][0].scope == "all_saved"
        assert service.search_calls[0][0].limit == 50
        assert [call[0].session_id for call in service.read_calls] == ["s-2", "s-1"]
        assert all(call[0].limit == 1 for call in service.read_calls)

    @pytest.mark.asyncio
    async def test_load_sessions_marks_failed_read_unknown_instead_of_faking(self) -> None:
        service = _FakeService(
            hits=(_hit("s-2"), _hit("s-1")),
            session_reads={"s-1": _session_read(title="研究 A")},
            read_errors={"s-2": _FakeError("PERSISTENCE_UNAVAILABLE")},
        )
        vm = ResearchObserverViewModel(service)

        await vm.load_sessions()

        failed, ok = vm.state.sessions
        assert failed.status_unknown is True
        assert failed.title is None
        assert failed.revision is None
        assert failed.status_key == SESSION_STATUS_UNKNOWN
        assert ok.status_key == SESSION_STATUS_ACTIVE
        assert vm.state.sessions_error_code == "PERSISTENCE_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_load_sessions_search_failure_reports_code_and_leaves_list_empty(self) -> None:
        service = _FakeService(search_error=_FakeError("PERSISTENCE_UNAVAILABLE"))
        vm = ResearchObserverViewModel(service)

        await vm.load_sessions()

        assert vm.state.sessions == ()
        assert vm.state.sessions_loading is False
        assert vm.state.sessions_error_code == "PERSISTENCE_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_create_session_rejects_blank_title_without_write(self) -> None:
        service = _FakeService(hits=())
        vm = ResearchObserverViewModel(service)
        vm.set_new_session_title("   ")

        await vm.create_session()

        assert vm.state.session_action_error_key == "agent_research_session_title_required"
        assert service.change_calls == []

    @pytest.mark.asyncio
    async def test_create_session_commits_create_then_navigates_to_new_session(self) -> None:
        service = _FakeService(hits=())
        vm = ResearchObserverViewModel(service)
        vm.set_new_session_title(" 新研究 ")

        await vm.create_session()

        command = service.change_calls[0]
        assert command.action is SessionAction.CREATE
        assert command.expected_session_revision == 0
        assert command.title == "新研究"
        assert command.command.source_module == "ui"
        new_id = vm.state.session_id
        assert new_id is not None
        assert new_id.startswith("ui-session-")
        assert vm.state.sessions[0].session_id == new_id
        assert vm.state.sessions[0].title == "新研究"
        assert vm.state.new_session_title == ""

    @pytest.mark.asyncio
    async def test_rename_uses_list_revision_and_sends_title(self) -> None:
        service = _FakeService(
            hits=(_hit("s-1"),),
            session_reads={"s-1": _session_read(title="研究 A", revision=4)},
        )
        vm = ResearchObserverViewModel(service)
        await vm.load_sessions()

        vm.begin_rename("s-1")
        assert vm.state.rename_text == "研究 A"
        vm.set_rename_text("研究 A·改")
        await vm.commit_rename()

        command = service.change_calls[0]
        assert command.action is SessionAction.RENAME
        assert command.expected_session_revision == 4
        assert command.title == "研究 A·改"
        assert vm.state.rename_target_session_id is None
        assert vm.state.rename_text == ""

    @pytest.mark.asyncio
    async def test_rename_rejects_blank_title_and_unknown_revision(self) -> None:
        service = _FakeService(
            hits=(_hit("s-1"),),
            session_reads={"s-1": _session_read(title="研究 A", revision=0)},
        )
        vm = ResearchObserverViewModel(service)
        await vm.load_sessions()

        vm.begin_rename("s-1")
        vm.set_rename_text("   ")
        await vm.commit_rename()
        assert vm.state.session_action_error_key == "agent_research_session_title_required"

        vm.set_rename_text("研究 A·改")
        await vm.commit_rename()
        assert vm.state.session_action_error_key == "agent_research_session_revision_unknown"
        assert service.change_calls == []

    @pytest.mark.asyncio
    async def test_pin_and_archive_forward_metadata_actions(self) -> None:
        service = _FakeService(
            hits=(_hit("s-1"),),
            session_reads={"s-1": _session_read(title="研究 A", revision=4)},
        )
        vm = ResearchObserverViewModel(service)
        await vm.load_sessions()

        await vm.pin_session("s-1")
        await vm.archive_session("s-1")

        assert [call.action for call in service.change_calls] == [SessionAction.PIN, SessionAction.ARCHIVE]
        assert all(call.expected_session_revision == 4 for call in service.change_calls)

    @pytest.mark.asyncio
    async def test_metadata_failure_reports_code_and_releases_pending(self) -> None:
        service = _FakeService(
            hits=(_hit("s-1"),),
            session_reads={"s-1": _session_read(title="研究 A", revision=4)},
            change_error=_FakeError("REVISION_CONFLICT"),
        )
        vm = ResearchObserverViewModel(service)
        await vm.load_sessions()

        await vm.pin_session("s-1")

        assert vm.state.session_action_error_code == "REVISION_CONFLICT"
        assert vm.state.session_action_pending is False
        assert vm.state.last_error_code == "REVISION_CONFLICT"

    @pytest.mark.asyncio
    async def test_switch_session_clears_session_scoped_draft_and_keeps_answer_drafts(self) -> None:
        service = _FakeService(
            hits=(_hit("s-1"),),
            session_reads={
                "s-1": _session_read(title="研究 A"),
                "s-2": _session_read(title="研究 B"),
            },
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.set_composer_text("未发送的首问")
        vm.set_answer_draft("d-1", "答复草稿")

        await vm.open_session("s-2")

        assert vm.state.session_id == "s-2"
        assert vm.state.session_title == "研究 B"
        assert vm.state.composer_text == "", "切换会话不得把上一会话的首问草稿串到新会话"
        assert vm.state.draft_for("d-1") == "答复草稿", "按决定身份保存的答复草稿不应被会话切换清空"

    @pytest.mark.asyncio
    async def test_no_session_refresh_clears_session_scoped_state_but_keeps_first_question_draft(self) -> None:
        service = _FakeService(hits=())
        vm = ResearchObserverViewModel(service)
        vm.set_composer_text("草稿")

        await vm.refresh()

        assert vm.state.session_id is None
        assert vm.state.session_title is None
        assert vm.state.session_revision == 0
        assert vm.state.rename_target_session_id is None
        assert vm.state.composer_text == "草稿"


class _EventsService(_FakeService):
    """持久事件读取替身：按 after_seq 增量返回（重复调用幂等）。"""

    def __init__(self, events: tuple[Any, ...]) -> None:
        super().__init__()
        self.events = events
        self.event_calls: list[Any] = []

    async def read_events(self, query: Any) -> Any:
        self.event_calls.append(query)
        remaining = tuple(event for event in self.events if event.session_seq > query.after_seq)
        page = remaining[: query.limit]
        last_seq = page[-1].session_seq if page else query.after_seq
        return SimpleNamespace(events=page, last_seq=last_seq, has_more=False)


def _stream_event(sequence: int, text: str) -> Any:
    return SimpleNamespace(kind="text_delta", sequence=sequence, text_delta=text)


class TestStreamingAndCatchUp:
    """W-13：增量合并顺序、synthetic 标记与返焦/重连权威补齐。"""

    @pytest.mark.asyncio
    async def test_stream_fragments_merge_in_sequence_and_keep_synthetic_separate(self) -> None:
        vm = ResearchObserverViewModel(_FakeService())
        await vm.refresh()

        vm.apply_stream_event(_stream_event(2, "世界"))
        vm.apply_stream_event(_stream_event(1, "你好"))
        vm.apply_stream_event(_stream_event(1, "你好"))  # 重复序号幂等
        vm.apply_stream_text("正在生成…", sequence=3, synthetic=True)

        state = vm.state
        assert [fragment.sequence for fragment in state.stream_fragments] == [1, 2, 3]
        assert state.stream_text == "你好世界", "合成片段不得混入真实模型正文"
        assert state.stream_synthetic_visible is True
        assert state.progress.doing_key == PROGRESS_DOING_STREAMING
        assert state.progress.next_key == PROGRESS_NEXT_WAIT

    def test_stream_unknown_session_keeps_progress_unknown(self) -> None:
        vm = ResearchObserverViewModel(_FakeService())
        vm.apply_stream_text("增量")

        assert vm.state.stream_text == "增量"
        assert vm.state.progress == ProgressSummaryView(), "未读到会话时进度四项必须显式未知（R21）"
        assert vm.state.progress.doing_key == PROGRESS_UNKNOWN_KEY

    @pytest.mark.asyncio
    async def test_non_text_events_ignored_and_auto_sequence_and_reset(self) -> None:
        vm = ResearchObserverViewModel(_FakeService())
        await vm.refresh()

        vm.apply_stream_event(SimpleNamespace(kind="finish", sequence=9))
        assert vm.state.stream_fragments == (), "终止/工具事件不产生文本片段"

        vm.apply_stream_text("甲")
        vm.apply_stream_text("乙")
        assert [fragment.sequence for fragment in vm.state.stream_fragments] == [1, 2]

        vm.reset_stream()
        assert vm.state.stream_fragments == ()
        assert vm.state.stream_text == ""
        assert vm.state.stream_synthetic_visible is False
        assert vm.state.progress.doing_key == PROGRESS_DOING_RUNNING

    @pytest.mark.asyncio
    async def test_stream_hub_updates_state_within_100ms(self) -> None:
        """F-02：主回合/叶流事件经 Hub 在 100ms 内落到 stream_text。"""

        hub = SessionStreamHub()
        vm = ResearchObserverViewModel(_FakeService(), stream_hub=hub)
        await vm.refresh()

        hub.publish("s-1", SessionStreamEvent(kind="text_delta", text_delta="实时输出"))
        await asyncio.sleep(0.1)

        assert vm.state.stream_text == "实时输出"
        vm._stop_stream_watch()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_main_turn_sdk_delta_reaches_state_within_100ms(self) -> None:
        """F-02：主回合 SDK PartDeltaEvent 经投影 + Hub 在 100ms 内落到 stream_text。"""

        hub = SessionStreamHub()
        vm = ResearchObserverViewModel(_FakeService(), stream_hub=hub)
        await vm.refresh()
        handler = build_sdk_event_stream_handler(lambda event: hub.publish("s-1", event))

        async def _stream() -> Any:
            yield PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="主回合增量"))

        await handler(None, _stream())
        await asyncio.sleep(0.1)

        assert vm.state.stream_text == "主回合增量"
        vm._stop_stream_watch()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_stream_hub_batches_deltas_and_shows_tool_name(self) -> None:
        """F-02：50ms 内的多个 text_delta 合并为一次 state 更新，并显示当前工具名。"""

        hub = SessionStreamHub()
        vm = ResearchObserverViewModel(_FakeService(), stream_hub=hub)
        await vm.refresh()

        hub.publish("s-1", SessionStreamEvent(kind="tool_call", tool_name="web_search"))
        hub.publish("s-1", SessionStreamEvent(kind="text_delta", text_delta="你"))
        hub.publish("s-1", SessionStreamEvent(kind="text_delta", text_delta="好"))
        await asyncio.sleep(0.1)

        assert vm.state.stream_text == "你好"
        assert vm.state.stream_tool_name == "web_search"
        assert len(vm.state.stream_fragments) == 1, "批合并不得为每个 token 生成片段/重绘"
        vm._stop_stream_watch()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_stream_hub_reset_clears_old_attempt_text(self) -> None:
        """F-02：重试取代旧 attempt 时先清空旧分片，不拼接脏片段。"""

        hub = SessionStreamHub()
        vm = ResearchObserverViewModel(_FakeService(), stream_hub=hub)
        await vm.refresh()

        hub.publish("s-1", SessionStreamEvent(kind="text_delta", text_delta="旧尝试"))
        await asyncio.sleep(0.1)
        assert vm.state.stream_text == "旧尝试"

        hub.publish("s-1", SessionStreamEvent(kind="reset"))
        hub.publish("s-1", SessionStreamEvent(kind="text_delta", text_delta="新尝试"))
        await asyncio.sleep(0.1)

        assert vm.state.stream_text == "新尝试"
        vm._stop_stream_watch()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_stream_hub_thinking_and_compaction_are_temporary_channels(self) -> None:
        """F-06：思考摘要/压缩提示只进临时通道，回合结束即清空（不入历史，E4）。"""

        hub = SessionStreamHub()
        vm = ResearchObserverViewModel(_FakeService(), stream_hub=hub)
        await vm.refresh()

        hub.publish("s-1", SessionStreamEvent(kind="thinking_summary", text_delta="先想"))
        hub.publish("s-1", SessionStreamEvent(kind="thinking_summary", text_delta="再想"))
        hub.publish(
            "s-1",
            SessionStreamEvent(kind="compaction_start", compaction_reason="threshold", messages_before=8),
        )
        await asyncio.sleep(0.1)

        assert vm.state.stream_thinking_summary == "先想再想"
        assert vm.state.stream_text == "", "思考摘要不得混入可见正文"
        assert vm.state.stream_fragments == (), "临时通道不得生成历史片段"
        assert vm.state.stream_compaction_kind == "compaction_start"
        assert vm.state.stream_compaction_reason == "threshold"
        assert vm.state.stream_compaction_messages_before == 8

        hub.publish(
            "s-1",
            SessionStreamEvent(
                kind="compaction_end",
                compaction_reason="threshold",
                messages_before=8,
                messages_after=3,
            ),
        )
        await asyncio.sleep(0.1)

        assert vm.state.stream_compaction_kind == "compaction_end"
        assert vm.state.stream_compaction_messages_before == 8
        assert vm.state.stream_compaction_messages_after == 3

        hub.publish("s-1", SessionStreamEvent(kind="finish"))
        await asyncio.sleep(0.1)

        assert vm.state.stream_thinking_summary == ""
        assert vm.state.stream_compaction_kind is None
        assert vm.state.stream_compaction_reason is None
        assert vm.state.stream_compaction_messages_before is None
        assert vm.state.stream_compaction_messages_after is None
        vm._stop_stream_watch()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_zero_reduction_compaction_end_clears_notice_silently(self) -> None:
        """ERR-11c：零缩减的压缩结束（before >= after）不弹「正在整理」干扰横幅。"""

        hub = SessionStreamHub()
        vm = ResearchObserverViewModel(_FakeService(), stream_hub=hub)
        await vm.refresh()

        hub.publish(
            "s-1",
            SessionStreamEvent(kind="compaction_start", compaction_reason="threshold", messages_before=8),
        )
        await asyncio.sleep(0.1)
        assert vm.state.stream_compaction_kind == "compaction_start"

        hub.publish(
            "s-1",
            SessionStreamEvent(
                kind="compaction_end",
                compaction_reason="threshold",
                messages_before=8,
                messages_after=8,
                compaction_handler="SlidingWindowCompaction",
            ),
        )
        await asyncio.sleep(0.1)

        assert vm.state.stream_compaction_kind is None
        assert vm.state.stream_compaction_reason is None
        assert vm.state.stream_compaction_messages_before is None
        assert vm.state.stream_compaction_messages_after is None
        vm._stop_stream_watch()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_lightweight_compaction_end_clears_notice_silently(self) -> None:
        """BUG-04：零成本轻量清理（去重/清工具结果）即使真的缩减也不弹重型横幅。"""

        hub = SessionStreamHub()
        vm = ResearchObserverViewModel(_FakeService(), stream_hub=hub)
        await vm.refresh()

        hub.publish(
            "s-1",
            SessionStreamEvent(kind="compaction_start", compaction_reason="threshold", messages_before=8),
        )
        await asyncio.sleep(0.1)

        hub.publish(
            "s-1",
            SessionStreamEvent(
                kind="compaction_end",
                compaction_reason="threshold",
                messages_before=8,
                messages_after=6,
                compaction_handler="deduplicate_file_reads",
            ),
        )
        await asyncio.sleep(0.1)

        assert vm.state.stream_compaction_kind is None
        assert vm.state.stream_compaction_reason is None
        assert vm.state.stream_compaction_messages_before is None
        assert vm.state.stream_compaction_messages_after is None
        vm._stop_stream_watch()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_heavy_compaction_end_shows_notice(self) -> None:
        """重型摘要压缩真实缩减历史时必须保留「正在整理」提示。"""

        hub = SessionStreamHub()
        vm = ResearchObserverViewModel(_FakeService(), stream_hub=hub)
        await vm.refresh()

        hub.publish(
            "s-1",
            SessionStreamEvent(
                kind="compaction_end",
                compaction_reason="threshold",
                messages_before=8,
                messages_after=3,
                compaction_handler="summarizing",
            ),
        )
        await asyncio.sleep(0.1)

        assert vm.state.stream_compaction_kind == "compaction_end"
        assert vm.state.stream_compaction_messages_before == 8
        assert vm.state.stream_compaction_messages_after == 3
        vm._stop_stream_watch()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_thinking_deltas_are_batched_into_single_state_update(self) -> None:
        """K-S02：思考摘要走 50ms 批合并，逐 token 不得触发同步重绘（否则 O(N²) 卡 UI）。"""

        hub = SessionStreamHub()
        vm = ResearchObserverViewModel(_FakeService(), stream_hub=hub)
        await vm.refresh()

        updates: list[str] = []
        original_set_state = vm._set_state

        def _counting_set_state(**changes: Any) -> None:
            if "stream_thinking_summary" in changes:
                updates.append(changes["stream_thinking_summary"])
            original_set_state(**changes)

        vm._set_state = _counting_set_state  # type: ignore[method-assign]  # 测试计数器

        for token in "思考流批合并验证":
            hub.publish("s-1", SessionStreamEvent(kind="thinking_summary", text_delta=token))
        await asyncio.sleep(0.1)

        assert vm.state.stream_thinking_summary == "思考流批合并验证"
        assert updates == ["思考流批合并验证"], "一个批窗口内只允许一次 state 更新"
        vm._stop_stream_watch()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_wildcard_stream_adopts_only_main_turn_session(self) -> None:
        """F-02：新会话未知 id 时只采纳主回合事件，避免误采纳其他会话的叶流。"""

        hub = SessionStreamHub()
        vm = ResearchObserverViewModel(_FakeService(), stream_hub=hub)
        vm._start_stream_watch(None)

        hub.publish(
            "s-other",
            SessionStreamEvent(kind="text_delta", text_delta="别的叶", session_id="s-other", source="leaf"),
        )
        hub.publish(
            "s-new",
            SessionStreamEvent(kind="text_delta", text_delta="主回合", session_id="s-new", source="main_turn"),
        )
        hub.publish(
            "s-new",
            SessionStreamEvent(kind="text_delta", text_delta="本会话叶", session_id="s-new", source="leaf"),
        )
        hub.publish(
            "s-other",
            SessionStreamEvent(kind="text_delta", text_delta="别的叶2", session_id="s-other", source="leaf"),
        )
        await asyncio.sleep(0.1)

        assert vm.state.stream_text == "主回合本会话叶"
        vm._stop_stream_watch()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_catch_up_uses_persisted_events_and_is_idempotent(self) -> None:
        service = _EventsService(
            (SimpleNamespace(session_seq=5), SimpleNamespace(session_seq=9)),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.apply_stream_text("临时增量", sequence=4)

        await vm.catch_up()

        assert vm.state.authoritative_seq == 9
        assert vm.state.stream_text == "", "持久事件确认更新后，内存增量由权威快照取代"
        messages_after_first = vm.state.messages

        await vm.catch_up()

        assert vm.state.authoritative_seq == 9, "重复返焦不得推进水位或重复应用事件"
        assert vm.state.messages == messages_after_first
        assert vm.state.last_catch_up_error_code is None
        assert len(service.event_calls) >= 2, "每次返焦都按水位重新核对持久事件"

    @pytest.mark.asyncio
    async def test_catch_up_reports_error_without_faking_success(self) -> None:
        vm = ResearchObserverViewModel(_FailingEventsService())
        await vm.refresh()

        await vm.catch_up()

        assert vm.state.authoritative_seq == 0
        assert vm.state.last_catch_up_error_code == "PERSISTENCE_UNAVAILABLE"


class _FailingEventsService(_FakeService):
    """事件读取失败的替身：如实报码，不伪装成已核水位。"""

    async def read_events(self, query: Any) -> Any:
        raise _FakeError("PERSISTENCE_UNAVAILABLE")


async def _wait_until(predicate: Any, *, timeout: float) -> bool:
    """轮询等待状态变化（测试实时同步的端到端时延）。"""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def _cancel_and_assert_closed(watch: Any, service: Any) -> None:
    """取消订阅并验证取消传播 + 迭代器关闭（不留后台订阅）。"""

    watch.cancel()
    with pytest.raises(asyncio.CancelledError) as exc_info:
        await watch
    assert isinstance(exc_info.value, asyncio.CancelledError)
    assert service.closed is True


class _LiveEventsService(_FakeService):
    """持久观察替身：队列驱动事件 + 可变首读（模拟 DAO 写入后事件到达）。"""

    def __init__(self, *, read: Any | None = None) -> None:
        super().__init__(read=read)
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.observe_calls: list[tuple[str, str, int]] = []
        self.closed = False

    def observe_session(
        self,
        session_id: str,
        *,
        user_scope: str,
        after_seq: int = 0,
        poll_interval_s: float = 0.25,
    ) -> Any:
        self.observe_calls.append((session_id, user_scope, after_seq))

        async def _events() -> Any:
            try:
                while True:
                    event = await self.queue.get()
                    if event is None:
                        return
                    yield event
            finally:
                self.closed = True

        return _events()


class TestLiveSync:
    """F-08：观察层打开期间持久事件 → 权威刷新（≤300ms，取消传播，零副作用）。"""

    @pytest.mark.asyncio
    async def test_live_event_refreshes_state_within_500ms(self) -> None:
        service = _LiveEventsService()
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        assert vm.state.session_title == "研究 A"

        watch = asyncio.create_task(vm.watch_live_events())
        await asyncio.sleep(0.01)
        service.read = _session_read(title="研究 B")  # 模拟 DAO 写入后的新快照
        service.queue.put_nowait(SimpleNamespace(session_seq=1))

        assert await _wait_until(lambda: vm.state.session_title == "研究 B", timeout=0.5)
        assert vm.state.session_title == "研究 B"
        assert service.observe_calls == [("s-1", LOCAL_DESKTOP_USER_SCOPE, 0)]

        await _cancel_and_assert_closed(watch, service)

    @pytest.mark.asyncio
    async def test_no_session_has_zero_side_effects(self) -> None:
        service = _LiveEventsService()
        vm = ResearchObserverViewModel(service)

        await vm.watch_live_events()

        assert service.observe_calls == [], "无会话不得建立持久订阅"
        assert vm.state.session_id is None

    @pytest.mark.asyncio
    async def test_missing_observer_port_returns_without_background_task(self) -> None:
        vm = ResearchObserverViewModel(_FakeService())
        await vm.refresh()

        await vm.watch_live_events()

        assert vm.state.session_id == "s-1", "未接线观察端口时保持既有快照与手动刷新行为"

    @pytest.mark.asyncio
    async def test_active_execution_triggers_decision_refresh_hook(self) -> None:
        service = _LiveEventsService()  # 默认首读含 running 执行
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        assert vm.state.has_active_executions is True
        calls: list[int] = []

        watch = asyncio.create_task(vm.watch_live_events(on_activity=lambda: calls.append(1)))
        await asyncio.sleep(0.01)
        service.queue.put_nowait(SimpleNamespace(session_seq=1))

        assert await _wait_until(lambda: bool(calls), timeout=0.5), "有活跃执行时应同步刷新决定中心"
        assert calls == [1]
        await _cancel_and_assert_closed(watch, service)

    @pytest.mark.asyncio
    async def test_live_refresh_keeps_inflight_stream_text(self) -> None:
        service = _LiveEventsService()
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.apply_stream_text("仍在输出")

        watch = asyncio.create_task(vm.watch_live_events())
        await asyncio.sleep(0.01)
        service.read = _session_read(revision=4)
        service.queue.put_nowait(SimpleNamespace(session_seq=1))

        assert await _wait_until(lambda: vm.state.session_revision == 4, timeout=0.5)
        assert vm.state.session_revision == 4
        assert vm.state.stream_text == "仍在输出", "实时同步不得把仍在输出的正文短暂清空"
        await _cancel_and_assert_closed(watch, service)

    @pytest.mark.asyncio
    async def test_live_refresh_clears_stream_after_execution_ends(self) -> None:
        service = _LiveEventsService()
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        vm.apply_stream_text("上一回合正文")

        watch = asyncio.create_task(vm.watch_live_events())
        await asyncio.sleep(0.01)
        service.read = _session_read(executions=(_execution(display_state="succeeded"),))
        service.queue.put_nowait(SimpleNamespace(session_seq=1))

        assert await _wait_until(lambda: vm.state.stream_text == "", timeout=0.5), "执行收尾后不得残留临时正文"
        assert vm.state.stream_fragments == ()
        await _cancel_and_assert_closed(watch, service)

    @pytest.mark.asyncio
    async def test_subscribe_failure_degrades_without_raising(self) -> None:
        class _SubscribeFails(_FakeService):
            def __init__(self) -> None:
                super().__init__()
                self.observe_calls = 0

            def observe_session(self, *_args: Any, **_kwargs: Any) -> Any:
                self.observe_calls += 1
                raise _FakeError("PERSISTENCE_UNAVAILABLE")

        service = _SubscribeFails()
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await asyncio.wait_for(vm.watch_live_events(), timeout=1)

        assert service.observe_calls == 1
        assert vm.state.session_title == "研究 A", "订阅失败不得清空既有快照或向上抛错"

    @pytest.mark.asyncio
    async def test_event_iteration_failure_degrades_and_closes_iterator(self) -> None:
        class _IterationFails(_FakeService):
            def __init__(self) -> None:
                super().__init__()
                self.closed = False

            def observe_session(self, *_args: Any, **_kwargs: Any) -> Any:
                async def _events() -> Any:
                    try:
                        raise _FakeError("PERSISTENCE_UNAVAILABLE")
                        yield  # pragma: no cover - 生成器形态，实际不会到达
                    finally:
                        self.closed = True

                return _events()

        service = _IterationFails()
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await asyncio.wait_for(vm.watch_live_events(), timeout=1)

        assert service.closed is True
        assert vm.state.session_title == "研究 A", "读取面故障应降级为手动刷新，不得清空快照"

    @pytest.mark.asyncio
    async def test_iterator_exhaustion_ends_watch_without_cancel(self) -> None:
        class _OneShot(_FakeService):
            def observe_session(self, *_args: Any, **_kwargs: Any) -> Any:
                async def _events() -> Any:
                    yield SimpleNamespace(session_seq=1)

                return _events()

        service = _OneShot()
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        service.read = _session_read(title="研究 B")

        await asyncio.wait_for(vm.watch_live_events(), timeout=1)

        assert vm.state.session_title == "研究 B"

    @pytest.mark.asyncio
    async def test_session_change_exits_watch_loop(self) -> None:
        service = _LiveEventsService()
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        assert vm.state.session_id == "s-1"

        watch = asyncio.create_task(vm.watch_live_events())
        await asyncio.sleep(0.01)
        vm._preferred_session_id = "s-2"  # 模拟观察层切到另一会话
        service.queue.put_nowait(SimpleNamespace(session_seq=1))
        service.queue.put_nowait(SimpleNamespace(session_seq=2))

        await asyncio.wait_for(watch, timeout=1)

        assert vm.state.session_id == "s-2", "切会话后旧迭代器必须退出并交由订阅方重订"
        assert service.closed is True


class TestProgressSummary:
    """W-13：首层进度四问的文案状态（含显式未知，R21）。"""

    @pytest.mark.asyncio
    async def test_running_execution_and_no_pending(self) -> None:
        vm = ResearchObserverViewModel(_FakeService(read=_session_read()))

        await vm.refresh()

        assert vm.state.progress.doing_key == PROGRESS_DOING_RUNNING
        assert vm.state.progress.waiting_key == PROGRESS_WAITING_NONE
        assert vm.state.progress.saved_key == PROGRESS_SAVED_NONE
        assert vm.state.progress.next_key == PROGRESS_NEXT_WAIT

    @pytest.mark.asyncio
    async def test_pending_decision_switches_waiting_and_next(self) -> None:
        vm = ResearchObserverViewModel(_FakeService(read=_session_read(decisions=(_decision(),))))

        await vm.refresh()

        assert vm.state.progress.waiting_key == PROGRESS_WAITING_USER
        assert vm.state.progress.next_key == PROGRESS_NEXT_ANSWER

    @pytest.mark.asyncio
    async def test_saved_artifacts_are_reported(self) -> None:
        vm = ResearchObserverViewModel(_FakeService(read=_session_read(artifacts=(_artifact(),))))

        await vm.refresh()

        assert vm.state.progress.saved_key == PROGRESS_SAVED_ARTIFACTS


class _RecordingViewStore:
    """注入式现场存储替身：记录调用并返回固定现场。"""

    def __init__(self) -> None:
        self.saved: list[tuple[str, str, ObservationViewState]] = []
        self.loaded: list[tuple[str, str]] = []
        self.restore: ObservationViewState | None = None

    def save(self, session_id: str, execution_id: str, view: ObservationViewState) -> None:
        self.saved.append((session_id, execution_id, view))

    def load(self, session_id: str, execution_id: str) -> ObservationViewState | None:
        self.loaded.append((session_id, execution_id))
        return self.restore


class TestSubSessionReturn:
    """W-13：子会话只读视图与两级返回（父→子→返回父）现场恢复。"""

    @pytest.mark.asyncio
    async def test_return_to_parent_restores_scroll_anchor_and_child_selection(self) -> None:
        read = _session_read(
            executions=(_execution("e-1"), _execution("e-2", parent_execution_id="e-1")),
        )
        vm = ResearchObserverViewModel(_FakeService(read=read))
        await vm.refresh()

        vm.select_execution("e-1")
        assert vm.state.return_to_execution_id is None
        vm.select_execution("e-2", scroll_anchor="m-7")
        assert vm.state.observation_path == ("e-1",)
        assert vm.state.return_to_execution_id == "e-1"

        vm.select_execution("e-1")

        assert vm.state.selected_execution_id == "e-1"
        assert vm.state.return_to_execution_id is None
        assert vm.state.restored_scroll_anchor == "m-7"
        assert vm.state.restored_child_selection == "e-2"

    @pytest.mark.asyncio
    async def test_injected_view_store_is_used_for_save_and_restore(self) -> None:
        store = _RecordingViewStore()
        store.restore = ObservationViewState(scroll_anchor="saved-anchor", selected_execution_id="e-2")
        read = _session_read(
            executions=(_execution("e-1"), _execution("e-2", parent_execution_id="e-1")),
        )
        vm = ResearchObserverViewModel(_FakeService(read=read), view_store=store)
        await vm.refresh()

        vm.select_execution("e-1", scroll_anchor="current-anchor")

        assert store.saved[-1] == ("s-1", "", ObservationViewState("current-anchor", "e-1"))
        assert ("s-1", "e-1") in store.loaded
        assert vm.state.restored_scroll_anchor == "saved-anchor"
        assert vm.state.restored_child_selection == "e-2"

    @pytest.mark.asyncio
    async def test_default_view_store_is_in_memory_and_session_scoped(self) -> None:
        store = InMemoryObservationViewStateStore()
        store.save("s-1", "e-1", ObservationViewState(scroll_anchor="a", selected_execution_id="e-2"))

        assert store.load("s-1", "e-1") == ObservationViewState("a", "e-2")
        assert store.load("s-2", "e-1") is None, "现场必须按会话隔离，不跨会话复用锚点"

    @pytest.mark.asyncio
    async def test_catch_up_before_first_read_refreshes_instead_of_guessing(self) -> None:
        service = _EventsService((SimpleNamespace(session_seq=2),))
        vm = ResearchObserverViewModel(service)

        await vm.catch_up()

        assert vm.state.session_id == "s-1", "无当前会话时返焦应先完成权威首读"
        assert service.event_calls == [], "首读前没有可核对的水位，不伪造追平"

    @pytest.mark.asyncio
    async def test_catch_up_without_event_reader_still_reprojects_session(self) -> None:
        vm = ResearchObserverViewModel(_FakeService())
        await vm.refresh()

        await vm.catch_up()

        assert vm.state.authoritative_seq == 0
        assert vm.state.last_catch_up_error_code is None, "未接线事件读取不报错也不宣称已核"

    @pytest.mark.asyncio
    async def test_catch_up_follows_pages_until_exhausted(self) -> None:
        class _PagedService(_FakeService):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            async def read_events(self, query: Any) -> Any:
                self.calls += 1
                if query.after_seq >= 30:
                    return SimpleNamespace(events=(), last_seq=query.after_seq, has_more=False)
                page = (SimpleNamespace(session_seq=query.after_seq + 10),)
                return SimpleNamespace(events=page, last_seq=query.after_seq + 10, has_more=True)

        vm = ResearchObserverViewModel(_PagedService())
        await vm.refresh()

        await vm.catch_up()

        assert vm.state.authoritative_seq == 30
        assert vm.state.last_catch_up_error_code is None

    @pytest.mark.asyncio
    async def test_catch_up_page_cap_reports_incomplete_not_success(self) -> None:
        class _EndlessService(_FakeService):
            def __init__(self) -> None:
                super().__init__()
                self.cursor = 0

            async def read_events(self, query: Any) -> Any:
                self.cursor = query.after_seq + 1
                return SimpleNamespace(
                    events=(SimpleNamespace(session_seq=self.cursor),),
                    last_seq=self.cursor,
                    has_more=True,
                )

        vm = ResearchObserverViewModel(_EndlessService())
        await vm.refresh()

        await vm.catch_up()

        assert vm.state.last_catch_up_error_code == CATCH_UP_INCOMPLETE, "未追平必须如实报码（R21）"

    def test_select_without_loaded_session_does_not_save_placeholder_view(self) -> None:
        vm = ResearchObserverViewModel(_FakeService())

        vm.select_execution("e-1")
        vm.apply_stream_text("")

        assert vm.state.selected_execution_id is None
        assert vm.state.restored_scroll_anchor is None
        assert vm.state.stream_fragments == ()


class _CodedError(Exception):
    """带类型化 code 的 facade 错误替身（VM 必须原样透出错误码）。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _w15_read(*messages: Any, title: str = "研究 A") -> Any:
    return _session_read(title=title, messages=tuple(messages))


class TestMessageTools:
    """消息修订重发、前缀分支、局部复制工具栏。"""

    def _vm(self, *, messages: tuple[Any, ...], intake: _FakeIntake | None = None, **service_kwargs: Any) -> Any:
        service = _FakeService(
            hits=(_hit("s-1"),),
            session_reads={"s-1": _w15_read(*messages)},
            **service_kwargs,
        )
        vm = ResearchObserverViewModel(service, intake=intake or _FakeIntake())
        return vm, service

    @pytest.mark.asyncio
    async def test_begin_edit_only_accepts_user_message_with_version(self) -> None:
        vm, _ = self._vm(
            messages=(
                _message("m-user", role="user", text="原提问", session_seq=1, subject_revision=2),
                _message("m-assistant", role="assistant", text="原结论", session_seq=2),
            )
        )
        await vm.refresh()

        vm.begin_edit_message("m-assistant")
        assert vm.state.edit_message_id is None
        assert vm.state.edit_error_key == MESSAGE_EDIT_NOT_USER_KEY

        vm.begin_edit_message("m-user")
        assert vm.state.edit_message_id == "m-user"
        assert vm.state.edit_text == "原提问"
        assert vm.state.edit_error_key is None

    @pytest.mark.asyncio
    async def test_submit_edit_revises_then_resends_with_prefix_cutoff(self) -> None:
        intake = _FakeIntake()
        vm, service = self._vm(
            messages=(
                _message("m-0", role="user", text="第一条", session_seq=1, subject_revision=1),
                _message("m-1", role="assistant", text="答复", session_seq=2, subject_revision=1),
                _message("m-2", role="user", text="原提问", session_seq=3, subject_revision=4),
                _message("m-3", role="assistant", text="末条答复", session_seq=4, subject_revision=1),
            ),
            intake=intake,
        )
        await vm.refresh()
        vm.begin_edit_message("m-2")
        vm.set_edit_text("修订后的提问")
        expected_mode = Mode(vm.state.composer_mode)
        expected_draft_revision = vm.state.session_draft_revision

        await vm.submit_edit_message()

        assert len(service.change_calls) == 1
        command = service.change_calls[0]
        assert command.action is SessionAction.REVISE
        assert command.source_message_id == "m-2"
        assert command.source_message_revision == 4
        assert command.causal_cutoff_message_id == "m-1", "因果截点必须是源消息之前最近一条"
        assert command.expected_session_revision == vm.state.session_revision
        assert intake.question_calls == [("修订后的提问", expected_mode, "s-1", expected_draft_revision, ())]
        assert intake.revise_calls == [("m-2", "m-1")], "重发必须携带修订声明"
        assert vm.state.edit_message_id is None
        assert vm.state.edit_error_code is None
        # 原消息历史未被覆盖：投影仍是四条
        assert len(vm.state.messages) == 4

    @pytest.mark.asyncio
    async def test_submit_edit_reports_service_error_code_and_keeps_edit_state(self) -> None:
        vm, _ = self._vm(
            messages=(_message("m-1", role="user", text="原提问", session_seq=1, subject_revision=3),),
            change_error=_CodedError("REVISION_CONFLICT"),
        )
        await vm.refresh()
        vm.begin_edit_message("m-1")
        vm.set_edit_text("新表述")

        await vm.submit_edit_message()

        assert vm.state.edit_error_code == "REVISION_CONFLICT"
        assert vm.state.edit_pending is False
        assert vm.state.edit_message_id == "m-1", "失败不得丢弃编辑态"

    @pytest.mark.asyncio
    async def test_submit_edit_rejects_blank_text(self) -> None:
        intake = _FakeIntake()
        vm, service = self._vm(
            messages=(_message("m-1", role="user", text="原提问", session_seq=1),),
            intake=intake,
        )
        await vm.refresh()
        vm.begin_edit_message("m-1")
        vm.set_edit_text("   ")

        await vm.submit_edit_message()

        assert vm.state.edit_error_key == "agent_research_empty_draft"
        assert service.change_calls == []
        assert intake.question_calls == []

    @pytest.mark.asyncio
    async def test_branch_creates_session_and_opens_branch_view(self) -> None:
        service = _FakeService(
            hits=(_hit("s-1"),),
            session_reads={
                "s-1": _w15_read(
                    _message("m-0", role="user", text="第一问", session_seq=1),
                    _message("m-1", role="assistant", text="第一答", session_seq=2),
                ),
            },
        )
        branch_id = ""
        vm = ResearchObserverViewModel(service, intake=_FakeIntake())
        await vm.refresh()

        original_message_ids = tuple(message.message_id for message in vm.state.messages)
        await vm.branch_from_message("m-1")

        assert len(service.change_calls) == 1
        command = service.change_calls[0]
        assert command.action is SessionAction.BRANCH
        assert command.source_message_id == "m-1"
        assert command.source_message_revision == 1
        assert command.causal_cutoff_message_id == "m-0"
        assert command.expected_session_revision == 0
        branch_id = command.session_id
        assert branch_id.startswith("session-branch-")
        assert vm.state.session_id == branch_id, "成功后必须就位新分支会话"
        assert original_message_ids == ("m-0", "m-1"), "分支不得改动父会话消息"

    @pytest.mark.asyncio
    async def test_branch_projects_parent_and_source_for_traceability(self) -> None:
        summary = SimpleNamespace(
            title="研究 B",
            updated_at="2026-11-17T02:00:00.000000Z",
            draft_revision=0,
            cleaned_at=None,
            revision=1,
            pinned=False,
            archived=False,
            parent_session_id="s-1",
            branch_metadata='{"source_message_id": "m-9", "causal_cutoff_message_id": "m-8"}',
        )
        read = SimpleNamespace(
            summary=summary,
            executions=(),
            messages=SimpleNamespace(items=(), has_more=False, next_cursor=None),
            artifacts=SimpleNamespace(items=(), has_more=False, next_cursor=None),
            decisions=(),
        )
        service = _FakeService(
            hits=(_hit("s-1"),),
            session_reads={"s-1": _w15_read(), "session-branch-x": read},
        )
        vm = ResearchObserverViewModel(service, intake=_FakeIntake())
        await vm.refresh()
        vm._preferred_session_id = "session-branch-x"
        await vm.refresh("session-branch-x")

        assert vm.state.session_parent_id == "s-1"
        assert vm.state.session_branch_source_message_id == "m-9"

    @pytest.mark.asyncio
    async def test_branch_unavailable_reports_reason_code_without_calling(self) -> None:
        class _NoChangeService(_FakeService):
            def __getattribute__(self, name: str) -> Any:
                # 模拟「未接线 facade」：change_session 存在性探测必须得到 None。
                if name == "change_session":
                    return None
                return super().__getattribute__(name)

        service = _NoChangeService(
            hits=(_hit("s-1"),),
            session_reads={"s-1": _w15_read(_message("m-1", role="user", text="问", session_seq=1))},
        )
        vm = ResearchObserverViewModel(service, intake=_FakeIntake())
        await vm.refresh()
        assert vm.state.message_branch_available is False
        assert vm.state.message_edit_available is False

        await vm.branch_from_message("m-1")
        assert vm.state.branch_error_key == MESSAGE_BRANCH_UNAVAILABLE_KEY
        assert vm.state.branch_error_code == MESSAGE_TOOLS_UNAVAILABLE_KEY

    @pytest.mark.asyncio
    async def test_empty_selection_disables_copy_with_reason(self) -> None:
        vm, _ = self._vm(messages=(_message("m-1", role="assistant", text="正文"),))
        await vm.refresh()

        vm.set_copy_toolbar("m-1", "   ")

        assert vm.state.copy_selection_available() is False
        assert vm.copy_toolbar_text() is None
        assert vm.state.copy_error_key == MESSAGE_COPY_EMPTY_KEY
        assert vm.state.copy_error_code == "selection_empty"
        assert vm.state.copy_notice_key is None

    @pytest.mark.asyncio
    async def test_copy_summary_truncates_with_explicit_ellipsis(self) -> None:
        vm, _ = self._vm(messages=(_message("m-1", role="assistant", text="正文"),))
        await vm.refresh()
        vm.set_copy_toolbar("m-1", "词 " * 200)

        summary = vm.copy_toolbar_summary()

        assert summary is not None
        assert summary.endswith("…")
        assert len(summary) == MESSAGE_COPY_SUMMARY_LIMIT + 1
        assert "  " not in summary, "摘要必须折叠空白"

    @pytest.mark.asyncio
    async def test_copy_results_are_reported_honestly(self) -> None:
        vm, _ = self._vm(messages=(_message("m-1", role="assistant", text="正文"),))
        await vm.refresh()
        vm.set_copy_toolbar("m-1", "选中文本")

        vm.note_message_copy_done()
        assert vm.state.copy_notice_key == MESSAGE_COPY_DONE_KEY
        assert vm.state.copy_error_key is None

        vm.note_message_copy_failed()
        assert vm.state.copy_notice_key is None, "失败不得保留已复制提示"
        assert vm.state.copy_error_key == MESSAGE_COPY_FAILED_KEY
        assert vm.state.copy_error_code == "clipboard_write_failed"

    @pytest.mark.asyncio
    async def test_begin_edit_rejects_unavailable_missing_and_unversioned_targets(self) -> None:
        no_change_vm = ResearchObserverViewModel(_no_change_service(_w15_read()), intake=_FakeIntake())
        await no_change_vm.refresh()
        no_change_vm.begin_edit_message("m-1")
        assert no_change_vm.state.edit_error_key == MESSAGE_EDIT_UNAVAILABLE_KEY
        assert no_change_vm.state.edit_error_code == MESSAGE_TOOLS_UNAVAILABLE_KEY

        vm, _ = self._vm(
            messages=(
                _message("m-unloaded", role="user", text=None, session_seq=1, subject_revision=1),
                _message("m-norv", role="user", text="无版本", session_seq=2, subject_revision=0),
            )
        )
        await vm.refresh()

        vm.begin_edit_message("m-missing")
        assert vm.state.edit_error_key == "agent_research_decision_stale"

        vm.begin_edit_message("m-unloaded")
        assert vm.state.edit_error_key == "agent_research_message_edit_body_unavailable"

        vm.begin_edit_message("m-norv")
        assert vm.state.edit_error_key == "agent_research_message_edit_body_unavailable"

    @pytest.mark.asyncio
    async def test_cancel_edit_clears_edit_state_only(self) -> None:
        vm, _ = self._vm(messages=(_message("m-1", role="user", text="原提问", session_seq=1, subject_revision=2),))
        await vm.refresh()
        vm.begin_edit_message("m-1")

        vm.cancel_edit_message()

        assert vm.state.edit_message_id is None
        assert vm.state.edit_text == ""
        assert vm.state.edit_pending is False
        assert vm.state.messages[0].body_text == "原提问", "取消编辑不得改动既有消息"

    @pytest.mark.asyncio
    async def test_submit_edit_guards_pending_missing_target_and_missing_session(self) -> None:
        intake = _FakeIntake()
        vm, service = self._vm(
            messages=(_message("m-1", role="user", text="原提问", session_seq=1, subject_revision=2),),
            intake=intake,
        )
        await vm.refresh()

        vm._set_state(edit_pending=True)
        await vm.submit_edit_message()
        assert service.change_calls == [], "在途时不得重复提交"

        vm._set_state(edit_pending=False, edit_message_id=None)
        await vm.submit_edit_message()
        assert service.change_calls == []

        vm._set_state(edit_message_id="m-1", edit_text="新表述", session_id=None)
        await vm.submit_edit_message()
        assert vm.state.edit_error_key == MESSAGE_EDIT_UNAVAILABLE_KEY
        assert service.change_calls == []

    @pytest.mark.asyncio
    async def test_submit_edit_rejects_non_user_stale_and_unversioned_source(self) -> None:
        intake = _FakeIntake()
        vm, service = self._vm(
            messages=(
                _message("m-assistant", role="assistant", text="答复", session_seq=1),
                _message("m-norv", role="user", text="无版本", session_seq=2, subject_revision=0),
            ),
            intake=intake,
        )
        await vm.refresh()

        vm._set_state(edit_message_id="m-assistant", edit_text="改")
        await vm.submit_edit_message()
        assert vm.state.edit_error_key == MESSAGE_EDIT_NOT_USER_KEY
        assert service.change_calls == []

        vm._set_state(edit_message_id="m-ghost", edit_text="改")
        await vm.submit_edit_message()
        assert vm.state.edit_error_key == MESSAGE_EDIT_NOT_USER_KEY

        vm._set_state(edit_message_id="m-norv", edit_text="改")
        await vm.submit_edit_message()
        assert vm.state.edit_error_key == "agent_research_message_edit_body_unavailable"
        assert intake.question_calls == []

    @pytest.mark.asyncio
    async def test_submit_edit_rejects_unknown_role_selection_and_invalid_mode(self) -> None:
        intake = _FakeIntake()
        vm, _ = self._vm(
            messages=(_message("m-1", role="user", text="原提问", session_seq=1, subject_revision=2),),
            intake=intake,
        )
        await vm.refresh()

        vm._set_state(role_selection="ghost-role")
        vm.begin_edit_message("m-1")
        await vm.submit_edit_message()
        assert vm.state.edit_error_key == "agent_research_role_selection_unknown"

        vm._set_state(role_selection=None, role_selection_frozen=None, composer_mode="bogus")
        vm.begin_edit_message("m-1")
        await vm.submit_edit_message()
        assert vm.state.edit_error_key == "agent_research_message_mode_invalid"

    @pytest.mark.asyncio
    async def test_branch_guards_and_reports_service_error_code(self) -> None:
        vm, service = self._vm(
            messages=(
                _message("m-1", role="user", text="第一问", session_seq=1, subject_revision=1),
                _message("m-2", role="user", text="无版本", session_seq=2, subject_revision=0),
            )
        )
        await vm.refresh()

        await vm.branch_from_message("m-missing")
        assert vm.state.branch_error_key == "agent_research_decision_stale"

        await vm.branch_from_message("m-2")
        assert vm.state.branch_error_key == MESSAGE_BRANCH_UNAVAILABLE_KEY
        assert vm.state.branch_error_code == "source_revision_unavailable"
        assert service.change_calls == []

        vm._set_state(branch_pending_message_id="m-1")
        await vm.branch_from_message("m-1")
        assert service.change_calls == [], "在途分支未完成前不得重复创建"
        vm._set_state(branch_pending_message_id=None)

        failing, _ = self._vm(
            messages=(_message("m-1", role="user", text="第一问", session_seq=1, subject_revision=1),),
            change_error=_CodedError("BRANCH_CONFLICT"),
        )
        await failing.refresh()
        await failing.branch_from_message("m-1")
        assert failing.state.branch_error_code == "BRANCH_CONFLICT"
        assert failing.state.branch_pending_message_id is None

    @pytest.mark.asyncio
    async def test_branch_unavailable_without_service_reports_missing_capability(self) -> None:
        vm = ResearchObserverViewModel(None)
        assert vm.state.message_branch_available is False

        await vm.branch_from_message("m-1")
        assert vm.state.branch_error_key == MESSAGE_BRANCH_UNAVAILABLE_KEY
        assert vm.state.branch_error_code == vm.state.unavailable_reason_key

    @pytest.mark.asyncio
    async def test_copy_toolbar_dismiss_and_message_lookup(self) -> None:
        vm, _ = self._vm(messages=(_message("m-1", role="assistant", text="正文"),))
        await vm.refresh()
        vm.set_copy_toolbar("m-1", "选中")

        assert vm.state.message_by_id("m-1") is not None
        assert vm.state.message_by_id("m-ghost") is None
        assert vm.state.message_by_id(None) is None

        vm.dismiss_copy_toolbar()
        assert vm.state.copy_toolbar_message_id is None
        assert vm.state.copy_selection_text == ""
        assert vm.state.copy_notice_key is None
        assert vm.state.copy_error_key is None

    @pytest.mark.asyncio
    async def test_branch_metadata_bad_payload_is_ignored(self) -> None:
        for payload in ("not-json", "[]", '{"source_message_id": ""}'):
            summary = SimpleNamespace(
                title="研究 B",
                updated_at="2026-11-17T02:00:00.000000Z",
                draft_revision=0,
                cleaned_at=None,
                revision=1,
                pinned=False,
                archived=False,
                parent_session_id="s-1",
                branch_metadata=payload,
            )
            read = SimpleNamespace(
                summary=summary,
                executions=(),
                messages=SimpleNamespace(items=(), has_more=False, next_cursor=None),
                artifacts=SimpleNamespace(items=(), has_more=False, next_cursor=None),
                decisions=(),
            )
            service = _FakeService(hits=(_hit("s-1"),), session_reads={"s-bad": read})
            vm = ResearchObserverViewModel(service, intake=_FakeIntake())
            await vm.refresh("s-bad")
            assert vm.state.session_parent_id == "s-1"
            assert vm.state.session_branch_source_message_id is None


def _no_change_service(read: Any) -> Any:
    """模拟未接线 facade（change_session 探测必须得到 None）。"""

    class _NoChange(_FakeService):
        def __getattribute__(self, name: str) -> Any:
            if name == "change_session":
                return None
            return super().__getattribute__(name)

    return _NoChange(hits=(_hit("s-1"),), session_reads={"s-1": read})


class TestSessionOriginProjection:
    """成果卡事实来源投影：canonical JSON 优先，origin_ref 兜底，缺失即 None（R21）。"""

    @pytest.mark.asyncio
    async def test_refresh_projects_origin_ref_fallback(self) -> None:
        service = _FakeService(read=_session_read(origin_ref="screener_candidate:000001.SZ"))
        vm = ResearchObserverViewModel(service)

        await vm.refresh()

        origin = vm.state.session_origin
        assert origin is not None
        assert origin.object_kind == "screener_candidate"
        assert origin.object_id == "000001.SZ"
        assert origin.source_module is None
        assert origin.display_name is None, "origin_ref 不含展示名时必须留 None，不得编造"
        assert origin.object_version is None
        assert origin.summary_items == ()

    @pytest.mark.asyncio
    async def test_refresh_without_origin_leaves_origin_none(self) -> None:
        service = _FakeService(read=_session_read())
        vm = ResearchObserverViewModel(service)

        await vm.refresh()

        assert vm.state.session_origin is None

    @pytest.mark.asyncio
    async def test_load_draft_parses_canonical_object_context(self) -> None:
        context = json.dumps(
            {
                "source_module": "screener",
                "object_kind": "screener_candidate",
                "object_id": "000001.SZ",
                "object_version": "v" * 32,
                "digest": "d" * 64,
                "display_name": "平安银行",
                "available_at": "2026-11-20",
                "period": "20261120",
                "availability_state": "available",
                "summary": {"score": 88, "flags": ["a", "b"], "ratio": 0.5},
                "batch_ref": "batch-1",
            },
            ensure_ascii=False,
        )
        service = _FakeService(
            read=_session_read(draft_revision=2, origin_ref="news_item:news-1"),
            draft_read=_draft_read(object_context=context),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.load_draft("s-1", 2)

        origin = vm.state.session_origin
        assert origin is not None
        assert origin.source_module == "screener"
        assert origin.object_kind == "screener_candidate"
        assert origin.object_id == "000001.SZ"
        assert origin.object_version == "v" * 32
        assert origin.display_name == "平安银行"
        assert origin.available_at == "2026-11-20"
        assert origin.period == "20261120"
        assert origin.availability_state == "available"
        assert origin.batch_ref == "batch-1"
        assert origin.summary_items == (
            ("flags", '["a", "b"]'),
            ("ratio", "0.5"),
            ("score", "88"),
        ), "标量取 str()，容器取 canonical JSON（键排序，中文不转义）"

    @pytest.mark.asyncio
    async def test_invalid_object_context_json_yields_none(self) -> None:
        service = _FakeService(
            read=_session_read(draft_revision=2, origin_ref="screener_candidate:000001.SZ"),
            draft_read=_draft_read(object_context="{not json"),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.load_draft("s-1", 2)

        assert vm.state.session_origin is None, "非法 JSON 不抛、不猜，且不得回落成半截来源"

    @pytest.mark.asyncio
    async def test_non_mapping_object_context_yields_none(self) -> None:
        service = _FakeService(
            read=_session_read(draft_revision=2),
            draft_read=_draft_read(object_context="[1, 2]"),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.load_draft("s-1", 2)

        assert vm.state.session_origin is None

    @pytest.mark.asyncio
    async def test_draft_without_object_context_keeps_origin_ref_fallback(self) -> None:
        service = _FakeService(
            read=_session_read(draft_revision=2, origin_ref="backtest_result:bt-1"),
            draft_read=_draft_read(),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.load_draft("s-1", 2)

        assert vm.state.session_origin == SessionOriginView(
            source_module=None,
            object_kind="backtest_result",
            object_id="bt-1",
            object_version=None,
            display_name=None,
            available_at=None,
            period=None,
            availability_state=None,
            batch_ref=None,
            summary_items=(),
        )

    @pytest.mark.asyncio
    async def test_session_switch_does_not_leak_previous_origin(self) -> None:
        service = _FakeService(
            hits=(_hit("s-1"),),
            session_reads={
                "s-1": _session_read(title="研究 A", origin_ref="screener_candidate:000001.SZ"),
                "s-2": _session_read(title="研究 B"),
            },
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        assert (vm.state.session_origin.object_kind, vm.state.session_origin.object_id) == (
            "screener_candidate",
            "000001.SZ",
        )

        await vm.open_session("s-2")

        assert vm.state.session_id == "s-2"
        assert vm.state.session_origin is None, "新会话无来源时必须清空，不得残留上一会话"

    @pytest.mark.asyncio
    async def test_refresh_switching_session_replaces_origin(self) -> None:
        service = _FakeService(read=_session_read(origin_ref="screener_candidate:000001.SZ"))
        vm = ResearchObserverViewModel(service)
        await vm.refresh()
        assert vm.state.session_origin == SessionOriginView(
            source_module=None,
            object_kind="screener_candidate",
            object_id="000001.SZ",
            object_version=None,
            display_name=None,
            available_at=None,
            period=None,
            availability_state=None,
            batch_ref=None,
            summary_items=(),
        )

        service.read = _session_read(origin_ref="news_item:news-9")
        await vm.refresh()

        assert vm.state.session_origin == SessionOriginView(
            source_module=None,
            object_kind="news_item",
            object_id="news-9",
            object_version=None,
            display_name=None,
            available_at=None,
            period=None,
            availability_state=None,
            batch_ref=None,
            summary_items=(),
        )

    @pytest.mark.asyncio
    async def test_object_context_summary_non_mapping_yields_empty_items(self) -> None:
        context = json.dumps({"object_kind": "stock", "object_id": "600519.SH", "summary": "not-a-map"})
        service = _FakeService(
            read=_session_read(draft_revision=2),
            draft_read=_draft_read(object_context=context),
        )
        vm = ResearchObserverViewModel(service)
        await vm.refresh()

        await vm.load_draft("s-1", 2)

        origin = vm.state.session_origin
        assert origin is not None
        assert origin.summary_items == ()
        assert origin.display_name is None


class _RoleCatalog:
    """自定义角色目录替身（只实现 VM 需要的 list_active）。"""

    def __init__(self, definitions: tuple[Any, ...] = (), *, error: Exception | None = None) -> None:
        self._definitions = definitions
        self._error = error
        self.calls = 0

    async def list_active(self) -> tuple[Any, ...]:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._definitions


class _SkillAssignmentService(_FakeService):
    """在既有 facade 替身上追加角色 Skill 分配读取面。"""

    def __init__(self, assignment: Any | None = None, *, error: Exception | None = None) -> None:
        super().__init__()
        self.assignment = assignment
        self.assignment_error = error
        self.assignment_reads: list[tuple[str, str, str]] = []

    async def read_role_skill_assignment(self, *, user_scope: str, role_id: str, role_version: str) -> Any:
        self.assignment_reads.append((user_scope, role_id, role_version))
        if self.assignment_error is not None:
            raise self.assignment_error
        return self.assignment


class _BlockingSkillService(_FakeService):
    """授权读取可挂起的 facade 替身：用于验证授权读取窗口内的并发首问不重复受理。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def read_role_skill_assignment(self, *, user_scope: str, role_id: str, role_version: str) -> Any:
        self.started.set()
        await self.release.wait()
        return None


class _SkillIntake(_FakeIntake):
    """记录首问实际下发的 Skill 手选集合。"""

    def __init__(self) -> None:
        super().__init__()
        self.skill_calls: list[tuple[tuple[str, str], ...]] = []

    async def start_question(self, text: str, *, skill_refs: Any = (), **kwargs: Any) -> Any:
        self.skill_calls.append(tuple(skill_refs))
        return await super().start_question(text, skill_refs=skill_refs, **kwargs)


class _MCPRoleCatalog:
    """MCP 服务目录 + 角色 MCP 分配替身（验证范围与角色授权求交）。"""

    def __init__(self, assignment: RoleMCPAssignment | None) -> None:
        self._assignment = assignment
        self.identity = MCPServiceIdentity(service_id="svc-quote", config_version=1)
        self.other = MCPServiceIdentity(service_id="svc-news", config_version=2)

    async def list_services(self) -> tuple[Any, ...]:
        return (
            SimpleNamespace(identity=self.identity, display_name="行情服务"),
            SimpleNamespace(identity=self.other, display_name="新闻服务"),
        )

    async def list_role_assignments(self) -> tuple[RoleMCPAssignment, ...]:
        return () if self._assignment is None else (self._assignment,)


def _main_role_version() -> str:
    version = build_role_options()[0].version
    assert version is not None
    return version


class TestRoleCatalogAndSkillScope:
    @pytest.mark.asyncio
    async def test_custom_active_role_loaded_into_options(self) -> None:
        definition = SimpleNamespace(role_id="custom-analyst", role_version="r2", display_name="自定义分析角色")
        vm = ResearchObserverViewModel(
            _FakeService(), intake=_FakeIntake(), role_catalog=cast(Any, _RoleCatalog((definition,)))
        )

        await vm.load_model_selection()

        option = vm.state.role_option("custom-analyst")
        assert option is not None
        assert (option.version, option.eligible, option.display_name) == ("r2", True, "自定义分析角色")
        assert vm.state.role_catalog_error_key is None

    @pytest.mark.asyncio
    async def test_role_catalog_failure_reported_without_hiding_preset_roles(self) -> None:
        vm = ResearchObserverViewModel(
            _FakeService(), intake=_FakeIntake(), role_catalog=cast(Any, _RoleCatalog(error=RuntimeError("boom")))
        )

        await vm.load_model_selection()

        assert vm.state.role_catalog_error_key == "agent_research_role_catalog_error"
        main_option = vm.state.role_option("main")
        assert main_option is not None
        assert (main_option.role_key, main_option.eligible, main_option.reject_key) == ("main", True, None)
        assert main_option.version == _main_role_version()

    @pytest.mark.asyncio
    async def test_skill_selection_passes_through_and_intersects_role_authorization(self) -> None:
        """冻结 Skill = 手选 ∩ 角色启用集合；角色默认版本不自动授予。"""

        version = _main_role_version()
        assignment = RoleSkillAssignment(
            role_id="main",
            role_version=version,
            enabled=(SkillVersionRef("skill-a", 2), SkillVersionRef("skill-b", 1)),
            defaults=(SkillVersionRef("skill-b", 1),),
        )
        service = _SkillAssignmentService(assignment)
        intake = _SkillIntake()
        vm = ResearchObserverViewModel(service, intake=intake)

        await vm.load_model_selection()
        await vm.load_role_skill_scope()

        assert {option.key for option in vm.state.skill_options} == {("skill-a", "2"), ("skill-b", "1")}
        vm.toggle_role_skill("skill-a", "2")
        # 模拟越权注入：发送前仍必须与角色授权求交，未授权的 skill-x 不得下发。
        vm._set_state(skill_selection=(("skill-a", "2"), ("skill-x", "9")))
        vm.set_composer_text("整理内部资料")

        await vm.send_first_question()

        assert intake.skill_calls == [(("skill-a", "2"),)]
        assert vm.state.skill_selection_frozen == (("skill-a", "2"),)
        assert ("skill-b", "1") not in vm.state.skill_selection_frozen

    @pytest.mark.asyncio
    async def test_toggle_rejects_skill_outside_role_authorization(self) -> None:
        version = _main_role_version()
        assignment = RoleSkillAssignment(
            role_id="main",
            role_version=version,
            enabled=(SkillVersionRef("skill-a", 2),),
            defaults=(),
        )
        vm = ResearchObserverViewModel(_SkillAssignmentService(assignment), intake=_SkillIntake())
        await vm.load_model_selection()
        await vm.load_role_skill_scope()

        vm.toggle_role_skill("skill-x", "9")

        assert vm.state.skill_selection == ()
        assert vm.state.skill_scope_error_key == "agent_research_skill_selection_unknown"

    @pytest.mark.asyncio
    async def test_role_assignment_read_failure_blocks_send(self) -> None:
        service = _SkillAssignmentService(error=RuntimeError("boom"))
        intake = _SkillIntake()
        vm = ResearchObserverViewModel(service, intake=intake)
        await vm.load_model_selection()
        vm.set_composer_text("整理内部资料")

        await vm.send_first_question()

        assert intake.skill_calls == []
        assert vm.state.composer_error_key == "agent_research_skill_scope_error"

    @pytest.mark.asyncio
    async def test_mcp_scope_intersects_role_authorization(self) -> None:
        version = _main_role_version()
        catalog = _MCPRoleCatalog(
            RoleMCPAssignment(
                role_id="main",
                role_version=version,
                available=(
                    RoleMCPServiceBinding(identity=MCPServiceIdentity(service_id="svc-quote", config_version=1)),
                ),
            )
        )
        intake = _SkillIntake()
        vm = ResearchObserverViewModel(_FakeService(), intake=intake, mcp_catalog=cast(Any, catalog))
        await vm.load_model_selection()
        await vm.load_mcp_scope()
        vm.toggle_mcp_scope(catalog.identity.stable_key())
        vm.toggle_mcp_scope(catalog.other.stable_key())
        vm.set_composer_text("整理内部资料")

        await vm.send_first_question()

        assert intake.question_calls[0][4] == (catalog.identity,)

    @pytest.mark.asyncio
    async def test_discuss_send_not_blocked_by_skill_assignment_read_failure(self) -> None:
        """讨论模式零研究：授权读取失败不阻断直答，且不携带未知外部能力。"""

        service = _SkillAssignmentService(error=RuntimeError("boom"))
        intake = _SkillIntake()
        vm = ResearchObserverViewModel(service, intake=intake)
        await vm.load_model_selection()
        vm.set_composer_mode("discuss")
        vm.set_composer_text("解释概念")

        await vm.send_first_question()

        assert intake.skill_calls == [()]
        assert vm.state.composer_error_key is None

    @pytest.mark.asyncio
    async def test_concurrent_send_does_not_dispatch_twice_during_authorization_read(self) -> None:
        """授权读取窗口内再次发送被 pending 拦住，不重复受理（重入保护）。"""

        service = _BlockingSkillService()
        intake = _SkillIntake()
        vm = ResearchObserverViewModel(service, intake=intake)
        await vm.load_model_selection()
        vm.set_composer_text("研究银行股")

        first = asyncio.create_task(vm.send_first_question())
        await asyncio.wait_for(service.started.wait(), timeout=2)
        second = asyncio.create_task(vm.send_first_question())
        await second  # pending 已置位：第二次直接返回，不进入受理
        service.release.set()
        await first

        assert intake.skill_calls == [()]


def _usage_snapshot(
    *,
    cost_state: str = "unknown",
    attempt_count: int = 1,
    active_ms: int | None = 1000,
) -> Any:
    """用量投影快照替身：仅提供费用/耗时解算所需字段。"""

    return SimpleNamespace(
        usage=SimpleNamespace(cost_state=cost_state, model_attempt_count=attempt_count, active_ms=active_ms),
        operation_summaries=(),
        execution=SimpleNamespace(created_at=None, ended_at=None),
        decisions=(),
        messages_page=SimpleNamespace(items=()),
        artifacts_page=SimpleNamespace(items=()),
    )


class _GatedUsageService(_FakeService):
    """``get_snapshot`` 按执行门控返回（验证旧响应不覆盖新会话/新执行）。"""

    def __init__(self, snapshots: dict[str, Any], *, blocked: frozenset[str]) -> None:
        super().__init__()
        self.snapshots = snapshots
        self.started = {execution_id: asyncio.Event() for execution_id in snapshots}
        self.gates = {execution_id: asyncio.Event() for execution_id in blocked}
        self.snapshot_calls: list[str] = []

    async def get_snapshot(self, execution_id: str, **kwargs: Any) -> Any:
        self.snapshot_calls.append(execution_id)
        started = self.started.get(execution_id)
        if started is not None:
            started.set()
        gate = self.gates.get(execution_id)
        if gate is not None:
            await gate.wait()
        return self.snapshots[execution_id]


class _GatedArtifactService(_FakeService):
    """``read_artifact`` 阻塞到放行（验证读取返回前切会话时旧成果被丢弃）。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def read_artifact(self, query: Any, *, user_scope: str) -> Any:
        self.artifact_calls.append((query, user_scope))
        self.started.set()
        await self.gate.wait()
        if self.artifact_error is not None:
            raise self.artifact_error
        return self.artifact_read


class TestUsageSessionGuard:
    """D09-07：用量投影/成果读取的旧响应不得覆写新会话（票据 + 会话归属）。"""

    @pytest.mark.asyncio
    async def test_slow_execution_switch_keeps_latest_usage(self) -> None:
        service = _GatedUsageService(
            {
                "e-a": _usage_snapshot(cost_state="unknown"),
                "e-b": _usage_snapshot(cost_state="known", attempt_count=0),
            },
            blocked=frozenset({"e-a"}),
        )
        vm = ResearchObserverViewModel(service)
        vm._set_state(session_id="s-1", executions=(("e-b", "running"),), selected_execution_id="e-a")

        slow = asyncio.create_task(vm.refresh_usage())
        await asyncio.wait_for(service.started["e-a"].wait(), timeout=2)
        vm._set_state(selected_execution_id="e-b")
        fast = asyncio.create_task(vm.refresh_usage())
        await fast

        assert vm.state.durations_execution_id == "e-b"
        assert vm.state.usage_round is not None and vm.state.usage_round.state == "known"

        service.gates["e-a"].set()
        await slow

        assert vm.state.durations_execution_id == "e-b", "慢 A 的旧响应不得覆盖已展示的 B"
        assert vm.state.usage_round is not None and vm.state.usage_round.state == "known"

    @pytest.mark.asyncio
    async def test_slow_session_response_dropped_after_session_switch(self) -> None:
        service = _GatedUsageService(
            {
                "e-a": _usage_snapshot(cost_state="unknown"),
                "e-b": _usage_snapshot(cost_state="known", attempt_count=0),
            },
            blocked=frozenset({"e-a"}),
        )
        vm = ResearchObserverViewModel(service)
        vm._set_state(session_id="s-1", executions=(("e-a", "running"),), selected_execution_id="e-a")

        slow = asyncio.create_task(vm.refresh_usage())
        await asyncio.wait_for(service.started["e-a"].wait(), timeout=2)
        vm._set_state(session_id="s-2", executions=(("e-b", "running"),), selected_execution_id="e-b")
        fast = asyncio.create_task(vm.refresh_usage())
        await fast

        assert vm.state.durations_execution_id == "e-b"

        service.gates["e-a"].set()
        await slow

        assert vm.state.durations_execution_id == "e-b", "旧会话 A 的响应不得覆写新会话 B"

    @pytest.mark.asyncio
    async def test_slow_artifact_success_dropped_after_session_switch(self) -> None:
        service = _GatedArtifactService()
        vm = ResearchObserverViewModel(service)
        vm._set_state(session_id="s-1")

        task = asyncio.create_task(vm.load_artifact("a-1", 1, "e-1", "r-1"))
        await asyncio.wait_for(service.started.wait(), timeout=2)
        vm._set_state(session_id="s-2", artifact_bodies=(), artifact_body_pending_keys=(), last_error_code=None)
        service.gate.set()
        await task

        assert vm.state.artifact_bodies == (), "旧会话成果正文不得写入新会话"
        assert vm.state.last_error_code is None

    @pytest.mark.asyncio
    async def test_slow_artifact_error_dropped_after_session_switch(self) -> None:
        service = _GatedArtifactService()
        vm = ResearchObserverViewModel(service)
        vm._set_state(session_id="s-1")

        task = asyncio.create_task(vm.load_artifact("a-1", 1, "e-1", "r-1"))
        await asyncio.wait_for(service.started.wait(), timeout=2)
        vm._set_state(session_id="s-2", artifact_bodies=(), artifact_body_pending_keys=(), last_error_code=None)
        service.artifact_error = _FakeError("PERSISTENCE_UNAVAILABLE")
        service.gate.set()
        await task

        assert vm.state.last_error_code is None, "旧会话读取错误不得污染新会话错误态"
        assert vm.state.artifact_bodies == ()
