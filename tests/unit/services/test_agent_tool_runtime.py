"""工具 runtime 装配与执行端口（DD §10.3 / §SQ-03）。

- 冻结目录 ∩ 角色/请求/许可 → 只装交集；非法 schema 不装、不降低校验；
- 无新鲜决定/许可 → ``denied`` 且零派发；
- 结果三态落库；结果保存失败 → ``tool_result_not_saved``；
- 预算超限按 unknown 落库后继续传播。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    MCPServiceIdentity,
    OperationGrantScope,
    ToolGrantFact,
    ToolGrantState,
)
from pydantic_ai import DeferredToolRequests, ToolApproved, ToolDenied
from pydantic_ai.external_events import ExternalEventError
from pydantic_ai.messages import ToolCallPart

from core.agent_types import AgentValidationError
from services.agent_service import tool_runtime as tool_runtime_module
from services.agent_service.mcp import MCPToolDescriptor
from services.agent_service.mcp_budget import MCPBudgetExceeded
from services.agent_service.mcp_tools import (
    ToolBoundaryAttestation,
    ToolCallOutcome,
    ToolCallRequest,
    ToolCallState,
    audit_scope_digest,
    canonical_arguments_digest,
)
from services.agent_service.tool_runtime import (
    ToolRunScope,
    ToolRuntime,
    ToolSpec,
    _make_tool_fn,
    _operation_id,
    build_runtime_tools,
    build_tool_runtime,
    validate_tool_schema,
)
from services.agent_service.research_verification import EvidenceCollector

pytestmark = pytest.mark.unit

_IDENTITY = MCPServiceIdentity(service_id="svc-1", config_version=2)
_SCOPE = ToolRunScope(
    user_scope="user-1",
    session_id="session-1",
    execution_id="execution-1",
    round_id="round-1",
    node_id="n1",
)

_VALID_SCHEMA = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
    "required": ["query"],
    "additionalProperties": False,
}


def _schema(description: str = "search tool") -> str:
    return json.dumps(
        {
            "type": "object",
            "description": description,
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        }
    )


class _Manager:
    def __init__(self, catalog: tuple[MCPToolDescriptor, ...], scope: tuple[str, ...] = ("search",)) -> None:
        self.catalog = catalog
        self.scope = scope

    def frozen_catalog(self, identity: MCPServiceIdentity) -> tuple[MCPToolDescriptor, ...]:
        return self.catalog

    def connection_generation(self, identity: MCPServiceIdentity) -> int:
        return 3

    def audit_tool_scope(self, identity: MCPServiceIdentity) -> tuple[str, ...]:
        return self.scope


class _Dao:
    def __init__(self, *, decision_error: Exception | None = None, result_error: Exception | None = None) -> None:
        self.decision_error = decision_error
        self.result_error = result_error
        self.decisions: list[Any] = []
        self.results: list[Any] = []

    async def admit_usage_and_save_tool_decision(self, request: Any) -> ToolGrantFact:
        # 准入与决定同一事务：runtime 只发一次合并调用（重放幂等由 DAO 承担）。
        self.decisions.append(request)
        if self.decision_error is not None:
            raise self.decision_error
        return ToolGrantFact(
            decision_id=request.decision_id,
            grant_id="grant-1",
            grant_revision=1,
            grant_state=ToolGrantState.GRANTED,
        )

    async def save_tool_result(self, request: Any) -> None:
        self.results.append(request)
        if self.result_error is not None:
            raise self.result_error

    async def read_operation_grant_scope(self, *, operation_id: str) -> Any:
        return None

    async def claim_tool_dispatch(self, request: Any) -> ToolGrantFact:
        raise AssertionError("claim must go through dispatcher")


class _Dispatcher:
    def __init__(self, outcome: ToolCallOutcome | Exception) -> None:
        self.outcome = outcome
        self.requests: list[ToolCallRequest] = []

    async def call(self, request: ToolCallRequest) -> ToolCallOutcome:
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class _RacingDispatcher(_Dispatcher):
    """调用门拒绝前模拟并发撤销：验证按持久事实回判而非沿用 source_disabled。"""

    def __init__(self, outcome: Exception, on_call: Any) -> None:
        super().__init__(outcome)
        self._on_call = on_call

    async def call(self, request: ToolCallRequest) -> ToolCallOutcome:
        self._on_call()
        return await super().call(request)


_BOUNDARY_DIGEST = "f" * 64


class _Boundary:
    """研究边界事实替身：固定摘要与阻断原因（``None`` = 允许派发）。"""

    def __init__(self, *, digest: str = _BOUNDARY_DIGEST, blocked_reason: str | None = None) -> None:
        self.digest = digest
        self.blocked_reason = blocked_reason
        self.calls = 0

    async def attest(self) -> ToolBoundaryAttestation:
        self.calls += 1
        return ToolBoundaryAttestation(self.digest, self.blocked_reason)


def _runtime(
    dispatcher: _Dispatcher,
    dao: Any,
    boundary: _Boundary | None = None,
    *,
    approval_timeout_s: float | None = None,
    specs: tuple[ToolSpec, ...] = (),
) -> ToolRuntime:
    values: dict[str, Any] = {
        "dispatcher": dispatcher,
        "catalog": (MCPToolDescriptor(name="search", schema_json=_schema()),),
        "connection_generation": 3,
        "identity": _IDENTITY,
        "scope": _SCOPE,
        "role_tools": ("search",),
        "request_tools": ("search",),
        "permission_tools": ("search",),
        "service_tools": ("search",),
        "audit_scope": ("search",),
        "dao": dao,
        "boundary": boundary or _Boundary(),
        "specs": specs,
    }
    if approval_timeout_s is not None:
        values["approval_timeout_s"] = approval_timeout_s
    return ToolRuntime(**values)  # type: ignore[arg-type]  # 单测替身，非真实管理器/DAO


def _requests(*, tool_name: str = "search", arguments: dict[str, Any] | None = None) -> DeferredToolRequests:
    args = {"query": "x"} if arguments is None else arguments
    return DeferredToolRequests(
        approvals=[ToolCallPart(tool_name=tool_name, args=args, tool_call_id="call-1")],
        validated_args={"call-1": args},
    )


def _install_native_wait(
    monkeypatch: pytest.MonkeyPatch,
    *,
    answer: Any = None,
    error: Exception | None = None,
    on_ask: Any = None,
) -> list[str]:
    """替身原生等待：调用 ``ask(token)`` 后立即返回答复/抛错，记录令牌。"""

    tokens: list[str] = []

    async def _fake_wait(*, name: str, ask: Any, timeout: Any) -> Any:
        token = f"token-{len(tokens)}"
        tokens.append(token)
        await ask(token)
        if on_ask is not None:
            on_ask()
        if error is not None:
            raise error
        return answer

    monkeypatch.setattr(tool_runtime_module, "wait_for_external_event", _fake_wait)
    return tokens


async def _request_approval(
    runtime: ToolRuntime, *, tool_name: str = "search", arguments: dict[str, Any] | None = None
) -> Any:
    return await runtime.handle_deferred_tool_calls(None, _requests(tool_name=tool_name, arguments=arguments))  # type: ignore[arg-type]


class TestBuildToolRuntime:
    def test_installs_only_intersection(self) -> None:
        manager = _Manager(
            (
                MCPToolDescriptor(name="search", schema_json=_schema()),
                MCPToolDescriptor(name="quote", schema_json=_schema("quote tool")),
            )
        )

        runtime = build_tool_runtime(
            dao=_Dao(),  # type: ignore[arg-type]
            manager=manager,  # type: ignore[arg-type]
            identity=_IDENTITY,
            scope=_SCOPE,
            role_tools=("search", "quote"),
            request_tools=("search",),
            permission_tools=("search", "quote"),
            boundary=_Boundary(),
        )

        assert [tool.name for tool in runtime.build_tools()] == ["search"]
        assert runtime.service_tools == ("quote", "search")
        assert runtime.audit_scope == ("search",)

    def test_empty_allowlist_installs_zero_tools(self) -> None:
        manager = _Manager((MCPToolDescriptor(name="search", schema_json=_schema()),))

        runtime = build_tool_runtime(
            dao=_Dao(),  # type: ignore[arg-type]
            manager=manager,  # type: ignore[arg-type]
            identity=_IDENTITY,
            scope=_SCOPE,
            role_tools=("search",),
            request_tools=(),
            permission_tools=("search",),
            boundary=_Boundary(),
        )

        assert runtime.build_tools() == ()

    def test_incomplete_schema_tool_is_not_installed(self) -> None:
        incomplete = json.dumps({"type": "object", "properties": {"query": {"type": "string"}}})
        manager = _Manager(
            (
                MCPToolDescriptor(name="search", schema_json=_schema()),
                MCPToolDescriptor(name="loose", schema_json=incomplete),
            )
        )

        runtime = build_tool_runtime(
            dao=_Dao(),  # type: ignore[arg-type]
            manager=manager,  # type: ignore[arg-type]
            identity=_IDENTITY,
            scope=_SCOPE,
            role_tools=("search", "loose"),
            request_tools=("search", "loose"),
            permission_tools=("search", "loose"),
            boundary=_Boundary(),
        )

        assert [tool.name for tool in runtime.build_tools()] == ["search"]


class TestToolSchemaValidation:
    def test_valid_closed_object_schema_passes(self) -> None:
        validate_tool_schema(ToolSpec(name="search", description="search tool", json_schema=dict(_VALID_SCHEMA)))

    @pytest.mark.parametrize(
        "schema",
        [
            {"type": "object", "properties": {"q": {"type": "string"}}},
            {"type": "object", "properties": {"q": {"type": "string"}}, "additionalProperties": True},
            {"type": "array", "items": {"type": "string"}, "additionalProperties": False},
            {"type": "object", "additionalProperties": False},
            {"type": "object", "properties": {"q": {"type": 123}}, "additionalProperties": False},
        ],
    )
    def test_incomplete_or_invalid_schema_rejected(self, schema: dict) -> None:
        with pytest.raises(AgentValidationError) as exc:
            validate_tool_schema(ToolSpec(name="search", description="d", json_schema=schema))
        assert exc.value.code == "invalid_schema"

    def test_empty_name_or_description_rejected(self) -> None:
        with pytest.raises(AgentValidationError) as exc:
            validate_tool_schema(ToolSpec(name="", description="d", json_schema=dict(_VALID_SCHEMA)))
        assert exc.value.code == "invalid_tool_field"
        with pytest.raises(AgentValidationError) as exc:
            validate_tool_schema(ToolSpec(name="t", description=" ", json_schema=dict(_VALID_SCHEMA)))
        assert exc.value.code == "invalid_tool_field"

    def test_runtime_tools_require_approval(self) -> None:
        runtime = _runtime(
            _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1")),
            _Dao(),
            specs=(ToolSpec(name="search", description="d", json_schema=dict(_VALID_SCHEMA)),),
        )

        tools = build_runtime_tools(runtime.specs, runtime)

        assert [tool.name for tool in tools] == ["search"]
        assert tools[0].requires_approval is True
        assert tools[0].sequential is True
        assert tools[0].takes_ctx is True


class TestToolRuntimeExecute:
    async def _approved(self, monkeypatch: pytest.MonkeyPatch, runtime: ToolRuntime, **overrides: Any) -> Any:
        _install_native_wait(monkeypatch, answer={"approve": True})
        results = await _request_approval(runtime)
        meta = results.metadata["call-1"]
        arguments = {"query": "x"}
        return await runtime.execute_approved(
            tool_name="search",
            arguments=arguments,
            tool_call_id="call-1",
            operation_id=meta["operation_id"],
            boundary_digest=meta["boundary_digest"],
            **overrides,
        )

    async def test_success_claims_then_saves_completed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {"answer": 1}, "op-1"))
        dao = _Dao()
        runtime = _runtime(dispatcher, dao)

        outcome = await self._approved(monkeypatch, runtime)

        assert outcome.state is ToolCallState.COMPLETED
        request = dispatcher.requests[0]
        assert request.arguments_digest == canonical_arguments_digest({"query": "x"})
        assert request.operation_id == dao.decisions[0].operation_id
        assert request.connection_generation == 3
        assert dao.decisions[0].audit_scope_digest == audit_scope_digest(("search",))
        payload = json.loads(dao.decisions[0].question_payload)
        assert payload["service_id"] == _IDENTITY.service_id
        assert payload["config_version"] == _IDENTITY.config_version
        assert payload["resume_token"].startswith("token-")
        # I43：授权时的研究边界事实摘要进入请求与持久化决定载荷。
        assert request.boundary_digest == _BOUNDARY_DIGEST
        assert payload["boundary_digest"] == _BOUNDARY_DIGEST
        # P1-10：决定必须有界有效期（未答/过期不可派发），不得缺省为无限期。
        decision = dao.decisions[0]
        assert decision.expires_at is not None
        expires_at = datetime.strptime(decision.expires_at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        assert datetime.now(UTC) < expires_at <= datetime.now(UTC) + timedelta(minutes=6)
        # R2-I33：准入计数与决定落库由 DAO 在**同一事务**完成（runtime 只发一次合并调用）。
        assert len(dao.decisions) == 1
        assert dao.results[-1].outcome_state == "completed"
        assert dao.results[-1].result_payload is not None

    async def test_disabled_source_blocks_before_decision_with_zero_dispatch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """I43：来源已禁用即零决定/零 claim/零派发（不把「读不到/已禁用」当作可用）。"""

        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _Dao()
        boundary = _Boundary(blocked_reason="source_disabled")
        runtime = _runtime(dispatcher, dao, boundary)
        _install_native_wait(monkeypatch, answer={"approve": True})

        results = await _request_approval(runtime)

        denied = results.approvals["call-1"]
        assert isinstance(denied, ToolDenied)
        assert denied.message == AgentErrorCode.SOURCE_DISABLED.value
        assert dao.decisions == []
        assert dao.results == []
        assert dispatcher.requests == []
        assert boundary.calls == 1
        # OPT-05：来源禁用由自动策略拒绝，答复来源记 policy（零人工答复）。
        assert results.answered_by == {"call-1": "policy"}

    async def test_missing_permission_is_denied_with_zero_dispatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _Dao(decision_error=AgentServiceError(AgentErrorCode.SOURCE_DISABLED, "revoked", "id"))
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, answer={"approve": True})

        results = await _request_approval(runtime)

        denied = results.approvals["call-1"]
        assert isinstance(denied, ToolDenied)
        assert denied.message == AgentErrorCode.SOURCE_DISABLED.value
        assert dispatcher.requests == []
        assert results.answered_by == {"call-1": "policy"}

    async def test_dispatcher_denial_is_recorded_as_failed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dispatcher = _Dispatcher(AgentServiceError(AgentErrorCode.POLICY_DENIED, "stale", "id"))
        dao = _Dao()
        runtime = _runtime(dispatcher, dao)

        outcome = await self._approved(monkeypatch, runtime)

        assert outcome.state is ToolCallState.FAILED
        assert dao.results[-1].outcome_state == "failed"

    async def test_result_save_failure_is_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {"answer": 1}, "op-1"))
        dao = _Dao(result_error=RuntimeError("db down"))
        runtime = _runtime(dispatcher, dao)

        with pytest.raises(AgentServiceError) as excinfo:
            await self._approved(monkeypatch, runtime)

        assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN
        assert excinfo.value.sanitized_message == "tool_result_not_saved"

    async def test_budget_exceeded_records_unknown_then_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dispatcher = _Dispatcher(MCPBudgetExceeded("single_result_bytes", "id"))
        dao = _Dao()
        runtime = _runtime(dispatcher, dao)

        with pytest.raises(MCPBudgetExceeded) as exc:
            await self._approved(monkeypatch, runtime)
        assert exc.value.family == "single_result_bytes"

        assert dao.results[-1].outcome_state == "unknown"

    async def test_forged_operation_metadata_is_denied_with_zero_dispatch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _Dao()
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, answer={"approve": True})
        results = await _request_approval(runtime)
        meta = results.metadata["call-1"]

        outcome = await runtime.execute_approved(
            tool_name="search",
            arguments={"query": "x"},
            tool_call_id="call-1",
            operation_id="op-forged",
            boundary_digest=meta["boundary_digest"],
        )

        assert outcome.state is ToolCallState.FAILED
        assert outcome.result == {"state": "denied", "reason": AgentErrorCode.INPUT_INVALID.value}
        assert dispatcher.requests == []


class _ApprovalDao:
    """审批状态机替身：读出的持久许可状态由用例显式驱动（不直接返回 granted）。"""

    def __init__(
        self,
        *,
        state: ToolGrantState = ToolGrantState.PENDING,
        approval: bool | None = None,
        operation_phase: str = "prepared",
        effect_state: str = "not_dispatched",
        expires_in: float | None = 300.0,
    ) -> None:
        self.state = state
        self.approval = approval
        self.operation_phase = operation_phase
        self.effect_state = effect_state
        self.expires_at = None if expires_in is None else _wire(datetime.now(UTC) + timedelta(seconds=expires_in))
        self.decisions: list[Any] = []
        self.results: list[Any] = []

    async def admit_usage_and_save_tool_decision(self, request: Any) -> ToolGrantFact:
        self.decisions.append(request)
        return ToolGrantFact(
            decision_id=request.decision_id,
            grant_id="grant-1",
            grant_revision=1,
            grant_state=self.state,
        )

    async def save_tool_result(self, request: Any) -> None:
        self.results.append(request)
        phase, effect = {
            "completed": ("result_saved", "confirmed"),
            "failed": ("failed_confirmed", "not_dispatched"),
            "unknown": ("unknown", "unknown"),
        }[request.outcome_state]
        self.operation_phase = phase
        self.effect_state = effect

    async def read_operation_grant_scope(self, *, operation_id: str) -> OperationGrantScope:
        request = self.decisions[-1]
        return OperationGrantScope(
            user_scope=request.user_scope,
            operation_id=operation_id,
            execution_id=request.execution_id,
            round_id=request.round_id,
            grant_id="grant-1",
            decision_id=request.decision_id,
            grant_revision=1,
            grant_state=self.state,
            tool_call_id=request.tool_call_id,
            parameter_digest=request.parameter_digest,
            expires_at=self.expires_at,
            approval=self.approval,
            operation_phase=self.operation_phase,
            effect_state=self.effect_state,
            io_state="not_started",
        )

    async def claim_tool_dispatch(self, request: Any) -> ToolGrantFact:
        raise AssertionError("claim must go through dispatcher")


def _wire(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class TestToolApprovalWait:
    async def test_pending_timeout_denies_with_approval_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """PENDING 超时未答 → approval_timeout，零派发，如实落 failed。"""

        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _ApprovalDao()
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, error=ExternalEventError("approval_timeout"))

        results = await _request_approval(runtime)

        denied = results.approvals["call-1"]
        assert isinstance(denied, ToolDenied)
        assert denied.message == "approval_timeout"
        assert dispatcher.requests == []
        assert dao.results[-1].outcome_state == "failed"
        # OPT-05：无人答复不填 answered_by（R21：不把超时伪装成「已答复」）。
        assert results.answered_by == {}

    async def test_user_rejection_denies_with_permission_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _ApprovalDao()
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, answer={"approve": False})

        results = await _request_approval(runtime)

        denied = results.approvals["call-1"]
        assert isinstance(denied, ToolDenied)
        assert denied.message == "permission_rejected"
        assert dispatcher.requests == []
        assert dao.results[-1].outcome_state == "failed"
        assert results.answered_by == {"call-1": "user"}

    async def test_malformed_answer_is_denied_as_input_invalid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _ApprovalDao()
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, answer={"approve": "yes"})

        results = await _request_approval(runtime)

        denied = results.approvals["call-1"]
        assert isinstance(denied, ToolDenied)
        assert denied.message == AgentErrorCode.INPUT_INVALID.value
        assert dispatcher.requests == []

    async def test_approval_dispatches_once_and_replay_does_not_resend(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {"answer": 1}, "op-1"))
        dao = _ApprovalDao()
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, answer={"approve": True})
        results = await _request_approval(runtime)
        meta = results.metadata["call-1"]
        # OPT-05：人批准 → answered_by=user（审计来源，不含个人信息）。
        assert results.answered_by == {"call-1": "user"}
        first = await runtime.execute_approved(
            tool_name="search",
            arguments={"query": "x"},
            tool_call_id="call-1",
            operation_id=meta["operation_id"],
            boundary_digest=meta["boundary_digest"],
        )

        assert first.state is ToolCallState.COMPLETED
        assert len(dispatcher.requests) == 1
        assert dao.results[-1].outcome_state == "completed"

        # 已认领/已入终态：重放由调用门 CAS 拒绝，按持久事实回明未知，不改写已知结果。
        dao.state = ToolGrantState.CLAIMED
        dao.operation_phase = "result_saved"
        dao.effect_state = "confirmed"
        replay_dispatcher = _Dispatcher(AgentServiceError(AgentErrorCode.SOURCE_DISABLED, "claimed", "id"))
        replay_runtime = _runtime(replay_dispatcher, dao)
        results_before = len(dao.results)

        replay = await replay_runtime.execute_approved(
            tool_name="search",
            arguments={"query": "x"},
            tool_call_id="call-1",
            operation_id=meta["operation_id"],
            boundary_digest=meta["boundary_digest"],
        )

        assert replay.state is ToolCallState.UNKNOWN
        assert len(dao.results) == results_before

    async def test_claimed_replay_approves_with_metadata_without_wait(self) -> None:
        """已认领（已授且已派发）重放：短路批准并交接元数据，不进入等待。"""

        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _ApprovalDao(state=ToolGrantState.CLAIMED)
        runtime = _runtime(dispatcher, dao)

        results = await _request_approval(runtime)

        assert isinstance(results.approvals["call-1"], ToolApproved)
        assert results.metadata["call-1"] == {
            "operation_id": _operation_id(_SCOPE, "call-1"),
            "boundary_digest": _BOUNDARY_DIGEST,
        }
        assert dispatcher.requests == []
        assert dao.results == []

    async def test_revocation_before_grant_denies_with_permission_revoked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _ApprovalDao(state=ToolGrantState.REVOKED, approval=True)
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, answer={"approve": True})

        results = await _request_approval(runtime)

        denied = results.approvals["call-1"]
        assert isinstance(denied, ToolDenied)
        assert denied.message == "permission_revoked"
        assert dispatcher.requests == []
        assert dao.results[-1].outcome_state == "failed"
        # OPT-05：无法区分来源的撤销不冒认「人答」→ answered_by=policy。
        assert results.answered_by == {"call-1": "policy"}

    async def test_cancellation_while_waiting_propagates_with_zero_dispatch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _ApprovalDao()
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, error=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion 取消类异常无参数可断言，副作用在下方断言
            await _request_approval(runtime)

        assert dispatcher.requests == []
        assert dao.results == []

    async def test_admitted_but_expired_denies_with_approval_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _ApprovalDao(state=ToolGrantState.GRANTED, expires_in=-1.0)
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, answer={"approve": True})

        results = await _request_approval(runtime)

        denied = results.approvals["call-1"]
        assert isinstance(denied, ToolDenied)
        assert denied.message == "approval_timeout"
        assert dispatcher.requests == []
        # OPT-05：人已批准但决定过期，拒绝由有效期策略给出 → policy。
        assert results.answered_by == {"call-1": "policy"}

    async def test_claim_race_revocation_is_reclassified_precisely(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dao = _ApprovalDao()
        dispatcher = _RacingDispatcher(
            AgentServiceError(AgentErrorCode.SOURCE_DISABLED, "revoked", "svc-1:2"),
            lambda: setattr(dao, "state", ToolGrantState.REVOKED),
        )
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, answer={"approve": True})
        results = await _request_approval(runtime)
        meta = results.metadata["call-1"]

        outcome = await runtime.execute_approved(
            tool_name="search",
            arguments={"query": "x"},
            tool_call_id="call-1",
            operation_id=meta["operation_id"],
            boundary_digest=meta["boundary_digest"],
        )

        assert outcome.state is ToolCallState.FAILED
        assert outcome.result == {"state": "denied", "reason": "permission_revoked"}
        assert len(dispatcher.requests) == 1
        assert dao.results[-1].outcome_state == "failed"

    async def test_multiple_approvals_resolve_independently(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _ApprovalDao()
        runtime = _runtime(dispatcher, dao)
        tokens = _install_native_wait(monkeypatch, answer={"approve": True})
        requests = DeferredToolRequests(
            approvals=[
                ToolCallPart(tool_name="search", args={"query": "a"}, tool_call_id="call-1"),
                ToolCallPart(tool_name="search", args={"query": "b"}, tool_call_id="call-2"),
            ],
            validated_args={"call-1": {"query": "a"}, "call-2": {"query": "b"}},
        )

        results = await runtime.handle_deferred_tool_calls(None, requests)  # type: ignore[arg-type]

        assert set(results.approvals) == {"call-1", "call-2"}
        assert all(isinstance(value, ToolApproved) for value in results.approvals.values())
        assert set(results.metadata) == {"call-1", "call-2"}
        assert results.answered_by == {"call-1": "user", "call-2": "user"}
        assert len(tokens) == 2
        assert len(dao.decisions) == 2

    async def test_multiple_approvals_resolve_in_sorted_tool_call_id_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """3-1：多次审批按 ``tool_call_id`` 稳定排序顺序处理（重放按序号对齐）。"""

        dispatcher = _Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1"))
        dao = _ApprovalDao()
        runtime = _runtime(dispatcher, dao)
        _install_native_wait(monkeypatch, answer={"approve": True})
        requests = DeferredToolRequests(
            approvals=[
                ToolCallPart(tool_name="search", args={"query": "b"}, tool_call_id="call-2"),
                ToolCallPart(tool_name="search", args={"query": "a"}, tool_call_id="call-1"),
            ],
            validated_args={"call-1": {"query": "a"}, "call-2": {"query": "b"}},
        )

        results = await runtime.handle_deferred_tool_calls(None, requests)  # type: ignore[arg-type]

        assert results is not None
        assert [decision.tool_call_id for decision in dao.decisions] == ["call-1", "call-2"]
        assert set(results.approvals) == {"call-1", "call-2"}

    async def test_approval_wait_extends_current_leaf_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """3-1：审批等待的实测时长顺延叶预算（等人不占模型计算预算）。"""

        from services.agent_service.leaf_runtime import LeafBudgetClock, set_current_leaf_budget

        clock = LeafBudgetClock(asyncio.get_running_loop().time() + 30.0)
        before = clock.deadline
        dao = _ApprovalDao()
        runtime = _runtime(_Dispatcher(ToolCallOutcome(ToolCallState.COMPLETED, {}, "op-1")), dao)

        async def _fake_wait(*, name: str, ask: Any, timeout: Any) -> Any:
            await ask("token-0")
            await asyncio.sleep(0.02)
            return {"approve": True}

        monkeypatch.setattr(tool_runtime_module, "wait_for_external_event", _fake_wait)

        with set_current_leaf_budget(clock):
            results = await _request_approval(runtime)

        assert results is not None
        assert isinstance(results.approvals["call-1"], ToolApproved)
        assert clock.deadline >= before + 0.015


class TestMcpToolEvidence:
    """ERR-06：MCP 工具 ``completed`` 结果登记为可引用证据。"""

    @staticmethod
    def _ctx(collector: EvidenceCollector | None = None) -> Any:
        deps = SimpleNamespace(evidence=collector) if collector is not None else SimpleNamespace()
        return SimpleNamespace(
            tool_call_metadata={"operation_id": "op-1", "boundary_digest": "digest-1"},
            tool_call_id="call-1",
            deps=deps,
        )

    @staticmethod
    def _runtime(outcome: ToolCallOutcome) -> ToolRuntime:
        async def _execute_approved(**_kwargs: Any) -> ToolCallOutcome:
            return outcome

        return cast(
            ToolRuntime,
            SimpleNamespace(identity=_IDENTITY, execute_approved=_execute_approved),
        )

    async def test_mapping_result_merges_evidence_id_and_records(self) -> None:
        collector = EvidenceCollector()
        runtime = self._runtime(ToolCallOutcome(ToolCallState.COMPLETED, {"price": 12.5}, "op-1"))

        text = await _make_tool_fn(runtime, "search")(self._ctx(collector), query="x")

        payload = json.loads(text)
        assert payload == {"evidence_id": "mcp:svc-1:search:op-1", "price": 12.5}
        assert collector.items == {"mcp:svc-1:search:op-1": text}

    @pytest.mark.parametrize(
        ("result", "expected_result"),
        [
            ({"evidence_id": "svc-owned", "price": 1}, {"evidence_id": "svc-owned", "price": 1}),
            ([1, 2], [1, 2]),
            ("plain", "plain"),
            (None, None),
        ],
    )
    async def test_non_mergeable_results_are_wrapped(self, result: Any, expected_result: Any) -> None:
        collector = EvidenceCollector()
        runtime = self._runtime(ToolCallOutcome(ToolCallState.COMPLETED, result, "op-9"))

        text = await _make_tool_fn(runtime, "search")(self._ctx(collector), query="x")

        payload = json.loads(text)
        assert payload == {"evidence_id": "mcp:svc-1:search:op-9", "result": expected_result}
        assert "mcp:svc-1:search:op-9" in collector.ids

    async def test_failed_outcome_is_not_recorded(self) -> None:
        collector = EvidenceCollector()
        runtime = self._runtime(ToolCallOutcome(ToolCallState.FAILED, {"error": "boom"}, "op-2"))

        text = await _make_tool_fn(runtime, "search")(self._ctx(collector), query="x")

        assert json.loads(text)["state"] == "failed"
        assert collector.ids == frozenset()

    async def test_missing_collector_does_not_raise(self) -> None:
        runtime = self._runtime(ToolCallOutcome(ToolCallState.COMPLETED, {"price": 1}, "op-3"))

        text = await _make_tool_fn(runtime, "search")(self._ctx(), query="x")

        assert json.loads(text)["evidence_id"] == "mcp:svc-1:search:op-3"


def _completed_outcome() -> ToolCallOutcome:
    return ToolCallOutcome(ToolCallState.COMPLETED, {"result": "ok"}, "op")


class TestToolRuntimeGuardBranches:
    """交接防伪造 / 参数非法 / 未知工具与纯判定函数：fail-closed 且零外发。"""

    async def test_execute_approved_rejects_operation_mismatch(self) -> None:
        runtime = _runtime(_Dispatcher(_completed_outcome()), _Dao())

        outcome = await runtime.execute_approved(
            tool_name="search",
            arguments={"query": "x"},
            tool_call_id="call-1",
            operation_id="op-other",
            boundary_digest=_BOUNDARY_DIGEST,
        )

        assert outcome.state is ToolCallState.FAILED
        assert outcome.result == {"state": "denied", "reason": AgentErrorCode.INPUT_INVALID.value}

    async def test_execute_approved_rejects_invalid_arguments(self) -> None:
        runtime = _runtime(_Dispatcher(_completed_outcome()), _Dao())
        operation_id = _operation_id(_SCOPE, "call-1")

        outcome = await runtime.execute_approved(
            tool_name="search",
            arguments={"query": object()},
            tool_call_id="call-1",
            operation_id=operation_id,
            boundary_digest=_BOUNDARY_DIGEST,
        )

        assert outcome.state is ToolCallState.FAILED
        assert outcome.result == {"state": "failed", "error": "invalid_arguments"}

    async def test_execute_approved_rejects_unknown_tool(self) -> None:
        runtime = _runtime(_Dispatcher(_completed_outcome()), _Dao())
        operation_id = _operation_id(_SCOPE, "call-1")

        outcome = await runtime.execute_approved(
            tool_name="unknown-tool",
            arguments={"query": "x"},
            tool_call_id="call-1",
            operation_id=operation_id,
            boundary_digest=_BOUNDARY_DIGEST,
        )

        assert outcome.state is ToolCallState.FAILED
        assert outcome.result == {"state": "denied", "reason": AgentErrorCode.INPUT_INVALID.value}

    async def test_handler_without_approvals_is_not_taken_over(self) -> None:
        runtime = _runtime(_Dispatcher(_completed_outcome()), _Dao())
        from types import SimpleNamespace

        assert (
            await runtime.handle_deferred_tool_calls(None, SimpleNamespace(calls=(), approvals=(), validated_args={}))
            is None
        )  # type: ignore[arg-type]  # 单测显式喂入 None / 非协议对象，验证入参护栏
        assert (
            await runtime.handle_deferred_tool_calls(
                None, SimpleNamespace(calls=(object(),), approvals=(), validated_args={})
            )
            is None
        )  # type: ignore[arg-type]  # 单测显式喂入 None / 非协议对象，验证入参护栏

    def test_parse_wire_moment_rejects_malformed(self) -> None:
        from services.agent_service.tool_runtime import _parse_wire_moment

        assert _parse_wire_moment(None) is None
        assert _parse_wire_moment("not-a-moment") is None

    def test_operation_started_detects_any_outbound_state(self) -> None:
        from services.agent_service.tool_runtime import _operation_started
        from types import SimpleNamespace

        assert (
            _operation_started(SimpleNamespace(operation_phase="prepared", effect_state=None, io_state=None)) is False
        )
        assert _operation_started(SimpleNamespace(operation_phase="called", effect_state=None, io_state=None)) is True
        assert (
            _operation_started(SimpleNamespace(operation_phase=None, effect_state="dispatched", io_state=None)) is True
        )
        assert _operation_started(SimpleNamespace(operation_phase=None, effect_state=None, io_state="started")) is True

    def test_revocation_reason_distinguishes_user_rejection(self) -> None:
        from services.agent_service.tool_runtime import PERMISSION_REJECTED, PERMISSION_REVOKED, _revocation_reason
        from types import SimpleNamespace

        assert _revocation_reason(SimpleNamespace(approval=False)) == PERMISSION_REJECTED
        assert _revocation_reason(SimpleNamespace(approval=None)) == PERMISSION_REVOKED

    def test_canonical_text_rejects_non_json_payload(self) -> None:
        from services.agent_service.tool_runtime import _canonical_text

        with pytest.raises(AgentServiceError, match="canonical json"):
            _canonical_text({"bad": object()})


class TestToolRuntimePureTextHelpers:
    """答复解析 / 结果文本 / 证据封装：形态不明一律 fail-closed，不伪装成功。"""

    def test_approval_answer_rejects_malformed_payloads(self) -> None:
        from services.agent_service.tool_runtime import _approval_answer

        assert _approval_answer(["not", "mapping"]) == (False, AgentErrorCode.INPUT_INVALID.value)
        assert _approval_answer({}) == (False, AgentErrorCode.INPUT_INVALID.value)
        assert _approval_answer({"approve": "yes"}) == (False, AgentErrorCode.INPUT_INVALID.value)

    def test_approval_answer_distinguishes_approval_and_reasons(self) -> None:
        from services.agent_service.tool_runtime import PERMISSION_REJECTED, PERMISSION_REVOKED, _approval_answer

        assert _approval_answer({"approve": True}) == (True, "")
        assert _approval_answer({"approve": False, "reason": PERMISSION_REVOKED}) == (False, PERMISSION_REVOKED)
        # 未知原因串不得透传：归一为用户拒绝
        assert _approval_answer({"approve": False, "reason": "weird"}) == (False, PERMISSION_REJECTED)

    def test_result_text_marks_unknown_and_failed_explicitly(self) -> None:
        from services.agent_service.tool_runtime import _tool_result_text

        unknown = json.loads(_tool_result_text(ToolCallOutcome(ToolCallState.UNKNOWN, None, "op-1")))
        assert unknown == {"state": "unknown", "operation_id": "op-1"}

        failed = json.loads(_tool_result_text(ToolCallOutcome(ToolCallState.FAILED, {"reason": "x"}, "op-2")))
        assert failed == {"state": "failed", "operation_id": "op-2", "reason": "x"}

        failed_empty = json.loads(_tool_result_text(ToolCallOutcome(ToolCallState.FAILED, None, "op-3")))
        assert failed_empty == {"state": "failed", "operation_id": "op-3"}

        completed_none = json.loads(_tool_result_text(ToolCallOutcome(ToolCallState.COMPLETED, None, "op-4")))
        assert completed_none == {"state": "completed"}

        completed = json.loads(_tool_result_text(ToolCallOutcome(ToolCallState.COMPLETED, {"rows": 1}, "op-5")))
        assert completed == {"rows": 1}

    def test_evidence_wrapped_text_merges_or_wraps(self) -> None:
        from services.agent_service.tool_runtime import _evidence_wrapped_text

        merged = json.loads(_evidence_wrapped_text("ev-1", {"rows": 1}))
        assert merged == {"evidence_id": "ev-1", "rows": 1}

        wrapped_mapping = json.loads(_evidence_wrapped_text("ev-2", {"evidence_id": "other"}))
        assert wrapped_mapping == {"evidence_id": "ev-2", "result": {"evidence_id": "other"}}

        wrapped_list = json.loads(_evidence_wrapped_text("ev-3", [1, 2]))
        assert wrapped_list == {"evidence_id": "ev-3", "result": [1, 2]}

    async def test_tool_fn_without_call_metadata_fails_closed(self) -> None:
        from types import SimpleNamespace

        from services.agent_service.tool_runtime import _make_tool_fn

        runtime = _runtime(_Dispatcher(_completed_outcome()), _Dao())
        tool_fn = _make_tool_fn(runtime, "search")

        text = await tool_fn(SimpleNamespace(tool_call_metadata=None), query="x")

        assert json.loads(text) == {"state": "failed", "error": "missing_call_metadata"}
