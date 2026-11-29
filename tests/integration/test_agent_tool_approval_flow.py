"""逐调用审批闭环（D7-01）的真实 embedded PG 集成验证。

覆盖：PENDING 等待本次人答 → 批准后仅派发一次且重放不二次外发；拒绝/已授后
撤销/超时未答分别得到 ``permission_rejected`` / ``permission_revoked`` /
``approval_timeout``，不再混同为 ``source_disabled``。

工具调用门使用真实 :class:`MCPToolDispatcher` 与真实 :class:`AgentDao`
（``DaoToolGrantPort``）；仅 MCP 会话/管理器为本地替身（不发起真实网络 IO）。
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from pydantic_ai import DeferredToolRequests, ToolDenied
from pydantic_ai.external_events import resolve_external_event
from pydantic_ai.messages import ToolCallPart
from sqlalchemy import text

from core.agent_types import (
    AcceptRequest,
    AgentErrorCode,
    AgentServiceError,
    BindActualInputRequest,
    ConsumeAnswerRequest,
    GrantRevisionRequest,
    MCPBudgetProfile,
    MCPServiceIdentity,
    Mode,
    Purpose,
    SaveAnswerRequest,
    SaveLeafQuestionDecisionRequest,
    ToolGrantState,
    derive_round_id,
    json_doc,
)
from data.persistence.daos.agent_dao import AgentDao
from data.persistence.embedded_postgres.protocol import ConnectionInfo
from data.persistence.models import AgentDecision, AgentOperation
from services.agent_service.mcp import (
    MCPAuditEvidenceRecheck,
    MCPBudgetGuard,
    MCPToolDescriptor,
)
from services.agent_service.mcp_tools import (
    MCPToolDispatcher,
    ToolBoundaryAttestation,
    ToolCallState,
)
from services.agent_service.tool_grants import DaoToolGrantPort
from services.agent_service.tool_runtime import ToolRunScope, ToolRuntime
from tests._helpers import create_test_engine, make_alembic_cfg

pytestmark = [pytest.mark.integration, pytest.mark.embedded_real]

_IDENTITY = MCPServiceIdentity(service_id="svc-1", config_version=1)
_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
        "additionalProperties": False,
    }
)
_BOUNDARY_DIGEST = "d" * 64


def _budget() -> MCPBudgetProfile:
    return MCPBudgetProfile(
        receive_bytes=10_000,
        decoded_bytes=10_000,
        structure_depth=16,
        catalog_items=10,
        catalog_bytes=10_000,
        schema_bytes=10_000,
        single_result_bytes=10_000,
        retention_bytes=10_000,
    )


class _Session:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], int]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any], *, deadline_s: int) -> dict[str, Any]:
        self.calls.append((name, arguments, deadline_s))
        return {"answer": 1}


class _Manager:
    """MCP 管理器替身：只提供调用门所需的内存取证，不建真实连接。"""

    def __init__(self, session: _Session) -> None:
        self._session = session
        self._catalog = (MCPToolDescriptor("search", _SCHEMA),)
        self._guard = MCPBudgetGuard(_budget(), identity=_IDENTITY.stable_key())

    async def recheck_audit_evidence(self, identity: MCPServiceIdentity) -> MCPAuditEvidenceRecheck:
        return MCPAuditEvidenceRecheck(admitted=True, reason=None, trust_limited=False)

    def frozen_catalog(self, identity: MCPServiceIdentity) -> tuple[MCPToolDescriptor, ...]:
        return self._catalog

    def connection_generation(self, identity: MCPServiceIdentity) -> int:
        return 1

    def audit_tool_scope(self, identity: MCPServiceIdentity) -> tuple[str, ...]:
        return ("search",)

    def session(self, identity: MCPServiceIdentity) -> _Session:
        return self._session

    def tool_deadline_s(self, identity: MCPServiceIdentity) -> int:
        return 5

    def budget_guard(self, identity: MCPServiceIdentity) -> MCPBudgetGuard:
        return self._guard

    def register_in_flight(self, identity: MCPServiceIdentity, operation_id: str) -> None:
        return None

    def release_in_flight(self, identity: MCPServiceIdentity, operation_id: str) -> None:
        return None

    def mark_in_flight_unknown(self, identity: MCPServiceIdentity, operation_id: str) -> None:
        return None


class _Boundary:
    async def attest(self) -> ToolBoundaryAttestation:
        return ToolBoundaryAttestation(_BOUNDARY_DIGEST, None)


class _Validator:
    def validate(self, schema_json: str, arguments: dict[str, Any]) -> None:
        return None


async def _reset_schema(url: str) -> None:
    engine = create_test_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()


async def _setup(url: str) -> AgentDao:
    await _reset_schema(url)
    cfg = make_alembic_cfg(url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    return AgentDao(create_test_engine(url))


async def _seed_session(dao: AgentDao, user_scope: str, session_id: str) -> None:
    from data.persistence.models import AgentSession

    async with dao.engine.begin() as conn:  # type: ignore[union-attr]
        await conn.execute(
            sa.insert(AgentSession).values(
                user_scope=user_scope,
                session_id=session_id,
                title=f"session {session_id}",
            )
        )


def _request(user_scope: str = "u1", session_id: str = "s1") -> AcceptRequest:
    return AcceptRequest(
        user_scope=user_scope,
        session_id=session_id,
        source_module="ui",
        business_request_id="req-1",
        client_command_id="client-1",
        expected_revision=0,
        node_id="root",
        workflow_id="wf-1",
        mode=Mode.DISCUSS,
        purpose=Purpose.CONCEPT,
        text="研究三家公司",
        manifest_payload=json_doc(
            {
                "schema_version": 1,
                "source_module": "ui",
                "business_request_id": "req-1",
                "mode": "discuss",
                "purpose": "concept",
                "text": "研究三家公司",
            }
        ),
        source_display_name="用户消息",
    )


async def _full_setup(real_embedded_pg: ConnectionInfo) -> tuple[AgentDao, str, str]:
    dao = await _setup(real_embedded_pg.url)
    await _seed_session(dao, "u1", "s1")
    receipt = await dao.accept_request(_request())
    bind_receipt = await dao.bind_actual_input(
        BindActualInputRequest(
            user_scope="u1",
            session_id="s1",
            execution_id=receipt.execution_id,
            node_id="root",
            workflow_id=receipt.workflow_id,
            workflow_code_version="wcv-1",
            run_epoch=1,
            expected_input_revision=1,
            frozen_manifest=json_doc(
                {
                    "payload_version": 2,
                    "execution_id": receipt.execution_id,
                    "round_id": derive_round_id(
                        user_scope="u1", execution_id=receipt.execution_id, workflow_id=receipt.workflow_id
                    ),
                    "binding_identity": {
                        "user_scope": "u1",
                        "session_id": "s1",
                        "workflow_code_version": "wcv-1",
                        "run_epoch": 1,
                        "expected_input_revision": 1,
                    },
                }
            ),
            actual_input=json_doc({"schema_version": 1, "kind": "actual_input"}),
        )
    )
    return dao, receipt.execution_id, bind_receipt.round_id


def _runtime(
    dao: AgentDao,
    session: _Session,
    *,
    execution_id: str,
    round_id: str,
    approval_timeout_s: float = 2.0,
) -> ToolRuntime:
    manager = _Manager(session)
    boundary = _Boundary()
    dispatcher = MCPToolDispatcher(
        manager=manager,  # type: ignore[arg-type]  # 仅本地会话替身
        validator=_Validator(),  # type: ignore[arg-type]
        grants=DaoToolGrantPort(dao),
        boundary=boundary,  # type: ignore[arg-type]
    )
    return ToolRuntime(
        dispatcher=dispatcher,
        catalog=manager.frozen_catalog(_IDENTITY),
        connection_generation=manager.connection_generation(_IDENTITY),
        identity=_IDENTITY,
        scope=ToolRunScope(
            user_scope="u1",
            session_id="s1",
            execution_id=execution_id,
            round_id=round_id,
            node_id="root",
        ),
        role_tools=("search",),
        request_tools=("search",),
        permission_tools=("search",),
        service_tools=("search",),
        audit_scope=("search",),
        dao=dao,
        boundary=boundary,  # type: ignore[arg-type]
        specs=(),
        approval_timeout_s=approval_timeout_s,
    )


def _requests(tool_call_id: str) -> DeferredToolRequests:
    args = {"query": "x"}
    return DeferredToolRequests(
        approvals=[ToolCallPart(tool_name="search", args=args, tool_call_id=tool_call_id)],
        validated_args={tool_call_id: args},
    )


async def _wait_decision(dao: AgentDao, *, execution_id: str, round_id: str) -> tuple[str, str]:
    """等待决定落库，返回 (decision_id, resume_token)。"""

    for _ in range(500):
        async with dao.engine.connect() as conn:  # type: ignore[union-attr]
            row = (
                await conn.execute(
                    sa.select(AgentDecision.decision_id, AgentDecision.question_payload).where(
                        AgentDecision.user_scope == "u1",
                        AgentDecision.execution_id == execution_id,
                        AgentDecision.round_id == round_id,
                    )
                )
            ).first()
        if row is not None:
            payload = row.question_payload if isinstance(row.question_payload, dict) else {}
            token = payload.get("resume_token")
            assert isinstance(token, str) and token
            return row.decision_id, token
        await asyncio.sleep(0.01)
    raise AssertionError("decision was not persisted")


async def _answer(
    dao: AgentDao,
    *,
    decision_id: str,
    token: str,
    execution_id: str,
    round_id: str,
    client_command_id: str,
    approve: bool,
    resolve: bool = True,
) -> None:
    """走真实人答事务（save → consume），再按原生 external event 唤醒等待者。"""

    receipt = await dao.save_answer(
        SaveAnswerRequest(
            user_scope="u1",
            decision_id=decision_id,
            client_command_id=client_command_id,
            expected_decision_revision=1,
            expected_execution_id=execution_id,
            expected_round_id=round_id,
            # 答复必须满足保存决定时的原问题 schema（仅 approve，无额外键）。
            answer_payload=json_doc({"approve": approve}),
        )
    )
    await dao.consume_answer(ConsumeAnswerRequest(user_scope="u1", command_record_id=receipt.command_record_id))
    if resolve:
        resolve_external_event(token, {"approve": approve, "decision_id": decision_id})


async def _operation_id_for_call(dao: AgentDao, *, execution_id: str, tool_call_id: str) -> str:
    async with dao.engine.connect() as conn:  # type: ignore[union-attr]
        return (
            await conn.execute(
                sa.select(AgentOperation.operation_id).where(
                    AgentOperation.user_scope == "u1",
                    AgentOperation.execution_id == execution_id,
                    AgentOperation.tool_call_id == tool_call_id,
                )
            )
        ).scalar_one()


async def _operation(dao: AgentDao, operation_id: str) -> Any:
    """按 operation_id 读三态列（显式列而非整行：Core 连接不返回 ORM 实体）。"""

    async with dao.engine.connect() as conn:  # type: ignore[union-attr]
        return (
            await conn.execute(
                sa.select(
                    AgentOperation.phase,
                    AgentOperation.effect_state,
                    AgentOperation.io_state,
                ).where(AgentOperation.operation_id == operation_id)
            )
        ).one()


@pytest.mark.asyncio(loop_scope="session")
async def test_pending_timeout_denies_with_approval_timeout(real_embedded_pg: ConnectionInfo) -> None:
    dao, execution_id, round_id = await _full_setup(real_embedded_pg)
    session = _Session()
    runtime = _runtime(dao, session, execution_id=execution_id, round_id=round_id, approval_timeout_s=0.05)

    task = asyncio.create_task(runtime.handle_deferred_tool_calls(None, _requests("call-timeout")))  # type: ignore[arg-type]
    decision_id, _ = await _wait_decision(dao, execution_id=execution_id, round_id=round_id)
    results = await asyncio.wait_for(task, timeout=5)

    denied = results.approvals["call-timeout"]
    assert isinstance(denied, ToolDenied)
    assert denied.message == "approval_timeout"
    assert session.calls == []
    operation_id = await _operation_id_for_call(dao, execution_id=execution_id, tool_call_id="call-timeout")
    operation = await _operation(dao, operation_id)
    assert operation.phase == "failed_confirmed"
    assert operation.effect_state == "not_dispatched"


@pytest.mark.asyncio(loop_scope="session")
async def test_rejection_denies_with_permission_rejected(real_embedded_pg: ConnectionInfo) -> None:
    dao, execution_id, round_id = await _full_setup(real_embedded_pg)
    session = _Session()
    runtime = _runtime(dao, session, execution_id=execution_id, round_id=round_id)

    task = asyncio.create_task(runtime.handle_deferred_tool_calls(None, _requests("call-reject")))  # type: ignore[arg-type]
    decision_id, token = await _wait_decision(dao, execution_id=execution_id, round_id=round_id)
    await _answer(
        dao,
        decision_id=decision_id,
        token=token,
        execution_id=execution_id,
        round_id=round_id,
        client_command_id="ans-reject",
        approve=False,
    )
    results = await asyncio.wait_for(task, timeout=5)

    denied = results.approvals["call-reject"]
    assert isinstance(denied, ToolDenied)
    assert denied.message == "permission_rejected"
    assert session.calls == []


@pytest.mark.asyncio(loop_scope="session")
async def test_approval_dispatches_once_and_replay_is_not_resent(real_embedded_pg: ConnectionInfo) -> None:
    dao, execution_id, round_id = await _full_setup(real_embedded_pg)
    session = _Session()
    runtime = _runtime(dao, session, execution_id=execution_id, round_id=round_id)

    task = asyncio.create_task(runtime.handle_deferred_tool_calls(None, _requests("call-approve")))  # type: ignore[arg-type]
    decision_id, token = await _wait_decision(dao, execution_id=execution_id, round_id=round_id)
    await _answer(
        dao,
        decision_id=decision_id,
        token=token,
        execution_id=execution_id,
        round_id=round_id,
        client_command_id="ans-approve",
        approve=True,
    )
    results = await asyncio.wait_for(task, timeout=5)
    meta = results.metadata["call-approve"]

    first = await runtime.execute_approved(
        tool_name="search",
        arguments={"query": "x"},
        tool_call_id="call-approve",
        operation_id=meta["operation_id"],
        boundary_digest=meta["boundary_digest"],
    )

    assert first.state is ToolCallState.COMPLETED
    assert session.calls == [("search", {"query": "x"}, 5)]
    operation = await _operation(dao, first.operation_id or "")
    assert operation.phase == "result_saved"

    # 重放：同一决定已授（持久事实）→ handler 直接短路批准，不再等待；
    # 派发由调用门 CAS 拒绝，按持久事实回明未知且不二次外发。
    replay_results = await asyncio.wait_for(
        runtime.handle_deferred_tool_calls(None, _requests("call-approve")),  # type: ignore[arg-type]
        timeout=5,
    )
    replay_meta = replay_results.metadata["call-approve"]
    replay = await runtime.execute_approved(
        tool_name="search",
        arguments={"query": "x"},
        tool_call_id="call-approve",
        operation_id=replay_meta["operation_id"],
        boundary_digest=replay_meta["boundary_digest"],
    )

    assert replay.state is ToolCallState.UNKNOWN
    assert session.calls == [("search", {"query": "x"}, 5)]
    after = await _operation(dao, replay.operation_id or "")
    assert after.phase == "result_saved"


@pytest.mark.asyncio(loop_scope="session")
async def test_revocation_after_grant_denies_with_permission_revoked(real_embedded_pg: ConnectionInfo) -> None:
    dao, execution_id, round_id = await _full_setup(real_embedded_pg)
    session = _Session()
    runtime = _runtime(dao, session, execution_id=execution_id, round_id=round_id)

    task = asyncio.create_task(runtime.handle_deferred_tool_calls(None, _requests("call-revoke")))  # type: ignore[arg-type]
    decision_id, token = await _wait_decision(dao, execution_id=execution_id, round_id=round_id)
    receipt = await dao.save_answer(
        SaveAnswerRequest(
            user_scope="u1",
            decision_id=decision_id,
            client_command_id="ans-revoke",
            expected_decision_revision=1,
            expected_execution_id=execution_id,
            expected_round_id=round_id,
            answer_payload=json_doc({"approve": True}),
        )
    )
    consumed = await dao.consume_answer(
        ConsumeAnswerRequest(user_scope="u1", command_record_id=receipt.command_record_id)
    )
    assert consumed.consumption_state.value == "consumed"
    revoked = await dao.revoke_tool_grant(
        GrantRevisionRequest(
            user_scope="u1",
            decision_id=decision_id,
            expected_grant_revision=2,
            operation_id=None,
            mcp_service_key=_IDENTITY.stable_key(),
        )
    )
    assert revoked.grant_state is ToolGrantState.REVOKED
    resolve_external_event(token, {"approve": True, "decision_id": decision_id})

    results = await asyncio.wait_for(task, timeout=5)
    meta = results.metadata["call-revoke"]
    outcome = await runtime.execute_approved(
        tool_name="search",
        arguments={"query": "x"},
        tool_call_id="call-revoke",
        operation_id=meta["operation_id"],
        boundary_digest=meta["boundary_digest"],
    )

    assert outcome.state is ToolCallState.FAILED
    assert outcome.result == {"state": "denied", "reason": "permission_revoked"}
    assert session.calls == []


@pytest.mark.asyncio(loop_scope="session")
async def test_leaf_question_decision_is_idempotent_and_routes_resume_token(
    real_embedded_pg: ConnectionInfo,
) -> None:
    """叶内追问决定：同身份重放零新行、令牌更新为最新等待者、问题冲突拒绝。"""

    dao, execution_id, round_id = await _full_setup(real_embedded_pg)
    expires_at = (datetime.now(UTC) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    request = SaveLeafQuestionDecisionRequest(
        user_scope="u1",
        session_id="s1",
        execution_id=execution_id,
        round_id=round_id,
        node_id="root",
        decision_id="leaf-q-1",
        question_text="请选择统计口径",
        impact="影响覆盖范围",
        resume_token="token-a",
        expires_at=expires_at,
    )

    first = await dao.save_leaf_question_decision(request)
    second = await dao.save_leaf_question_decision(replace(request, resume_token="token-b"))

    assert second.presentation_batch_seq == first.presentation_batch_seq
    async with dao.engine.connect() as conn:  # type: ignore[union-attr]
        rows = (
            await conn.execute(
                sa.select(AgentDecision.decision_id, AgentDecision.question_payload).where(
                    AgentDecision.user_scope == "u1",
                    AgentDecision.execution_id == execution_id,
                    AgentDecision.decision_id == "leaf-q-1",
                )
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].question_payload["resume_token"] == "token-b"

    # 答复与回读：deliver_answer 依赖 read_answer_command 暴露的决定类型与令牌。
    receipt = await dao.save_answer(
        SaveAnswerRequest(
            user_scope="u1",
            decision_id="leaf-q-1",
            client_command_id="ans-leaf-q",
            expected_decision_revision=1,
            expected_execution_id=execution_id,
            expected_round_id=round_id,
            answer_payload=json_doc({"text": "用 A 口径"}),
        )
    )
    await dao.consume_answer(ConsumeAnswerRequest(user_scope="u1", command_record_id=receipt.command_record_id))
    fact = await dao.read_answer_command(user_scope="u1", command_record_id=receipt.command_record_id)
    assert fact.decision_kind == "leaf_clarification"
    assert fact.resume_token == "token-b"

    with pytest.raises(AgentServiceError) as excinfo:
        await dao.save_leaf_question_decision(replace(request, question_text="另一个问题"))
    assert excinfo.value.code is AgentErrorCode.INPUT_CONFLICT
