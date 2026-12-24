"""ModelConfigurationService：CAS 转译 / 回执恢复 / 授权与撤销 / 单次测试 / 迁移预览。

S1「配置与凭据」服务层判定回归（reviews/模型统一.md §5.1、§4.3、§4.4、§12.1；
ADR-0014 §4 三态契约；MM-01 / MM-02(S1 侧) / MM-09(S1 侧) / MM-12(S1 侧)）。
S6「切换交付」批 A：迁移三方法 begin/seal/activate（s6_plan.md §1 D4）与
D7 pending 费用型测试屏障。
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import socket
import threading
import time
from dataclasses import replace as dc_replace
from pathlib import Path
from types import MappingProxyType
from unittest import mock

import pytest

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    CommandRef,
    CommandReceipt,
    CommitState,
    ConnectionAuthorizationRef,
    ConsumptionState,
    DataAttemptAuthorization,
    DataAttemptOutcome,
    DataAttemptReceipt,
    DataConsentBinding,
    DataConsentClaim,
    DataConsentClaimFact,
    DataConsentCommand,
    DataConsentRevokeCommand,
    DataConsentState,
    DeliveryState,
    decode_data_consent_binding,
    derive_data_consent_command_identity,
    local_target_fingerprint,
    sha256_hex,
)
from core.model_management_types import (
    ConfigurationSaveOutcome,
    MigrationTransitionError,
    ModelConfigurationConflictError,
    SyntheticTestConsent,
    SyntheticTestContext,
)
from data.persistence import engine_provider
from data.persistence.daos.base_dao import EngineDisposedError
from services.model_configuration_service import (
    ConnectionRevisionChangedError,
    ModelConfigurationService,
    _FrozenMapping,
    _MAX_CREDENTIAL_LEASES,
    _freeze_value,
    _lease_expired,
    _outcome_from_cas,
    _parse_utc_lease,
)
from utils.config_models import ModelManagementSaveResult
import utils.config_handler as cfg_mod
from utils.loop_local import get_loop_local

CONN_A = "11111111-1111-4111-8111-111111111111"
CONN_B = "22222222-2222-4222-8222-222222222222"


@pytest.fixture()
def isolated_config(tmp_path):
    """为单个测试提供独立配置文件与干净缓存（与 test_model_management_config 同语义）。"""
    config_file = tmp_path / "user_settings.json"
    with (
        mock.patch.object(cfg_mod, "CONFIG_FILE", str(config_file)),
        mock.patch.object(cfg_mod.ConfigHandler, "_config_cache", None),
    ):
        yield config_file


@pytest.fixture()
def service(isolated_config):
    """isolated_config 来自 test_model_management_config 同名 fixture 语义：独立配置文件。"""
    cfg_mod.ConfigHandler.ensure_defaults()
    return ModelConfigurationService()


def _read_raw(config_file: Path) -> dict:
    return json.loads(config_file.read_text(encoding="utf-8"))


def _write_raw(config_file: Path, data: dict) -> None:
    config_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _base_connection(conn_id: str, api_base: str, adapter_kind: str = "litellm_chat") -> dict:
    return {
        "connection_id": conn_id,
        "name": "官方 API",
        "adapter_kind": adapter_kind,
        "provider": "deepseek",
        "model": "deepseek-chat",
        "api_base": api_base,
        "billing": {"mode": "usage_only", "pricing_unit": "llm_tokens"},
    }


def _load_mm() -> dict:
    return dict(cfg_mod.ConfigHandler.read_model_management_fresh()["model_management"])


def _fresh_transition() -> dict:
    transition = _load_mm().get("migration_transition")
    assert transition is not None
    return dict(transition)


def _expire_lease_on_disk(isolated_config: Path) -> None:
    """把磁盘上的迁移租约改为过期（S6 租约过期接管 / D7 过期屏障用例）。"""
    raw = _read_raw(isolated_config)
    raw["model_management"]["migration_transition"]["lease_expires_at"] = "2000-01-01T00:00:00+00:00"
    _write_raw(isolated_config, raw)
    cfg_mod.ConfigHandler._clear_cache()


def _set_active_state_on_disk(isolated_config: Path) -> None:
    """把磁盘改为 active（D7 active 不受限用例）。

    F07：active 只能经 activate 从 sealed 跃迁落出且屏障保留作审计——测试数据
    对齐 activate 后的真实落盘形态（active + sealed 屏障），active+None 会被
    schema 合法跃迁守卫拒绝。
    """
    raw = _read_raw(isolated_config)
    raw["model_management"]["migration_state"] = "active"
    raw["model_management"]["migration_transition"] = {
        "transition_id": "t-active",
        "owner_session_id": "owner-1",
        "transition_epoch": 1,
        "phase": "sealed",
        "lease_expires_at": "2099-01-01T00:00:00+00:00",
        "source_fingerprint": "fp",
        "legacy_seals": [],
    }
    _write_raw(isolated_config, raw)
    cfg_mod.ConfigHandler._clear_cache()


class TestSaveDraft:
    @pytest.mark.asyncio
    async def test_save_draft_commits_and_increments_revision(self, service, isolated_config):
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]

        outcome = await service.save_draft(mm, expected, "op-d1")

        assert isinstance(outcome, ConfigurationSaveOutcome)
        assert outcome.status == "committed"
        assert outcome.committed_revision == expected + 1
        raw = _read_raw(isolated_config)
        assert raw["model_management"]["connections"][0]["connection_id"] == CONN_A

    @pytest.mark.asyncio
    async def test_save_draft_conflict_raises_conflict_error(self, service):
        mm = _load_mm()
        with pytest.raises(ModelConfigurationConflictError) as excinfo:
            await service.save_draft(mm, 999, "op-c1")
        assert excinfo.value.current_revision == mm["config_revision"]

    @pytest.mark.asyncio
    async def test_save_draft_invalid_payload_not_committed(self, service):
        """非迁移字段非法 payload 仍 fail-closed：schema 校验拒绝 → not_committed。"""
        mm = _load_mm()
        mm["schema_version"] = 0  # Literal[1] 非法（CAS revision 比对用磁盘现值，不受影响）
        outcome = await service.save_draft(mm, mm["config_revision"], "op-bad")
        assert outcome.status == "not_committed"

    @pytest.mark.asyncio
    async def test_save_draft_smuggled_migration_state_is_stripped(self, service):
        """F07：草稿注入非法迁移状态被 CAS 剥离（回填磁盘现值），提交不受牵连。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["migration_state"] = "bogus"

        outcome = await service.save_draft(mm, expected, "op-f07-bogus")

        assert outcome.status == "committed"
        assert _load_mm()["migration_state"] == "pending"

    @pytest.mark.asyncio
    async def test_save_draft_preserves_disk_security_state(self, service):
        """save_draft 不修改安全子域：payload 安全键被磁盘现值替换（§5.3）。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        mm["security_state"] = {"security_revision": 99, "grants": [], "revoked_credential_versions": []}

        outcome = await service.save_draft(mm, expected, "op-sec-guard")

        assert outcome.status == "committed"
        fresh = _load_mm()
        assert fresh["security_state"]["security_revision"] == 0


class TestOutcomeFromCas:
    """F11：CAS 五态 → 服务层三态转译，commit_unknown 必须可表达（不臆断未提交）。"""

    def test_commit_unknown_passthrough_without_revision(self):
        outcome = _outcome_from_cas(ModelManagementSaveResult(status="commit_unknown"), expected_revision=1)

        assert outcome.status == "commit_unknown"
        assert outcome.current_revision is None

    def test_commit_unknown_carries_current_revision(self):
        outcome = _outcome_from_cas(
            ModelManagementSaveResult(status="commit_unknown", current_revision=7), expected_revision=1
        )

        assert outcome.status == "commit_unknown"
        assert outcome.current_revision == 7
        assert outcome.committed_revision is None
        assert outcome.last_config_commit is None


class TestResolveOutcome:
    @pytest.mark.asyncio
    async def test_resolve_confirms_committed_by_receipt(self, service, isolated_config):
        """MM-12：os.replace 后缓存更新失败 / 回执核对——按相同锁顺序重读磁盘凭回执确认。"""
        mm = _load_mm()
        expected = mm["config_revision"]

        outcome = await service.save_draft(mm, expected, "op-r1")
        assert outcome.status == "committed"

        # 模拟「缓存更新失败」：清掉进程缓存后仅凭磁盘回执裁决
        cfg_mod.ConfigHandler._clear_cache()
        resolved = await service.resolve_save_outcome("op-r1")

        assert resolved.status == "committed"
        assert resolved.committed_revision == expected + 1
        # 确认后不重写配置：revision 保持 N+1
        assert _load_mm()["config_revision"] == expected + 1

    @pytest.mark.asyncio
    async def test_resolve_unknown_when_receipt_overwritten(self, service):
        """回执被后续提交覆写：不能证明提交结果 → commit_unknown，保守不重试。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        await service.save_draft(mm, expected, "op-lost")

        # 另一次提交覆写回执
        mm2 = _load_mm()
        await service.save_draft(mm2, mm2["config_revision"], "op-newer")

        resolved = await service.resolve_save_outcome("op-lost")
        assert resolved.status == "commit_unknown"

    @pytest.mark.asyncio
    async def test_resolve_unknown_when_receipt_missing(self, service):
        resolved = await service.resolve_save_outcome("never-seen")
        assert resolved.status == "commit_unknown"


class TestCredentialVersioning:
    @pytest.mark.asyncio
    async def test_same_operation_id_reuses_version(self, service):
        """MM-12：同 operation_id 安全重试复用新引用，不重复创建版本。"""
        ref1, ver1 = await service.prepare_credential_version("op-k1", "sk-test-123")
        ref2, ver2 = await service.prepare_credential_version("op-k1", "sk-test-123")
        assert ver1 == ver2
        assert ref1 == ref2

    @pytest.mark.asyncio
    async def test_different_operation_id_gets_new_version(self, service):
        ref1, ver1 = await service.prepare_credential_version("op-a", "sk-1")
        ref2, ver2 = await service.prepare_credential_version("op-b", "sk-2")
        assert ver1 != ver2

    @pytest.mark.asyncio
    async def test_credential_written_to_keyring(self, service):
        import keyring

        ref, ver = await service.prepare_credential_version("op-kr", "sk-secret")
        # ref 形如 keyring:<service>:<item>；keyring 中可读回
        _, item = ref.split(":", 1)
        assert keyring.get_password(cfg_mod.KEYRING_SERVICE_NAME, item) == "sk-secret"


class _SlowKeyring:
    """慢速 keyring fake：以线程内 sleep 放大 await 前查后写窗口，供并发用例真实并发。"""

    def __init__(self, delay: float = 0.05, fail: bool = False) -> None:
        self.write_count = 0
        self._delay = delay
        self._fail = fail
        self._count_lock = threading.Lock()

    def set_password(self, service_name: str, username: str, password: str) -> None:
        time.sleep(self._delay)
        with self._count_lock:
            self.write_count += 1
        if self._fail:
            raise RuntimeError("keyring unavailable")


class TestCredentialVersionConcurrency:
    """T4：prepare_credential_version「await 前查后写」并发窗口的幂等回归。

    修复前：首个调用在 keyring 线程池写入（await 点）期间，同 id 后续并发任务
    全部穿透 lease 检查并各自创建版本（write_count > 1）；修复后 per-operation_id
    锁串行化检查-创建-登记区间，只创建一次版本。
    """

    @pytest.mark.asyncio
    async def test_concurrent_same_operation_id_creates_single_version(self, service, monkeypatch):
        """同 operation_id 并发调用只创建一次版本：全部等待者返回同一 (ref, version)。"""
        slow = _SlowKeyring(delay=0.05)
        monkeypatch.setattr(cfg_mod, "keyring", slow)
        calls = [asyncio.create_task(service.prepare_credential_version("op-conc", f"sk-{i}")) for i in range(8)]
        results = await asyncio.gather(*calls)

        assert len({ver for _, ver in results}) == 1
        assert len({ref for ref, _ in results}) == 1
        assert slow.write_count == 1

    @pytest.mark.asyncio
    async def test_concurrent_different_operation_ids_not_serialized(self, service, monkeypatch):
        """不同 operation_id 各持各锁：并发完成且版本互异（细粒度不互拖）。"""
        slow = _SlowKeyring(delay=0.05)
        monkeypatch.setattr(cfg_mod, "keyring", slow)
        calls = [asyncio.create_task(service.prepare_credential_version(f"op-m{i}", f"sk-{i}")) for i in range(4)]
        results = await asyncio.gather(*calls)

        assert len({ver for _, ver in results}) == 4
        assert slow.write_count == 4

    @pytest.mark.asyncio
    async def test_cancelled_waiter_propagates_and_lock_released(self, service, monkeypatch):
        """R2：锁上等待被取消须传播 CancelledError，且锁不泄漏（后续同 id 可复用）。"""
        monkeypatch.setattr(cfg_mod, "keyring", _SlowKeyring(delay=0.3))
        first = asyncio.create_task(service.prepare_credential_version("op-cx", "sk-1"))
        await asyncio.sleep(0.05)  # 让 first 进入锁内 await（keyring 写入中）
        waiter = asyncio.create_task(service.prepare_credential_version("op-cx", "sk-2"))
        await asyncio.sleep(0.05)  # 让 waiter 进入锁等待

        waiter.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await waiter
        assert exc_info.type is asyncio.CancelledError
        assert waiter.cancelled()

        ref, ver = await first
        # 锁未随取消泄漏：后续同 id 调用立即命中 lease 复用同一版本
        ref2, ver2 = await service.prepare_credential_version("op-cx", "sk-3")
        assert ver2 == ver
        assert ref2 == ref

    @pytest.mark.asyncio
    async def test_creation_failure_leaves_no_stale_lease(self, service, monkeypatch):
        """失败路径：创建异常传播、lease 未登记、无占位残留，后续同 id 可重建。"""
        monkeypatch.setattr(cfg_mod, "keyring", _SlowKeyring(delay=0.01, fail=True))
        with pytest.raises(RuntimeError, match="keyring unavailable"):
            await service.prepare_credential_version("op-cf", "sk-1")
        assert service._credential_leases.get("op-cf") is None

        monkeypatch.setattr(cfg_mod, "keyring", _SlowKeyring(delay=0.0))
        ref, ver = await service.prepare_credential_version("op-cf", "sk-2")
        assert service._credential_leases["op-cf"] == (ref, ver)


