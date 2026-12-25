"""AgentService 只读门面单测（DD §4.1/§4.2，F-01 前置）。

服务层是事实读写的唯一边界：本片只验证「委托 + 关闭语义 + 错误原样传播」，
DAO 事务语义由集成测试覆盖。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from core.agent_types import (
    AcceptRequest,
    AgentErrorCode,
    AgentServiceError,
    AnswerCommandFact,
    AnswerDeliveryRequest,
    CommandReceipt,
    CommandRef,
    CommitState,
    ConsumptionState,
    DeliveryRead,
    DeliveryState,
    DraftPayload,
    DraftRead,
    DraftReadQuery,
    DraftReceipt,
    DraftSaveCommand,
    DraftTransferCommand,
    DraftTransferPhase,
    DraftTransferReceipt,
    DraftTransferSourceKind,
    EventPage,
    EventReadQuery,
    GrantRevisionRequest,
    HistoryQuery,
    HistoryRoundSelection,
    LeafQuestionSpec,
    Mode,
    PendingAnswerPage,
    PlanItemSnapshot,
    Purpose,
    ReadMarkCommand,
    ResearchSnapshot,
    ReviseQueuedRequest,
    SaveAnswerRequest,
    SendableOwner,
    SessionRead,
    SessionReadQuery,
    SessionAction,
    SessionChangeCommand,
    SourceStopCommand,
    SubmissionReceipt,
    ToolGrantFact,
    ToolGrantState,
    derive_draft_transfer_id,
    draft_transfer_payload_digest,
    json_doc,
)
from data.persistence.daos.agent_dao import AgentDao
from services.agent_service.service import AgentService, WaitResult

_REF = CommandRef(
    user_scope="u1",
    source_module="ui",
    business_request_id="req-1",
    command_id="client-1",
    expected_revision=0,
)

_RECEIPT = CommandReceipt(
    command=_REF,
    target_id="s1",
    current_revision=3,
    commit_state=CommitState.COMMITTED,
    delivery_state=DeliveryState.NOT_DELIVERED,
    consumption_state=ConsumptionState.NOT_CONSUMED,
    updated_at="2026-11-14T00:00:00.000000Z",
    error_code=None,
    next_action=None,
)

_SUBMISSION_RECEIPT = SubmissionReceipt(
    command=_REF,
    command_record_id="cmd-1",
    session_id="s1",
    execution_id="execution-1",
    workflow_id="wf-1",
    intent_digest="a" * 64,
    commit_state=CommitState.COMMITTED,
    verified_at="2026-11-14T00:00:00.000000Z",
    next_action="await workflow dispatch; query read_command for delivery facts",
)


def _draft_payload(**overrides: Any) -> DraftPayload:
    values: dict[str, Any] = {
        "schema_version": 2,
        "text": "草稿正文",
        "mode": Mode.DISCUSS,
        "model_selection": None,
        "source_refs": (),
        "skill_versions": (),
        "mcp_selection": (),
        "purpose": None,
        "research_date": None,
        "cutoff": None,
        "send_target": None,
        "object_context": None,
        "role_prompt_selection": None,
        "customized_fields": (),
        "defaults_baseline_digest": None,
    }
    values.update(overrides)
    return DraftPayload(**values)


def _draft_command(
    *, ref_revision: int = 3, expected: int = 3, payload: DraftPayload | None = None
) -> DraftSaveCommand:
    return DraftSaveCommand(
        command=CommandRef(
            user_scope="u1",
            source_module="ui",
            business_request_id="req-1",
            command_id="client-1",
            expected_revision=ref_revision,
        ),
        session_id="s1",
        expected_draft_revision=expected,
        payload=_draft_payload() if payload is None else payload,
    )


_DRAFT_RECEIPT = DraftReceipt(
    session_id="s1",
    command_record_id="cmd-1",
    commit_state=CommitState.COMMITTED,
    draft_revision=4,
    verified_at="2026-11-14T00:00:00.000000Z",
    error=None,
)


def _transfer_command(
    *,
    target: str = "s2",
    expected_source: int = 2,
    expected_target: int = 1,
    payload: DraftPayload | None = None,
    payload_digest: str | None = None,
    confirmed: Any = True,
    ref_revision: int | None = None,
) -> DraftTransferCommand:
    payload = _draft_payload() if payload is None else payload
    command = DraftTransferCommand(
        command=CommandRef(
            user_scope="u1",
            source_module="ui",
            business_request_id="req-transfer",
            command_id="client-transfer-1",
            expected_revision=expected_target if ref_revision is None else ref_revision,
        ),
        transfer_id="transfer-pending",
        source_kind=DraftTransferSourceKind.SESSION_DRAFT,
        source_id="s1",
        source_session_id="s1",
        expected_source_draft_revision=expected_source,
        target_session_id=target,
        expected_target_draft_revision=expected_target,
        payload=payload,
        payload_digest=draft_transfer_payload_digest(payload) if payload_digest is None else payload_digest,
        confirmed=confirmed,
    )
    return replace(command, transfer_id=derive_draft_transfer_id(command))


_TRANSFER_RECEIPT = DraftTransferReceipt(
    command_record_id="cmd-transfer-1",
    transfer_id="draft_transfer_abc",
    source_kind=DraftTransferSourceKind.SESSION_DRAFT,
    source_id="s1",
    source_session_id="s1",
    target_session_id="s2",
    expected_source_draft_revision=3,
    expected_target_draft_revision=1,
    payload_digest="a" * 64,
    commit_state=CommitState.COMMITTED,
    phase=DraftTransferPhase.COMPLETED,
    sendable_owner=SendableOwner.TARGET,
    source_revision=4,
    target_revision=2,
    verified_at="2026-11-14T00:00:00.000000Z",
    next_action=None,
)


def _session_command(
    *,
    action: SessionAction = SessionAction.PIN,
    expected: int = 1,
    title: str | None = None,
    ref_revision: int | None = None,
) -> SessionChangeCommand:
    return SessionChangeCommand(
        command=CommandRef(
            user_scope="u1",
            source_module="ui",
            business_request_id="req-1",
            command_id="client-1",
            expected_revision=expected if ref_revision is None else ref_revision,
        ),
        action=action,
        session_id="s1",
        expected_session_revision=expected,
        title=title,
    )


def _request(**overrides: Any) -> AcceptRequest:
    values: dict[str, Any] = {
        "user_scope": "u1",
        "session_id": "s1",
        "source_module": "ui",
        "business_request_id": "req-1",
        "client_command_id": "client-1",
        "expected_revision": 0,
        "node_id": "root",
        "workflow_id": "wf-1",
        "mode": Mode.DISCUSS,
        "purpose": Purpose.CONCEPT,
        "text": "研究三家公司",
        "manifest_payload": json_doc({"schema_version": 1, "text": "研究三家公司"}),
        "source_display_name": "用户消息",
    }
    values.update(overrides)
    return AcceptRequest(**values)


class _FakeDao:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.error: Exception | None = None
        self.consume_error: Exception | None = None
        self.session = object()
        self.snapshot = object()
        self.events = object()
        self.event_pages: list[EventPage] | None = None
        self.event_page_delay_s = 0.0
        self.observed = object()
        self.receipt = _SUBMISSION_RECEIPT
        self.revision_receipt = object()
        self.answer_receipt = object()
        self.history = object()
        self.stop_receipt = object()
        self.read_mark_receipt = object()
        self.draft_read = object()
        self.pending_page = PendingAnswerPage(
            items=(),
            read_moment="2026-11-23T00:00:00.000000Z",
            truncated=False,
            answer_count=0,
            delivery_count=0,
            consumption_count=0,
        )
        self.answer_command: Any = None
        self.grant_fact = ToolGrantFact(
            decision_id="decision-1",
            grant_id="grant-1",
            grant_revision=2,
            grant_state=ToolGrantState.REVOKED,
        )
        self.delivered_receipt = SimpleNamespace(
            command_record_id="cmd-1",
            delivery_state=DeliveryState.DELIVERED,
            verified_at="2026-11-23T00:00:01.000000Z",
        )

    async def accept_request(self, request: AcceptRequest) -> SubmissionReceipt:
        self.calls.append(("accept_request", (request,), {}))
        if self.error is not None:
            raise self.error
        return self.receipt

    async def save_draft(self, command: DraftSaveCommand) -> DraftReceipt:
        self.calls.append(("save_draft", (command,), {}))
        if self.error is not None:
            raise self.error
        return _DRAFT_RECEIPT

    async def change_session(self, command: SessionChangeCommand) -> CommandReceipt:
        self.calls.append(("change_session", (command,), {}))
        if self.error is not None:
            raise self.error
        return _RECEIPT

    async def transfer_draft(self, command: DraftTransferCommand) -> DraftTransferReceipt:
        self.calls.append(("transfer_draft", (command,), {}))
        if self.error is not None:
            raise self.error
        return _TRANSFER_RECEIPT

    async def read_draft_transfer(
        self, ref: CommandRef, *, user_scope: str, target_session_id: str
    ) -> DraftTransferReceipt:
        self.calls.append(
            ("read_draft_transfer", (ref,), {"user_scope": user_scope, "target_session_id": target_session_id})
        )
        if self.error is not None:
            raise self.error
        return _TRANSFER_RECEIPT

    async def read_draft(self, query: DraftReadQuery, *, user_scope: str) -> DraftRead:
        self.calls.append(("read_draft", (query,), {"user_scope": user_scope}))
        if self.error is not None:
            raise self.error
        return cast(DraftRead, self.draft_read)

    async def read_command(self, ref: CommandRef, *, user_scope: str, target_id: str) -> CommandReceipt:
        self.calls.append(("read_command", (ref,), {"user_scope": user_scope, "target_id": target_id}))
        if self.error is not None:
            raise self.error
        return _RECEIPT

    async def read_delivery(self, *, user_scope: str, operation_id: str) -> DeliveryRead:
        self.calls.append(("read_delivery", (), {"user_scope": user_scope, "operation_id": operation_id}))
        if self.error is not None:
            raise self.error
        return DeliveryRead(operation_id=operation_id, revision=4, manifest=None)

    async def get_session_read(self, query: SessionReadQuery, *, user_scope: str) -> SessionRead:
        self.calls.append(("get_session_read", (query,), {"user_scope": user_scope}))
        return cast(SessionRead, self.session)

    async def get_execution_snapshot(self, execution_id: str, **kwargs: Any) -> ResearchSnapshot:
        self.calls.append(("get_execution_snapshot", (execution_id,), dict(kwargs)))
        return cast(ResearchSnapshot, self.snapshot)

    async def read_events(self, query: EventReadQuery) -> EventPage:
        self.calls.append(("read_events", (query,), {}))
        if self.event_pages is not None:
            if self.event_page_delay_s:
                await asyncio.sleep(self.event_page_delay_s)
            return self.event_pages.pop(0)
        return cast(EventPage, self.events)

    def observe_session_events(self, session_id: str, **kwargs: Any) -> Any:
        self.calls.append(("observe_session_events", (session_id,), dict(kwargs)))
        return self.observed

    async def revise_queued(self, request: ReviseQueuedRequest) -> Any:
        self.calls.append(("revise_queued", (request,), {}))
        if self.error is not None:
            raise self.error
        return self.revision_receipt

    async def save_answer(self, request: SaveAnswerRequest) -> Any:
        self.calls.append(("save_answer", (request,), {}))
        if self.error is not None:
            raise self.error
        return self.answer_receipt

    async def search_history(self, query: HistoryQuery, *, user_scope: str) -> Any:
        self.calls.append(("search_history", (query,), {"user_scope": user_scope}))
        if self.error is not None:
            raise self.error
        return self.history

    async def stop_source_use(self, request: SourceStopCommand) -> Any:
        self.calls.append(("stop_source_use", (request,), {}))
        if self.error is not None:
            raise self.error
        return self.stop_receipt

    async def save_read_mark_max(self, command: ReadMarkCommand) -> Any:
        self.calls.append(("save_read_mark_max", (command,), {}))
        if self.error is not None:
            raise self.error
        return self.read_mark_receipt

    async def read_pending_answers(self, *, user_scope: str, limit: int = 200) -> PendingAnswerPage:
        self.calls.append(("read_pending_answers", (), {"user_scope": user_scope, "limit": limit}))
        if self.error is not None:
            raise self.error
        return self.pending_page

    async def revoke_tool_grant(self, request: GrantRevisionRequest) -> ToolGrantFact:
        self.calls.append(("revoke_tool_grant", (request,), {}))
        if self.error is not None:
            raise self.error
        return self.grant_fact

    async def read_answer_command(self, *, user_scope: str, command_record_id: str) -> AnswerCommandFact:
        self.calls.append(
            ("read_answer_command", (), {"user_scope": user_scope, "command_record_id": command_record_id})
        )
        if self.error is not None:
            raise self.error
        return cast(AnswerCommandFact, self.answer_command)

    async def mark_answer_delivered(self, request: Any) -> Any:
        self.calls.append(("mark_answer_delivered", (request,), {}))
        if self.error is not None:
            raise self.error
        return self.delivered_receipt

    async def save_plan_proposal(
        self, *, user_scope: str, execution_id: str, expected_revision: int, items: Any
    ) -> Any:
        self.calls.append(
            (
                "save_plan_proposal",
                (),
                {
                    "user_scope": user_scope,
                    "execution_id": execution_id,
                    "expected_revision": expected_revision,
                    "items": items,
                },
            )
        )
        if self.error is not None:
            raise self.error
        return SimpleNamespace(items=tuple(items), plan_revision=expected_revision + 1)

    async def consume_answer(self, request: Any) -> Any:
        self.calls.append(("consume_answer", (request,), {}))
        if self.consume_error is not None:
            raise self.consume_error
        if self.error is not None:
            raise self.error
        return _ConsumedAnswer()


def _service(fake: _FakeDao) -> AgentService:
    return AgentService(cast(AgentDao, fake))


class TestPlanEditing:
    @pytest.mark.asyncio
    async def test_save_plan_items_delegates_with_cas_revision(self) -> None:
        fake = _FakeDao()
        item = PlanItemSnapshot(
            id="step-1",
            content="分析银行股",
            status="pending",
            active_form="",
            parent_id=None,
            depends_on=(),
        )

        proposal = await _service(fake).save_plan_items(
            user_scope="u1", execution_id="exec-1", expected_revision=3, items=(item,)
        )

        assert proposal.plan_revision == 4
        assert fake.calls == [
            (
                "save_plan_proposal",
                (),
                {
                    "user_scope": "u1",
                    "execution_id": "exec-1",
                    "expected_revision": 3,
                    "items": (item,),
                },
            )
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("revision", [0, -1, True, "1"])
    async def test_save_plan_items_rejects_invalid_revision(self, revision: Any) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(_FakeDao()).save_plan_items(
                user_scope="u1", execution_id="exec-1", expected_revision=revision, items=()
            )

        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID


class TestReadDelegation:
    @pytest.mark.asyncio
    async def test_read_command_passes_caller_scope(self) -> None:
        fake = _FakeDao()
        receipt = await _service(fake).read_command(_REF, user_scope="u1", target_id="s1")
        assert receipt is _RECEIPT
        assert fake.calls == [("read_command", (_REF,), {"user_scope": "u1", "target_id": "s1"})]

    @pytest.mark.asyncio
    async def test_get_snapshot_passes_all_read_bounds(self) -> None:
        fake = _FakeDao()
        snapshot = await _service(fake).get_snapshot(
            "execution_1",
            user_scope="u1",
            limit=10,
            round_id="round_1",
            message_cursor="m:0123456789abcdef:3",
            artifact_cursor="a:0123456789abcdef:2026-11-14T00:00:00.000000Z:art_1:2",
        )
        assert snapshot is fake.snapshot
        call = fake.calls[0]
        assert call[0] == "get_execution_snapshot"
        assert call[1] == ("execution_1",)
        assert call[2] == {
            "user_scope": "u1",
            "limit": 10,
            "round_id": "round_1",
            "message_cursor": "m:0123456789abcdef:3",
            "artifact_cursor": "a:0123456789abcdef:2026-11-14T00:00:00.000000Z:art_1:2",
        }

    @pytest.mark.asyncio
    async def test_read_session_and_events_delegate_verbatim(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        query = SessionReadQuery(session_id="s1")
        assert await service.read_session(query, user_scope="u1") is fake.session
        event_query = EventReadQuery(user_scope="u1", session_id="s1", after_seq=0)
        assert await service.read_events(event_query) is fake.events
        assert [call[0] for call in fake.calls] == ["get_session_read", "read_events"]

    @pytest.mark.asyncio
    async def test_read_draft_passes_query_and_scope(self) -> None:
        fake = _FakeDao()
        query = DraftReadQuery(session_id="s1", draft_revision=2)
        assert await _service(fake).read_draft(query, user_scope="u1") is fake.draft_read
        assert fake.calls == [("read_draft", (query,), {"user_scope": "u1"})]

    @pytest.mark.asyncio
    async def test_read_draft_invalid_query_never_reaches_dao(self) -> None:
        fake = _FakeDao()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).read_draft(DraftReadQuery(session_id=""), user_scope="u1")
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_read_draft_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.read_draft(DraftReadQuery(session_id="s1"), user_scope="u1")
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_read_delivery_passes_operation_identity(self) -> None:
        fake = _FakeDao()
        read = await _service(fake).read_delivery(user_scope="u1", operation_id="op-1")
        assert read.operation_id == "op-1"
        assert read.manifest is None
        assert fake.calls == [("read_delivery", (), {"user_scope": "u1", "operation_id": "op-1"})]

    @pytest.mark.asyncio
    async def test_read_delivery_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.read_delivery(user_scope="u1", operation_id="op-1")
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []

    def test_observe_session_delegates_iterator(self) -> None:
        fake = _FakeDao()
        iterator = _service(fake).observe_session("s1", user_scope="u1", after_seq=7)
        assert iterator is fake.observed
        assert fake.calls[0][2] == {"user_scope": "u1", "after_seq": 7, "poll_interval_s": 0.25}


class TestSubmitAuthority:
    """受理入口：可信命令引用与受理输入必须逐字段一致（INV-01）。"""

    @pytest.mark.asyncio
    async def test_matching_ref_delegates_and_returns_receipt(self) -> None:
        fake = _FakeDao()
        receipt = await _service(fake).submit(_request(), command=_REF)
        assert receipt is _SUBMISSION_RECEIPT
        assert [call[0] for call in fake.calls] == ["accept_request"]

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("user_scope", "u2"),
            ("source_module", "api"),
            ("business_request_id", "req-2"),
            ("command_id", "client-2"),
            ("expected_revision", 3),
        ],
    )
    @pytest.mark.asyncio
    async def test_ref_mismatch_rejected_before_dao(self, field: str, value: Any) -> None:
        fake = _FakeDao()
        values = {
            "user_scope": "u1",
            "source_module": "ui",
            "business_request_id": "req-1",
            "command_id": "client-1",
            "expected_revision": 0,
        }
        values[field] = value
        command = CommandRef(**values)
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).submit(_request(), command=command)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert field in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_invalid_request_rejected_as_input_invalid(self) -> None:
        fake = _FakeDao()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).submit(_request(text=""), command=_REF)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.text" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_submit_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.submit(_request(), command=_REF)
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []


class TestDraftSaveAuthority:
    """草稿保存入口：边界整份校验，失败不触达 DAO（F-03-1）。"""

    @pytest.mark.asyncio
    async def test_valid_command_delegates(self) -> None:
        fake = _FakeDao()
        assert await _service(fake).save_draft(_draft_command()) is _DRAFT_RECEIPT
        assert [call[0] for call in fake.calls] == ["save_draft"]

    @pytest.mark.asyncio
    async def test_invalid_payload_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        command = _draft_command(payload=_draft_payload(cutoff="2026-13-01"))
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).save_draft(command)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.payload.cutoff" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_revision_mismatch_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        command = _draft_command(ref_revision=3, expected=4)
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).save_draft(command)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.command.expected_revision" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_save_draft_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.save_draft(_draft_command())
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []


class TestSessionChangeAuthority:
    """会话元数据入口：边界校验动作自身字段，失败不触达 DAO（F-03-2）。"""

    @pytest.mark.asyncio
    async def test_valid_command_delegates(self) -> None:
        fake = _FakeDao()
        assert await _service(fake).change_session(_session_command()) is _RECEIPT
        assert [call[0] for call in fake.calls] == ["change_session"]

    @pytest.mark.asyncio
    async def test_revise_without_source_message_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        command = _session_command(action=SessionAction.REVISE, expected=1)
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).change_session(command)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.source_message_id" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_create_without_title_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        command = _session_command(action=SessionAction.CREATE, expected=0, title=None)
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).change_session(command)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.title" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_revision_mismatch_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        command = _session_command(expected=2, ref_revision=1)
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).change_session(command)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.command.expected_revision" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_change_session_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.change_session(_session_command())
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []


class TestDraftTransferAuthority:
    """草稿移入入口：边界整份校验，失败不触达 DAO（F-03-3）。"""

    @pytest.mark.asyncio
    async def test_valid_command_delegates(self) -> None:
        fake = _FakeDao()
        assert await _service(fake).transfer_draft(_transfer_command()) is _TRANSFER_RECEIPT
        assert [call[0] for call in fake.calls] == ["transfer_draft"]

    @pytest.mark.asyncio
    async def test_payload_digest_mismatch_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        command = _transfer_command(payload_digest="a" * 64)
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).transfer_draft(command)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.payload_digest" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_unconfirmed_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).transfer_draft(_transfer_command(confirmed=False))
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.confirmed" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_self_target_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).transfer_draft(_transfer_command(target="s1"))
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.target_session_id" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_revision_mismatch_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).transfer_draft(_transfer_command(ref_revision=9))
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.command.expected_revision" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_transfer_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.transfer_draft(_transfer_command())
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_read_draft_transfer_delegates_caller_scope(self) -> None:
        fake = _FakeDao()
        receipt = await _service(fake).read_draft_transfer(_REF, user_scope="u1", target_session_id="s2")
        assert receipt is _TRANSFER_RECEIPT
        assert fake.calls == [("read_draft_transfer", (_REF,), {"user_scope": "u1", "target_session_id": "s2"})]

    @pytest.mark.asyncio
    async def test_read_draft_transfer_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.read_draft_transfer(_REF, user_scope="u1", target_session_id="s2")
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []


class TestClosedService:
    @pytest.mark.asyncio
    async def test_aclose_is_idempotent_and_blocks_reads(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.read_command(_REF, user_scope="u1", target_id="s1")
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []

    def test_observe_session_rejected_after_close(self) -> None:
        service = _service(_FakeDao())
        service._closed = True  # 直接置位以覆盖同步入口
        with pytest.raises(AgentServiceError) as excinfo:
            service.observe_session("s1", user_scope="u1")
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE


class TestErrorPropagation:
    @pytest.mark.asyncio
    async def test_dao_service_error_not_rewrapped(self) -> None:
        fake = _FakeDao()
        fake.error = AgentServiceError(AgentErrorCode.INPUT_INVALID, "not found", "u1/client-1")
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).read_command(_REF, user_scope="u1", target_id="s1")
        assert excinfo.value is fake.error


def _revise_request(**overrides: Any) -> ReviseQueuedRequest:
    values: dict[str, Any] = {
        "user_scope": "u1",
        "session_id": "s1",
        "execution_id": "execution-1",
        "client_command_id": "client-revise-1",
        "expected_execution_revision": 1,
        "node_id": "root",
        "text": "修订后的问题",
        "manifest_payload": json_doc({"schema_version": 1, "text": "修订后的问题"}),
        "source_display_name": "用户消息",
    }
    values.update(overrides)
    return ReviseQueuedRequest(**values)


def _answer_request(**overrides: Any) -> SaveAnswerRequest:
    values: dict[str, Any] = {
        "user_scope": "u1",
        "decision_id": "decision-1",
        "client_command_id": "client-answer-1",
        "expected_decision_revision": 1,
        "expected_execution_id": "execution-1",
        "expected_round_id": "round-1",
        "answer_payload": json_doc({"schema_version": 1, "choice": "a"}),
    }
    values.update(overrides)
    return SaveAnswerRequest(**values)


def _history_query(**overrides: Any) -> HistoryQuery:
    values: dict[str, Any] = {
        "scope": "all_saved",
        "round_selection": HistoryRoundSelection(kind="all_rounds"),
        "query_text": "",
        "time_basis": "created",
        "sort": "newest_first",
    }
    values.update(overrides)
    return HistoryQuery(**values)


def _stop_command(**overrides: Any) -> SourceStopCommand:
    values: dict[str, Any] = {
        "user_scope": "u1",
        "source_id": "source-1",
        "source_version": "1",
        "command_id": "client-stop-1",
    }
    values.update(overrides)
    return SourceStopCommand(**values)


def _read_mark(**overrides: Any) -> ReadMarkCommand:
    values: dict[str, Any] = {
        "user_scope": "u1",
        "session_id": "s1",
        "command_id": "client-read-1",
        "message_ids": ("msg-1",),
        "artifact_refs": (),
        "observed_through_seq": None,
        "observation_scope_digest": None,
    }
    values.update(overrides)
    return ReadMarkCommand(**values)


def _snapshot(display_state: str) -> ResearchSnapshot:
    return cast(
        ResearchSnapshot,
        SimpleNamespace(
            identity=SimpleNamespace(session_id="s1"),
            execution=SimpleNamespace(display_state=display_state),
        ),
    )


class TestControlAndAnswer:
    """统一合同写入口：委托原 DAO 事务，重放返回原回执（不伪造新事实）。"""

    @pytest.mark.asyncio
    async def test_control_delegates_revise_queued(self) -> None:
        fake = _FakeDao()
        request = _revise_request()
        assert await _service(fake).control(request) is fake.revision_receipt
        assert fake.calls == [("revise_queued", (request,), {})]

    @pytest.mark.asyncio
    async def test_answer_delegates_save_answer(self) -> None:
        fake = _FakeDao()
        request = _answer_request()
        assert await _service(fake).answer(request) is fake.answer_receipt
        assert fake.calls == [("save_answer", (request,), {})]

    @pytest.mark.asyncio
    async def test_control_replay_returns_original_receipt(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        request = _revise_request()
        first = await service.control(request)
        second = await service.control(request)
        assert first is second is fake.revision_receipt
        assert [call[0] for call in fake.calls] == ["revise_queued", "revise_queued"]

    @pytest.mark.asyncio
    async def test_answer_dao_conflict_propagates_unwrapped(self) -> None:
        fake = _FakeDao()
        fake.error = AgentServiceError(AgentErrorCode.INPUT_CONFLICT, "same key different input", "u1/decision-1")
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).answer(_answer_request())
        assert excinfo.value is fake.error

    @pytest.mark.asyncio
    async def test_control_and_answer_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        for coroutine in (
            service.control(_revise_request()),
            service.answer(_answer_request()),
        ):
            with pytest.raises(AgentServiceError) as excinfo:
                await coroutine
            assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []


class TestSearch:
    @pytest.mark.asyncio
    async def test_search_delegates_with_caller_scope(self) -> None:
        fake = _FakeDao()
        query = _history_query()
        assert await _service(fake).search(query, user_scope="u1") is fake.history
        assert fake.calls == [("search_history", (query,), {"user_scope": "u1"})]

    @pytest.mark.asyncio
    async def test_invalid_scope_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).search(_history_query(scope="other"), user_scope="u1")
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.scope" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_missing_user_scope_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).search(_history_query(), user_scope="")
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.user_scope" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_search_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.search(_history_query(), user_scope="u1")
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []


class TestStopUsingAndMarkRead:
    @pytest.mark.asyncio
    async def test_stop_using_delegates(self) -> None:
        fake = _FakeDao()
        command = _stop_command()
        assert await _service(fake).stop_using(command) is fake.stop_receipt
        assert fake.calls == [("stop_source_use", (command,), {})]

    @pytest.mark.asyncio
    async def test_stop_using_replay_returns_original_receipt(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        command = _stop_command()
        first = await service.stop_using(command)
        second = await service.stop_using(command)
        assert first is second is fake.stop_receipt

    @pytest.mark.asyncio
    async def test_mark_read_delegates(self) -> None:
        fake = _FakeDao()
        command = _read_mark()
        assert await _service(fake).mark_read(command) is fake.read_mark_receipt
        assert fake.calls == [("save_read_mark_max", (command,), {})]

    @pytest.mark.asyncio
    async def test_mark_read_scope_pair_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).mark_read(_read_mark(observed_through_seq=3))
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.observed_through_seq" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_stop_using_and_mark_read_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        for coroutine in (
            service.stop_using(_stop_command()),
            service.mark_read(_read_mark()),
        ):
            with pytest.raises(AgentServiceError) as excinfo:
                await coroutine
            assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []


class _ConsumedAnswer:
    consumption_state = ConsumptionState.CONSUMED


def _answer_command_fact(
    *,
    delivery_state: DeliveryState = DeliveryState.NOT_DELIVERED,
    consumption_state: ConsumptionState = ConsumptionState.NOT_CONSUMED,
    decision_kind: str = "user_choice",
    resume_token: str | None = None,
    request_payload: str | None = None,
    leaf_questions: tuple[LeafQuestionSpec, ...] = (),
) -> AnswerCommandFact:
    return AnswerCommandFact(
        command_record_id="cmd-1",
        client_command_id="ui-answer:decision-1",
        decision_id="decision-1",
        session_id="s1",
        execution_id="exec-1",
        round_id="round-1",
        workflow_id="wf-1",
        delivery_state=delivery_state,
        consumption_state=consumption_state,
        answer_digest="sha256:abc",
        request_payload=json_doc({"text": "a"}) if request_payload is None else json_doc(request_payload),
        verified_at=None,
        decision_kind=decision_kind,
        resume_token=resume_token,
        leaf_questions=leaf_questions,
    )


class _RecordingSender:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[AnswerCommandFact] = []

    async def send_answer(self, fact: AnswerCommandFact) -> None:
        self.calls.append(fact)
        if self.error is not None:
            raise self.error


class TestPendingAnswersAndDelivery:
    @pytest.mark.asyncio
    async def test_pending_answers_delegates_scope_and_limit(self) -> None:
        fake = _FakeDao()
        page = await _service(fake).read_pending_answers(user_scope="u1", limit=7)
        assert page is fake.pending_page
        assert fake.calls == [("read_pending_answers", (), {"user_scope": "u1", "limit": 7})]

    @pytest.mark.asyncio
    async def test_delivery_rejected_when_sender_not_wired(self) -> None:
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert [call[0] for call in fake.calls] == ["read_answer_command"]

    @pytest.mark.asyncio
    async def test_native_decision_delivers_without_sender(self) -> None:
        """原生审批答复：消费 → 核定交付 → 唤醒 external event（无发送器也可交付）。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="tool_permission",
            # 未注册令牌：resolve 抛 UserError（等待者已超时/已重放），交付仍成立。
            resume_token="no-such-token",
        )
        outcome = await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))
        assert outcome.delivery_state is DeliveryState.DELIVERED
        assert outcome.consumption_state is ConsumptionState.CONSUMED
        assert [call[0] for call in fake.calls] == [
            "read_answer_command",
            "consume_answer",
            "mark_answer_delivered",
        ]

    @pytest.mark.asyncio
    async def test_native_decision_forwards_consumed_answer_payload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """唤醒载荷 = 已消费答复命令载荷（工具审批键 ``approve``，与决定 schema 一致）。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="tool_permission",
            resume_token="token-1",
            request_payload={"approve": True},
        )
        captured: list[tuple[str, Any]] = []

        async def _resolve(token: str, payload: Any, *, raise_on_transient: bool = False) -> bool:
            captured.append((token, payload))
            return True

        monkeypatch.setattr("services.agent_service.service.resolve_native_answer_event", _resolve)

        outcome = await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))

        assert outcome.delivery_state is DeliveryState.DELIVERED
        assert captured == [("token-1", {"approve": True, "decision_id": "decision-1"})]

    @pytest.mark.asyncio
    async def test_leaf_structured_answers_forwarded_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """叶内追问：逐题 answers 原样转标准 AskUserResponse（多选不丢选项）。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="leaf_clarification",
            resume_token="token-1",
            request_payload={
                "answers": [
                    {"header": "口径", "selected": ["前复权"]},
                    {"header": "范围", "selected": ["A", "C"]},
                ]
            },
            leaf_questions=(
                LeafQuestionSpec("口径", "用哪个口径？", ("前复权", "不复权")),
                LeafQuestionSpec("范围", "包含哪些？", ("A", "B", "C"), True),
            ),
        )
        captured: list[tuple[str, Any]] = []

        async def _resolve(token: str, payload: Any, *, raise_on_transient: bool = False) -> bool:
            captured.append((token, payload))
            return True

        monkeypatch.setattr("services.agent_service.service.resolve_native_answer_event", _resolve)

        outcome = await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))

        assert outcome.delivery_state is DeliveryState.DELIVERED
        assert captured == [
            (
                "token-1",
                {
                    "answers": [
                        {"header": "口径", "selected": ["前复权"]},
                        {"header": "范围", "selected": ["A", "C"]},
                    ],
                    "cancelled": False,
                },
            )
        ]

    @pytest.mark.asyncio
    async def test_leaf_text_answer_maps_to_single_question(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """纯文本兜底：仅唯一一题时映射为该题 custom_answer。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="leaf_clarification",
            resume_token="token-1",
            request_payload={"text": "前复权"},
            leaf_questions=(LeafQuestionSpec("口径", "用哪个口径？", ("前复权", "不复权")),),
        )
        captured: list[tuple[str, Any]] = []

        async def _resolve(token: str, payload: Any, *, raise_on_transient: bool = False) -> bool:
            captured.append((token, payload))
            return True

        monkeypatch.setattr("services.agent_service.service.resolve_native_answer_event", _resolve)

        outcome = await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))

        assert outcome.delivery_state is DeliveryState.DELIVERED
        assert captured == [
            ("token-1", {"answers": [{"header": "口径", "custom_answer": "前复权"}], "cancelled": False})
        ]

    @pytest.mark.asyncio
    async def test_leaf_text_answer_with_multiple_questions_is_rejected_before_consume(self) -> None:
        """多题只给纯文本：不可猜映射，消费前拒绝（零消费、零投递）。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="leaf_clarification",
            resume_token="token-1",
            request_payload={"text": "都行"},
            leaf_questions=(
                LeafQuestionSpec("口径", "用哪个口径？", ("前复权", "不复权")),
                LeafQuestionSpec("范围", "包含哪些？", ("A", "B"), True),
            ),
        )
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert [call[0] for call in fake.calls] == ["read_answer_command"]

    @pytest.mark.asyncio
    async def test_leaf_single_select_rejects_multiple_choices_before_consume(self) -> None:
        """单选题目给出多项：原生 check_response 预校验拒绝，消费前失败。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="leaf_clarification",
            resume_token="token-1",
            request_payload={"answers": [{"header": "口径", "selected": ["前复权", "不复权"]}]},
            leaf_questions=(LeafQuestionSpec("口径", "用哪个口径？", ("前复权", "不复权")),),
        )
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert [call[0] for call in fake.calls] == ["read_answer_command"]

    @pytest.mark.asyncio
    async def test_native_decision_without_token_is_unknown(self) -> None:
        """无 resume_token：不冒充「已唤醒」，保留未交付事实。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(decision_kind="leaf_clarification", resume_token=None)
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))
        assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN
        assert [call[0] for call in fake.calls] == ["read_answer_command"]

    @pytest.mark.asyncio
    async def test_native_decision_consume_failure_does_not_mark_delivered(self) -> None:
        """消费失败即止：不得先标 delivered（交付不得先于消费）。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(decision_kind="tool_permission", resume_token="token-1")
        fake.consume_error = AgentServiceError(AgentErrorCode.INPUT_CONFLICT, "not answerable", "u1")
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))
        assert excinfo.value.code is AgentErrorCode.INPUT_CONFLICT
        assert excinfo.value.sanitized_message == "not answerable"
        assert [call[0] for call in fake.calls] == ["read_answer_command", "consume_answer"]

    @pytest.mark.asyncio
    async def test_native_decision_wakes_before_marking_delivered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """顺序：消费 → 唤醒 → 成功后才核定交付（投递事实不得先于唤醒）。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="tool_permission",
            resume_token="token-1",
            request_payload={"approve": True},
        )
        seen: list[list[str]] = []
        strict: list[bool] = []

        async def _resolve(token: str, payload: Any, *, raise_on_transient: bool = False) -> bool:
            seen.append([call[0] for call in fake.calls])
            strict.append(raise_on_transient)
            return True

        monkeypatch.setattr("services.agent_service.service.resolve_native_answer_event", _resolve)

        outcome = await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))

        assert outcome.delivery_state is DeliveryState.DELIVERED
        assert seen == [["read_answer_command", "consume_answer"]]
        # 交付路径要求瞬态失败可见（不得把引擎未知折成「无通道」）。
        assert strict == [True]
        assert [call[0] for call in fake.calls] == [
            "read_answer_command",
            "consume_answer",
            "mark_answer_delivered",
        ]

    @pytest.mark.asyncio
    async def test_native_transient_wake_failure_stays_not_delivered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """引擎瞬态失败：保持 NOT_DELIVERED 可重试，不得先行核定已投递（R21）。"""
        from dbos import error as dbos_error

        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="tool_permission",
            resume_token="token-1",
            request_payload={"approve": True},
        )

        async def _resolve(_token: str, _payload: Any, *, raise_on_transient: bool = False) -> bool:
            raise dbos_error.DBOSException("system database is unavailable")

        monkeypatch.setattr("services.agent_service.service.resolve_native_answer_event", _resolve)

        outcome = await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))

        assert outcome.delivery_state is DeliveryState.NOT_DELIVERED
        assert outcome.consumption_state is ConsumptionState.CONSUMED
        assert outcome.reason is not None and outcome.reason.startswith("event_failed:")
        assert all(call[0] != "mark_answer_delivered" for call in fake.calls)

    @pytest.mark.asyncio
    async def test_native_transient_failure_then_retry_marks_delivered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """首次瞬态失败保持未投递；重试成功唤醒后才转 DELIVERED（不再被短路）。"""
        from dbos import error as dbos_error

        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="tool_permission",
            resume_token="token-1",
            request_payload={"approve": True},
        )
        attempts: list[str] = []

        async def _resolve(token: str, _payload: Any, *, raise_on_transient: bool = False) -> bool:
            attempts.append(token)
            if len(attempts) == 1:
                raise dbos_error.DBOSException("transient engine failure")
            return True

        monkeypatch.setattr("services.agent_service.service.resolve_native_answer_event", _resolve)

        service = _service(fake)
        request = AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1")
        first = await service.deliver_answer(request)
        second = await service.deliver_answer(request)

        assert (first.delivery_state, second.delivery_state) == (DeliveryState.NOT_DELIVERED, DeliveryState.DELIVERED)
        assert attempts == ["token-1", "token-1"]
        assert [call[0] for call in fake.calls] == [
            "read_answer_command",
            "consume_answer",
            "read_answer_command",
            "consume_answer",
            "mark_answer_delivered",
        ]

    @pytest.mark.asyncio
    async def test_native_wake_then_mark_failure_keeps_not_delivered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """崩溃窗口：唤醒已送达但核定交付失败 → 保持未投递，重试按事件键幂等重发。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="tool_permission",
            resume_token="token-1",
            request_payload={"approve": True},
        )
        wakes: list[str] = []
        marks: list[int] = []

        async def _resolve(token: str, _payload: Any, *, raise_on_transient: bool = False) -> bool:
            wakes.append(token)
            return True

        async def _mark(request: Any) -> Any:
            marks.append(1)
            if len(marks) == 1:
                raise RuntimeError("delivery assertion lost connection")
            return await original_mark(request)

        original_mark = fake.mark_answer_delivered
        monkeypatch.setattr("services.agent_service.service.resolve_native_answer_event", _resolve)
        monkeypatch.setattr(fake, "mark_answer_delivered", _mark)

        service = _service(fake)
        request = AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1")
        with pytest.raises(RuntimeError) as excinfo:
            await service.deliver_answer(request)
        assert str(excinfo.value) == "delivery assertion lost connection"
        assert wakes == ["token-1"]
        assert [call[0] for call in fake.calls] == ["read_answer_command", "consume_answer"]

        retried = await service.deliver_answer(request)

        assert retried.delivery_state is DeliveryState.DELIVERED
        assert wakes == ["token-1", "token-1"]
        assert marks == [1, 1]

    @pytest.mark.asyncio
    async def test_native_concurrent_delivery_is_single_flight(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """同一命令并发投递：只唤醒一次、只核定一次，后来者报在途。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="tool_permission",
            resume_token="token-1",
            request_payload={"approve": True},
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        wakes: list[str] = []

        async def _resolve(token: str, _payload: Any, *, raise_on_transient: bool = False) -> bool:
            wakes.append(token)
            entered.set()
            await release.wait()
            return True

        monkeypatch.setattr("services.agent_service.service.resolve_native_answer_event", _resolve)

        service = _service(fake)
        request = AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1")
        first = asyncio.create_task(service.deliver_answer(request))
        await entered.wait()
        second = await service.deliver_answer(request)
        release.set()
        outcome = await first

        assert second.reason == "delivery_in_flight"
        assert second.delivery_state is DeliveryState.NOT_DELIVERED
        assert wakes == ["token-1"]
        assert [call[0] for call in fake.calls].count("mark_answer_delivered") == 1
        assert outcome.delivery_state is DeliveryState.DELIVERED

    @pytest.mark.asyncio
    async def test_native_cancelled_wake_propagates_and_releases_single_flight(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """取消原样传播（R2），且单飞标记在取消后释放、此前零核定交付。"""
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(
            decision_kind="tool_permission",
            resume_token="token-1",
            request_payload={"approve": True},
        )
        attempts: list[str] = []

        async def _resolve(token: str, _payload: Any, *, raise_on_transient: bool = False) -> bool:
            attempts.append(token)
            if len(attempts) == 1:
                raise asyncio.CancelledError
            return True

        monkeypatch.setattr("services.agent_service.service.resolve_native_answer_event", _resolve)

        service = _service(fake)
        request = AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1")
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await service.deliver_answer(request)
        assert isinstance(excinfo.value, asyncio.CancelledError)
        assert [call[0] for call in fake.calls] == ["read_answer_command", "consume_answer"]

        retried = await service.deliver_answer(request)

        assert retried.delivery_state is DeliveryState.DELIVERED
        assert [call[0] for call in fake.calls].count("mark_answer_delivered") == 1

    @pytest.mark.asyncio
    async def test_delivered_command_is_idempotent_and_not_resent(self) -> None:
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(delivery_state=DeliveryState.DELIVERED)
        sender = _RecordingSender()
        service = AgentService(cast(AgentDao, fake), answer_sender=sender)
        outcome = await service.deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))
        assert outcome.delivery_state is DeliveryState.DELIVERED
        assert sender.calls == []
        assert [call[0] for call in fake.calls] == ["read_answer_command"]

    @pytest.mark.asyncio
    async def test_delivery_unknown_is_not_resent(self) -> None:
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact(delivery_state=DeliveryState.DELIVERY_UNKNOWN)
        sender = _RecordingSender()
        service = AgentService(cast(AgentDao, fake), answer_sender=sender)
        with pytest.raises(AgentServiceError) as excinfo:
            await service.deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))
        assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN
        assert sender.calls == []

    @pytest.mark.asyncio
    async def test_send_failure_stays_not_delivered_and_retryable(self) -> None:
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact()
        sender = _RecordingSender(error=TimeoutError("native send timed out"))
        service = AgentService(cast(AgentDao, fake), answer_sender=sender)
        outcome = await service.deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))
        assert outcome.delivery_state is DeliveryState.NOT_DELIVERED
        assert outcome.reason is not None and outcome.reason.startswith("send_failed:")
        assert [fact.client_command_id for fact in sender.calls] == ["ui-answer:decision-1"]
        assert all(call[0] != "mark_answer_delivered" for call in fake.calls)

    @pytest.mark.asyncio
    async def test_success_marks_delivered_once(self) -> None:
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact()
        sender = _RecordingSender()
        service = AgentService(cast(AgentDao, fake), answer_sender=sender)
        outcome = await service.deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1"))
        assert outcome.delivery_state is DeliveryState.DELIVERED
        assert outcome.verified_at == fake.delivered_receipt.verified_at
        assert [call[0] for call in fake.calls] == ["read_answer_command", "mark_answer_delivered"]

    @pytest.mark.asyncio
    async def test_concurrent_delivery_is_single_flight(self) -> None:
        fake = _FakeDao()
        fake.answer_command = _answer_command_fact()
        entered = asyncio.Event()
        release = asyncio.Event()

        class _BlockingSender:
            def __init__(self) -> None:
                self.calls: list[AnswerCommandFact] = []

            async def send_answer(self, fact: AnswerCommandFact) -> None:
                self.calls.append(fact)
                entered.set()
                await release.wait()

        sender = _BlockingSender()
        service = AgentService(cast(AgentDao, fake), answer_sender=sender)
        request = AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1")
        first = asyncio.create_task(service.deliver_answer(request))
        await entered.wait()
        second = await service.deliver_answer(request)
        release.set()
        outcome = await first
        assert second.reason == "delivery_in_flight"
        assert outcome.delivery_state is DeliveryState.DELIVERED
        assert [fact.client_command_id for fact in sender.calls] == ["ui-answer:decision-1"]

    @pytest.mark.asyncio
    async def test_empty_command_id_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id=""))
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_pending_and_delivery_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        for coroutine in (
            service.read_pending_answers(user_scope="u1"),
            service.deliver_answer(AnswerDeliveryRequest(user_scope="u1", command_record_id="cmd-1")),
        ):
            with pytest.raises(AgentServiceError) as excinfo:
                await coroutine
            assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []


class TestToolGrantRevoke:
    """撤销 facade：委托 DAO 的 grant_revision CAS，冲突原样传播，关闭后拒绝。"""

    @staticmethod
    def _grant_request() -> GrantRevisionRequest:
        return GrantRevisionRequest(user_scope="u1", decision_id="decision-1", expected_grant_revision=1)

    @pytest.mark.asyncio
    async def test_revoke_delegates_to_dao_cas(self) -> None:
        fake = _FakeDao()
        request = self._grant_request()
        assert await _service(fake).revoke_tool_grant(request) is fake.grant_fact
        assert fake.calls == [("revoke_tool_grant", (request,), {})]

    @pytest.mark.asyncio
    async def test_revoke_cas_conflict_propagates_unwrapped(self) -> None:
        fake = _FakeDao()
        fake.error = AgentServiceError(AgentErrorCode.REVISION_CONFLICT, "grant cas lost", "u1/decision-1")
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).revoke_tool_grant(self._grant_request())
        assert excinfo.value is fake.error

    @pytest.mark.asyncio
    async def test_revoke_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.revoke_tool_grant(self._grant_request())
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []


class _FakeMemoryClearer:
    def __init__(self, deleted: int = 3, error: Exception | None = None) -> None:
        self.deleted = deleted
        self.error = error
        self.calls: list[str] = []

    async def clear_user_memory(self, user_scope: str) -> int:
        self.calls.append(user_scope)
        if self.error is not None:
            raise self.error
        return self.deleted


