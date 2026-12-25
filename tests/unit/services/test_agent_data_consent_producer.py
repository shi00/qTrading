"""叶执行资料许可申请生产者单测（F-06-2b）。

覆盖：pending 申请构造（v1/v2 + 会诊条目）、幂等复用（pending/approved）、
终态后按确定性身份新建、连接/来源事实不可证时整体 fail-closed（零决定）、
并发双创建冲突回读胜者、有效期与可核验语义、默认连接事实解析（冻结/新鲜交叉核）。
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core.agent_types import (
    DATA_CONSENT_ROLE_ADVISOR,
    AgentErrorCode,
    AgentServiceError,
    ConnectionAuthorizationRef,
    DataConsentBinding,
    DataConsentCommand,
    DataConsentConnectionAuthorization,
    DataConsentSourceItem,
    DataConsentState,
    PlanNodeSpec,
    SelectedRange,
    Selection,
    SourceKind,
    SourceLocator,
    SourceVersionRef,
    data_consent_source_scope_digest,
    decode_data_consent_binding,
    encode_data_consent_binding,
    selected_range_digest,
    sha256_hex,
)
from core.model_management_types import ExecutionSnapshot
from services.agent_service import data_consent as dc
from services.agent_service.data_consent import (
    DATA_CONSENT_PENDING_TTL,
    ConnectionFacts,
    consent_covers_dispatch,
    consent_payload_covers_dispatch,
    ensure_pending_data_consent,
    is_data_consent_usable,
    resolve_connection_facts,
)
from services.agent_service.leaf_runtime import resolve_leaf_data_consent
from services.agent_service.workflows import LeafExecutionContext
from services.ai_service.scenario_dispatch import build_route_snapshot

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 7, 9, 0, 0, tzinfo=UTC)
_SCENARIO = "agent_research"


def _wire(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


_FACTS = SimpleNamespace(
    user_scope="user-1",
    owner_epoch=3,
    run_epoch=2,
    session_id="session-1",
    input_revision=1,
)


def _source_item() -> DataConsentSourceItem:
    text = "研究三家公司：A、B、C"
    digest = sha256_hex(text)
    origin = SourceVersionRef(
        source_kind=SourceKind.ATTACHMENT,
        source_id="src-1",
        source_version="1",
        source_digest=digest,
    )
    selected = SelectedRange(selection=Selection(kind="all"))
    return DataConsentSourceItem(
        source_kind=SourceKind.ATTACHMENT,
        source_id="src-1",
        source_version="1",
        source_digest=digest,
        selected_range=selected,
        locator=SourceLocator(locator_kind="source_range", origin_ref=origin, selection=Selection(kind="all")),
        selected_range_digest=selected_range_digest(selected),
        representation_version="utf8-v1",
        representation_digest=sha256_hex(text),
        provenance_refs=(),
    )


def _context(*, with_source: bool = False, node_id: str = "n1", round_id: str = "round-1") -> LeafExecutionContext:
    refs: tuple[SourceVersionRef, ...] = ()
    if with_source:
        refs = (
            SourceVersionRef(
                source_kind=SourceKind.ATTACHMENT,
                source_id="src-1",
                source_version="1",
                source_digest=sha256_hex("研究三家公司：A、B、C"),
            ),
        )
    return LeafExecutionContext(
        execution_id="execution-1",
        round_id=round_id,
        plan_digest="b" * 64,
        node=PlanNodeSpec(node_id=node_id, target="梳理公司业务", role_key="analyst", source_refs=refs),
    )


def _snapshot(*, advisor: bool = False, scope_version: int = 1) -> ExecutionSnapshot:
    route: dict[str, Any] = {
        "route_revision": 1,
        "transient_retries": 0,
        "fallback_enabled": False,
        "total_timeout_seconds": 30.0,
    }
    if advisor:
        route["advisor_connection_id"] = "conn-advisor"
    candidates = (
        {
            "candidate_index": 0,
            "task_id": "agent_research",
            "connection_id": "conn-local",
            "budget_limit_cny": None,
            "budget_policy_snapshot": None,
            "target_fingerprint": "fp-local",
            "purpose": "agent_research",
        },
    )
    advisor_candidate = (
        {
            "candidate_index": 0,
            "task_id": "agent_research",
            "connection_id": "conn-advisor",
            "budget_limit_cny": None,
            "budget_policy_snapshot": None,
            "target_fingerprint": "fp-advisor",
            "purpose": "agent_research",
        }
        if advisor
        else None
    )
    return ExecutionSnapshot(
        snapshot_id="snap-1",
        run_id=None,
        config_revision=1,
        routes=(
            build_route_snapshot(
                route,
                scenario_id="agent_research",
                candidates=candidates,
                advisor_candidate=advisor_candidate,
            ),
        ),
        connections=(
            {"connection_id": "conn-local", "connection_revision": 1, "credential_version": None},
            {"connection_id": "conn-advisor", "connection_revision": 2, "credential_version": "adv-v1"},
        ),
        business_contract_versions={},
        security_scope_version=scope_version,
        created_at="2026-12-07T00:00:00.000000Z",
    )


async def _facts(user_scope: str, snapshot: ExecutionSnapshot, candidate: Any) -> ConnectionFacts | None:
    connection_id = candidate.get("connection_id")
    if connection_id == "conn-local":
        return ConnectionFacts(
            connection_id="conn-local",
            connection_revision=1,
            security_revision=4,
            credential_version=None,
            target_fingerprint="fp-local",
            purpose="agent_research",
            adapter_kind="gguf_chat",
        )
    if connection_id == "conn-advisor":
        return ConnectionFacts(
            connection_id="conn-advisor",
            connection_revision=2,
            security_revision=4,
            credential_version="adv-v1",
            target_fingerprint="fp-advisor",
            purpose="agent_research",
            adapter_kind="litellm_chat",
        )
    return None


async def _none_facts(user_scope: str, snapshot: ExecutionSnapshot, candidate: Any) -> ConnectionFacts | None:
    return None


def _authority(binding: DataConsentBinding, revision: int | None = None) -> Any:
    return SimpleNamespace(
        consent_id=binding.consent_id, revision=revision or binding.consent_revision, binding=binding
    )


def _binding(
    *,
    consent_id: str = "dec-existing",
    state: DataConsentState = DataConsentState.PENDING,
    expires_at: str | None = None,
    revision: int = 1,
) -> DataConsentBinding:
    selections: tuple[DataConsentSourceItem, ...] = ()
    return DataConsentBinding(
        schema_version=1,
        consent_id=consent_id,
        consent_revision=revision,
        state=state,
        approver_ref="user-1" if state is DataConsentState.APPROVED else None,
        user_scope="user-1",
        execution_id="execution-1",
        round_id="round-1",
        valid_from=_wire(_NOW - timedelta(minutes=1)) if state is DataConsentState.APPROVED else None,
        expires_at=expires_at,
        requires_egress_grant=False,
        connection_authorization_ref=ConnectionAuthorizationRef(
            connection_id="conn-local",
            target_fingerprint="fp-local",
            purpose="agent_research",
            scope_version=1,
            verified_connection_grant_id=None,
        ),
        connection_revision=1,
        security_revision=4,
        credential_version=None,
        target_fingerprint="fp-local",
        purpose="agent_research",
        scope_version=1,
        source_selections=selections,
        source_scope_digest=data_consent_source_scope_digest(selections),
    )


def _advisor_authorization(**overrides: Any) -> DataConsentConnectionAuthorization:
    """会诊连接批准条目（默认与 ``_snapshot(advisor=True)`` 的冻结事实逐项一致）。"""

    fields: dict[str, Any] = {
        "connection_id": "conn-advisor",
        "connection_revision": 2,
        "security_revision": 4,
        "credential_version": "adv-v1",
        "target_fingerprint": "fp-advisor",
        "purpose": "agent_research",
        "scope_version": 1,
        "role": DATA_CONSENT_ROLE_ADVISOR,
    }
    fields.update(overrides)
    return DataConsentConnectionAuthorization(**fields)


def _advisor_binding(**overrides: Any) -> DataConsentBinding:
    """带会诊条目的 v2 许可（``schema_version=2``）。"""

    fields: dict[str, Any] = {
        "schema_version": 2,
        "connection_authorizations": (_advisor_authorization(),),
    }
    fields.update(overrides)
    return dataclasses.replace(_binding(state=DataConsentState.APPROVED), **fields)


def _consent_payload(binding: DataConsentBinding) -> dict[str, Any]:
    return {
        "user_scope": binding.user_scope,
        "operation_id": "op",
        "consent_id": binding.consent_id,
        "expected_consent_revision": binding.consent_revision,
        "connection_id": binding.connection_authorization_ref.connection_id,
        "connection_revision": binding.connection_revision,
        "security_revision": binding.security_revision,
        "credential_version": binding.credential_version,
        "purpose": binding.purpose,
        "target_fingerprint": binding.target_fingerprint,
        "scope_version": binding.scope_version,
        "source_selections": binding.source_selections,
        "source_scope_digest": binding.source_scope_digest,
        "owner_epoch": 3,
        "run_epoch": 2,
    }


def _advisor_consent_payload(binding: DataConsentBinding) -> dict[str, Any]:
    """装配侧多连接上下文（与 ``resolve_leaf_data_consent`` 产出的 ``connection_consents`` 同形）。"""

    payload = _consent_payload(binding)
    consents = tuple(
        {
            "role": authorization.role,
            "consent": {
                **payload,
                "connection_id": authorization.connection_id,
                "connection_revision": authorization.connection_revision,
                "security_revision": authorization.security_revision,
                "credential_version": authorization.credential_version,
                "target_fingerprint": authorization.target_fingerprint,
                "purpose": authorization.purpose,
                "scope_version": authorization.scope_version,
            },
        }
        for authorization in binding.connection_authorizations
    )
    return {**payload, "connection_consents": consents}


class _Dao:
    def __init__(
        self,
        *,
        authority: Any = None,
        winner: Any = None,
        source_items: tuple[DataConsentSourceItem, ...] = (),
        conflict: bool = False,
        save_error: Exception | None = None,
    ) -> None:
        self.authority = authority
        self.winner = winner
        self.source_items = source_items
        self.conflict = conflict
        self.save_error = save_error
        self.saved: list[DataConsentCommand] = []
        self.source_refs: tuple[Any, ...] | None = None
        self.authority_reads = 0
        self.facts_round_id: str | None = None

    async def read_leaf_dispatch_facts(self, execution_id: str, round_id: str) -> Any:
        assert execution_id == "execution-1"
        self.facts_round_id = round_id
        return _FACTS

    async def read_authoritative_data_consent(self, *, execution_id: str, round_id: str, node_id: str) -> Any:
        self.authority_reads += 1
        if self.authority_reads > 1 and self.winner is not None:
            return self.winner
        return self.authority

    async def read_data_consent_source_items(
        self, *, user_scope: str, refs: tuple[Any, ...]
    ) -> tuple[DataConsentSourceItem, ...]:
        self.source_refs = refs
        return self.source_items

    async def save_data_consent_decision(self, command: DataConsentCommand) -> DataConsentBinding:
        if self.save_error is not None:
            raise self.save_error
        if self.conflict:
            raise AgentServiceError(AgentErrorCode.INPUT_CONFLICT, "concurrent create", command.consent_id)
        self.saved.append(command)
        self.authority = _authority(command.binding)
        return command.binding


class TestEnsurePendingDataConsent:
    async def test_creates_pending_v1_application_from_authoritative_facts(self) -> None:
        dao = _Dao()
        binding = await ensure_pending_data_consent(
            _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
        )

        assert binding.state is DataConsentState.PENDING
        assert binding.consent_revision == 1
        assert binding.schema_version == 1
        assert binding.connection_authorizations == ()
        assert binding.user_scope == "user-1"
        assert binding.execution_id == "execution-1"
        assert binding.round_id == "round-1"
        assert binding.connection_authorization_ref.connection_id == "conn-local"
        assert binding.target_fingerprint == "fp-local"
        assert binding.requires_egress_grant is False
        assert binding.security_revision == 4
        assert binding.expires_at == _wire(_NOW + DATA_CONSENT_PENDING_TTL)
        assert binding.consent_id.startswith("data_consent_")
        assert len(dao.saved) == 1
        command = dao.saved[0]
        assert command.session_id == "session-1"
        assert command.node_id == "n1"
        assert command.command.expected_revision == 0
        assert command.command.source_module == dc.DATA_CONSENT_SOURCE_MODULE
        assert command.command.command_id == f"leaf_data_consent:{binding.consent_id}"
        assert dao.source_refs == ()
        wire = encode_data_consent_binding(binding)
        assert len(wire) == 20
        assert decode_data_consent_binding(wire, "$") == binding

    async def test_includes_frozen_manifest_sources(self) -> None:
        item = _source_item()
        dao = _Dao(source_items=(item,))
        binding = await ensure_pending_data_consent(
            _context(with_source=True),
            snapshot=_snapshot(),
            dao=dao,
            scenario_id=_SCENARIO,
            connection_facts=_facts,
            now=_NOW,
        )

        assert binding.source_selections == (item,)
        assert binding.source_scope_digest == data_consent_source_scope_digest((item,))
        assert dao.source_refs is not None and len(dao.source_refs) == 1

    async def test_advisor_connection_uses_v2_encoding(self) -> None:
        dao = _Dao()
        binding = await ensure_pending_data_consent(
            _context(),
            snapshot=_snapshot(advisor=True),
            dao=dao,
            scenario_id=_SCENARIO,
            connection_facts=_facts,
            now=_NOW,
        )

        assert binding.schema_version == 2
        assert len(binding.connection_authorizations) == 1
        authorization = binding.connection_authorizations[0]
        assert authorization.role == DATA_CONSENT_ROLE_ADVISOR
        assert authorization.connection_id == "conn-advisor"
        assert authorization.connection_revision == 2
        assert authorization.credential_version == "adv-v1"
        assert authorization.target_fingerprint == "fp-advisor"
        assert authorization.security_revision == 4
        wire = encode_data_consent_binding(binding)
        assert len(wire) == 21
        assert decode_data_consent_binding(wire, "$") == binding

    async def test_reuses_unexpired_pending_authority(self) -> None:
        existing = _binding(expires_at=_wire(_NOW + timedelta(minutes=4)))
        dao = _Dao(authority=_authority(existing))
        binding = await ensure_pending_data_consent(
            _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
        )

        assert binding is existing
        assert dao.saved == []

    async def test_reuses_unexpired_approved_authority(self) -> None:
        existing = _binding(
            state=DataConsentState.APPROVED,
            expires_at=_wire(_NOW + timedelta(minutes=4)),
        )
        dao = _Dao(authority=_authority(existing, revision=2))
        binding = await ensure_pending_data_consent(
            _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
        )

        assert binding is existing
        assert dao.saved == []

    async def test_expired_approved_creates_new_decision(self) -> None:
        expired = _binding(state=DataConsentState.APPROVED, expires_at=_wire(_NOW - timedelta(seconds=1)))
        dao = _Dao(authority=_authority(expired, revision=2))
        binding = await ensure_pending_data_consent(
            _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
        )

        assert binding.state is DataConsentState.PENDING
        assert binding.consent_id != expired.consent_id
        assert binding.consent_revision == 1
        assert len(dao.saved) == 1

    async def test_revoked_authority_creates_new_decision(self) -> None:
        revoked = _binding(state=DataConsentState.REVOKED, expires_at=_wire(_NOW + timedelta(minutes=4)))
        dao = _Dao(authority=_authority(revoked, revision=3))
        binding = await ensure_pending_data_consent(
            _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
        )

        assert binding.consent_id != revoked.consent_id
        assert len(dao.saved) == 1

    async def test_expired_pending_creates_new_decision(self) -> None:
        stale = _binding(expires_at=_wire(_NOW - timedelta(seconds=1)))
        dao = _Dao(authority=_authority(stale))
        binding = await ensure_pending_data_consent(
            _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
        )

        assert binding.consent_id != stale.consent_id
        assert len(dao.saved) == 1

    async def test_advisor_facts_unavailable_fails_closed(self) -> None:
        dao = _Dao()

        async def _no_advisor(user_scope: str, snapshot: ExecutionSnapshot, candidate: Any) -> ConnectionFacts | None:
            if candidate.get("connection_id") == "conn-advisor":
                return None
            return await _facts(user_scope, snapshot, candidate)

        with pytest.raises(ValueError) as excinfo:
            await ensure_pending_data_consent(
                _context(),
                snapshot=_snapshot(advisor=True),
                dao=dao,
                scenario_id=_SCENARIO,
                connection_facts=_no_advisor,
                now=_NOW,
            )
        assert "advisor" in str(excinfo.value)
        assert dao.saved == []

    async def test_missing_advisor_evidence_fails_closed(self) -> None:
        snapshot = _snapshot(advisor=True)
        route = dict(snapshot.routes[0])
        route.pop("advisor_candidate", None)
        broken = dataclasses.replace(snapshot, routes=(route,))
        dao = _Dao()

        with pytest.raises(ValueError) as excinfo:
            await ensure_pending_data_consent(
                _context(), snapshot=broken, dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
            )
        assert "advisor" in str(excinfo.value)
        assert dao.saved == []

    async def test_primary_facts_unavailable_fails_closed(self) -> None:
        dao = _Dao()
        with pytest.raises(ValueError) as excinfo:
            await ensure_pending_data_consent(
                _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_none_facts, now=_NOW
            )
        assert "primary" in str(excinfo.value)
        assert dao.saved == []

    async def test_snapshot_without_route_fails_closed(self) -> None:
        snapshot = dataclasses.replace(_snapshot(), routes=())
        dao = _Dao()
        with pytest.raises(ValueError) as excinfo:
            await ensure_pending_data_consent(
                _context(), snapshot=snapshot, dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
            )
        assert "route" in str(excinfo.value)
        assert dao.saved == []

    async def test_concurrent_create_conflict_returns_winner(self) -> None:
        winner = _binding(consent_id="dec-winner")
        dao = _Dao(conflict=True, winner=_authority(winner))
        binding = await ensure_pending_data_consent(
            _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
        )

        assert binding is winner
        assert dao.saved == []

    async def test_conflict_with_expired_winner_propagates(self) -> None:
        """并发胜者已过期：不得返回不可操作绑定（否则叶等待一个不可能获批的决定）。"""

        stale = _binding(expires_at=_wire(_NOW - timedelta(seconds=1)))
        dao = _Dao(conflict=True, winner=_authority(stale))

        with pytest.raises(AgentServiceError) as excinfo:
            await ensure_pending_data_consent(
                _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
            )
        assert excinfo.value.code is AgentErrorCode.INPUT_CONFLICT

    async def test_conflict_with_revoked_winner_propagates(self) -> None:
        revoked = _binding(state=DataConsentState.REVOKED, expires_at=_wire(_NOW + timedelta(minutes=4)))
        dao = _Dao(conflict=True, winner=_authority(revoked))

        with pytest.raises(AgentServiceError) as excinfo:
            await ensure_pending_data_consent(
                _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
            )
        assert excinfo.value.code is AgentErrorCode.INPUT_CONFLICT

    async def test_conflict_with_advisor_drift_winner_propagates(self) -> None:
        """胜者会诊条目的连接版本漂移：同样重抛原冲突异常。"""

        drifted = _advisor_binding(
            state=DataConsentState.PENDING,
            expires_at=_wire(_NOW + timedelta(minutes=4)),
            connection_authorizations=(_advisor_authorization(connection_revision=3),),
        )
        dao = _Dao(conflict=True, winner=_authority(drifted))

        with pytest.raises(AgentServiceError) as excinfo:
            await ensure_pending_data_consent(
                _context(),
                snapshot=_snapshot(advisor=True),
                dao=dao,
                scenario_id=_SCENARIO,
                connection_facts=_facts,
                now=_NOW,
            )
        assert excinfo.value.code is AgentErrorCode.INPUT_CONFLICT

    async def test_conflict_without_winner_propagates(self) -> None:
        dao = _Dao(conflict=True, winner=None)
        with pytest.raises(AgentServiceError) as excinfo:
            await ensure_pending_data_consent(
                _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
            )
        assert excinfo.value.code is AgentErrorCode.INPUT_CONFLICT

    async def test_route_without_candidates_fails_closed(self) -> None:
        snapshot = dataclasses.replace(_snapshot(), routes=({"scenario_id": _SCENARIO},))
        dao = _Dao()

        with pytest.raises(ValueError) as excinfo:
            await ensure_pending_data_consent(
                _context(), snapshot=snapshot, dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
            )
        assert "primary candidate" in str(excinfo.value)
        assert dao.saved == []

    async def test_advisor_must_differ_from_primary(self) -> None:
        """会诊连接与主连接相同不构成「第二个模型」：零决定、零外发。"""

        async def _same_facts(user_scope: str, snapshot: ExecutionSnapshot, candidate: Any) -> ConnectionFacts | None:
            return ConnectionFacts(
                connection_id="conn-local",
                connection_revision=1,
                security_revision=4,
                credential_version=None,
                target_fingerprint="fp-local",
                purpose="agent_research",
                adapter_kind="gguf_chat",
            )

        dao = _Dao()

        with pytest.raises(ValueError) as excinfo:
            await ensure_pending_data_consent(
                _context(),
                snapshot=_snapshot(advisor=True),
                dao=dao,
                scenario_id=_SCENARIO,
                connection_facts=_same_facts,
                now=_NOW,
            )
        assert "must differ" in str(excinfo.value)
        assert dao.saved == []

    async def test_non_conflict_save_failure_propagates(self) -> None:
        dao = _Dao(save_error=AgentServiceError(AgentErrorCode.PERSISTENCE_UNAVAILABLE, "db down", "x"))

        with pytest.raises(AgentServiceError) as excinfo:
            await ensure_pending_data_consent(
                _context(), snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
            )
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE


class _RoundIsolationDao(_Dao):
    """重试轮只读本轮决定：任何跨轮定位读取都视为缺陷（D08-10 / M19 单轮隔离）。"""

    async def read_latest_node_data_consent(self, *, execution_id: str, node_id: str) -> Any:
        raise AssertionError("cross-round consent lookup must not be used (single-round isolation)")


class TestRoundIsolation:
    """D08-10：新轮（重试轮）不得复用旧轮批准，申请身份必须绑定当前轮。"""

    async def test_round_two_retry_requires_fresh_round_bound_application(self) -> None:
        dao = _RoundIsolationDao()
        context = _context(round_id="round-2")

        # 当前轮无决定 → 装配侧按「无许可」处置（不得借用其他轮批准）。
        assert await resolve_leaf_data_consent(context, dao=dao) is None

        binding = await ensure_pending_data_consent(
            context, snapshot=_snapshot(), dao=dao, scenario_id=_SCENARIO, connection_facts=_facts, now=_NOW
        )

        # 新建待批决定的轮归属 == 当前轮：``claim_data_consent`` 的轮归属核验
        # 因此通过（旧行为复用 round-1 批准 → operation_scope_mismatch 死锁）。
        assert dao.facts_round_id == "round-2"
        assert binding.state is DataConsentState.PENDING
        assert binding.round_id == "round-2"
        assert dao.saved[-1].round_id == "round-2"


class TestIsDataConsentUsable:
    def test_pending_without_expiry_is_actionable(self) -> None:
        assert is_data_consent_usable(_binding(state=DataConsentState.PENDING), _NOW) is True

    def test_pending_past_expiry_is_not_actionable(self) -> None:
        binding = _binding(state=DataConsentState.PENDING, expires_at=_wire(_NOW - timedelta(seconds=1)))
        assert is_data_consent_usable(binding, _NOW) is False

    def test_approved_without_expiry_is_not_usable(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED, expires_at=None)
        assert is_data_consent_usable(binding, _NOW) is False

    def test_approved_future_expiry_is_usable(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED, expires_at=_wire(_NOW + timedelta(minutes=1)))
        assert is_data_consent_usable(binding, _NOW) is True

    def test_terminal_states_are_not_usable(self) -> None:
        assert is_data_consent_usable(_binding(state=DataConsentState.REVOKED), _NOW) is False
        assert (
            is_data_consent_usable(
                _binding(state=DataConsentState.EXPIRED, expires_at=_wire(_NOW - timedelta(minutes=1))), _NOW
            )
            is False
        )


class _MmSnapshot:
    def __init__(
        self,
        *,
        connections: tuple[dict[str, Any], ...],
        security_revision: int = 4,
        security_scope_version: int = 1,
    ) -> None:
        self.connections = connections
        self.security_revision = security_revision
        self.security_scope_version = security_scope_version


def _egress_connection(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "connection_id": "conn-local",
        "enabled": True,
        "adapter_kind": "litellm_chat",
        "api_base": "https://api.example.com:443/v1",
        "connection_revision": 1,
        "credential_version": None,
    }
    entry.update(overrides)
    return entry


def _patch_snapshot(monkeypatch: pytest.MonkeyPatch, mm: _MmSnapshot) -> None:
    class _Service:
        async def get_snapshot(self) -> _MmSnapshot:
            return mm

    monkeypatch.setattr(dc, "_new_config_service", lambda: _Service())


def _frozen_snapshot(*, connection: dict[str, Any] | None = None, scope_version: int = 1) -> ExecutionSnapshot:
    entry = (
        connection
        if connection is not None
        else {
            "connection_id": "conn-local",
            "connection_revision": 1,
            "credential_version": None,
            "adapter_kind": "litellm_chat",
        }
    )
    return ExecutionSnapshot(
        snapshot_id="snap-1",
        run_id=None,
        config_revision=1,
        routes=(
            build_route_snapshot(
                {
                    "route_revision": 1,
                    "transient_retries": 0,
                    "fallback_enabled": False,
                    "total_timeout_seconds": 30.0,
                },
                scenario_id="agent_research",
                candidates=(
                    {
                        "candidate_index": 0,
                        "task_id": "agent_research",
                        "connection_id": "conn-local",
                        "budget_limit_cny": None,
                        "budget_policy_snapshot": None,
                        "target_fingerprint": "https://api.example.com:443/v1",
                        "purpose": "agent_research",
                    },
                ),
            ),
        ),
        connections=(entry,),
        business_contract_versions={},
        security_scope_version=scope_version,
        created_at="2026-12-07T00:00:00.000000Z",
    )


def _candidate() -> dict[str, Any]:
    return {
        "connection_id": "conn-local",
        "target_fingerprint": "https://api.example.com:443/v1",
        "purpose": "agent_research",
    }


class TestConsentCoversDispatch:
    def _payload(self, binding: DataConsentBinding) -> dict[str, Any]:
        return _consent_payload(binding)

    def test_matching_consent_covers_current_dispatch(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        assert consent_covers_dispatch(binding, snapshot=_snapshot(), source_refs=(), scenario_id=_SCENARIO) is True
        assert (
            consent_payload_covers_dispatch(
                self._payload(binding), snapshot=_snapshot(), source_refs=(), scenario_id=_SCENARIO
            )
            is True
        )

    def test_connection_drift_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        payload = self._payload(binding)
        payload["connection_id"] = "conn-other"
        assert (
            consent_payload_covers_dispatch(payload, snapshot=_snapshot(), source_refs=(), scenario_id=_SCENARIO)
            is False
        )

    def test_scope_version_drift_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED, revision=1)
        payload = self._payload(binding)
        payload["scope_version"] = 2
        assert (
            consent_payload_covers_dispatch(payload, snapshot=_snapshot(), source_refs=(), scenario_id=_SCENARIO)
            is False
        )

    def test_source_set_drift_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        ref = SourceVersionRef(
            source_kind=SourceKind.ATTACHMENT, source_id="src-1", source_version="1", source_digest="a" * 64
        )
        assert (
            consent_covers_dispatch(binding, snapshot=_snapshot(), source_refs=(ref,), scenario_id=_SCENARIO) is False
        )

    def test_missing_advisor_authorization_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        assert (
            consent_covers_dispatch(binding, snapshot=_snapshot(advisor=True), source_refs=(), scenario_id=_SCENARIO)
            is False
        )
        payload = self._payload(binding)
        assert (
            consent_payload_covers_dispatch(
                payload, snapshot=_snapshot(advisor=True), source_refs=(), scenario_id=_SCENARIO
            )
            is False
        )

    def test_unknown_scenario_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        assert (
            consent_covers_dispatch(binding, snapshot=_snapshot(), source_refs=(), scenario_id="other_scenario")
            is False
        )
        assert (
            consent_payload_covers_dispatch(
                self._payload(binding), snapshot=_snapshot(), source_refs=(), scenario_id="other_scenario"
            )
            is False
        )

    def test_route_without_candidates_is_not_covered(self) -> None:
        """路由在但无候选：无法证明主连接，仍视为无许可。"""

        binding = _binding(state=DataConsentState.APPROVED)
        snapshot = dataclasses.replace(_snapshot(), routes=({"scenario_id": _SCENARIO},))

        assert consent_covers_dispatch(binding, snapshot=snapshot, source_refs=(), scenario_id=_SCENARIO) is False
        assert (
            consent_payload_covers_dispatch(
                self._payload(binding), snapshot=snapshot, source_refs=(), scenario_id=_SCENARIO
            )
            is False
        )

    def test_connection_authorization_drift_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        drifted = dataclasses.replace(
            binding,
            connection_authorization_ref=dataclasses.replace(
                binding.connection_authorization_ref, connection_id="conn-other"
            ),
        )

        assert consent_covers_dispatch(drifted, snapshot=_snapshot(), source_refs=(), scenario_id=_SCENARIO) is False

    def test_purpose_drift_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        assert (
            consent_covers_dispatch(
                dataclasses.replace(binding, purpose="other_purpose"),
                snapshot=_snapshot(),
                source_refs=(),
                scenario_id=_SCENARIO,
            )
            is False
        )
        payload = self._payload(binding)
        payload["purpose"] = "other_purpose"
        assert (
            consent_payload_covers_dispatch(payload, snapshot=_snapshot(), source_refs=(), scenario_id=_SCENARIO)
            is False
        )

    def test_scope_version_drift_in_binding_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        assert (
            consent_covers_dispatch(
                dataclasses.replace(binding, scope_version=2),
                snapshot=_snapshot(),
                source_refs=(),
                scenario_id=_SCENARIO,
            )
            is False
        )

    def test_target_fingerprint_drift_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        assert (
            consent_covers_dispatch(
                dataclasses.replace(binding, target_fingerprint="fp-other"),
                snapshot=_snapshot(),
                source_refs=(),
                scenario_id=_SCENARIO,
            )
            is False
        )
        payload = self._payload(binding)
        payload["target_fingerprint"] = "fp-other"
        assert (
            consent_payload_covers_dispatch(payload, snapshot=_snapshot(), source_refs=(), scenario_id=_SCENARIO)
            is False
        )

    def test_frozen_connection_revision_drift_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        assert (
            consent_covers_dispatch(
                dataclasses.replace(binding, connection_revision=2),
                snapshot=_snapshot(),
                source_refs=(),
                scenario_id=_SCENARIO,
            )
            is False
        )
        payload = self._payload(binding)
        payload["connection_revision"] = 2
        assert (
            consent_payload_covers_dispatch(payload, snapshot=_snapshot(), source_refs=(), scenario_id=_SCENARIO)
            is False
        )

    def test_frozen_credential_drift_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        assert (
            consent_covers_dispatch(
                dataclasses.replace(binding, credential_version="cred-v1"),
                snapshot=_snapshot(),
                source_refs=(),
                scenario_id=_SCENARIO,
            )
            is False
        )
        payload = self._payload(binding)
        payload["credential_version"] = "cred-v1"
        assert (
            consent_payload_covers_dispatch(payload, snapshot=_snapshot(), source_refs=(), scenario_id=_SCENARIO)
            is False
        )

    def test_payload_with_non_tuple_selections_is_not_covered(self) -> None:
        binding = _binding(state=DataConsentState.APPROVED)
        payload = self._payload(binding)
        payload["source_selections"] = list(binding.source_selections)

        assert (
            consent_payload_covers_dispatch(payload, snapshot=_snapshot(), source_refs=(), scenario_id=_SCENARIO)
            is False
        )

    def test_matching_source_selection_covers_dispatch(self) -> None:
        """资料集合逐项一致才复用批准（正向用例，避免只有拒绝路径）。"""

        item = _source_item()
        selections = (item,)
        binding = dataclasses.replace(
            _binding(state=DataConsentState.APPROVED),
            source_selections=selections,
            source_scope_digest=data_consent_source_scope_digest(selections),
        )
        ref = SourceVersionRef(
            source_kind=SourceKind.ATTACHMENT,
            source_id=item.source_id,
            source_version=item.source_version,
            source_digest=item.source_digest,
        )

        assert consent_covers_dispatch(binding, snapshot=_snapshot(), source_refs=(ref,), scenario_id=_SCENARIO) is True
        assert (
            consent_payload_covers_dispatch(
                self._payload(binding), snapshot=_snapshot(), source_refs=(ref,), scenario_id=_SCENARIO
            )
            is True
        )


class TestAdvisorConnectionCoversDispatch:
    """会诊连接六项事实（含证据缺失）逐项核对：任一漂移即视为无许可（fail-closed）。"""

    def test_matching_advisor_authorization_covers_dispatch(self) -> None:
        binding = _advisor_binding()

        assert (
            consent_covers_dispatch(binding, snapshot=_snapshot(advisor=True), source_refs=(), scenario_id=_SCENARIO)
            is True
        )
        assert (
            consent_payload_covers_dispatch(
                _advisor_consent_payload(binding),
                snapshot=_snapshot(advisor=True),
                source_refs=(),
                scenario_id=_SCENARIO,
            )
            is True
        )

    @pytest.mark.parametrize(
        ("field", "drifted"),
        [
            ("connection_id", "conn-other"),
            ("purpose", "other_purpose"),
            ("scope_version", 2),
            ("target_fingerprint", "fp-other"),
            ("connection_revision", 3),
            ("credential_version", "adv-v2"),
        ],
    )
    def test_advisor_field_drift_is_not_covered(self, field: str, drifted: Any) -> None:
        binding = _advisor_binding(connection_authorizations=(_advisor_authorization(**{field: drifted}),))

        assert (
            consent_covers_dispatch(binding, snapshot=_snapshot(advisor=True), source_refs=(), scenario_id=_SCENARIO)
            is False
        )

        payload = _advisor_consent_payload(binding)
        consent = {**payload["connection_consents"][0]["consent"], field: drifted}
        payload["connection_consents"] = ({"role": DATA_CONSENT_ROLE_ADVISOR, "consent": consent},)
        assert (
            consent_payload_covers_dispatch(
                payload, snapshot=_snapshot(advisor=True), source_refs=(), scenario_id=_SCENARIO
            )
            is False
        )

    def test_missing_advisor_evidence_is_not_covered(self) -> None:
        """路由声明了会诊但冻结候选不可证：批准不得复用（不回退「只核 connection_id」）。"""

        binding = _advisor_binding()
        route = dict(_snapshot(advisor=True).routes[0])
        route.pop("advisor_candidate", None)
        broken = dataclasses.replace(_snapshot(advisor=True), routes=(route,))

        assert consent_covers_dispatch(binding, snapshot=broken, source_refs=(), scenario_id=_SCENARIO) is False
        assert (
            consent_payload_covers_dispatch(
                _advisor_consent_payload(binding), snapshot=broken, source_refs=(), scenario_id=_SCENARIO
            )
            is False
        )

    def test_missing_frozen_advisor_connection_is_not_covered(self) -> None:
        """冻结快照缺会诊连接条目：版本/凭据不可核对，视为缺证据。"""

        binding = _advisor_binding()
        broken = dataclasses.replace(
            _snapshot(advisor=True),
            connections=({"connection_id": "conn-local", "connection_revision": 1, "credential_version": None},),
        )

        assert consent_covers_dispatch(binding, snapshot=broken, source_refs=(), scenario_id=_SCENARIO) is False
        assert (
            consent_payload_covers_dispatch(
                _advisor_consent_payload(binding), snapshot=broken, source_refs=(), scenario_id=_SCENARIO
            )
            is False
        )

    def test_non_advisor_role_authorization_is_not_covered(self) -> None:
        """connection_id 相同但角色不是 advisor：不算会诊批准。"""

        binding = _advisor_binding(connection_authorizations=(_advisor_authorization(role="primary"),))
        payload = _advisor_consent_payload(binding)
        consent = {**payload["connection_consents"][0]["consent"]}
        payload["connection_consents"] = ({"role": "primary", "consent": consent},)

        assert (
            consent_covers_dispatch(binding, snapshot=_snapshot(advisor=True), source_refs=(), scenario_id=_SCENARIO)
            is False
        )
        assert (
            consent_payload_covers_dispatch(
                payload, snapshot=_snapshot(advisor=True), source_refs=(), scenario_id=_SCENARIO
            )
            is False
        )


class TestResolveConnectionFacts:
    async def test_egress_connection_uses_normalized_target(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(_egress_connection(),)))
        facts = await resolve_connection_facts("user-1", _frozen_snapshot(), _candidate())

        assert facts is not None
        assert facts.connection_id == "conn-local"
        assert facts.security_revision == 4
        assert facts.adapter_kind == "litellm_chat"
        assert facts.requires_egress_grant is True
        assert facts.target_fingerprint == "https://api.example.com:443/v1"

    async def test_local_connection_uses_owner_recomputed_fingerprint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from core.agent_types import local_target_fingerprint

        connection = _egress_connection(adapter_kind="gguf_chat", api_base=None)
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(connection,)))
        candidate = {"connection_id": "conn-local", "target_fingerprint": None, "purpose": "agent_research"}
        frozen = _frozen_snapshot(connection={**connection, "connection_revision": 1})
        facts = await resolve_connection_facts("user-1", frozen, candidate)

        assert facts is not None
        assert facts.requires_egress_grant is False
        assert facts.target_fingerprint == local_target_fingerprint("user-1", "conn-local", 1, "gguf_chat")

    async def test_disabled_connection_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(_egress_connection(enabled=False),)))
        assert await resolve_connection_facts("user-1", _frozen_snapshot(), _candidate()) is None

    async def test_missing_connection_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=()))
        assert await resolve_connection_facts("user-1", _frozen_snapshot(), _candidate()) is None

    async def test_non_chat_adapter_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        connection = _egress_connection(adapter_kind="gguf_sentiment")
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(connection,)))
        frozen = _frozen_snapshot(connection={**connection, "connection_revision": 1})
        assert await resolve_connection_facts("user-1", frozen, _candidate()) is None

    async def test_connection_revision_drift_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(_egress_connection(connection_revision=2),)))
        assert await resolve_connection_facts("user-1", _frozen_snapshot(), _candidate()) is None

    async def test_credential_version_drift_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(_egress_connection(credential_version="v2"),)))
        assert await resolve_connection_facts("user-1", _frozen_snapshot(), _candidate()) is None

    async def test_scope_version_drift_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(_egress_connection(),), security_scope_version=2))
        assert await resolve_connection_facts("user-1", _frozen_snapshot(), _candidate()) is None

    async def test_missing_egress_target_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        connection = _egress_connection(api_base=None)
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(connection,)))
        frozen = _frozen_snapshot(connection={**connection, "connection_revision": 1})
        candidate = {"connection_id": "conn-local", "target_fingerprint": None, "purpose": "agent_research"}
        assert await resolve_connection_facts("user-1", frozen, candidate) is None

    async def test_frozen_target_mismatch_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(_egress_connection(),)))
        candidate = {"connection_id": "conn-local", "target_fingerprint": "other", "purpose": "agent_research"}
        assert await resolve_connection_facts("user-1", _frozen_snapshot(), candidate) is None

    async def test_frozen_adapter_drift_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """派发冻结的 adapter_kind 与新鲜配置不一致：换 adapter 视为另一连接。"""

        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(_egress_connection(),)))
        frozen = _frozen_snapshot(
            connection={
                "connection_id": "conn-local",
                "connection_revision": 1,
                "credential_version": None,
                "adapter_kind": "gguf_chat",
            }
        )

        assert await resolve_connection_facts("user-1", frozen, _candidate()) is None

    async def test_local_target_fingerprint_drift_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """M21：设备内目标由 owner 按冻结连接重算，不自报字符串。"""

        connection = _egress_connection(adapter_kind="gguf_chat", api_base=None)
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(connection,)))
        candidate = {"connection_id": "conn-local", "target_fingerprint": "other", "purpose": "agent_research"}
        frozen = _frozen_snapshot(connection={**connection, "connection_revision": 1})

        assert await resolve_connection_facts("user-1", frozen, candidate) is None

    async def test_missing_candidate_connection_id_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """连接事实残缺不是「不适用」：显式拒绝而不是返回半套事实。"""

        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(_egress_connection(),)))

        with pytest.raises(ValueError, match="connection_id"):
            await resolve_connection_facts("user-1", _frozen_snapshot(), {"purpose": "agent_research"})

    async def test_non_positive_connection_revision_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(_egress_connection(connection_revision=0),)))

        with pytest.raises(ValueError, match="connection_revision"):
            await resolve_connection_facts("user-1", _frozen_snapshot(), _candidate())


class TestMalformedWireMoment:
    def test_malformed_expiry_is_not_usable(self) -> None:
        """期限字符串不可解析 → 视为无期限证据，批准不可用。"""

        binding = _binding(state=DataConsentState.APPROVED, expires_at="not-a-moment")

        assert is_data_consent_usable(binding, _NOW) is False


class TestAdvisorEvidenceFallback:
    def test_advisor_candidate_fallback_and_miss(self) -> None:
        route = {"candidates": (), "advisor_candidate": {"connection_id": "conn-advisor"}}

        assert dc._advisor_evidence(route, "conn-advisor") == {"connection_id": "conn-advisor"}
        assert dc._advisor_evidence({"candidates": ()}, "conn-advisor") is None


def test_new_config_service_is_the_real_service() -> None:
    """生产构造点直接实例化 ModelConfigurationService（非替身）。"""

    from services.model_configuration_service import ModelConfigurationService

    assert isinstance(dc._new_config_service(), ModelConfigurationService)

    async def test_unknown_connection_in_frozen_snapshot_is_unprovable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_snapshot(monkeypatch, _MmSnapshot(connections=(_egress_connection(),)))
        frozen = _frozen_snapshot(connection={"connection_id": "conn-other"})
        assert await resolve_connection_facts("user-1", frozen, _candidate()) is None