class _TrackingKeyring:
    """可观测 keyring fake（写入耗时 / 删除记录 / 内存存储），供临时凭据清理用例。"""

    def __init__(self, delay: float = 0.0) -> None:
        self.store: dict[tuple[str, str], str] = {}
        self.write_count = 0
        self.deleted: list[tuple[str, str]] = []
        self._delay = delay
        self._lock = threading.Lock()

    def set_password(self, service_name: str, username: str, password: str) -> None:
        time.sleep(self._delay)
        with self._lock:
            self.store[(service_name, username)] = password
            self.write_count += 1

    def get_password(self, service_name: str, username: str) -> str | None:
        return self.store.get((service_name, username))

    def delete_password(self, service_name: str, username: str) -> None:
        with self._lock:
            self.deleted.append((service_name, username))
            self.store.pop((service_name, username), None)


class TestTemporaryCredentialDiscard:
    """D6-03：单次测试临时凭据的幂等清理（覆盖取消后迟到写入竞态）。"""

    @pytest.mark.asyncio
    async def test_discard_removes_temporary_item_and_is_idempotent(self, service, monkeypatch):
        kr = _TrackingKeyring()
        monkeypatch.setattr(cfg_mod, "keyring", kr)
        ref, _ver = await service.prepare_credential_version("op-tmp", "sk-secret", temporary=True)
        item = ref.split(":", 1)[1]
        assert kr.get_password(cfg_mod.KEYRING_SERVICE_NAME, item) == "sk-secret"

        await service.discard_prepared_credential("op-tmp")

        assert kr.get_password(cfg_mod.KEYRING_SERVICE_NAME, item) is None
        assert service._credential_leases.get("op-tmp") is None
        # 幂等：重复清理不重复删除
        await service.discard_prepared_credential("op-tmp")
        assert len(kr.deleted) == 1

    @pytest.mark.asyncio
    async def test_discard_waits_for_late_write_after_cancel(self, service, monkeypatch):
        """取消不中断后台写入；清理等待写入完成后删除，不留孤儿密钥。"""
        kr = _TrackingKeyring(delay=0.2)
        monkeypatch.setattr(cfg_mod, "keyring", kr)
        task = asyncio.create_task(service.prepare_credential_version("op-late", "sk-late", temporary=True))
        await asyncio.sleep(0.05)  # 让调用方进入被 shield 保护的 keyring 写入

        task.cancel()
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await task
        assert excinfo.type is asyncio.CancelledError

        await service.discard_prepared_credential("op-late")

        assert kr.write_count == 1
        assert kr.store == {}
        assert len(kr.deleted) == 1

    @pytest.mark.asyncio
    async def test_discard_does_not_touch_non_temporary_lease(self, service, monkeypatch):
        """默认（保存路径）语义不变：discard 不得误删已提交凭据或清除租约。"""
        kr = _TrackingKeyring()
        monkeypatch.setattr(cfg_mod, "keyring", kr)
        ref, ver = await service.prepare_credential_version("op-save", "sk-save")

        await service.discard_prepared_credential("op-save")

        item = ref.split(":", 1)[1]
        assert kr.get_password(cfg_mod.KEYRING_SERVICE_NAME, item) == "sk-save"
        assert service._credential_leases["op-save"] == (ref, ver)
        assert kr.deleted == []


class TestBoundedInternalRegistries:
    """D06-12：准备锁 / 临时许可 / 凭据租约不得随 operation_id 无界增长。"""

    @staticmethod
    def _prepare_locks() -> dict:
        return get_loop_local("model_config_prepare_locks", dict)

    @pytest.mark.asyncio
    async def test_prepare_lock_entry_released_after_use(self, service, monkeypatch):
        """引用计数归零即从 loop-local 移除；重建锁不破坏租约幂等。"""
        monkeypatch.setattr(cfg_mod, "keyring", _TrackingKeyring())

        ref, ver = await service.prepare_credential_version("op-lock", "sk-1")

        assert "op-lock" not in self._prepare_locks()
        ref2, ver2 = await service.prepare_credential_version("op-lock", "sk-1")
        assert (ref2, ver2) == (ref, ver)
        assert "op-lock" not in self._prepare_locks()

    @pytest.mark.asyncio
    async def test_prepare_lock_entry_released_after_concurrent_waiters(self, service, monkeypatch):
        """多个等待者共享同一条目，全部退出后才释放（不早退导致串行失效）。"""
        monkeypatch.setattr(cfg_mod, "keyring", _SlowKeyring(delay=0.01))
        calls = [asyncio.create_task(service.prepare_credential_version("op-lock-c", f"sk-{i}")) for i in range(5)]

        results = await asyncio.gather(*calls)

        assert len({ver for _, ver in results}) == 1  # 仍严格串行复用同一版本
        assert "op-lock-c" not in self._prepare_locks()

    @pytest.mark.asyncio
    async def test_create_purges_expired_unconsumed_consent(self, service):
        """只创建不消费的过期许可在下次创建时被清理（注册表有界）。"""
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        now = asyncio.get_running_loop().time()
        expired_ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")
        expired = service.create_synthetic_test_consent(
            expired_ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=now - 1.0
        )
        assert service._pending_synthetic_consents[expired.test_operation_id] is expired

        fresh_ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")
        fresh = service.create_synthetic_test_consent(
            fresh_ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=now + 60.0
        )

        assert expired.test_operation_id not in service._pending_synthetic_consents
        assert service._pending_synthetic_consents[fresh.test_operation_id] is fresh

    @pytest.mark.asyncio
    async def test_credential_leases_bounded_evict_oldest(self, service, monkeypatch):
        """租约上限：超限淘汰最旧，最近登记的可复用。"""
        monkeypatch.setattr(cfg_mod, "keyring", _TrackingKeyring())
        for i in range(_MAX_CREDENTIAL_LEASES + 5):
            await service.prepare_credential_version(f"op-bound-{i}", f"sk-{i}")

        leases = service._credential_leases
        assert len(leases) == _MAX_CREDENTIAL_LEASES
        assert "op-bound-0" not in leases
        assert f"op-bound-{_MAX_CREDENTIAL_LEASES + 4}" in leases

    def test_create_consent_without_running_loop_keeps_registration(self, service):
        """无运行循环时 deadline 不可比：保留登记且不抛错（消费侧仍按过期拒绝）。"""
        ctx = SyntheticTestContext(
            test_operation_id="op-noloop",
            invocation_id="inv-noloop",
            host_identity=socket.gethostname(),
            draft_connection_id=CONN_B,
            draft_connection_revision=1,
            draft_fingerprint="fp",
            task_id="news_annotation",
            credential_version=None,
            config_revision=1,
        )

        consent = service.create_synthetic_test_consent(
            ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=0.0
        )

        assert service._pending_synthetic_consents[consent.test_operation_id] is consent


class TestEgressGrantAndAuthorize:
    @pytest.mark.asyncio
    async def test_grant_then_authorize_attempt_permits(self, service):
        """MM-01：目标 + 用途 grant 后 authorize_attempt 发放许可。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        await service.save_draft(mm, expected, "op-g0")

        outcome = await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-g1",
        )
        assert outcome.status == "committed"

        fresh = _load_mm()
        assert fresh["security_state"]["security_revision"] == 1
        assert len(fresh["security_state"]["grants"]) == 1

        permit = await service.authorize_attempt(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            credential_version=None,
            attempt_id="att-1",
        )
        assert permit.security_revision == 1

    @pytest.mark.asyncio
    async def test_frozen_connection_revision_exact_match_permits(self, service):
        """M15：按受理冻结的连接 ID + revision 精确授权（同版本才发放许可）。"""
        mm = _load_mm()
        conn = _base_connection(CONN_A, "https://api.deepseek.com")
        conn["connection_revision"] = 3
        mm["connections"] = [conn]
        await service.save_draft(mm, mm["config_revision"], "op-rv0")
        outcome = await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-rv1",
        )
        assert outcome.status == "committed"

        permit = await service.authorize_attempt(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            credential_version=None,
            attempt_id="att-rv1",
            connection_revision=3,
        )
        assert permit.connection_id == CONN_A

    @pytest.mark.asyncio
    async def test_same_connection_revision_switch_is_transient(self, service, isolated_config):
        """M15：同 ID 版本切换瞬间是瞬态竞态，不得用当前连接顶替冻结版本。"""
        mm = _load_mm()
        conn = _base_connection(CONN_A, "https://api.deepseek.com")
        conn["connection_revision"] = 3
        mm["connections"] = [conn]
        await service.save_draft(mm, mm["config_revision"], "op-rv2")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-rv3",
        )
        # 模拟同 ID 连接被替换：磁盘事实源已切到新版本
        raw = _read_raw(isolated_config)
        raw["model_management"]["connections"][0]["connection_revision"] = 4
        _write_raw(isolated_config, raw)

        with pytest.raises(ConnectionRevisionChangedError) as exc_info:
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="https://api.deepseek.com:443",
                purpose="stock_analysis",
                scope_version=1,
                credential_version=None,
                attempt_id="att-rv2",
                connection_revision=3,
            )
        assert exc_info.value.frozen_revision == 3
        assert exc_info.value.actual_revision == 4

    @pytest.mark.asyncio
    async def test_legacy_unknown_revision_policy_not_inherited_by_strict(self, service, isolated_config):
        """M15：未冻结版本（None）维持旧链宽松政策，严格路径不受其影响。"""
        mm = _load_mm()
        conn = _base_connection(CONN_A, "https://api.deepseek.com")
        conn["connection_revision"] = 3
        mm["connections"] = [conn]
        await service.save_draft(mm, mm["config_revision"], "op-rv4")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-rv5",
        )
        raw = _read_raw(isolated_config)
        raw["model_management"]["connections"][0]["connection_revision"] = 4
        _write_raw(isolated_config, raw)

        # 旧直推链路不冻结版本：维持既有行为（不因未知版本拒绝）
        permit = await service.authorize_attempt(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            credential_version=None,
            attempt_id="att-rv3",
        )
        assert permit.connection_id == CONN_A

    @pytest.mark.asyncio
    async def test_authorize_without_matching_grant_rejects(self, service):
        """MM-01：无匹配 grant 零出站——服务层拒绝且不发起任何网络 IO。"""
        mm = _load_mm()
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        await service.save_draft(mm, mm["config_revision"], "op-n0")

        with pytest.raises(PermissionError, match="无匹配外发授权"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="https://other.example.com:443",
                purpose="stock_analysis",
                scope_version=1,
                credential_version=None,
                attempt_id="att-2",
            )

    @pytest.mark.asyncio
    async def test_authorize_purpose_mismatch_rejects(self, service):
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        await service.save_draft(mm, expected, "op-p0")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-p1",
        )

        with pytest.raises(PermissionError, match="无匹配外发授权"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="https://api.deepseek.com:443",
                purpose="news_annotation",
                scope_version=1,
                credential_version=None,
                attempt_id="att-3",
            )

    @pytest.mark.asyncio
    async def test_revoke_egress_blocks_new_permits(self, service):
        """MM-02：撤销提交后不再发新许可；security_revision 单调递增。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        await service.save_draft(mm, expected, "op-v0")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-v1",
        )

        # grant_id 由服务生成，先读真实 grant_id 再撤销
        grant_id = _load_mm()["security_state"]["grants"][0]["grant_id"]
        outcome = await service.revoke_egress(
            grant_id=grant_id,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-v2",
        )
        assert outcome.status == "committed"

        fresh = _load_mm()
        assert fresh["security_state"]["security_revision"] == 2
        assert fresh["security_state"]["grants"][0]["revoked_at"] is not None

        with pytest.raises(PermissionError, match="无匹配外发授权"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="https://api.deepseek.com:443",
                purpose="stock_analysis",
                scope_version=1,
                credential_version=None,
                attempt_id="att-4",
            )

    @pytest.mark.asyncio
    async def test_authorize_fails_closed_when_revocation_key_dropped(self, service, isolated_config):
        """F08 端到端：真实撤销后仅删磁盘撤销列表键（grants 存活），许可必须失败关闭。

        缺陷形态：Pydantic 把缺失的 revoked_credential_versions 补成空列表 →
        撤销事实被消除 + grant 仍匹配 → 许可被错误放行。
        """
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        await service.save_draft(mm, expected, "op-f08-0")
        outcome = await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f08-1",
        )
        assert outcome.status == "committed"
        revoke_outcome = await service.revoke_credential(
            credential_version="v-old",
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f08-2",
        )
        assert revoke_outcome.status == "committed"

        # 模拟「合法 JSON 的部分字段丢失」：仅删除撤销列表键，grants 原样保留
        raw = _read_raw(isolated_config)
        del raw["model_management"]["security_state"]["revoked_credential_versions"]
        _write_raw(isolated_config, raw)

        from utils.config.storage import ConfigFreshReadError

        with pytest.raises(ConfigFreshReadError, match="security subdomain corruption"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="https://api.deepseek.com:443",
                purpose="stock_analysis",
                scope_version=1,
                credential_version=None,
                attempt_id="att-f08",
            )

    @pytest.mark.asyncio
    async def test_revoke_credential_blocks_new_permits(self, service):
        """MM-02：版本撤销立即阻止后续新许可。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        conn = _base_connection(CONN_A, "https://api.deepseek.com")
        conn["credential_version"] = "cred-v1"
        mm["connections"] = [conn]
        await service.save_draft(mm, expected, "op-rc0")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-rc1",
        )

        outcome = await service.revoke_credential(
            credential_version="cred-v1",
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-rc2",
        )
        assert outcome.status == "committed"

        fresh = _load_mm()
        assert fresh["security_state"]["revoked_credential_versions"][0]["credential_version"] == "cred-v1"

        with pytest.raises(PermissionError, match="凭据版本已撤销"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="https://api.deepseek.com:443",
                purpose="stock_analysis",
                scope_version=1,
                credential_version="cred-v1",
                attempt_id="att-5",
            )


class TestAuthorizeCredentialVersionBinding:
    """F06 回归：撤销校验绑定实际执行版本（快照冻结），而非磁盘当前连接版本。"""

    @pytest.mark.asyncio
    async def test_revoked_frozen_version_rejected_even_when_disk_rotated(self, service):
        """F06 主场景：v1 快照 → 磁盘切 v2 → 撤销 v1 → 旧快照申请新许可必须拒绝。

        修复前：authorize_attempt 查磁盘当前连接版本（v2，未撤销）→ 错误放行，
        已撤销的 v1 凭据仍会出站。
        """
        mm = _load_mm()
        expected = mm["config_revision"]
        conn = _base_connection(CONN_A, "https://api.deepseek.com")
        conn["credential_version"] = "cred-v2"  # 磁盘已轮换到 v2
        mm["connections"] = [conn]
        await service.save_draft(mm, expected, "op-f06-0")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f06-1",
        )
        revoke_outcome = await service.revoke_credential(
            credential_version="cred-v1",
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f06-2",
        )
        assert revoke_outcome.status == "committed"

        with pytest.raises(PermissionError, match="凭据版本已撤销"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="https://api.deepseek.com:443",
                purpose="stock_analysis",
                scope_version=1,
                credential_version="cred-v1",  # 旧快照冻结的实际执行版本
                attempt_id="att-f06-1",
            )

    @pytest.mark.asyncio
    async def test_unrevoked_frozen_version_permitted_when_disk_version_revoked(self, service):
        """v2 不受误伤（反向）：磁盘 v2 已撤销，未撤销的 v1 快照仍获许可。

        许可的撤销断言只针对实际执行版本；磁盘其他版本的撤销状态不参与判定。
        """
        mm = _load_mm()
        expected = mm["config_revision"]
        conn = _base_connection(CONN_A, "https://api.deepseek.com")
        conn["credential_version"] = "cred-v2"
        mm["connections"] = [conn]
        await service.save_draft(mm, expected, "op-f06-3")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f06-4",
        )
        revoke_outcome = await service.revoke_credential(
            credential_version="cred-v2",
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f06-5",
        )
        assert revoke_outcome.status == "committed"

        permit = await service.authorize_attempt(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            credential_version="cred-v1",  # 旧快照冻结，未撤销
            attempt_id="att-f06-2",
        )
        assert permit.credential_version == "cred-v1"
        assert permit.connection_id == CONN_A

    @pytest.mark.asyncio
    async def test_none_version_skips_credential_revocation_check(self, service):
        """无版本化凭据（ref 缺失 / env: 形态）无撤销校验对象：grant 命中即许可。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        conn = _base_connection(CONN_A, "https://api.deepseek.com")
        conn["credential_version"] = "cred-v2"
        mm["connections"] = [conn]
        await service.save_draft(mm, expected, "op-f06-6")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f06-7",
        )
        revoke_outcome = await service.revoke_credential(
            credential_version="cred-v2",
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f06-8",
        )
        assert revoke_outcome.status == "committed"

        permit = await service.authorize_attempt(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            credential_version=None,
            attempt_id="att-f06-3",
        )
        assert permit.credential_version is None