class TestClearUserMemory:
    """清除用户级记忆：显式确认 + 已接线才委托；未接线/关闭/空域 fail-closed。"""

    @pytest.mark.asyncio
    async def test_confirmed_clear_delegates_with_scope(self) -> None:
        clearer = _FakeMemoryClearer(deleted=3)
        service = AgentService(cast(AgentDao, _FakeDao()), memory_clearer=clearer)

        assert await service.clear_user_memory("u1", confirmed=True) == 3
        assert clearer.calls == ["u1"]

    @pytest.mark.asyncio
    async def test_unconfirmed_clear_has_zero_side_effects(self) -> None:
        clearer = _FakeMemoryClearer()
        service = AgentService(cast(AgentDao, _FakeDao()), memory_clearer=clearer)

        with pytest.raises(AgentServiceError) as excinfo:
            await service.clear_user_memory("u1", confirmed=False)

        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert clearer.calls == []

    @pytest.mark.asyncio
    async def test_blank_scope_is_rejected(self) -> None:
        clearer = _FakeMemoryClearer()
        service = AgentService(cast(AgentDao, _FakeDao()), memory_clearer=clearer)

        with pytest.raises(AgentServiceError) as excinfo:
            await service.clear_user_memory("", confirmed=True)

        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert clearer.calls == []

    @pytest.mark.asyncio
    async def test_unwired_clearer_reports_unavailable(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(_FakeDao()).clear_user_memory("u1", confirmed=True)

        assert excinfo.value.code is AgentErrorCode.CONFIG_UNAVAILABLE

    @pytest.mark.asyncio
    async def test_clear_rejected_after_close(self) -> None:
        clearer = _FakeMemoryClearer()
        service = AgentService(cast(AgentDao, _FakeDao()), memory_clearer=clearer)
        await service.aclose()

        with pytest.raises(AgentServiceError) as excinfo:
            await service.clear_user_memory("u1", confirmed=True)

        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert clearer.calls == []

    @pytest.mark.asyncio
    async def test_clearer_error_propagates_unwrapped(self) -> None:
        error = AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "engine unavailable", "u1/clear_memory")
        clearer = _FakeMemoryClearer(error=error)
        service = AgentService(cast(AgentDao, _FakeDao()), memory_clearer=clearer)

        with pytest.raises(AgentServiceError) as excinfo:
            await service.clear_user_memory("u1", confirmed=True)

        assert excinfo.value is error


