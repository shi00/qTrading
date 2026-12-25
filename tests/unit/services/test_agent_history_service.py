"""W-04 清理确认门面单元测试（替代端口，不连数据库）。

覆盖：作业缺失显式失败（不构造空作业）、预览冻结集合计数、确认必须显式、
确认必须回传用户确认时的原预览摘要/修订（缺失/非法即拒绝且零副作用）、
预览后库内摘要或修订变更被真实 ``CleanupService`` 双重 CAS 拒绝且零删除、
准入阻断原样传播、回执投影保真（retry_pending 非完成）。
"""

from __future__ import annotations

import pytest

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    CleanupJobRecord,
    CleanupPhase,
    CleanupPrecondition,
)
from services.agent_service.cleanup import CleanupConfirmCommand, CleanupService
from services.agent_service.cleanup_execution import CleanupExecutionReceipt
from services.agent_history import HistoryCleanupGateway

pytestmark = pytest.mark.unit

_USER_SCOPE = "local-desktop"
_JOB_ID = "ui-cleanup:s-1"
_DIGEST = "a" * 64


def _record(**overrides: object) -> CleanupJobRecord:
    values: dict[str, object] = {
        "user_scope": _USER_SCOPE,
        "cleanup_job_id": _JOB_ID,
        "owner_ref": "session-owner",
        "preview_digest": _DIGEST,
        "expected_revision": 3,
        "exact_ids": ("wf-b", "wf-a"),
        "phase": CleanupPhase.PREPARED,
        "fence_committed": False,
        "session_ids": ("s-1",),
        "asset_keys": (("asset-1", "1"),),
    }
    values.update(overrides)
    return CleanupJobRecord(**values)  # type: ignore[arg-type]  # 测试受控覆盖


class _Store:
    """作业只读存储替身：记录被读取次数（用于证明确认不再回读）。"""

    def __init__(self, record: CleanupJobRecord | None) -> None:
        self.record = record
        self.loaded: list[tuple[str, str]] = []

    async def load(self, user_scope: str, cleanup_job_id: str) -> CleanupJobRecord | None:
        self.loaded.append((user_scope, cleanup_job_id))
        if self.record is None:
            return None
        if (self.record.user_scope, self.record.cleanup_job_id) != (user_scope, cleanup_job_id):
            return None
        return self.record


class _Execution:
    def __init__(
        self,
        *,
        phase: CleanupPhase = CleanupPhase.VERIFIED,
        error: Exception | None = None,
    ) -> None:
        self.phase = phase
        self.error = error
        self.commands: list[CleanupConfirmCommand] = []

    async def confirm_and_execute(self, command: CleanupConfirmCommand) -> CleanupExecutionReceipt:
        self.commands.append(command)
        if self.error is not None:
            raise self.error
        return CleanupExecutionReceipt(
            cleanup_job_id=command.cleanup_job_id,
            phase=self.phase,
            replayed=False,
            verified_counts={"agent_ds.datasource_outputs": 0},
            tombstoned={"agent_session": 1},
        )


class _FenceStore:
    """真实 ``CleanupService`` 的作业存储替身：记录 fence 提交（即删除授权）。"""

    def __init__(self, record: CleanupJobRecord) -> None:
        self.record = record
        self.committed: list[CleanupJobRecord] = []

    async def load(self, user_scope: str, cleanup_job_id: str) -> CleanupJobRecord | None:
        if (self.record.user_scope, self.record.cleanup_job_id) != (user_scope, cleanup_job_id):
            return None
        return self.record

    async def commit_fence(self, record: CleanupJobRecord) -> None:
        self.committed.append(record)
        self.record = record


class _Facts:
    """准入事实替身：静止且闭包已知（只验证 CAS，不验证准入）。"""

    async def derive_precondition(self, user_scope: str, cleanup_job_id: str) -> CleanupPrecondition | None:
        return CleanupPrecondition(
            scope_settled=True,
            writers_exited=True,
            closure_known=True,
            preview_valid=True,
            new_reference_conflict=False,
            unknown_deliveries=False,
        )