class TestAuthorizeEgressRequirement:
    """F01：许可按真实执行位置决定是否要求 egress grant；空身份显式拒绝。"""

    @pytest.mark.asyncio
    async def test_local_connection_permitted_without_egress_grant(self, service):
        """本地 gguf 连接不产生外发：无任何 grant 仍发放许可（设备内模型不被阻止）。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, None, adapter_kind="gguf_chat")]
        await service.save_draft(mm, expected, "op-f01-0")

        permit = await service.authorize_attempt(
            connection_id=CONN_A,
            target_fingerprint="",
            purpose="stock_analysis",
            scope_version=1,
            credential_version=None,
            attempt_id="att-f01-1",
            requires_egress_grant=False,
        )
        assert permit.connection_id == CONN_A

    @pytest.mark.asyncio
    async def test_local_connection_revoked_credential_still_rejected(self, service):
        """F01 本地仍检查其他安全状态：免 egress grant 不豁免凭据撤销校验。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        conn = _base_connection(CONN_A, None, adapter_kind="gguf_chat")
        conn["credential_version"] = "cred-loc-1"
        mm["connections"] = [conn]
        await service.save_draft(mm, expected, "op-f01-2")
        outcome = await service.revoke_credential(
            credential_version="cred-loc-1",
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f01-3",
        )
        assert outcome.status == "committed"

        with pytest.raises(PermissionError, match="凭据版本已撤销"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="",
                purpose="stock_analysis",
                scope_version=1,
                credential_version="cred-loc-1",
                attempt_id="att-f01-4",
                requires_egress_grant=False,
            )

    @pytest.mark.asyncio
    async def test_egress_missing_target_rejected(self, service):
        """外发执行缺目标身份即拒绝（不依赖 grant 无匹配的间接拒绝）。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        await service.save_draft(mm, expected, "op-f01-6")

        with pytest.raises(PermissionError, match="外发目标缺失"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="",
                purpose="stock_analysis",
                scope_version=1,
                credential_version=None,
                attempt_id="att-f01-7",
            )

    @pytest.mark.asyncio
    async def test_empty_purpose_rejected_even_for_local(self, service):
        """空用途一律拒绝（含本地路径）：用途是许可的审计身份，不因免 grant 放宽。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, None, adapter_kind="gguf_chat")]
        await service.save_draft(mm, expected, "op-f01-8")

        with pytest.raises(PermissionError, match="用途缺失"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="",
                purpose="",
                scope_version=1,
                credential_version=None,
                attempt_id="att-f01-9",
                requires_egress_grant=False,
            )

    @pytest.mark.asyncio
    async def test_egress_scope_version_mismatch_rejected(self, service, isolated_config):
        """P11 对齐：范围版本不匹配的 grant 不授权（空参数 / 错范围被拒语义保持）。

        D06-02 后现行世代一致性先于 grant 匹配判定，本用例固定为「请求世代 =
        磁盘现行世代，但 grant 属旧世代」形态，验证旧世代 grant 不被续用。
        """
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        await service.save_draft(mm, expected, "op-f01-10")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f01-11",
        )
        # 范围世代轮转：磁盘升到 2，旧世代 grant 保留（未逐条写 revoked_at）
        raw = _read_raw(isolated_config)
        raw["model_management"]["security_state"]["scope_version"] = 2
        _write_raw(isolated_config, raw)
        cfg_mod.ConfigHandler._clear_cache()

        with pytest.raises(PermissionError, match="无匹配外发授权"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="https://api.deepseek.com:443",
                purpose="stock_analysis",
                scope_version=2,
                credential_version=None,
                attempt_id="att-f01-12",
            )

    @pytest.mark.asyncio
    async def test_stale_snapshot_scope_version_rejected_by_disk_current(self, service, isolated_config):
        """D06-02：磁盘范围世代升版后，旧快照（scope_version=1）不得续用未撤销的旧世代 grant。"""
        mm = _load_mm()
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        await service.save_draft(mm, mm["config_revision"], "op-d0602-0")
        outcome = await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-d0602-1",
        )
        assert outcome.status == "committed"
        assert _load_mm()["security_state"]["grants"][0]["revoked_at"] is None

        # 范围世代轮转：磁盘 scope_version 升到 2，历史 grant 未逐条撤销
        raw = _read_raw(isolated_config)
        raw["model_management"]["security_state"]["scope_version"] = 2
        _write_raw(isolated_config, raw)
        cfg_mod.ConfigHandler._clear_cache()

        with pytest.raises(PermissionError, match="外发授权范围版本已过期"):
            await service.authorize_attempt(
                connection_id=CONN_A,
                target_fingerprint="https://api.deepseek.com:443",
                purpose="stock_analysis",
                scope_version=1,
                credential_version=None,
                attempt_id="att-d0602-2",
            )

    @pytest.mark.asyncio
    async def test_snapshot_scope_version_independent_of_security_revision(self, service, isolated_config):
        """F01：快照 scope 版本取 security_state.scope_version；旧磁盘缺键默认 1，
        与 security_revision（随安全命令递增）相互独立。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        await service.save_draft(mm, expected, "op-f01-14")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f01-15",
        )

        snapshot = await service.get_snapshot()
        assert snapshot.security_revision == 1  # 一次安全命令
        assert snapshot.security_scope_version == 1  # 范围世代不变

        # 旧版本磁盘形态：安全子域无 scope_version 键 → 读取默认 1（不视为损坏）
        raw = _read_raw(isolated_config)
        raw["model_management"]["security_state"].pop("scope_version", None)
        _write_raw(isolated_config, raw)
        cfg_mod.ConfigHandler._clear_cache()

        legacy_snapshot = await service.get_snapshot()
        assert legacy_snapshot.security_revision == 1
        assert legacy_snapshot.security_scope_version == 1


class TestSyntheticTestContext:
    @pytest.mark.asyncio
    async def test_begin_synthetic_test_freezes_draft_without_persist(self, service):
        """MM-09(S1)：单次测试上下文不写 grants、不改 config_revision（本地 gguf 无屏障要求）。"""
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        revision_before = _load_mm()["config_revision"]
        grants_before = _load_mm()["security_state"]["grants"]

        ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")

        assert ctx.test_operation_id
        assert ctx.draft_connection_id == CONN_B
        assert ctx.purpose == "synthetic_test"
        # 未落盘：config_revision 与 grants 均未变化
        assert _load_mm()["config_revision"] == revision_before
        assert _load_mm()["security_state"]["grants"] == grants_before

    @pytest.mark.asyncio
    async def test_begin_synthetic_test_rejects_revoked_credential(self, service):
        """F17-002：合成测试直连适配器、不经 authorize_attempt，撤销版本须在建上下文时拒绝。"""
        revoke_outcome = await service.revoke_credential(
            credential_version="cred-v1",
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f17-002-revoke",
        )
        assert revoke_outcome.status == "committed"
        draft_conn = _base_connection(CONN_B, "https://api.deepseek.com", adapter_kind="gguf_chat")

        with pytest.raises(PermissionError, match="凭据版本已撤销"):
            await service.begin_synthetic_test(
                draft_connection=draft_conn,
                task_id="news_annotation",
                credential_version="cred-v1",
            )

    @pytest.mark.asyncio
    async def test_begin_synthetic_test_allows_unrevoked_credential(self, service):
        """F17-002 反向：撤销列表只拦截命中版本，未撤销版本仍可建立上下文。"""
        await service.revoke_credential(
            credential_version="cred-other",
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-f17-002-revoke-other",
        )
        draft_conn = _base_connection(CONN_B, "https://api.deepseek.com", adapter_kind="gguf_chat")

        ctx = await service.begin_synthetic_test(
            draft_connection=draft_conn,
            task_id="news_annotation",
            credential_version="cred-v1",
        )

        assert ctx.credential_version == "cred-v1"

    @pytest.mark.asyncio
    async def test_synthetic_consent_not_valid_for_business_entry(self, service):
        """测试许可仅受控测试入口接受；业务入口（stock_analysis 用途）不认。"""
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")
        consent = service.create_synthetic_test_consent(
            ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=1_000.0
        )
        assert consent.purpose == "synthetic_test"

        with pytest.raises(PermissionError, match="连接不存在"):
            await service.authorize_attempt(
                connection_id=CONN_B,
                target_fingerprint="http://127.0.0.1:8000:8000",
                purpose="stock_analysis",
                scope_version=1,
                credential_version=None,
                attempt_id="att-6",
            )

    @pytest.mark.asyncio
    async def test_business_entry_cannot_borrow_consent(self, service):
        """F15：业务授权通道不能借用测试许可——authorize_attempt 被拒后许可仍可消费。"""
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")
        consent = service.create_synthetic_test_consent(
            ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=asyncio.get_running_loop().time() + 30.0
        )

        # 即使业务调用使用 synthetic_test 用途（与许可同键身份），许可也不进入业务通道
        with pytest.raises(PermissionError, match="连接不存在"):
            await service.authorize_attempt(
                connection_id=CONN_B,
                target_fingerprint="http://127.0.0.1:8000:8000",
                purpose="synthetic_test",
                scope_version=1,
                credential_version=None,
                attempt_id="att-f15-borrow",
            )

        # 业务借用未消费许可：受控测试入口仍可一次性消费
        consumed = service.consume_synthetic_test_consent(
            consent, draft_connection=draft_conn, target_fingerprint="http://127.0.0.1:8000:8000"
        )
        assert consumed is consent

    @pytest.mark.asyncio
    async def test_consent_consumed_exactly_once(self, service):
        """F15：许可一次性消费——重放（二次出示）即拒绝。"""
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")
        consent = service.create_synthetic_test_consent(
            ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=asyncio.get_running_loop().time() + 30.0
        )

        consumed = service.consume_synthetic_test_consent(
            consent, draft_connection=draft_conn, target_fingerprint="http://127.0.0.1:8000:8000"
        )
        assert consumed is consent

        with pytest.raises(PermissionError, match="无效或已消费"):
            service.consume_synthetic_test_consent(
                consent, draft_connection=draft_conn, target_fingerprint="http://127.0.0.1:8000:8000"
            )

    @pytest.mark.asyncio
    async def test_consent_rejects_target_mismatch(self, service):
        """F15：换目标出示即拒（且许可已被出示烧毁，不可再消费）。"""
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")
        consent = service.create_synthetic_test_consent(
            ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=asyncio.get_running_loop().time() + 30.0
        )

        with pytest.raises(PermissionError, match="目标绑定不符"):
            service.consume_synthetic_test_consent(
                consent, draft_connection=draft_conn, target_fingerprint="http://other-host:443"
            )
        assert service._pending_synthetic_consents == {}

    @pytest.mark.asyncio
    async def test_consent_rejects_draft_mismatch(self, service):
        """F15：换草稿出示即拒（草稿指纹按全 payload 重算，覆盖凭据与连接身份）。"""
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")
        consent = service.create_synthetic_test_consent(
            ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=asyncio.get_running_loop().time() + 30.0
        )
        other_draft = _base_connection(CONN_B, "http://127.0.0.1:9999/v1", adapter_kind="gguf_chat")

        with pytest.raises(PermissionError, match="草稿绑定不符"):
            service.consume_synthetic_test_consent(
                consent, draft_connection=other_draft, target_fingerprint="http://127.0.0.1:8000:8000"
            )

    @pytest.mark.asyncio
    async def test_consent_rejects_expired(self, service):
        """F15：过期许可拒绝消费（deadline 为循环单调钟）。"""
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")
        consent = service.create_synthetic_test_consent(
            ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=asyncio.get_running_loop().time() - 1.0
        )

        with pytest.raises(PermissionError, match="已过期"):
            service.consume_synthetic_test_consent(
                consent, draft_connection=draft_conn, target_fingerprint="http://127.0.0.1:8000:8000"
            )

    @pytest.mark.asyncio
    async def test_consent_rejects_unregistered(self, service):
        """F15：非本服务登记的许可（伪造 / 异实例）拒绝消费。"""
        forged = SyntheticTestConsent(
            test_operation_id="forged-op",
            host_identity=socket.gethostname(),
            target_fingerprint="http://127.0.0.1:8000:8000",
            draft_fingerprint="fp",
            scope_version=1,
            deadline=asyncio.get_running_loop().time() + 30.0,
        )
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")

        with pytest.raises(PermissionError, match="无效或已消费"):
            service.consume_synthetic_test_consent(
                forged, draft_connection=draft_conn, target_fingerprint="http://127.0.0.1:8000:8000"
            )

    @pytest.mark.asyncio
    async def test_consent_rejects_host_mismatch(self, service, monkeypatch):
        """F15：登记许可被跨主机搬运后出示拒绝消费（consent 与登记主机绑定）。"""
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")
        consent = service.create_synthetic_test_consent(
            ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=asyncio.get_running_loop().time() + 30.0
        )
        # 跨主机搬运：出示时本机名与登记主机不符（非登记对象副本会先被 is 身份比对拒绝）
        monkeypatch.setattr(socket, "gethostname", lambda: "other-host")

        with pytest.raises(PermissionError, match="主机身份不符"):
            service.consume_synthetic_test_consent(
                consent, draft_connection=draft_conn, target_fingerprint="http://127.0.0.1:8000:8000"
            )

    @pytest.mark.asyncio
    async def test_consent_consumption_does_not_persist(self, service):
        """F15：许可消费纯内存——config_revision 与 grants 均不变（无隐式持久化授权）。"""
        draft_conn = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        ctx = await service.begin_synthetic_test(draft_connection=draft_conn, task_id="news_annotation")
        consent = service.create_synthetic_test_consent(
            ctx, target_fingerprint="http://127.0.0.1:8000:8000", deadline=asyncio.get_running_loop().time() + 30.0
        )
        revision_before = _load_mm()["config_revision"]
        grants_before = _load_mm()["security_state"]["grants"]
        security_revision_before = _load_mm()["security_state"]["security_revision"]

        service.consume_synthetic_test_consent(
            consent, draft_connection=draft_conn, target_fingerprint="http://127.0.0.1:8000:8000"
        )

        assert _load_mm()["config_revision"] == revision_before
        assert _load_mm()["security_state"]["grants"] == grants_before
        assert _load_mm()["security_state"]["security_revision"] == security_revision_before


class TestMigrationPreview:
    @pytest.mark.asyncio
    async def test_seven_sentiment_keys_map_to_gguf_sentiment_connection(self, service, isolated_config):
        """七键情绪映射：旧 news_sentiment_* 七键 → 一个 gguf_sentiment 连接预览。"""
        legacy = {
            "news_sentiment_enabled": True,
            "news_sentiment_model_path": "D:/models/finbert.gguf",
            "news_sentiment_head_path": "D:/models/head.npz",
            "news_sentiment_tokenizer_path": "D:/models/tokenizer.json",
            "news_sentiment_n_threads": 4,
            "news_sentiment_max_length": 256,
            "news_sentiment_timeout_s": 30,
            "llm_provider": "deepseek",
            "llm_model": "deepseek-chat",
        }
        with mock.patch.object(cfg_mod.ConfigHandler, "load_config", return_value=legacy):
            preview = await service.build_migration_preview()

        sentiment = preview["sentiment_connection"]
        assert sentiment["adapter_kind"] == "gguf_sentiment"
        assert sentiment["model_path"] == "D:/models/finbert.gguf"
        assert sentiment["head_path"] == "D:/models/head.npz"
        assert sentiment["tokenizer_path"] == "D:/models/tokenizer.json"
        assert sentiment["n_threads"] == 4
        assert sentiment["max_length"] == 256
        assert sentiment["timeout_s"] == 30
        assert preview["needs_review"] is True

    @pytest.mark.asyncio
    async def test_preview_maps_main_connection(self, service):
        legacy = {"llm_provider": "deepseek", "llm_model": "deepseek-chat"}
        with mock.patch.object(cfg_mod.ConfigHandler, "load_config", return_value=legacy):
            preview = await service.build_migration_preview()

        assert preview["main_connection"]["adapter_kind"] == "litellm_chat"
        assert preview["main_connection"]["provider"] == "deepseek"
        assert preview["main_connection"]["billing_mode_pending"] is True


class TestPendingNotActive:
    @pytest.mark.asyncio
    async def test_snapshot_keeps_pending_state(self, service):
        """pending 不切生产：快照保留 migration_state=pending，不自动转 active。"""
        snapshot = await service.get_snapshot()
        assert snapshot.migration_state == "pending"


class TestMigrationBegin:
    @pytest.mark.asyncio
    async def test_first_begin_creates_draining_barrier(self, service):
        """D4 begin：无 transition → draining（epoch=1、租约未来、id / fingerprint 就位）。"""
        mm = _load_mm()
        outcome = await service.begin_migration(
            expected_revision=mm["config_revision"], operation_id="op-m1", owner_session_id="owner-a"
        )
        assert outcome.status == "committed"
        transition = _fresh_transition()
        assert transition["phase"] == "draining"
        assert transition["transition_epoch"] == 1
        assert transition["owner_session_id"] == "owner-a"
        assert transition["transition_id"]
        assert transition["source_fingerprint"]
        assert transition["legacy_seals"] == []
        assert dt.datetime.fromisoformat(transition["lease_expires_at"]) > dt.datetime.now(dt.UTC)

    @pytest.mark.asyncio
    async def test_same_owner_renew_bumps_epoch(self, service):
        """D4 begin：同 owner 租约未过期 → 续租 epoch+1、transition_id 不变。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-m2", "owner-a")
        first = _fresh_transition()
        outcome = await service.begin_migration(_load_mm()["config_revision"], "op-m3", "owner-a")
        assert outcome.status == "committed"
        second = _fresh_transition()
        assert second["transition_epoch"] == 2
        assert second["transition_id"] == first["transition_id"]
        assert second["owner_session_id"] == "owner-a"

    @pytest.mark.asyncio
    async def test_other_owner_with_active_lease_rejected(self, service):
        """D4 begin：异 owner 租约未过期 → MigrationTransitionError（不抢占，屏障数据不变）。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-m4", "owner-a")
        with pytest.raises(MigrationTransitionError, match="拒绝接管"):
            await service.begin_migration(_load_mm()["config_revision"], "op-m5", "owner-b")
        transition = _fresh_transition()
        assert transition["owner_session_id"] == "owner-a"
        assert transition["transition_epoch"] == 1

    @pytest.mark.asyncio
    async def test_expired_lease_takeover_keeps_transition_id(self, service, isolated_config):
        """D4 begin：租约过期 → 异 owner 接管，epoch 单调递增且沿用原 transition_id。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-m6", "owner-a")
        original_id = _fresh_transition()["transition_id"]
        _expire_lease_on_disk(isolated_config)
        outcome = await service.begin_migration(_load_mm()["config_revision"], "op-m7", "owner-b")
        assert outcome.status == "committed"
        transition = _fresh_transition()
        assert transition["phase"] == "draining"
        assert transition["owner_session_id"] == "owner-b"
        assert transition["transition_epoch"] == 2
        assert transition["transition_id"] == original_id
        assert dt.datetime.fromisoformat(transition["lease_expires_at"]) > dt.datetime.now(dt.UTC)

    @pytest.mark.asyncio
    async def test_sealed_begin_idempotent(self, service):
        """D4 begin：已 sealed → 幂等返回，屏障数据不变（sealed 不可回退）。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-m8", "owner-a")
        await service.seal_legacy(_load_mm()["config_revision"], "op-m9", {"2026-10": "seal-x"}, "owner-a", 1)
        sealed = _fresh_transition()
        outcome = await service.begin_migration(_load_mm()["config_revision"], "op-m10", "owner-b")
        assert outcome.status == "committed"
        after = _fresh_transition()
        assert after["phase"] == "sealed"
        assert after["transition_id"] == sealed["transition_id"]
        assert after["transition_epoch"] == sealed["transition_epoch"]
        assert after["legacy_seals"] == sealed["legacy_seals"]


class TestMigrationSeal:
    @pytest.mark.asyncio
    async def test_seal_without_transition_rejected(self, service):
        """D4 seal：未取得屏障 → MigrationTransitionError。"""
        with pytest.raises(MigrationTransitionError, match="未取得迁移屏障"):
            await service.seal_legacy(_load_mm()["config_revision"], "op-s0", {"2026-10": "s"}, "owner-a", 1)

    @pytest.mark.asyncio
    async def test_seal_empty_month_seals_value_error(self, service):
        """D4 seal：month_seals 非空（缺月不自动补）。"""
        with pytest.raises(ValueError, match="不能为空"):
            await service.seal_legacy(_load_mm()["config_revision"], "op-s1", {}, "owner-a", 1)

    @pytest.mark.asyncio
    async def test_seal_bad_month_format_value_error(self, service):
        """D4 seal：month 形如 YYYY-MM。"""
        with pytest.raises(ValueError, match="YYYY-MM"):
            await service.seal_legacy(_load_mm()["config_revision"], "op-s2", {"202610": "s"}, "owner-a", 1)

    @pytest.mark.asyncio
    async def test_seal_empty_seal_id_value_error(self, service):
        """D4 seal：seal_id 非空。"""
        with pytest.raises(ValueError, match="seal_id 不能为空"):
            await service.seal_legacy(_load_mm()["config_revision"], "op-s3", {"2026-10": ""}, "owner-a", 1)

    @pytest.mark.asyncio
    async def test_seal_non_owner_rejected(self, service):
        """D4 seal（检视修复）：异 owner 未接管屏障直接封存 → MigrationTransitionError（MM-10 两进程收敛）。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-s15", "owner-a")
        with pytest.raises(MigrationTransitionError, match="仅限屏障 owner"):
            await service.seal_legacy(_load_mm()["config_revision"], "op-s16", {"2026-10": "seal-a"}, "owner-b", 1)

    @pytest.mark.asyncio
    async def test_seal_draining_to_sealed_merges(self, service):
        """D4 seal：draining + month_seals → sealed，legacy_seals 合并写入。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-s4", "owner-a")
        outcome = await service.seal_legacy(_load_mm()["config_revision"], "op-s5", {"2026-10": "seal-a"}, "owner-a", 1)
        assert outcome.status == "committed"
        transition = _fresh_transition()
        assert transition["phase"] == "sealed"
        assert transition["legacy_seals"] == [
            {"month": "2026-10", "legacy_seal_id": "seal-a", "sealed_at": transition["legacy_seals"][0]["sealed_at"]}
        ]
        assert transition["legacy_seals"][0]["sealed_at"]

    @pytest.mark.asyncio
    async def test_seal_same_seal_id_idempotent_keeps_sealed_at(self, service):
        """D4 seal：同月同 seal_id 幂等（保留原 sealed_at），phase 保持 sealed。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-s6", "owner-a")
        await service.seal_legacy(_load_mm()["config_revision"], "op-s7", {"2026-10": "seal-a"}, "owner-a", 1)
        first = _fresh_transition()["legacy_seals"][0]
        outcome = await service.seal_legacy(_load_mm()["config_revision"], "op-s8", {"2026-10": "seal-a"}, "owner-a", 1)
        assert outcome.status == "committed"
        assert _fresh_transition()["legacy_seals"] == [first]

    @pytest.mark.asyncio
    async def test_seal_conflicting_seal_id_rejected(self, service):
        """D4 seal：同月异 seal_id 拒绝（MigrationTransitionError），磁盘保持原封口。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-s9", "owner-a")
        await service.seal_legacy(_load_mm()["config_revision"], "op-s10", {"2026-10": "seal-a"}, "owner-a", 1)
        with pytest.raises(MigrationTransitionError, match="不同 seal_id"):
            await service.seal_legacy(_load_mm()["config_revision"], "op-s11", {"2026-10": "seal-b"}, "owner-a", 1)
        transition = _fresh_transition()
        assert transition["phase"] == "sealed"
        assert transition["legacy_seals"][0]["legacy_seal_id"] == "seal-a"

    @pytest.mark.asyncio
    async def test_seal_append_new_month_after_sealed(self, service):
        """Q4 跨月封口：sealed 后新月按同规则追加，phase 保持 sealed。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-s12", "owner-a")
        await service.seal_legacy(_load_mm()["config_revision"], "op-s13", {"2026-10": "seal-a"}, "owner-a", 1)
        outcome = await service.seal_legacy(
            _load_mm()["config_revision"], "op-s14", {"2026-11": "seal-b"}, "owner-a", 1
        )
        assert outcome.status == "committed"
        transition = _fresh_transition()
        assert transition["phase"] == "sealed"
        assert {s["month"]: s["legacy_seal_id"] for s in transition["legacy_seals"]} == {
            "2026-10": "seal-a",
            "2026-11": "seal-b",
        }

    @pytest.mark.asyncio
    async def test_seal_stale_epoch_rejected(self, service, isolated_config):
        """R03-D1 seal：旧 epoch 封口拒绝——A 失租被接管 / 续租推进 epoch 后，旧 in-flight 封口不得落盘。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-s17", "owner-a")
        await service.begin_migration(_load_mm()["config_revision"], "op-s18", "owner-a")  # 同 owner 续租 epoch→2
        with pytest.raises(MigrationTransitionError, match="epoch 与屏障不一致"):
            await service.seal_legacy(_load_mm()["config_revision"], "op-s19", {"2026-10": "seal-a"}, "owner-a", 1)
        transition = _fresh_transition()
        assert transition["phase"] == "draining"  # 磁盘保持未封存
        assert transition["legacy_seals"] == []
        # 以现值 epoch 重试（调用方重新 begin 后的正常路径）→ 成功
        outcome = await service.seal_legacy(
            _load_mm()["config_revision"], "op-s20", {"2026-10": "seal-a"}, "owner-a", 2
        )
        assert outcome.status == "committed"

    @pytest.mark.asyncio
    async def test_seal_expired_lease_rejected_before_takeover(self, service, isolated_config):
        """R03-D1 seal：owner 失租（租约过期、尚无人接管）不得封口——修复前仅校验 owner 相等即可写入。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-s21", "owner-a")
        _expire_lease_on_disk(isolated_config)
        with pytest.raises(MigrationTransitionError, match="租约已过期"):
            await service.seal_legacy(_load_mm()["config_revision"], "op-s22", {"2026-10": "seal-a"}, "owner-a", 1)
        transition = _fresh_transition()
        assert transition["phase"] == "draining"
        assert transition["legacy_seals"] == []

    @pytest.mark.asyncio
    async def test_seal_append_after_sealed_with_expired_lease_allowed(self, service, isolated_config):
        """R03-D1 seal：sealed 终态屏障豁免租约校验（begin 幂等分支不续租）——owner/epoch 仍须一致。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-s23", "owner-a")
        await service.seal_legacy(_load_mm()["config_revision"], "op-s24", {"2026-10": "seal-a"}, "owner-a", 1)
        _expire_lease_on_disk(isolated_config)
        outcome = await service.seal_legacy(
            _load_mm()["config_revision"], "op-s25", {"2026-11": "seal-b"}, "owner-a", 1
        )
        assert outcome.status == "committed"
        transition = _fresh_transition()
        assert transition["phase"] == "sealed"
        assert {s["month"]: s["legacy_seal_id"] for s in transition["legacy_seals"]} == {
            "2026-10": "seal-a",
            "2026-11": "seal-b",
        }

    @pytest.mark.asyncio
    async def test_seal_non_int_epoch_value_error(self, service):
        """R03-D1 seal：owner_epoch 非 int（bool 为 int 子类，显式排除）→ ValueError fail-fast。"""
        with pytest.raises(ValueError, match="owner_epoch 须为 int"):
            await service.seal_legacy(_load_mm()["config_revision"], "op-s26", {"2026-10": "s"}, "owner-a", True)


class TestMigrationActivate:
    @pytest.mark.asyncio
    async def test_activate_without_transition_rejected(self, service):
        """D4 activate：未取得屏障 → MigrationTransitionError。"""
        with pytest.raises(MigrationTransitionError, match="未取得迁移屏障"):
            await service.activate(_load_mm()["config_revision"], "op-a0")

    @pytest.mark.asyncio
    async def test_activate_requires_sealed(self, service):
        """D4 activate：draining 未封存 → 拒绝，migration_state 保持 pending。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-a1", "owner-a")
        with pytest.raises(MigrationTransitionError, match="未封存"):
            await service.activate(_load_mm()["config_revision"], "op-a2")
        assert _load_mm()["migration_state"] == "pending"

    @pytest.mark.asyncio
    async def test_activate_flips_active_and_keeps_transition(self, service):
        """D4 activate：sealed → active；transition 保留作审计。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-a3", "owner-a")
        await service.seal_legacy(_load_mm()["config_revision"], "op-a4", {"2026-10": "seal-a"}, "owner-a", 1)
        sealed = _fresh_transition()
        outcome = await service.activate(_load_mm()["config_revision"], "op-a5")
        assert outcome.status == "committed"
        fresh = _load_mm()
        assert fresh["migration_state"] == "active"
        assert fresh["migration_transition"] == sealed

    @pytest.mark.asyncio
    async def test_activate_revision_conflict_raises_conflict_error(self, service):
        """CAS revision 冲突：磁盘保持 sealed，ModelConfigurationConflictError 携带 current_revision。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-a6", "owner-a")
        await service.seal_legacy(_load_mm()["config_revision"], "op-a7", {"2026-10": "seal-a"}, "owner-a", 1)
        current = _load_mm()["config_revision"]
        with pytest.raises(ModelConfigurationConflictError) as excinfo:
            await service.activate(current - 1, "op-a8")
        assert excinfo.value.current_revision == current
        assert _load_mm()["migration_state"] == "pending"
        assert _fresh_transition()["phase"] == "sealed"