class TestWaitResult:
    """只读等待：收敛/超时如实分列，超时不伪造成果，零持久化。"""

    @pytest.mark.asyncio
    async def test_returns_converged_snapshot(self) -> None:
        fake = _FakeDao()
        snapshot = _snapshot("complete")
        fake.snapshot = snapshot
        fake.events = EventPage(events=(), last_seq=7, has_more=False)
        result = await _service(fake).wait_result("execution-1", user_scope="u1", timeout_s=1, poll_interval_s=0.01)
        assert isinstance(result, WaitResult)
        assert result.converged is True
        assert result.timed_out is False
        assert result.display_state == "complete"
        assert result.snapshot is snapshot
        assert result.events == ()
        event_call = next(call for call in fake.calls if call[0] == "read_events")
        assert event_call[1][0].session_id == "s1"
        assert event_call[1][0].after_seq == 0

    @pytest.mark.asyncio
    async def test_drains_all_event_pages_before_converged(self) -> None:
        fake = _FakeDao()
        fake.snapshot = _snapshot("complete")
        first_event: Any = object()
        last_event: Any = object()
        fake.event_pages = [
            EventPage(events=(first_event,), last_seq=1, has_more=True),
            EventPage(events=(last_event,), last_seq=2, has_more=False),
        ]
        result = await _service(fake).wait_result("execution-1", user_scope="u1", timeout_s=1, poll_interval_s=0.01)
        # 终态返回前必须追平全部增量页，末事件不得漏（T-05）
        assert result.converged is True
        assert result.events == (first_event, last_event)
        after_seqs = [call[1][0].after_seq for call in fake.calls if call[0] == "read_events"]
        assert after_seqs == [0, 1]

    @pytest.mark.asyncio
    async def test_event_page_claiming_more_without_events_fails_closed(self) -> None:
        fake = _FakeDao()
        fake.snapshot = _snapshot("complete")
        fake.event_pages = [EventPage(events=(), last_seq=0, has_more=True)]
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).wait_result("execution-1", user_scope="u1", timeout_s=1, poll_interval_s=0.01)
        assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN

    @pytest.mark.asyncio
    async def test_event_drain_is_bounded_by_timeout(self) -> None:
        fake = _FakeDao()
        fake.snapshot = _snapshot("running")
        page_event: Any = object()
        fake.event_pages = [EventPage(events=(page_event,), last_seq=index + 1, has_more=True) for index in range(5)]
        fake.event_page_delay_s = 0.06
        result = await _service(fake).wait_result("execution-1", user_scope="u1", timeout_s=0.05, poll_interval_s=0.01)
        # 期限到达即停止续读：不得把超时等待拖成无界追平
        assert result.converged is False
        assert result.timed_out is True
        # 未追平全部 5 页：期限到达即停（具体页数取决于调度，只需证明有界）
        assert 0 < len(result.events) < 5
        assert fake.event_pages

    @pytest.mark.asyncio
    async def test_timeout_returns_unconverged_fact_without_write(self) -> None:
        fake = _FakeDao()
        snapshot = _snapshot("running")
        fake.snapshot = snapshot
        fake.events = EventPage(events=(), last_seq=0, has_more=False)
        result = await _service(fake).wait_result("execution-1", user_scope="u1", timeout_s=0.05, poll_interval_s=0.01)
        assert result.converged is False
        assert result.timed_out is True
        assert result.display_state == "running"
        assert result.snapshot is snapshot
        assert {call[0] for call in fake.calls} == {"get_execution_snapshot", "read_events"}

    @pytest.mark.asyncio
    async def test_invalid_timeout_rejected_before_dao(self) -> None:
        fake = _FakeDao()
        with pytest.raises(AgentServiceError) as excinfo:
            await _service(fake).wait_result("execution-1", user_scope="u1", timeout_s=0)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert "$.timeout_s" in excinfo.value.sanitized_message
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_wait_result_rejected_after_close(self) -> None:
        fake = _FakeDao()
        service = _service(fake)
        await service.aclose()
        with pytest.raises(AgentServiceError) as excinfo:
            await service.wait_result("execution-1", user_scope="u1", timeout_s=1)
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
        assert fake.calls == []