class _ServiceExecution:
    """``CleanupExecutionPort`` 适配：委托真实 ``CleanupService.confirm``（保留双重 CAS）。"""

    def __init__(self, store: _FenceStore) -> None:
        self.service = CleanupService(store=store, facts=_Facts())

    async def confirm_and_execute(self, command: CleanupConfirmCommand) -> CleanupExecutionReceipt:
        receipt = await self.service.confirm(command)
        return CleanupExecutionReceipt(
            cleanup_job_id=receipt.cleanup_job_id,
            phase=receipt.phase,
            replayed=receipt.replayed,
            verified_counts={},
            tombstoned={},
        )


@pytest.mark.asyncio
async def test_preview_returns_frozen_identity_counts() -> None:
    store = _Store(_record())
    gateway = HistoryCleanupGateway(store=store, execution=_Execution())

    preview = await gateway.preview(_USER_SCOPE, _JOB_ID)

    assert preview.cleanup_job_id == _JOB_ID
    assert preview.exact_ids == ("wf-b", "wf-a")
    assert preview.session_ids == ("s-1",)
    assert preview.preview_digest == _DIGEST
    assert preview.expected_revision == 3
    assert preview.requires_confirmation is True
    assert store.loaded == [(_USER_SCOPE, _JOB_ID)]


@pytest.mark.asyncio
async def test_preview_missing_job_fails_without_creating_job() -> None:
    store = _Store(None)
    gateway = HistoryCleanupGateway(store=store, execution=_Execution())

    with pytest.raises(AgentServiceError) as excinfo:
        await gateway.preview(_USER_SCOPE, "ui-cleanup:absent")

    assert excinfo.value.code is AgentErrorCode.CONFIG_UNAVAILABLE
    assert "not prepared" in str(excinfo.value)


@pytest.mark.asyncio
async def test_confirm_requires_explicit_confirmation() -> None:
    store = _Store(_record())
    execution = _Execution()
    gateway = HistoryCleanupGateway(store=store, execution=execution)

    with pytest.raises(AgentServiceError) as excinfo:
        await gateway.confirm(
            _USER_SCOPE,
            _JOB_ID,
            command_id="cmd-1",
            confirmed=False,
            preview_digest=_DIGEST,
            expected_revision=3,
        )

    assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
    assert execution.commands == []


@pytest.mark.asyncio
async def test_confirm_without_preview_facts_is_rejected_without_side_effect() -> None:
    """旧调用方不传预览事实（缺失）时不得回读作业补填，必须直接拒绝。"""

    store = _Store(_record())
    execution = _Execution()
    gateway = HistoryCleanupGateway(store=store, execution=execution)

    with pytest.raises(AgentServiceError) as missing:
        await gateway.confirm(_USER_SCOPE, _JOB_ID, command_id="cmd-1", confirmed=True)
    assert missing.value.code is AgentErrorCode.INPUT_INVALID

    with pytest.raises(AgentServiceError) as blank_digest:
        await gateway.confirm(
            _USER_SCOPE, _JOB_ID, command_id="cmd-1", confirmed=True, preview_digest="", expected_revision=3
        )
    assert blank_digest.value.code is AgentErrorCode.INPUT_INVALID

    with pytest.raises(AgentServiceError) as missing_revision:
        await gateway.confirm(_USER_SCOPE, _JOB_ID, command_id="cmd-1", confirmed=True, preview_digest=_DIGEST)
    assert missing_revision.value.code is AgentErrorCode.INPUT_INVALID

    with pytest.raises(AgentServiceError) as negative_revision:
        await gateway.confirm(
            _USER_SCOPE, _JOB_ID, command_id="cmd-1", confirmed=True, preview_digest=_DIGEST, expected_revision=-1
        )
    assert negative_revision.value.code is AgentErrorCode.INPUT_INVALID

    assert execution.commands == []
    # 确认路径不再读作业记录：否则 CAS 恒真（本次缺陷根因）。
    assert store.loaded == []


@pytest.mark.asyncio
async def test_confirm_passes_user_confirmed_preview_facts_to_execution() -> None:
    execution = _Execution()
    gateway = HistoryCleanupGateway(store=_Store(_record()), execution=execution)

    outcome = await gateway.confirm(
        _USER_SCOPE,
        _JOB_ID,
        command_id="cmd-1",
        confirmed=True,
        preview_digest=_DIGEST,
        expected_revision=3,
    )

    assert len(execution.commands) == 1
    command = execution.commands[0]
    assert command.preview_digest == _DIGEST
    assert command.expected_revision == 3
    assert command.confirmed is True
    assert outcome.verified is True
    assert outcome.verified_counts == (("agent_ds.datasource_outputs", 0),)