class TestSnapshotMigrationTransition:
    @pytest.mark.asyncio
    async def test_snapshot_exposes_readonly_transition(self, service):
        """D2：get_snapshot 把 transition 转只读视图；未开启迁移时为 None。"""
        snapshot = await service.get_snapshot()
        assert snapshot.migration_transition is None
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-n1", "owner-a")
        snapshot = await service.get_snapshot()
        view = snapshot.migration_transition
        assert isinstance(view, MappingProxyType)
        assert view["phase"] == "draining"
        assert view["transition_epoch"] == 1


class TestSnapshotDeepFreeze:
    """F38：发布快照递归冻结——嵌套容器写入必须失败，序列化语义保持。"""

    @pytest.mark.asyncio
    async def test_snapshot_nested_writes_fail(self, service):
        """P12 回归：真实服务产出的 candidates / adapter_options 嵌套写入一律失败。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        mm["connections"] = [
            {
                **_base_connection(CONN_A, "https://api.deepseek.com"),
                "adapter_options": {"temperature": 0.7, "extra": {"nested_key": [1, 2]}},
            }
        ]
        mm["scenario_routes"] = [
            {
                "scenario_id": "news_annotation",
                "enabled": True,
                "candidates": [CONN_A],
                "total_timeout_seconds": 60,
                "task_routes": {
                    "sentiment": {"mode": "bundled", "candidates": [CONN_A], "reuse_bundled_sentiment": True}
                },
            }
        ]
        await service.save_draft(mm, expected, "op-f38-1")

        snapshot = await service.get_snapshot()
        connection = snapshot.connections[0]
        route = snapshot.scenario_routes[0]
        assert connection["adapter_options"]["extra"]["nested_key"] == (1, 2)  # list → 冻结项 tuple
        assert route["candidates"] == (CONN_A,)

        with pytest.raises(TypeError, match="read-only"):
            connection["adapter_options"]["temperature"] = 1.0
        with pytest.raises(TypeError, match="read-only"):
            connection["adapter_options"]["extra"]["nested_key"] = 1
        with pytest.raises(AttributeError, match="no attribute 'append'"):
            route["candidates"].append(CONN_B)
        with pytest.raises(TypeError, match="read-only"):
            route["task_routes"]["sentiment"]["mode"] = "dedicated"
        with pytest.raises(TypeError, match="does not support item assignment"):
            snapshot.usage_policy["any_key"] = 1

    @pytest.mark.asyncio
    async def test_snapshot_transition_nested_seals_frozen(self, service):
        """migration_transition.legacy_seals 嵌套叶子同获只读契约（顶层契约不变）。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-f38-2", "owner-a")
        await service.seal_legacy(_load_mm()["config_revision"], "op-f38-3", {"2026-10": "seal-f38"}, "owner-a", 1)

        snapshot = await service.get_snapshot()
        transition = snapshot.migration_transition
        assert transition is not None
        assert isinstance(transition, MappingProxyType)
        assert transition["legacy_seals"][0]["month"] == "2026-10"
        with pytest.raises(TypeError, match="does not support item assignment"):
            transition["phase"] = "sealed"  # type: ignore[reportIndexIssue]  # F38 被测契约：mappingproxy 顶层写入必须失败
        with pytest.raises(AttributeError, match="no attribute 'append'"):
            transition["legacy_seals"].append({"month": "2026-11"})
        with pytest.raises(TypeError, match="read-only"):
            transition["legacy_seals"][0]["sealed_at"] = "tampered"

    @pytest.mark.asyncio
    async def test_snapshot_frozen_payload_survives_cas_roundtrip(self, service):
        """序列化语义保持：快照冻结容器经消费方 dict() 浅拷贝重建 payload 后，
        deepcopy / 回执指纹 / Pydantic 校验全链路兼容，save_draft 落盘内容不变。"""
        mm = _load_mm()
        expected = mm["config_revision"]
        connection = {
            **_base_connection(CONN_A, "https://api.deepseek.com"),
            "adapter_options": {"temperature": 0.7, "extra": {"nested_key": [1, 2]}},
        }
        mm["connections"] = [connection]
        await service.save_draft(mm, expected, "op-f38-4")

        snapshot = await service.get_snapshot()
        # 模拟消费方（UI VM _build_payload）dict() 浅拷贝重建 CAS payload
        payload = {
            "schema_version": 1,
            "config_revision": snapshot.config_revision,
            "connections": [dict(c) for c in snapshot.connections],
            "scenario_routes": [dict(r) for r in snapshot.scenario_routes],
            "usage_policy": dict(snapshot.usage_policy),
        }
        deep_copied = copy.deepcopy(payload)  # storage 层对 payload 的既有处理必须兼容
        assert isinstance(deep_copied["connections"][0]["adapter_options"], _FrozenMapping)

        outcome = await service.save_draft(payload, snapshot.config_revision, "op-f38-5")
        assert outcome.status == "committed"

        fresh = dict(cfg_mod.ConfigHandler.read_model_management_fresh()["model_management"])
        assert fresh["connections"][0]["adapter_options"] == connection["adapter_options"]
        assert isinstance(fresh["connections"][0]["adapter_options"], dict)  # 落盘还原 plain dict

    def test_frozen_mapping_blocks_all_mutation_entrypoints(self):
        """_FrozenMapping 全部变更入口封禁；读语义与内容相等性保持。"""
        frozen = _freeze_value({"a": 1, "b": [1], "c": {"d": 2}})
        assert isinstance(frozen, _FrozenMapping)
        with pytest.raises(TypeError, match="read-only"):
            frozen["a"] = 2
        with pytest.raises(TypeError, match="read-only"):
            del frozen["a"]
        with pytest.raises(TypeError, match="read-only"):
            frozen.clear()
        with pytest.raises(TypeError, match="read-only"):
            frozen.pop("a")
        with pytest.raises(TypeError, match="read-only"):
            frozen.popitem()
        with pytest.raises(TypeError, match="read-only"):
            frozen.setdefault("z", 1)
        with pytest.raises(TypeError, match="read-only"):
            frozen.update({"z": 1})
        with pytest.raises(TypeError, match="read-only"):
            frozen |= {"z": 1}
        assert frozen == {"a": 1, "b": (1,), "c": {"d": 2}}
        assert frozen["b"] == (1,)

    def test_frozen_mapping_copy_semantics(self):
        """deepcopy / copy 保型保内容（CAS payload deepcopy 依赖此语义）。"""
        frozen = _freeze_value({"a": {"b": [1]}})
        duplicated = copy.deepcopy(frozen)
        assert isinstance(duplicated, _FrozenMapping)
        assert duplicated == frozen
        assert isinstance(duplicated["a"], _FrozenMapping)
        assert duplicated["a"]["b"] == (1,)
        shallow = copy.copy(frozen)
        assert isinstance(shallow, _FrozenMapping)
        assert shallow == frozen

    def test_freeze_value_passthrough_scalars(self):
        """标量与其余类型原样透传（冻结只约束容器）；tuple 输入逐项冻结。"""
        assert _freeze_value("text") == "text"
        assert _freeze_value(3) == 3
        assert _freeze_value(1.5) == 1.5
        assert _freeze_value(None) is None
        assert _freeze_value(("x", ["y"])) == ("x", ("y",))