class TestReadPlanValidation:
    """读取计划版：入参类型/版本校验与未找到语义（R21：不返回空计划冒充）。"""

    @pytest.mark.asyncio
    async def test_rejects_invalid_user_scope(self) -> None:
        service = _service(_FakeDao())
        with pytest.raises(AgentServiceError) as exc:
            await service.read_plan(user_scope="", execution_id="e1", plan_revision=1)
        assert exc.value.code is AgentErrorCode.INPUT_INVALID

    @pytest.mark.asyncio
    async def test_rejects_invalid_execution_id(self) -> None:
        service = _service(_FakeDao())
        with pytest.raises(AgentServiceError) as exc:
            await service.read_plan(user_scope="u1", execution_id="", plan_revision=1)
        assert exc.value.code is AgentErrorCode.INPUT_INVALID

    @pytest.mark.asyncio
    async def test_rejects_bool_or_non_positive_revision(self) -> None:
        service = _service(_FakeDao())
        for revision in (True, 0, -1):
            with pytest.raises(AgentServiceError) as exc:
                await service.read_plan(user_scope="u1", execution_id="e1", plan_revision=revision)
            assert exc.value.code is AgentErrorCode.INPUT_INVALID

    @pytest.mark.asyncio
    async def test_missing_plan_is_operation_unknown(self) -> None:
        fake = _FakeDao()
        fake.read_plan_proposal = AsyncMock(return_value=None)
        service = _service(fake)

        with pytest.raises(AgentServiceError) as exc:
            await service.read_plan(user_scope="u1", execution_id="e1", plan_revision=2)

        assert exc.value.code is AgentErrorCode.OPERATION_UNKNOWN
        fake.read_plan_proposal.assert_awaited_once_with(user_scope="u1", execution_id="e1", plan_revision=2)

    @pytest.mark.asyncio
    async def test_returns_proposal_from_dao(self) -> None:
        fake = _FakeDao()
        proposal = SimpleNamespace(plan_revision=3)
        fake.read_plan_proposal = AsyncMock(return_value=proposal)
        service = _service(fake)

        assert await service.read_plan(user_scope="u1", execution_id="e1", plan_revision=3) is proposal