@pytest.mark.asyncio
async def test_confirm_with_tampered_digest_is_refused_by_double_cas() -> None:
    store = _FenceStore(_record())
    gateway = HistoryCleanupGateway(store=store, execution=_ServiceExecution(store))

    with pytest.raises(AgentServiceError) as excinfo:
        await gateway.confirm(
            _USER_SCOPE,
            _JOB_ID,
            command_id="cmd-1",
            confirmed=True,
            preview_digest="c" * 64,
            expected_revision=3,
        )

    assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
    assert store.committed == []


@pytest.mark.asyncio
async def test_confirm_after_preview_set_changed_is_refused_with_zero_deletion() -> None:
    store = _FenceStore(_record())
    gateway = HistoryCleanupGateway(store=store, execution=_ServiceExecution(store))
    preview = await gateway.preview(_USER_SCOPE, _JOB_ID)
    assert preview.preview_digest == _DIGEST

    # 预览后作业被重新准备：冻结集合与修订都变了（用户看到的是集合 A，库内已是集合 B）。
    store.record = _record(preview_digest="d" * 64, expected_revision=4, exact_ids=("wf-c",))

    with pytest.raises(AgentServiceError) as excinfo:
        await gateway.confirm(
            _USER_SCOPE,
            _JOB_ID,
            command_id="cmd-1",
            confirmed=True,
            preview_digest=preview.preview_digest,
            expected_revision=preview.expected_revision,
        )

    assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
    assert store.committed == []
    assert store.record.exact_ids == ("wf-c",)


@pytest.mark.asyncio
async def test_confirm_with_stale_revision_is_refused_with_zero_deletion() -> None:
    store = _FenceStore(_record())
    gateway = HistoryCleanupGateway(store=store, execution=_ServiceExecution(store))

    # 摘要不变、仅修订前进：第二道 CAS 必须单独生效。
    store.record = _record(expected_revision=4)

    with pytest.raises(AgentServiceError) as excinfo:
        await gateway.confirm(
            _USER_SCOPE,
            _JOB_ID,
            command_id="cmd-1",
            confirmed=True,
            preview_digest=_DIGEST,
            expected_revision=3,
        )

    assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
    assert store.committed == []


@pytest.mark.asyncio
async def test_repeat_confirm_after_fence_replays_without_extending_set() -> None:
    store = _FenceStore(_record())
    gateway = HistoryCleanupGateway(store=store, execution=_ServiceExecution(store))

    await gateway.confirm(
        _USER_SCOPE, _JOB_ID, command_id="cmd-1", confirmed=True, preview_digest=_DIGEST, expected_revision=3
    )
    await gateway.confirm(
        _USER_SCOPE, _JOB_ID, command_id="cmd-2", confirmed=True, preview_digest=_DIGEST, expected_revision=3
    )

    assert len(store.committed) == 1
    assert store.committed[0].exact_ids == ("wf-a", "wf-b")


@pytest.mark.asyncio
async def test_confirm_propagates_admission_refusal() -> None:
    refusal = AgentServiceError(
        AgentErrorCode.POLICY_DENIED,
        "cleanup refused: unknown_delivery_pending",
        f"{_USER_SCOPE}/{_JOB_ID}",
    )
    gateway = HistoryCleanupGateway(store=_Store(_record()), execution=_Execution(error=refusal))

    with pytest.raises(AgentServiceError) as excinfo:
        await gateway.confirm(
            _USER_SCOPE, _JOB_ID, command_id="cmd-1", confirmed=True, preview_digest=_DIGEST, expected_revision=3
        )

    assert excinfo.value.code is AgentErrorCode.POLICY_DENIED


@pytest.mark.asyncio
async def test_confirm_retry_pending_is_not_reported_verified() -> None:
    gateway = HistoryCleanupGateway(
        store=_Store(_record(phase=CleanupPhase.RETRY_PENDING)),
        execution=_Execution(phase=CleanupPhase.RETRY_PENDING),
    )

    outcome = await gateway.confirm(
        _USER_SCOPE, _JOB_ID, command_id="cmd-1", confirmed=True, preview_digest=_DIGEST, expected_revision=3
    )

    assert outcome.verified is False
    assert outcome.phase is CleanupPhase.RETRY_PENDING