class TestPendingFeeTestBarrier:
    """D7 pending 费用型测试屏障：pending + 云端（litellm_chat）须未过期 draining 屏障。"""

    @pytest.mark.asyncio
    async def test_pending_litellm_without_barrier_rejected(self, service):
        """pending + litellm_chat + 无屏障 → MigrationTransitionError（费用型受限）。"""
        draft = _base_connection(CONN_B, "https://api.deepseek.com")
        with pytest.raises(MigrationTransitionError, match="draining 迁移屏障"):
            await service.begin_synthetic_test(draft_connection=draft, task_id="news_annotation")

    @pytest.mark.asyncio
    async def test_pending_litellm_with_active_barrier_allowed(self, service):
        """pending + litellm_chat + 未过期 draining 屏障 → 放行。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-d1", "owner-a")
        draft = _base_connection(CONN_B, "https://api.deepseek.com")
        ctx = await service.begin_synthetic_test(draft_connection=draft, task_id="news_annotation")
        assert ctx.draft_connection_id == CONN_B
        assert ctx.purpose == "synthetic_test"

    @pytest.mark.asyncio
    async def test_pending_litellm_with_expired_barrier_rejected(self, service, isolated_config):
        """pending + litellm_chat + 过期 draining 屏障 → 拒绝（须未过期才放行）。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-d2", "owner-a")
        _expire_lease_on_disk(isolated_config)
        draft = _base_connection(CONN_B, "https://api.deepseek.com")
        with pytest.raises(MigrationTransitionError, match="draining 迁移屏障"):
            await service.begin_synthetic_test(draft_connection=draft, task_id="news_annotation")

    @pytest.mark.asyncio
    async def test_pending_gguf_not_restricted(self, service):
        """pending + gguf（本地无云费用）→ 不受限。"""
        draft = _base_connection(CONN_B, "http://127.0.0.1:8000/v1", adapter_kind="gguf_chat")
        ctx = await service.begin_synthetic_test(draft_connection=draft, task_id="news_annotation")
        assert ctx.draft_connection_id == CONN_B

    @pytest.mark.asyncio
    async def test_active_litellm_not_restricted(self, service, isolated_config):
        """active（新链接管）+ litellm_chat → 不受限。"""
        _set_active_state_on_disk(isolated_config)
        draft = _base_connection(CONN_B, "https://api.deepseek.com")
        ctx = await service.begin_synthetic_test(draft_connection=draft, task_id="news_annotation")
        assert ctx.draft_connection_id == CONN_B


def _zero_seal_record(month: str) -> dict:
    """DAO ``seal_legacy_month`` 产出的零基线封口记录（对齐 ai_usage_dao 字段形态）。"""
    return {
        "seal_id": "seal-f13-zero",
        "month": month,
        "cost_cny": "0.000000",
        "unpriced_calls": 0,
        "unpriced_tokens": 0,
        "last_writer_session_id": "owner-x",
        "last_writer_epoch": 1,
        "seal_version": 1,
        "sealed_at": "2026-10-23T00:00:00+00:00",
    }


class TestLeaseParsingHelpers:
    """R03-D1 fence 锚解析辅助（R03-D1 补测）：fail-closed 语义逐分支锚定。"""

    def test_parse_utc_lease_missing_or_non_str_raises(self):
        """租约缺失 / 非 str → MigrationTransitionError（不得伪装为租约有效放行封口）。"""
        with pytest.raises(MigrationTransitionError, match="缺失或非法"):
            _parse_utc_lease(None)
        with pytest.raises(MigrationTransitionError, match="缺失或非法"):
            _parse_utc_lease("")
        with pytest.raises(MigrationTransitionError, match="缺失或非法"):
            _parse_utc_lease(123)

    def test_parse_utc_lease_invalid_format_raises(self):
        """非 ISO 文本 → MigrationTransitionError（fail-closed，坏锚不静默）。"""
        with pytest.raises(MigrationTransitionError, match="格式非法"):
            _parse_utc_lease("not-an-iso-timestamp")

    def test_parse_utc_lease_naive_interpreted_as_utc(self):
        """naive 值按 UTC 解释（与屏障写入侧 now(UTC).isoformat() 同源口径）。"""
        parsed = _parse_utc_lease("2026-01-02T03:04:05")
        assert parsed.tzinfo is dt.UTC
        assert parsed == dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)

    def test_lease_expired_parse_failure_counts_as_expired(self):
        """_lease_expired 保守降级：坏数据按已过期处理（不无限续权，接管方以合法租约覆写）。"""
        assert _lease_expired("not-an-iso-timestamp") is True


class TestActivateFreshSetup:
    """F13 首次配置激活编排：预检 fail-closed + begin → seal → activate 一条链。"""

    @pytest.mark.asyncio
    async def test_success_chain_activates_and_seals_month(self, isolated_config):
        """零 legacy 用量 + 零封口基线 → 全链提交，磁盘落 active + sealed 屏障。"""
        zero_reader = mock.AsyncMock(return_value=(0, 0, 0))
        dao = mock.Mock()
        dao.seal_legacy_month = mock.AsyncMock(return_value=dict(_zero_seal_record("2026-10")))
        svc = ModelConfigurationService(legacy_seal_dao=dao, legacy_usage_reader=zero_reader)
        cfg_mod.ConfigHandler.ensure_defaults()
        mm = _load_mm()

        outcome = await svc.activate_fresh_setup(mm["config_revision"], "op-f13", "owner-x", when=dt.date(2026, 10, 23))

        assert outcome.status == "committed"
        raw = _read_raw(isolated_config)["model_management"]
        assert raw["migration_state"] == "active"
        assert raw["migration_transition"]["phase"] == "sealed"
        assert {s["month"]: s["legacy_seal_id"] for s in raw["migration_transition"]["legacy_seals"]} == {
            "2026-10": "seal-f13-zero"
        }
        # R03-D1：seal_legacy_month 强门三参齐传（owner/epoch/lease，lease 取 begin 后屏障现值）
        dao.seal_legacy_month.assert_awaited_once()
        call_kwargs = dao.seal_legacy_month.await_args.kwargs
        assert call_kwargs["month"] == "2026-10"
        assert call_kwargs["owner_session_id"] == "owner-x"
        assert call_kwargs["owner_epoch"] == 1
        assert call_kwargs["owner_lease_expires_at"].tzinfo is not None
        assert call_kwargs["owner_lease_expires_at"] > dt.datetime.now(dt.UTC)
        zero_reader.assert_awaited_once_with(dt.date(2026, 10, 23))

    @pytest.mark.asyncio
    async def test_transition_owner_mismatch_after_begin_rejected(self, isolated_config):
        """R03-D1 编排防御纵深：begin 与 fence 锚重读之间屏障被异 owner 接管 → 诚实失败，dao 零调用。"""
        zero_reader = mock.AsyncMock(return_value=(0, 0, 0))
        dao = mock.Mock()
        dao.seal_legacy_month = mock.AsyncMock()
        svc = ModelConfigurationService(legacy_seal_dao=dao, legacy_usage_reader=zero_reader)
        cfg_mod.ConfigHandler.ensure_defaults()
        # 预置异 owner draining 屏障并 mock begin 返回 committed（模拟 begin 与重读之间被接管）
        raw = _read_raw(isolated_config)
        raw["model_management"]["migration_transition"] = {
            "transition_id": "t-hijack",
            "owner_session_id": "owner-hijack",
            "transition_epoch": 2,
            "phase": "draining",
            "lease_expires_at": "2099-01-01T00:00:00+00:00",
            "source_fingerprint": "fp",
            "legacy_seals": [],
        }
        _write_raw(isolated_config, raw)
        cfg_mod.ConfigHandler._clear_cache()
        committed = ConfigurationSaveOutcome(status="committed", current_revision=7, committed_revision=7)
        with mock.patch.object(svc, "begin_migration", mock.AsyncMock(return_value=committed)):
            with pytest.raises(MigrationTransitionError, match="owner mismatch after begin"):
                await svc.activate_fresh_setup(6, "op-f13g", "owner-x", when=dt.date(2026, 10, 23))
        dao.seal_legacy_month.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transition_epoch_invalid_after_begin_rejected(self, isolated_config):
        """R03-D1 编排防御纵深：fence 锚 epoch 非 int（bool 同样排除）→ 诚实失败，dao 零调用。

        pydantic 边界（MigrationTransitionConfig.transition_epoch: int ge=1）已拦截磁盘坏值，
        该分支为快照伪造/解析层演化场景的纵深防御——经 mock 快照直接锚定分支本身。
        """
        zero_reader = mock.AsyncMock(return_value=(0, 0, 0))
        dao = mock.Mock()
        dao.seal_legacy_month = mock.AsyncMock()
        svc = ModelConfigurationService(legacy_seal_dao=dao, legacy_usage_reader=zero_reader)
        cfg_mod.ConfigHandler.ensure_defaults()
        forged = mock.Mock()
        forged.migration_state = "pending"
        forged.migration_transition = {
            "transition_id": "t-bad-epoch",
            "owner_session_id": "owner-x",
            "transition_epoch": "2",  # 非 int（pydantic 之外注入的伪造快照）
            "phase": "draining",
            "lease_expires_at": "2099-01-01T00:00:00+00:00",
            "source_fingerprint": "fp",
            "legacy_seals": [],
        }
        committed = ConfigurationSaveOutcome(status="committed", current_revision=7, committed_revision=7)
        with (
            mock.patch.object(svc, "get_snapshot", mock.AsyncMock(return_value=forged)),
            mock.patch.object(svc, "begin_migration", mock.AsyncMock(return_value=committed)),
        ):
            with pytest.raises(MigrationTransitionError, match="invalid transition_epoch after begin"):
                await svc.activate_fresh_setup(6, "op-f13h", "owner-x", when=dt.date(2026, 10, 23))
        dao.seal_legacy_month.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transition_lease_invalid_after_begin_rejected(self, isolated_config):
        """R03-D1 编排防御纵深：begin 后重读屏障 lease 坏值（非 ISO）→ 诚实失败，dao 零调用。

        lease_expires_at 为 str 字段（pydantic 不校验 ISO 格式），磁盘注入即真实可达。
        """
        zero_reader = mock.AsyncMock(return_value=(0, 0, 0))
        dao = mock.Mock()
        dao.seal_legacy_month = mock.AsyncMock()
        svc = ModelConfigurationService(legacy_seal_dao=dao, legacy_usage_reader=zero_reader)
        cfg_mod.ConfigHandler.ensure_defaults()
        raw = _read_raw(isolated_config)
        raw["model_management"]["migration_transition"] = {
            "transition_id": "t-bad-lease",
            "owner_session_id": "owner-x",
            "transition_epoch": 2,
            "phase": "draining",
            "lease_expires_at": "garbage-lease",  # 非 ISO 文本：fail-closed
            "source_fingerprint": "fp",
            "legacy_seals": [],
        }
        _write_raw(isolated_config, raw)
        cfg_mod.ConfigHandler._clear_cache()
        committed = ConfigurationSaveOutcome(status="committed", current_revision=7, committed_revision=7)
        with mock.patch.object(svc, "begin_migration", mock.AsyncMock(return_value=committed)):
            with pytest.raises(MigrationTransitionError, match="invalid lease_expires_at after begin"):
                await svc.activate_fresh_setup(6, "op-f13i", "owner-x", when=dt.date(2026, 10, 23))
        dao.seal_legacy_month.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_already_active_rejected(self, service, isolated_config):
        """已 active → 重复一键激活非法（MigrationTransitionError），不触达 dao。"""
        _set_active_state_on_disk(isolated_config)
        with pytest.raises(MigrationTransitionError, match="already active"):
            await service.activate_fresh_setup(1, "op-f13a", "owner-x")

    @pytest.mark.asyncio
    async def test_sealed_barrier_resumes_activate_only(self, service):
        """pending + sealed 屏障 → 编排断点续走：跳过 begin/seal 直接 activate 收尾。

        sealed 是 seal 步骤已 committed 的唯一证据（phase="sealed" 仅由 seal_legacy
        落盘）；sealed 后 legacy 写入被 LegacySealedError 同事务阻断，无需重检用量。
        """
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-f13b1", "owner-a")
        await service.seal_legacy(_load_mm()["config_revision"], "op-f13b2", {"2026-10": "seal-a"}, "owner-a", 1)
        current = _load_mm()["config_revision"]
        with mock.patch.object(service, "begin_migration") as begin, mock.patch.object(service, "seal_legacy") as seal:
            outcome = await service.activate_fresh_setup(current, "op-f13b3", "owner-b", when=dt.date(2026, 10, 23))
        assert outcome.status == "committed"
        begin.assert_not_awaited()
        seal.assert_not_awaited()
        fresh = _load_mm()
        assert fresh["migration_state"] == "active"
        assert fresh["migration_transition"]["phase"] == "sealed"  # transition 保留作审计

    @pytest.mark.asyncio
    async def test_sealed_barrier_resume_conflict_keeps_sealed(self, service):
        """sealed 续走 activate CAS 冲突 → ConflictError（VM 映射提示），磁盘保持 sealed 可重试。"""
        mm = _load_mm()
        await service.begin_migration(mm["config_revision"], "op-f13b4", "owner-a")
        await service.seal_legacy(_load_mm()["config_revision"], "op-f13b5", {"2026-10": "seal-a"}, "owner-a", 1)
        stale = _load_mm()["config_revision"] - 1  # 陈旧 revision → CAS 必失配
        current = _load_mm()["config_revision"]
        with pytest.raises(ModelConfigurationConflictError) as excinfo:
            await service.activate_fresh_setup(stale, "op-f13b6", "owner-b", when=dt.date(2026, 10, 23))
        assert excinfo.value.current_revision == current
        fresh = _load_mm()
        assert fresh["migration_state"] == "pending"
        assert fresh["migration_transition"]["phase"] == "sealed"

    @pytest.mark.asyncio
    async def test_nonzero_legacy_usage_rejected_before_write(self, isolated_config):
        """当月 legacy 用量非零（cost/calls/tokens 任一）→ 预检拒绝，磁盘零写入。"""
        for reader_value in ((100, 0, 0), (0, 3, 0), (0, 0, 7)):
            reader = mock.AsyncMock(return_value=reader_value)
            dao = mock.Mock()
            dao.seal_legacy_month = mock.AsyncMock()
            svc = ModelConfigurationService(legacy_seal_dao=dao, legacy_usage_reader=reader)
            cfg_mod.ConfigHandler.ensure_defaults()
            mm = _load_mm()
            with pytest.raises(MigrationTransitionError, match="legacy usage non-zero"):
                await svc.activate_fresh_setup(mm["config_revision"], "op-f13c", "owner-x", when=dt.date(2026, 10, 23))
            dao.seal_legacy_month.assert_not_awaited()
            raw = _read_raw(isolated_config)["model_management"]
            assert raw["migration_state"] == "pending"
            assert raw["migration_transition"] is None

    @pytest.mark.asyncio
    async def test_engine_unavailable_fail_closed(self, isolated_config):
        """无 DI 时 engine 不可用 → fail-closed（不把读取失败伪装为零用量）。"""
        svc = ModelConfigurationService()
        cfg_mod.ConfigHandler.ensure_defaults()
        mm = _load_mm()
        with mock.patch("data.cache.cache_manager.CacheManager") as fake_cm:
            fake_cm.return_value = mock.Mock(engine=None)
            with pytest.raises(MigrationTransitionError, match="engine not initialized"):
                await svc.activate_fresh_setup(mm["config_revision"], "op-f13d", "owner-x", when=dt.date(2026, 10, 23))
        raw = _read_raw(isolated_config)["model_management"]
        assert raw["migration_transition"] is None

    @pytest.mark.asyncio
    async def test_disposed_engine_fail_closed_before_connect(self, isolated_config):
        """非 None 但已处置的引擎 → EngineDisposedError（R5），connect 不被调用且磁盘零写入。"""
        engine = mock.Mock()
        engine.connect = mock.AsyncMock()
        svc = ModelConfigurationService()
        cfg_mod.ConfigHandler.ensure_defaults()
        mm = _load_mm()
        engine_provider.set_engine(engine)
        engine_provider.mark_disposed(True)
        try:
            with mock.patch("data.cache.cache_manager.CacheManager") as fake_cm:
                fake_cm.return_value = mock.Mock(engine=engine)
                with pytest.raises(EngineDisposedError, match="engine disposed"):
                    await svc.activate_fresh_setup(
                        mm["config_revision"], "op-f13d2", "owner-x", when=dt.date(2026, 10, 23)
                    )
        finally:
            engine_provider.reset_engine_provider()
        engine.connect.assert_not_awaited()
        raw = _read_raw(isolated_config)["model_management"]
        assert raw["migration_state"] == "pending"
        assert raw["migration_transition"] is None

    @pytest.mark.asyncio
    async def test_alive_engine_reads_current_month_counts(self):
        """未处置的非 None 引擎正常读取三计数（缺键按 0），连接必须关闭。"""
        fetch_result = mock.Mock()
        fetch_result.fetchall = mock.Mock(return_value=[("ai_cost:202610", "150"), ("ai_unpriced_calls:202610", "2")])
        conn = mock.Mock()
        conn.execute = mock.AsyncMock(return_value=fetch_result)
        conn.close = mock.AsyncMock()
        engine = mock.Mock()
        engine.connect = mock.AsyncMock(return_value=conn)
        svc = ModelConfigurationService()
        engine_provider.set_engine(engine)
        try:
            with mock.patch("data.cache.cache_manager.CacheManager") as fake_cm:
                fake_cm.return_value = mock.Mock(engine=engine)
                counts = await svc._read_current_month_legacy_usage(dt.date(2026, 10, 23))
        finally:
            engine_provider.reset_engine_provider()
        assert counts == (150, 2, 0)
        engine.connect.assert_awaited_once()
        conn.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_di_reader_path_bypasses_engine_guard(self):
        """DI 读取器优先：不触达 CacheManager 与 disposed 守卫（行为不变）。"""
        reader = mock.AsyncMock(return_value=(0, 0, 0))
        svc = ModelConfigurationService(legacy_usage_reader=reader)
        with mock.patch("data.cache.cache_manager.CacheManager") as fake_cm:
            counts = await svc._read_current_month_legacy_usage(dt.date(2026, 10, 23))
        assert counts == (0, 0, 0)
        reader.assert_awaited_once_with(dt.date(2026, 10, 23))
        fake_cm.assert_not_called()

    @pytest.mark.asyncio
    async def test_nonzero_seal_baseline_rejected_after_seal(self, isolated_config):
        """TOCTOU 双保险：封口回执基线非零 → 拒绝 activate，磁盘保持 draining（seal 行保留审计）。"""
        zero_reader = mock.AsyncMock(return_value=(0, 0, 0))
        dirty = dict(_zero_seal_record("2026-10"))
        dirty["cost_cny"] = "1.500000"
        dao = mock.Mock()
        dao.seal_legacy_month = mock.AsyncMock(return_value=dirty)
        svc = ModelConfigurationService(legacy_seal_dao=dao, legacy_usage_reader=zero_reader)
        cfg_mod.ConfigHandler.ensure_defaults()
        mm = _load_mm()

        with pytest.raises(MigrationTransitionError, match="seal baseline non-zero"):
            await svc.activate_fresh_setup(mm["config_revision"], "op-f13e", "owner-x", when=dt.date(2026, 10, 23))

        raw = _read_raw(isolated_config)["model_management"]
        assert raw["migration_state"] == "pending"
        assert raw["migration_transition"]["phase"] == "draining"

    @pytest.mark.asyncio
    async def test_begin_not_committed_short_circuits(self, isolated_config):
        """begin CAS not_committed → 原样返回该结果，不触达 dao / seal / activate。"""
        zero_reader = mock.AsyncMock(return_value=(0, 0, 0))
        dao = mock.Mock()
        dao.seal_legacy_month = mock.AsyncMock()
        svc = ModelConfigurationService(legacy_seal_dao=dao, legacy_usage_reader=zero_reader)
        cfg_mod.ConfigHandler.ensure_defaults()
        not_committed = ConfigurationSaveOutcome(status="not_committed", current_revision=5)
        with mock.patch.object(svc, "begin_migration", mock.AsyncMock(return_value=not_committed)):
            outcome = await svc.activate_fresh_setup(4, "op-f13f", "owner-x", when=dt.date(2026, 10, 23))
        assert outcome.status == "not_committed"
        dao.seal_legacy_month.assert_not_awaited()
        raw = _read_raw(isolated_config)["model_management"]
        assert raw["migration_transition"] is None


# ---------------------------------------------------------------------------
# C-02-4b：R04 资料许可 owner 四方法（§10.2 L1773/L1774）
# ---------------------------------------------------------------------------

_R4_CONN = "33333333-3333-4333-8333-333333333333"
_R4_USER_SCOPE = "synthetic-user"
_R4_CONSENT_ID = "dec-consent-1"
_R4_TARGET_FP = local_target_fingerprint(_R4_USER_SCOPE, _R4_CONN, 2, "gguf_chat")


def _r4_source_item() -> dict:
    src_digest = sha256_hex("abc")
    return {
        "locator": {
            "locator_kind": "source_range",
            "origin_ref": {
                "source_digest": src_digest,
                "source_id": "资料-A",
                "source_kind": "attachment",
                "source_version": "v1",
            },
            "selection": {"kind": "all"},
        },
        "provenance_refs": [],
        "representation_digest": src_digest,
        "representation_version": "utf8-v1",
        "selected_range": {
            "accepted_limited_version": None,
            "limitations": [],
            "read_ranges": [{"kind": "all"}],
            "selection": {"kind": "all"},
            "stats": {"chars": 3, "pages": None, "rows": None, "sheets": None, "source_bytes": 3},
            "unread_ranges": [],
        },
        "selected_range_digest": "548d12d686601e50452f7cd140e44b26138e8c0f41dc52a68a32081cf8e34f31",
        "source_digest": src_digest,
        "source_id": "资料-A",
        "source_kind": "attachment",
        "source_version": "v1",
    }


def _r4_binding_payload(
    *,
    state: str = "approved",
    consent_revision: int = 1,
    expires_at: str | None = "2030-01-01T00:00:00.000000Z",
    valid_from: str = "2026-01-01T00:00:00.000000Z",
) -> dict:
    return {
        "schema_version": 1,
        "consent_id": _R4_CONSENT_ID,
        "consent_revision": consent_revision,
        "state": state,
        "approver_ref": None if state == "pending" else "user:local-owner",
        "user_scope": _R4_USER_SCOPE,
        "execution_id": "exec-1",
        "round_id": "round-1",
        "valid_from": None if state == "pending" else valid_from,
        "expires_at": expires_at,
        "requires_egress_grant": False,
        "connection_authorization_ref": {
            "connection_id": _R4_CONN,
            "target_fingerprint": _R4_TARGET_FP,
            "purpose": "agent_research",
            "scope_version": 1,
            "verified_connection_grant_id": None,
        },
        "connection_revision": 2,
        "security_revision": 0,
        "credential_version": None,
        "target_fingerprint": _R4_TARGET_FP,
        "purpose": "agent_research",
        "scope_version": 1,
        "source_selections": [_r4_source_item()],
        "source_scope_digest": "29aa96ad9f423ef236d5e2b8b06f566cbc69ac5385ef10d6dcd6e36dc44f83fa",
    }


def _r4_binding(**overrides) -> DataConsentBinding:
    return decode_data_consent_binding(_r4_binding_payload(**overrides), "$")


def _r4_payload_with_target(target: str, *, requires_egress_grant: bool = False) -> dict:
    """M21：自洽（绑定内外一致）但目标字符串可任填的本地绑定 payload。"""
    payload = _r4_binding_payload()
    payload["requires_egress_grant"] = requires_egress_grant
    payload["target_fingerprint"] = target
    payload["connection_authorization_ref"]["target_fingerprint"] = target
    return payload


def _r4_command_ref(expected_revision: int, command_id: str = "consent-cmd-1") -> CommandRef:
    return CommandRef(
        user_scope=_R4_USER_SCOPE,
        source_module="agent_workflows",
        business_request_id="req-1",
        command_id=command_id,
        expected_revision=expected_revision,
    )


def _r4_save_command(
    binding: DataConsentBinding, expected_revision: int = 0, command_id: str = "consent-cmd-1"
) -> DataConsentCommand:
    return DataConsentCommand(
        command=_r4_command_ref(expected_revision, command_id),
        consent_id=_R4_CONSENT_ID,
        session_id="s-1",
        execution_id="exec-1",
        round_id="round-1",
        node_id="root",
        binding=binding,
    )


def _r4_authorization(**overrides) -> DataAttemptAuthorization:
    from core.agent_types import decode_data_consent_source_item, data_consent_source_scope_digest

    item = decode_data_consent_source_item(_r4_source_item(), "$")
    values: dict = {
        "user_scope": _R4_USER_SCOPE,
        "operation_id": "op-1",
        "attempt_id": "attempt-1",
        "consent_id": _R4_CONSENT_ID,
        "expected_consent_revision": 1,
        "connection_id": _R4_CONN,
        "connection_revision": 2,
        "security_revision": 0,
        "credential_version": None,
        "purpose": "agent_research",
        "target_fingerprint": _R4_TARGET_FP,
        "scope_version": 1,
        "source_selections": (item,),
        "source_scope_digest": data_consent_source_scope_digest([item]),
        "owner_epoch": 1,
        "run_epoch": 1,
    }
    values.update(overrides)
    return DataAttemptAuthorization(**values)


class _FakeAgentDao:
    """AgentDao 鸭子类型替身（服务层编排验证；事务语义由集成测试真实覆盖）。"""

    def __init__(self) -> None:
        self.bindings: dict[tuple[str, str], DataConsentBinding] = {}
        self.commands: dict[tuple[str, str, str], tuple[str, DataConsentBinding | None]] = {}
        self.save_calls: list[DataConsentCommand] = []
        self.revoke_calls: list[DataConsentRevokeCommand] = []
        self.claims: list[tuple[DataAttemptAuthorization, DataConsentClaim]] = []
        self.claim_error: AgentServiceError | None = None

    async def read_data_consent_decision(self, user_scope: str, consent_id: str) -> DataConsentBinding | None:
        return self.bindings.get((user_scope, consent_id))

    async def read_data_consent_save_replay(self, command: DataConsentCommand) -> DataConsentBinding | None:
        user_scope = command.command.user_scope
        consent_id = command.consent_id
        record = self.commands.get((user_scope, consent_id, command.command.command_id))
        if record is None:
            return None
        stored_digest, stored_binding = record
        if stored_digest != derive_data_consent_command_identity(command).input_digest:
            raise AgentServiceError(
                AgentErrorCode.INPUT_CONFLICT,
                "same data consent command key with different input",
                f"{user_scope}/{consent_id}",
            )
        if stored_binding is None:
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN,
                "original data consent save receipt unavailable",
                f"{user_scope}/{consent_id}",
            )
        return stored_binding

    async def save_data_consent_decision(self, command: DataConsentCommand) -> DataConsentBinding:
        self.save_calls.append(command)
        identity = derive_data_consent_command_identity(command)
        self.commands[(command.command.user_scope, command.consent_id, command.command.command_id)] = (
            identity.input_digest,
            command.binding,
        )
        self.bindings[(command.command.user_scope, command.consent_id)] = command.binding
        return command.binding

    async def revoke_data_consent_decision(self, command: DataConsentRevokeCommand) -> CommandReceipt:
        self.revoke_calls.append(command)
        return CommandReceipt(
            command=command.command,
            target_id=command.consent_id,
            current_revision=command.command.expected_revision + 1,
            commit_state=CommitState.COMMITTED,
            delivery_state=DeliveryState.DELIVERED,
            consumption_state=ConsumptionState.CONSUMED,
            updated_at="2026-06-01T12:00:00.000000Z",
            error_code=None,
            next_action=None,
        )

    async def claim_data_consent(
        self, authorization: DataAttemptAuthorization, claim: DataConsentClaim
    ) -> DataConsentClaimFact:
        if self.claim_error is not None:
            raise self.claim_error
        self.claims.append((authorization, claim))
        return DataConsentClaimFact(claim=claim, replayed=False)


@pytest.fixture()
def r4_service(isolated_config):
    """独立配置 + 真实连接（本地 gguf 路径）+ 注入 FakeAgentDao 的服务实例。"""
    cfg_mod.ConfigHandler.ensure_defaults()
    mm = _load_mm()
    conn = _base_connection(_R4_CONN, "", adapter_kind="gguf_chat")
    # M15：绑定/核权请求冻结 connection_revision=2，配置须为同一真实版本
    conn["connection_revision"] = 2
    mm["connections"] = [conn]
    _write_raw(isolated_config, {"model_management": mm})
    fake = _FakeAgentDao()
    return ModelConfigurationService(agent_dao=fake), fake


class TestR04DataConsentOwnerStateMachine:
    @pytest.mark.asyncio
    async def test_save_create_pending(self, r4_service):
        svc, fake = r4_service
        binding = _r4_binding(state="pending")
        result = await svc.save_data_consent(_r4_save_command(binding))
        assert result.state is DataConsentState.PENDING
        assert len(fake.save_calls) == 1

    @pytest.mark.asyncio
    async def test_save_create_approved(self, r4_service):
        svc, fake = r4_service
        result = await svc.save_data_consent(_r4_save_command(_r4_binding(state="approved")))
        assert result.state is DataConsentState.APPROVED

    @pytest.mark.asyncio
    async def test_save_create_revoked_denied(self, r4_service):
        svc, _ = r4_service
        binding = _r4_binding(state="revoked")
        with pytest.raises(AgentServiceError) as exc:
            await svc.save_data_consent(_r4_save_command(binding))
        assert exc.value.code == AgentErrorCode.POLICY_DENIED

    @pytest.mark.asyncio
    async def test_save_update_pending_to_approved(self, r4_service):
        svc, fake = r4_service
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding(state="pending")
        result = await svc.save_data_consent(_r4_save_command(_r4_binding(consent_revision=2), expected_revision=1))
        assert result.state is DataConsentState.APPROVED
        assert fake.save_calls[0].command.expected_revision == 1

    @pytest.mark.asyncio
    async def test_save_update_non_pending_denied(self, r4_service):
        svc, fake = r4_service
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding(state="approved")
        with pytest.raises(AgentServiceError) as exc:
            await svc.save_data_consent(_r4_save_command(_r4_binding(consent_revision=2), expected_revision=1))
        assert exc.value.code == AgentErrorCode.POLICY_DENIED

    @pytest.mark.asyncio
    async def test_save_update_missing_decision_invalid(self, r4_service):
        svc, _ = r4_service
        with pytest.raises(AgentServiceError) as exc:
            await svc.save_data_consent(_r4_save_command(_r4_binding(consent_revision=2), expected_revision=1))
        assert exc.value.code == AgentErrorCode.INPUT_INVALID

    @pytest.mark.asyncio
    async def test_save_replay_after_approved_returns_original_receipt(self, r4_service):
        """M15：批准提交后回执丢失，同命令同输入重传查回原回执，零新增事实。"""
        svc, fake = r4_service
        await svc.save_data_consent(_r4_save_command(_r4_binding(state="pending"), command_id="create-1"))
        approve = _r4_save_command(_r4_binding(consent_revision=2), expected_revision=1, command_id="approve-1")
        first = await svc.save_data_consent(approve)
        assert first.state is DataConsentState.APPROVED
        replayed = await svc.save_data_consent(approve)
        assert replayed == first
        assert len(fake.save_calls) == 2  # 重放不再进入 DAO 写事务

    @pytest.mark.asyncio
    async def test_save_replay_same_key_different_input_conflicts(self, r4_service):
        """M15：同命令键异输入 → INPUT_CONFLICT，零写。"""
        svc, fake = r4_service
        await svc.save_data_consent(_r4_save_command(_r4_binding(state="pending"), command_id="create-1"))
        approve = _r4_save_command(_r4_binding(consent_revision=2), expected_revision=1, command_id="approve-1")
        await svc.save_data_consent(approve)
        changed = _r4_save_command(
            _r4_binding(consent_revision=2, expires_at="2031-01-01T00:00:00.000000Z"),
            expected_revision=1,
            command_id="approve-1",
        )
        with pytest.raises(AgentServiceError) as exc:
            await svc.save_data_consent(changed)
        assert exc.value.code == AgentErrorCode.INPUT_CONFLICT
        assert len(fake.save_calls) == 2

    @pytest.mark.asyncio
    async def test_save_new_command_reapprove_terminal_denied(self, r4_service):
        """M15：不同命令再批已批准终态仍拒绝（重放修复不放宽终态约束）。"""
        svc, fake = r4_service
        await svc.save_data_consent(_r4_save_command(_r4_binding(state="pending"), command_id="create-1"))
        approve = _r4_save_command(_r4_binding(consent_revision=2), expected_revision=1, command_id="approve-1")
        await svc.save_data_consent(approve)
        again = _r4_save_command(_r4_binding(consent_revision=2), expected_revision=1, command_id="approve-2")
        with pytest.raises(AgentServiceError) as exc:
            await svc.save_data_consent(again)
        assert exc.value.code == AgentErrorCode.POLICY_DENIED
        assert len(fake.save_calls) == 2

    @pytest.mark.asyncio
    async def test_read_existing_and_missing(self, r4_service):
        svc, fake = r4_service
        with pytest.raises(AgentServiceError) as exc:
            await svc.read_data_consent(_R4_CONSENT_ID, user_scope=_R4_USER_SCOPE)
        assert exc.value.code == AgentErrorCode.INPUT_INVALID
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding()
        read = await svc.read_data_consent(_R4_CONSENT_ID, user_scope=_R4_USER_SCOPE)
        assert read.state is DataConsentState.APPROVED

    @pytest.mark.asyncio
    async def test_revoke_passthrough(self, r4_service):
        svc, fake = r4_service
        cmd = DataConsentRevokeCommand(command=_r4_command_ref(1, "revoke-cmd-1"), consent_id=_R4_CONSENT_ID)
        receipt = await svc.revoke_data_consent(cmd)
        assert receipt.target_id == _R4_CONSENT_ID
        assert len(fake.revoke_calls) == 1


class TestR04AuthorizeDataAttempt:
    @pytest.mark.asyncio
    async def test_allow_local_path_and_claim_recorded(self, r4_service):
        svc, fake = r4_service
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding()
        receipt = await svc.authorize_data_attempt(_r4_authorization())
        assert receipt.outcome is DataAttemptOutcome.ALLOW
        assert receipt.reason is None
        assert receipt.binding is not None
        assert receipt.consent_revision == 1
        assert len(fake.claims) == 1
        authorization, claim = fake.claims[0]
        assert claim.consent_revision == 1
        assert claim.connection_authorization_ref.verified_connection_grant_id is None
        assert claim.connection_authorization_ref.connection_id == _R4_CONN
        assert claim.outcome is DataAttemptOutcome.ALLOW
        assert authorization is not None

    @pytest.mark.asyncio
    async def test_forged_local_target_denied(self, r4_service):
        """M21：自洽伪摘要（非规范拼接向量）→ deny 且零 claim。"""
        svc, fake = r4_service
        forged = "local-model-v1:" + sha256_hex("synthetic-user|conn|gguf_chat")
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = decode_data_consent_binding(
            _r4_payload_with_target(forged), "$"
        )
        receipt = await svc.authorize_data_attempt(_r4_authorization(target_fingerprint=forged))
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "connection_denied"
        assert fake.claims == []

    @pytest.mark.asyncio
    async def test_wrong_connection_revision_in_local_target_denied(self, r4_service):
        """M21：目标按错连接版重算（rev=3，冻结/真实 rev=2）→ deny 且零 claim。"""
        svc, fake = r4_service
        stale = local_target_fingerprint(_R4_USER_SCOPE, _R4_CONN, 3, "gguf_chat")
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = decode_data_consent_binding(
            _r4_payload_with_target(stale), "$"
        )
        receipt = await svc.authorize_data_attempt(_r4_authorization(target_fingerprint=stale))
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "connection_denied"
        assert fake.claims == []

    @pytest.mark.asyncio
    async def test_non_chat_local_kind_denied(self, isolated_config):
        """M21：非聊天本地 kind（gguf_sentiment）不得持有本地资料目标 → deny 零 claim。"""
        cfg_mod.ConfigHandler.ensure_defaults()
        mm = _load_mm()
        conn = _base_connection(_R4_CONN, "", adapter_kind="gguf_sentiment")
        conn["connection_revision"] = 2
        mm["connections"] = [conn]
        _write_raw(isolated_config, {"model_management": mm})
        fake = _FakeAgentDao()
        svc = ModelConfigurationService(agent_dao=fake)
        target = local_target_fingerprint(_R4_USER_SCOPE, _R4_CONN, 2, "gguf_chat")
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = decode_data_consent_binding(
            _r4_payload_with_target(target), "$"
        )
        receipt = await svc.authorize_data_attempt(_r4_authorization(target_fingerprint=target))
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "connection_denied"
        assert fake.claims == []

    @pytest.mark.asyncio
    async def test_cloud_connection_local_exemption_not_relaxed(self, isolated_config):
        """M21：云端连接声明本地免 grant 不放宽，仍按原策略 deny 且零 claim。"""
        cfg_mod.ConfigHandler.ensure_defaults()
        mm = _load_mm()
        conn = _base_connection(_R4_CONN, "https://api.example.com")
        conn["connection_revision"] = 2
        mm["connections"] = [conn]
        _write_raw(isolated_config, {"model_management": mm})
        fake = _FakeAgentDao()
        svc = ModelConfigurationService(agent_dao=fake)
        target = "https://api.example.com:443"
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = decode_data_consent_binding(
            _r4_payload_with_target(target), "$"
        )
        receipt = await svc.authorize_data_attempt(_r4_authorization(target_fingerprint=target))
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "connection_denied"
        assert fake.claims == []

    @pytest.mark.asyncio
    async def test_revision_switch_midflight_is_transient_unknown(self, r4_service, isolated_config):
        """M15：同 ID 连接版本切换 → unknown 瞬态（可重试），不误报策略 deny。"""
        svc, fake = r4_service
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding()
        raw = _read_raw(isolated_config)
        raw["model_management"]["connections"][0]["connection_revision"] = 3
        _write_raw(isolated_config, raw)

        receipt = await svc.authorize_data_attempt(_r4_authorization())
        assert receipt.outcome is DataAttemptOutcome.UNKNOWN
        assert receipt.reason == "connection_revision_transient"
        assert receipt.binding is not None
        assert fake.claims == []

    @pytest.mark.asyncio
    async def test_consent_not_found_deny(self, r4_service):
        svc, _ = r4_service
        receipt = await svc.authorize_data_attempt(_r4_authorization())
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "consent_not_found"
        assert receipt.binding is None

    @pytest.mark.asyncio
    async def test_unreadable_binding_unknown(self, r4_service):
        svc, fake = r4_service

        async def boom(user_scope: str, consent_id: str) -> DataConsentBinding | None:
            raise AgentServiceError(AgentErrorCode.OPERATION_UNKNOWN, "payload cannot be reliably decoded", "x")

        fake.read_data_consent_decision = boom  # 注入不可靠重读路径
        receipt = await svc.authorize_data_attempt(_r4_authorization())
        assert receipt.outcome is DataAttemptOutcome.UNKNOWN
        assert receipt.reason == "consent_unreadable"

    @pytest.mark.asyncio
    async def test_egress_without_grant_denies(self, isolated_config):
        """云端路径（requires_egress_grant=True）无 grant → deny connection_denied。"""
        cfg_mod.ConfigHandler.ensure_defaults()
        mm = _load_mm()
        conn = _base_connection(_R4_CONN, "https://api.example.com")
        conn["connection_revision"] = 2  # M15：与冻结核权请求同版本
        mm["connections"] = [conn]
        _write_raw(isolated_config, {"model_management": mm})
        fake = _FakeAgentDao()
        svc = ModelConfigurationService(agent_dao=fake)
        payload = _r4_binding_payload()
        payload["requires_egress_grant"] = True
        payload["target_fingerprint"] = "https://api.example.com:443"
        payload["connection_authorization_ref"]["target_fingerprint"] = "https://api.example.com:443"
        # 直接经 fake DAO 注入绑定（绕过 owner 状态机，聚焦核权判定）
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = decode_data_consent_binding(payload, "$")
        request = dc_replace(_r4_authorization(), target_fingerprint="https://api.example.com:443")
        receipt = await svc.authorize_data_attempt(request)
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "connection_denied"

    @pytest.mark.asyncio
    async def test_stale_scope_version_denies_egress_data_attempt(self, isolated_config):
        """D06-02：外发资料核权走同一校验——磁盘升版后旧快照请求 deny（零 claim）。

        历史 grant 保持未撤销，唯一拦截点是磁盘现行 scope_version 比对。
        """
        cfg_mod.ConfigHandler.ensure_defaults()
        mm = _load_mm()
        conn = _base_connection(_R4_CONN, "https://api.example.com")
        conn["connection_revision"] = 2
        mm["connections"] = [conn]
        _write_raw(isolated_config, {"model_management": mm})
        fake = _FakeAgentDao()
        svc = ModelConfigurationService(agent_dao=fake)
        target = "https://api.example.com:443"
        outcome = await svc.grant_egress(
            connection_id=_R4_CONN,
            target_fingerprint=target,
            purpose="agent_research",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-d0602-3",
        )
        assert outcome.status == "committed"
        assert _load_mm()["security_state"]["grants"][0]["revoked_at"] is None
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = decode_data_consent_binding(
            _r4_payload_with_target(target, requires_egress_grant=True), "$"
        )

        # 范围世代轮转：磁盘 scope_version 升到 2，旧世代 grant 保留未撤销
        raw = _read_raw(isolated_config)
        raw["model_management"]["security_state"]["scope_version"] = 2
        _write_raw(isolated_config, raw)
        cfg_mod.ConfigHandler._clear_cache()

        receipt = await svc.authorize_data_attempt(dc_replace(_r4_authorization(), target_fingerprint=target))
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "connection_denied"
        assert fake.claims == []

    @pytest.mark.asyncio
    async def test_binding_state_revoked_denies(self, r4_service):
        svc, fake = r4_service
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding(state="revoked")
        receipt = await svc.authorize_data_attempt(_r4_authorization())
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "state_not_approved"

    @pytest.mark.asyncio
    async def test_digest_mismatch_raises(self, r4_service):
        svc, fake = r4_service
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding()
        with pytest.raises(AgentServiceError) as exc:
            await svc.authorize_data_attempt(_r4_authorization(source_scope_digest="0" * 64))
        assert exc.value.code == AgentErrorCode.INPUT_INVALID

    @pytest.mark.asyncio
    async def test_claim_single_winner_deny(self, r4_service):
        svc, fake = r4_service
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding()
        fake.claim_error = AgentServiceError(AgentErrorCode.POLICY_DENIED, "state_not_approved", "x")
        receipt = await svc.authorize_data_attempt(_r4_authorization())
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "state_not_approved"

    @pytest.mark.asyncio
    async def test_claim_operation_missing_propagates(self, r4_service):
        svc, fake = r4_service
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding()
        fake.claim_error = AgentServiceError(AgentErrorCode.INPUT_INVALID, "operation does not exist", "x")
        with pytest.raises(AgentServiceError) as exc:
            await svc.authorize_data_attempt(_r4_authorization())
        assert exc.value.code == AgentErrorCode.INPUT_INVALID

    @pytest.mark.asyncio
    async def test_expired_binding_denies(self, r4_service):
        svc, fake = r4_service
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding(
            valid_from="2025-01-01T00:00:00.000000Z", expires_at="2026-01-01T00:00:00.000000Z"
        )
        receipt = await svc.authorize_data_attempt(_r4_authorization())
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "expired"

    @pytest.mark.asyncio
    async def test_null_expiry_denies(self, r4_service):
        """§9.8 L1539：expires_at=null=期限未核定（非永久）→ deny，不自动放行。"""
        svc, fake = r4_service
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = _r4_binding(expires_at=None)
        receipt = await svc.authorize_data_attempt(_r4_authorization())
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "expiry_unverified"

    @pytest.mark.asyncio
    async def test_security_revision_stale_permit_denies(self, r4_service):
        """请求声明 security_revision=1 与新鲜核权（permit=0）分叉 → deny。

        绑定同为 security_revision=1（decode 校验下与绑定一致判定可通过），
        若无新鲜 permit 交叉核，本用例将误放行——交叉核为唯一拦截点。
        """
        svc, fake = r4_service
        # 绑定 security_revision=1：与请求声明一致，使新鲜 permit 交叉核成为唯一拦截点
        payload = _r4_binding_payload()
        payload["security_revision"] = 1
        fake.bindings[(_R4_USER_SCOPE, _R4_CONSENT_ID)] = decode_data_consent_binding(payload, "$")
        request = _r4_authorization(security_revision=1)
        receipt = await svc.authorize_data_attempt(request)
        assert receipt.outcome is DataAttemptOutcome.DENY
        assert receipt.reason == "security_revision_mismatch"


class TestCommittedSaveInvalidatesStrictClientPool:
    """D06-06：配置提交成功后必须失效 strict 出站 client 池。

    已撤销 / 已轮换凭据的 ``AsyncOpenAI`` client 持有明文 ``api_key`` 与长连接，
    若仅靠 LRU 挤出则旧密钥在进程内存中滞留；三处提交路径（保存草稿、撤销授权、
    撤销凭据）都必须触发池失效，且失效失败不得改写已提交结果。
    """

    _POOL_INVALIDATOR = "services.ai_service.litellm_client.invalidate_strict_client_pool"

    @pytest.mark.asyncio
    async def test_committed_save_draft_invalidates_pool(self, service):
        mm = _load_mm()
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]

        with mock.patch(self._POOL_INVALIDATOR) as invalidate:
            outcome = await service.save_draft(mm, mm["config_revision"], "op-d06-pool-save")

        assert outcome.status == "committed"
        invalidate.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_not_committed_save_draft_keeps_pool(self, service):
        """未提交（schema 拒绝）时旧配置仍是磁盘现值：池内 client 仍对应有效凭据。"""
        mm = _load_mm()
        mm["schema_version"] = 0

        with mock.patch(self._POOL_INVALIDATOR) as invalidate:
            outcome = await service.save_draft(mm, mm["config_revision"], "op-d06-pool-bad")

        assert outcome.status == "not_committed"
        invalidate.assert_not_called()

    @pytest.mark.asyncio
    async def test_committed_revoke_egress_invalidates_pool(self, service):
        mm = _load_mm()
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
        await service.save_draft(mm, mm["config_revision"], "op-d06-egress-0")
        await service.grant_egress(
            connection_id=CONN_A,
            target_fingerprint="https://api.deepseek.com:443",
            purpose="stock_analysis",
            scope_version=1,
            expected_revision=_load_mm()["config_revision"],
            operation_id="op-d06-egress-1",
        )
        grant_id = _load_mm()["security_state"]["grants"][0]["grant_id"]

        with mock.patch(self._POOL_INVALIDATOR) as invalidate:
            outcome = await service.revoke_egress(
                grant_id=grant_id,
                expected_revision=_load_mm()["config_revision"],
                operation_id="op-d06-egress-2",
            )

        assert outcome.status == "committed"
        invalidate.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_committed_revoke_credential_invalidates_pool(self, service):
        with mock.patch(self._POOL_INVALIDATOR) as invalidate:
            outcome = await service.revoke_credential(
                credential_version="cred-d06",
                expected_revision=_load_mm()["config_revision"],
                operation_id="op-d06-cred",
            )

        assert outcome.status == "committed"
        invalidate.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_pool_invalidation_failure_does_not_block_commit(self, service, isolated_config):
        """失效属收尾动作：异常只降级告警，已提交结果与落盘内容不变。"""
        mm = _load_mm()
        mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]

        with mock.patch(self._POOL_INVALIDATOR, side_effect=RuntimeError("pool boom")):
            outcome = await service.save_draft(mm, mm["config_revision"], "op-d06-pool-err")

        assert outcome.status == "committed"
        assert _read_raw(isolated_config)["model_management"]["connections"][0]["connection_id"] == CONN_A

    @pytest.mark.asyncio
    async def test_committed_save_draft_closes_idle_pooled_client(self, service):
        """真实池（非桩）：提交后空闲 client 被关闭且池键移除，在途 client 不被打断。"""
        from services.ai_service import litellm_client as lc

        lc.reset_strict_client_pool()
        pool = lc._get_strict_client_pool()
        closed: list[str] = []
        idle = mock.MagicMock()
        busy = mock.MagicMock()

        def _closer(label: str):
            async def _close() -> None:
                closed.append(label)

            return _close

        idle.close = _closer("idle")
        busy.close = _closer("busy")
        try:
            pool.acquire(("idle",), lambda: idle)
            pool.release(("idle",))
            pool.acquire(("busy",), lambda: busy)

            mm = _load_mm()
            mm["connections"] = [_base_connection(CONN_A, "https://api.deepseek.com")]
            outcome = await service.save_draft(mm, mm["config_revision"], "op-d06-pool-real")

            assert outcome.status == "committed"
            await asyncio.gather(*tuple(pool._close_tasks))
            assert ("idle",) not in pool._clients
            assert ("busy",) in pool._clients  # 在途：标记过期，release 后关闭
            assert closed == ["idle"]

            pool.release(("busy",))
            await asyncio.gather(*tuple(pool._close_tasks))
            assert ("busy",) not in pool._clients
            assert closed == ["idle", "busy"]
        finally:
            await lc.aclose_strict_client_pool()
            lc.reset_strict_client_pool()