class TestReadComparisonValidation:
    """比较组读取：身份/范围校验与不可读 manifest 的显式错误（不返回空组）。"""

    async def test_rejects_blank_identifiers_and_bad_limit(self) -> None:
        from services.agent_service.comparison import ComparisonReadQuery

        service = _service(_FakeDao())
        queries = (
            ComparisonReadQuery(user_scope="", session_id="s1", group_ref="g1"),
            ComparisonReadQuery(user_scope="u1", session_id="", group_ref="g1"),
            ComparisonReadQuery(user_scope="u1", session_id="s1", group_ref=""),
            ComparisonReadQuery(user_scope="u1", session_id="s1", group_ref="g1", limit=0),
        )
        for query in queries:
            with pytest.raises(AgentServiceError) as exc:
                await service.read_comparison(query)
            assert exc.value.code is AgentErrorCode.INPUT_INVALID

    async def test_missing_manifest_is_operation_unknown(self) -> None:
        from services.agent_service.comparison import ComparisonReadQuery

        fake = _FakeDao()
        fake.read_comparison_manifest = AsyncMock(return_value=None)
        service = _service(fake)
        query = ComparisonReadQuery(user_scope="u1", session_id="s1", group_ref="g1")

        with pytest.raises(AgentServiceError) as exc:
            await service.read_comparison(query)

        assert exc.value.code is AgentErrorCode.OPERATION_UNKNOWN
        fake.read_comparison_manifest.assert_awaited_once_with(user_scope="u1", group_ref="g1")

    async def test_unreadable_manifest_is_operation_unknown(self) -> None:
        from services.agent_service.comparison import ComparisonReadQuery

        fake = _FakeDao()
        fake.read_comparison_manifest = AsyncMock(return_value="{not-json")
        service = _service(fake)
        query = ComparisonReadQuery(user_scope="u1", session_id="s1", group_ref="g1")

        with pytest.raises(AgentServiceError) as exc:
            await service.read_comparison(query)

        assert exc.value.code is AgentErrorCode.OPERATION_UNKNOWN
        assert "unreadable" in str(exc.value)


class TestSkillCatalogNotWired:
    """未注入 Skill 目录：如实返回 PERSISTENCE_UNAVAILABLE，不伪装成功/空结果。"""

    async def test_assign_requires_wired_catalog(self) -> None:
        service = _service(_FakeDao())
        with pytest.raises(AgentServiceError) as exc:
            await service.assign_role_skills(SimpleNamespace(), user_scope="u1", display_name="角色")
        assert exc.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_read_requires_wired_catalog(self) -> None:
        service = _service(_FakeDao())
        with pytest.raises(AgentServiceError) as exc:
            await service.read_role_skill_assignment(user_scope="u1", role_id="r1", role_version="1")
        assert exc.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_validate_requires_wired_catalog(self) -> None:
        service = _service(_FakeDao())
        with pytest.raises(AgentServiceError) as exc:
            await service.validate_role_skill_assignment(SimpleNamespace(), user_scope="u1")
        assert exc.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_resolve_requires_wired_catalog(self) -> None:
        service = _service(_FakeDao())
        with pytest.raises(AgentServiceError) as exc:
            await service.resolve_role_skill_selection(user_scope="u1", role_id="r1", role_version="1")
        assert exc.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE
