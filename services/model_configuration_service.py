"""统一模型管理配置应用服务（S1，reviews/模型统一.md §4.3 / §5 / §12.1）。

职责边界（§6.1）：
- 配置保存 / 回执恢复 / 迁移预览 / 外发授权命令 / authorize_attempt / 单次测试上下文；
- 安全命令只经 ConfigHandler 本域接口（compare_and_save_model_management /
  read_model_management_fresh），不新建授权文件或进程内授权单例；
- 同步 IO（文件锁 / keyring）经 ThreadPoolManager 提交（R16）；CancelledError 始终
  传播（R2）；本服务采用 DI，不注册单例（§6.1）。
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hashlib
import json
import re
import socket
import uuid
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Final

import sqlalchemy as sa

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    AgentValidationError,
    CommandReceipt,
    ConnectionAuthorizationRef,
    DataAttemptAuthorization,
    DataAttemptOutcome,
    DataAttemptReceipt,
    DataConsentBinding,
    DataConsentClaim,
    DataConsentCommand,
    DataConsentRevokeCommand,
    DataConsentState,
    derive_data_consent_command_identity,
    derive_data_consent_revoke_identity,
    evaluate_data_attempt,
    local_target_fingerprint,
    validate_data_attempt_authorization,
)
from core.model_management_types import (
    AttemptPermit,
    ConfigurationSaveOutcome,
    CredentialReleaseOutcome,
    MigrationTransitionError,
    ModelConfigurationConflictError,
    ModelManagementSnapshot,
    SyntheticTestConsent,
    SyntheticTestContext,
)
from data.persistence.models import AppState
from utils import config_handler as cfg
from utils.config_models import ModelManagementSaveResult
from utils.loop_local import get_loop_local
from utils.thread_pool import TaskType, ThreadPoolManager
from utils.time_utils import get_now

# §10.2：外发用途注册面新增 agent_research（旧 grant 不自动获得新用途，
# 仅允许以该用途显式创建新 grant）；与 EGRESS_PURPOSES 对齐。
_PURPOSES = ("news_annotation", "stock_analysis", "news_risk", "agent_research", "synthetic_test")

# legacy 封口月份格式（S6 D4）：与 LegacySealConfig.month 正则一致，服务侧先行校验给出精确错误
_MONTH_SEAL_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

# F13 激活编排：legacy 用量 app_state 键前缀（月键格式 f"{prefix}:{YYYYMM}"，与
# services/ai_service/usage_tracker.py 的 month_key 系列函数一致；刻意不 import
# 该模块避免 services 内部依赖重链，键名漂移由既有单测守护）。
_LEGACY_COST_KEY_PREFIX: Final[str] = "ai_cost"
_LEGACY_UNPRICED_CALLS_KEY_PREFIX: Final[str] = "ai_unpriced_calls"
_LEGACY_UNPRICED_TOKENS_KEY_PREFIX: Final[str] = "ai_unpriced_tokens"


def _keyring_item_from_ref(credential_ref: str | None) -> str | None:
    """``keyring:<item>`` → item；其它形态（None / env:）无物理 keyring 项。"""
    if not credential_ref or not credential_ref.startswith("keyring:"):
        return None
    item = credential_ref[len("keyring:") :]
    return item or None


def _credential_still_referenced(connections: Any, credential_ref: str | None, credential_version: str | None) -> bool:
    """是否有连接仍引用该凭据版本 / 引用（共享凭据不撤销、不删除）。"""
    for connection in connections or ():
        if not isinstance(connection, Mapping):
            continue
        if credential_version is not None and connection.get("credential_version") == credential_version:
            return True
        if credential_ref is not None and connection.get("credential_ref") == credential_ref:
            return True
    return False


def _credential_version_revoked(model_management: Mapping[str, Any], credential_version: str) -> bool:
    """新鲜读取的 security_state 是否已含该撤销版本（回执恢复确认用）。"""
    security = model_management.get("security_state") or {}
    return any(
        isinstance(record, Mapping) and record.get("credential_version") == credential_version
        for record in security.get("revoked_credential_versions") or ()
    )


class _FrozenMapping(dict):
    """嵌套层只读 dict（F38 运行快照契约）：任何变更入口一律 TypeError。

    刻意选 dict 子类而非 MappingProxyType：嵌套冻结容器会随消费方 ``dict()``
    浅拷贝进入 CAS 保存 payload，而 storage 层对 payload 做 ``copy.deepcopy``
    与 ``json.dumps``（回执指纹）——mappingproxy 两者均不支持（deepcopy 抛
    cannot pickle、json 抛 TypeError）；dict 子类对 deepcopy / json / Pydantic
    校验原生兼容，仅封禁变更面，磁盘 JSON 内容与指纹语义不变。
    """

    def __setitem__(self, key: Any, value: Any) -> None:
        raise TypeError("frozen snapshot mapping is read-only")

    def __delitem__(self, key: Any) -> None:
        raise TypeError("frozen snapshot mapping is read-only")

    def clear(self) -> None:
        raise TypeError("frozen snapshot mapping is read-only")

    def pop(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("frozen snapshot mapping is read-only")

    def popitem(self) -> tuple[Any, Any]:
        raise TypeError("frozen snapshot mapping is read-only")

    def setdefault(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("frozen snapshot mapping is read-only")

    def update(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError("frozen snapshot mapping is read-only")

    def __ior__(self, other: Any) -> _FrozenMapping:
        raise TypeError("frozen snapshot mapping is read-only")

    def __copy__(self) -> _FrozenMapping:
        return _FrozenMapping(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> _FrozenMapping:
        return _FrozenMapping(copy.deepcopy(dict(self), memo))


def _freeze_value(value: Any) -> Any:
    """递归冻结快照叶子（F38）：dict → :class:`_FrozenMapping`，list → 冻结项 tuple。

    标量与其余类型原样透传；tuple 容器本身已不可变，仅逐项冻结。
    """
    if isinstance(value, dict):
        return _FrozenMapping((key, _freeze_value(item)) for key, item in value.items())
    if isinstance(value, list):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_value(item) for item in value)
    return value


def _freeze_view(mapping: Mapping[str, Any]) -> Mapping[str, Any]:
    """顶层只读视图 + 嵌套叶子递归冻结（F38）。

    顶层保持既有 MappingProxyType 契约（只读语义与现有测试锚不变）；
    嵌套 dict / list 递归冻结，使 candidates、adapter_options、capabilities、
    legacy_seals 等嵌套叶子同获「发布后不可变」的运行快照契约。
    """
    return MappingProxyType({key: _freeze_value(item) for key, item in mapping.items()})


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def _parse_utc_lease(lease_expires_at: Any) -> dt.datetime:
    """解析屏障租约到期时刻（ISO 文本 → datetime，R03-D1 fence 锚）。

    naive 值按 UTC 解释（与屏障写入侧 ``now(UTC).isoformat()`` 同源）；缺失 /
    非法文本抛 :class:`MigrationTransitionError`（fail-closed：fence 锚坏数据
    不得伪装为「租约有效」放行封口，R21）。
    """
    if not isinstance(lease_expires_at, str) or not lease_expires_at:
        raise MigrationTransitionError(f"屏障租约缺失或非法，禁止封口: {lease_expires_at!r}")
    try:
        expires = dt.datetime.fromisoformat(lease_expires_at)
    except ValueError as exc:
        raise MigrationTransitionError(f"屏障租约格式非法，禁止封口: {lease_expires_at!r}") from exc
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=dt.UTC)
    return expires


def _lease_expired(lease_expires_at: Any) -> bool:
    """迁移租约过期判定（S6 D4）：``now(UTC) >= lease_expires_at`` 解析值即过期。

    缺失 / 格式非法按已过期处理（保守：坏数据不无限续权，接管方会以合法租约覆写）。
    """
    if not isinstance(lease_expires_at, str) or not lease_expires_at:
        return True
    try:
        expires = _parse_utc_lease(lease_expires_at)
    except MigrationTransitionError:
        return True
    return dt.datetime.now(dt.UTC) >= expires


def _payload_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _outcome_from_cas(result: ModelManagementSaveResult, expected_revision: int) -> ConfigurationSaveOutcome:
    """ConfigHandler 层状态转译服务层三态（R1：utils 不导入 services，转译在本层）。"""
    if result.status == "committed":
        return ConfigurationSaveOutcome(
            status="committed",
            current_revision=result.current_revision,
            committed_revision=result.committed_revision,
            last_config_commit=result.last_config_commit,
        )
    if result.status == "revision_conflict":
        raise ModelConfigurationConflictError(
            expected_revision=expected_revision, current_revision=result.current_revision
        )
    if result.status == "commit_unknown":
        # F11：替换成功后故障且读回无法证明——不臆断未提交，交调用方 resolve_save_outcome 恢复
        return ConfigurationSaveOutcome(status="commit_unknown", current_revision=result.current_revision)
    # not_committed / lock_timeout：替换前确定失败，旧配置仍有效
    return ConfigurationSaveOutcome(status="not_committed", current_revision=result.current_revision)


def _fresh_seal_baseline_is_zero(record: Mapping[str, Any]) -> bool:
    """封口基线是否为零（F13 激活双保险）：全零才允许继续 activate。

    ``cost_cny`` 为 DAO 侧「分 → 元」Decimal 字符串（``seal_legacy_month`` 产出）；
    解析失败按非零处理（fail-closed，R21 不把未知伪装为零）；unpriced 计数须为
    int 且非 bool（bool 是 int 子类，显式排除）且等于 0。
    """
    try:
        cost_zero = Decimal(str(record.get("cost_cny"))) == 0
    except (ArithmeticError, ValueError):
        # Decimal(str(None)) 等非法形态 → InvalidOperation（ArithmeticError 子类）
        return False
    calls = record.get("unpriced_calls")
    tokens = record.get("unpriced_tokens")
    return (
        cost_zero
        and isinstance(calls, int)
        and not isinstance(calls, bool)
        and calls == 0
        and isinstance(tokens, int)
        and not isinstance(tokens, bool)
        and tokens == 0
    )


class ConnectionRevisionChangedError(Exception):
    """冻结连接版本与新鲜快照不一致（M15）：同 ID 版本切换瞬间的瞬态拒绝。

    操作在受理时冻结 ``connection_id + connection_revision``；新鲜读取若发现
    同一连接 ID 已是另一版本，说明该连接正被替换，冻结对象本次不可用。这是
    竞态而非策略事实：调用方不得映射为策略拒绝（DENY），零出站后可由上层
    重试取得稳定快照。显式继承 ``Exception`` 而非 ``PermissionError``——避免
    既有 ``except PermissionError`` 分支将其误归为非瞬态策略拒绝。
    """

    def __init__(self, connection_id: str, frozen_revision: int, actual_revision: Any) -> None:
        super().__init__(
            f"连接版本已切换（瞬态）：connection={connection_id}, "
            f"frozen_revision={frozen_revision}, actual_revision={actual_revision}"
        )
        self.connection_id = connection_id
        self.frozen_revision = frozen_revision
        self.actual_revision = actual_revision


class ModelConfigurationService:
    """统一模型配置 / 凭据 / 授权应用服务（非单例，DI 组装）。"""

    def __init__(
        self,
        *,
        legacy_seal_dao: Any | None = None,
        legacy_usage_reader: Callable[[dt.date], Awaitable[tuple[int, int, int]]] | None = None,
        agent_dao: Any | None = None,
    ) -> None:
        # 同 operation_id 的安全重试复用同一凭据版本（MM-12）：进程内租约映射，
        # 不持久化；服务实例销毁即释放（keyring 项由保守清理策略保留）。
        self._credential_leases: dict[str, tuple[str, str]] = {}
        # D6-03：临时（单次测试）凭据版本登记 + 在途写入任务。版本号在写入前登记，
        # 使调用方取消后仍可定位并幂等删除 keyring 项；写入任务由 shield 保活，
        # 清理方等待其完成后再删除，覆盖「取消后迟到写入」的孤儿密钥竞态。
        self._temporary_credential_versions: dict[str, str] = {}
        self._pending_credential_writes: dict[str, asyncio.Task[None]] = {}
        # F15：单次测试许可注册表（一次性消费事实源）：create 时登记、consume 时
        # 出示即移除；实例级（服务非单例）且纯内存。业务授权通道 authorize_attempt
        # 不读取本注册表——业务调用不能借用测试许可（业务 grant 与测试 consent 两通道）。
        self._pending_synthetic_consents: dict[str, SyntheticTestConsent] = {}
        # F13 激活编排可选 DI（默认 None → 运行时经 CacheManager 惰性解析；
        # 测试经此注入 mock，避免真实 DB 依赖）：
        # - legacy_seal_dao：``seal_legacy_month`` 载体的 AIUsageDao（鸭子类型）；
        # - legacy_usage_reader：当月 legacy 用量读取器，返回 (cost_cents, unpriced_calls, unpriced_tokens)。
        self._legacy_seal_dao: Any | None = legacy_seal_dao
        self._legacy_usage_reader: Callable[[dt.date], Awaitable[tuple[int, int, int]]] | None = legacy_usage_reader
        # R04 资料许可 owner 可选 DI（C-02-4b）：AgentDao（鸭子类型，agent_dao）；
        # 默认 None → 运行时经 CacheManager 惰性解析（同 _resolve_legacy_seal_dao）。
        self._agent_dao: Any | None = agent_dao

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    async def get_snapshot(self) -> ModelManagementSnapshot:
        """新鲜读取并冻结已提交非敏感配置快照（§5.1：不经 load_config 缓存命中路径）。

        F38：冻结为递归语义——嵌套 dict / list（candidates、adapter_options、
        capabilities、legacy_seals 等）同获只读契约，嵌套写入一律失败；
        顶层仍为 MappingProxyType（契约不变）。
        """

        def _read() -> ModelManagementSnapshot:
            fresh = cfg.ConfigHandler.read_model_management_fresh()
            mm = fresh["model_management"]
            transition = mm.get("migration_transition")
            return ModelManagementSnapshot(
                snapshot_id=str(uuid.uuid4()),
                config_revision=mm["config_revision"],
                migration_state=mm["migration_state"],
                connections=tuple(_freeze_view(c) for c in mm["connections"]),
                scenario_routes=tuple(_freeze_view(r) for r in mm["scenario_routes"]),
                usage_policy=_freeze_view(mm["usage_policy"]),
                security_revision=mm["security_state"]["security_revision"],
                # F01：授权范围版本独立于 security_revision（磁盘缺键 → schema 默认 1，
                # 与旧配置及 UI grant 创建默认同域）
                security_scope_version=int(mm["security_state"].get("scope_version", 1)),
                security_grants=tuple(_freeze_view(g) for g in mm["security_state"]["grants"]),
                migration_transition=_freeze_view(transition) if transition is not None else None,
                created_at=_utc_now_iso(),
            )

        return await ThreadPoolManager().run_async(TaskType.IO, _read)

    # ------------------------------------------------------------------
    # 保存（§5.1）
    # ------------------------------------------------------------------

    async def save_draft(
        self,
        payload: dict[str, Any],
        expected_revision: int,
        operation_id: str,
    ) -> ConfigurationSaveOutcome:
        """保存草稿：CAS 提交；安全子域与迁移子域均以磁盘现值为准（§5.3 草稿
        不能改安全状态；F07 迁移子域由 begin / seal / activate 专用命令独占）。"""

        def _save() -> ModelManagementSaveResult:
            return cfg.ConfigHandler.compare_and_save_model_management(
                expected_revision, payload, operation_id, update_security_state=False
            )

        return _outcome_from_cas(await ThreadPoolManager().run_async(TaskType.IO, _save), expected_revision)

    async def resolve_save_outcome(self, operation_id: str) -> ConfigurationSaveOutcome:
        """按相同锁顺序重读磁盘凭回执确认提交结果（§5.1 / MM-12）。

        回执 operation_id 匹配即确认 committed 并刷新缓存，不再次写配置；
        不能证明提交结果或回执已被后续写入替换则保持 commit_unknown。
        """

        def _resolve() -> ConfigurationSaveOutcome:
            fresh = cfg.ConfigHandler.read_model_management_fresh()
            mm = fresh["model_management"]
            receipt = mm.get("last_config_commit")
            if isinstance(receipt, dict) and receipt.get("operation_id") == operation_id:
                return ConfigurationSaveOutcome(
                    status="committed",
                    current_revision=mm["config_revision"],
                    committed_revision=receipt.get("committed_revision"),
                    last_config_commit=receipt,
                )
            return ConfigurationSaveOutcome(status="commit_unknown", current_revision=mm["config_revision"])

        return await ThreadPoolManager().run_async(TaskType.IO, _resolve)

    # ------------------------------------------------------------------
    # 安全命令（§4.3：security_revision 单调；安全命令也递增 config_revision）
    # ------------------------------------------------------------------

    async def grant_egress(
        self,
        connection_id: str,
        target_fingerprint: str,
        purpose: str,
        scope_version: int,
        expected_revision: int,
        operation_id: str,
    ) -> ConfigurationSaveOutcome:
        """目标级外发授权 grant（MM-01）：仅追加安全子域，普通草稿路径不可及。"""
        if purpose not in _PURPOSES:
            raise ValueError(f"非法外发用途: {purpose}")

        def _grant() -> ModelManagementSaveResult:
            fresh = cfg.ConfigHandler.read_model_management_fresh()
            mm = dict(fresh["model_management"])
            security = dict(mm["security_state"])
            grants = list(security["grants"])
            grants.append(
                {
                    "grant_id": str(uuid.uuid4()),
                    "connection_id": connection_id,
                    "target_fingerprint": target_fingerprint,
                    "purpose": purpose,
                    "scope_version": scope_version,
                    "confirmed_at": _utc_now_iso(),
                    "revoked_at": None,
                }
            )
            security["grants"] = grants
            security["security_revision"] = int(security["security_revision"]) + 1
            mm["security_state"] = security
            return cfg.ConfigHandler.compare_and_save_model_management(
                expected_revision, mm, operation_id, update_security_state=True
            )

        return _outcome_from_cas(await ThreadPoolManager().run_async(TaskType.IO, _grant), expected_revision)

    async def revoke_egress(
        self,
        grant_id: str,
        expected_revision: int,
        operation_id: str,
    ) -> ConfigurationSaveOutcome:
        """撤销 grant（MM-02）：旧版本不允许取消撤销；撤销立即阻止新许可。"""

        def _revoke() -> ModelManagementSaveResult:
            fresh = cfg.ConfigHandler.read_model_management_fresh()
            mm = dict(fresh["model_management"])
            security = dict(mm["security_state"])
            grants = [dict(g) for g in security["grants"]]
            target = next((g for g in grants if g["grant_id"] == grant_id), None)
            if target is None:
                raise ValueError(f"grant 不存在: {grant_id}")
            target["revoked_at"] = _utc_now_iso()
            security["grants"] = grants
            security["security_revision"] = int(security["security_revision"]) + 1
            mm["security_state"] = security
            return cfg.ConfigHandler.compare_and_save_model_management(
                expected_revision, mm, operation_id, update_security_state=True
            )

        return _outcome_from_cas(await ThreadPoolManager().run_async(TaskType.IO, _revoke), expected_revision)

    async def revoke_credential(
        self,
        credential_version: str,
        expected_revision: int,
        operation_id: str,
    ) -> ConfigurationSaveOutcome:
        """凭据版本撤销（§5.2）：追加 revoked_credential_versions，不允许取消撤销。"""

        def _revoke() -> ModelManagementSaveResult:
            fresh = cfg.ConfigHandler.read_model_management_fresh()
            mm = dict(fresh["model_management"])
            security = dict(mm["security_state"])
            revoked = list(security["revoked_credential_versions"])
            if any(r["credential_version"] == credential_version for r in revoked):
                raise ValueError(f"凭据版本已撤销: {credential_version}")
            revoked.append({"credential_version": credential_version, "revoked_at": _utc_now_iso()})
            security["revoked_credential_versions"] = revoked
            security["security_revision"] = int(security["security_revision"]) + 1
            mm["security_state"] = security
            return cfg.ConfigHandler.compare_and_save_model_management(
                expected_revision, mm, operation_id, update_security_state=True
            )

        return _outcome_from_cas(await ThreadPoolManager().run_async(TaskType.IO, _revoke), expected_revision)

    async def release_credential(
        self,
        credential_ref: str | None,
        credential_version: str | None,
        operation_id: str,
        *,
        max_attempts: int = 3,
    ) -> CredentialReleaseOutcome:
        """连接清除 / 轮换凭据后释放旧凭据（D6-04）。

        调用时机：**配置 CAS 已确认 committed**（旧凭据不再被磁盘配置引用）之后。
        本方法在 IO 线程池内以新鲜磁盘状态完成三件事，保证与配置提交协调：

        1. **共享引用检查**：任一连接仍引用同一 ``credential_version`` /
           ``credential_ref`` 即不撤销、不删 keyring（多连接共享凭据不误删）；
        2. **版本撤销**：追加 ``revoked_credential_versions`` 并递增
           ``security_revision``（阻断持有冻结快照的在途任务在
           ``authorize_attempt`` 取得新许可）；CAS revision 冲突时重读并重试
           （有界），无法确认（``commit_unknown``）时不删除 keyring 并回报未确认；
        3. **keyring 物理删除**：仅在撤销确认 / 已撤销且删除前复查仍无引用时执行，
           删除本身也在 IO 线程池内（R16）；失败仅降级记录（撤销已生效）。

        ``credential_version`` 为 ``None``（旧式无版本 keyring 引用）时跳过撤销，
        仍按无共享引用删除 keyring 项。
        """

        if credential_ref is None and credential_version is None:
            return CredentialReleaseOutcome(status="no_credential")
        item = _keyring_item_from_ref(credential_ref)

        def _release() -> CredentialReleaseOutcome:
            for _ in range(max(1, max_attempts)):
                mm = dict(cfg.ConfigHandler.read_model_management_fresh()["model_management"])
                if _credential_still_referenced(mm.get("connections"), credential_ref, credential_version):
                    return CredentialReleaseOutcome(status="shared")

                if credential_version is not None and not _credential_version_revoked(mm, credential_version):
                    security = dict(mm["security_state"])
                    revoked = list(security["revoked_credential_versions"])
                    revoked.append({"credential_version": credential_version, "revoked_at": _utc_now_iso()})
                    security["revoked_credential_versions"] = revoked
                    security["security_revision"] = int(security["security_revision"]) + 1
                    mm["security_state"] = security
                    result = cfg.ConfigHandler.compare_and_save_model_management(
                        int(mm["config_revision"]),
                        mm,
                        f"{operation_id}:release-credential",
                        update_security_state=True,
                    )
                    if result.status == "revision_conflict":
                        # 并发保存推进了修订：重读最新引用与修订后重试
                        continue
                    if result.status == "commit_unknown":
                        confirmed = cfg.ConfigHandler.read_model_management_fresh()["model_management"]
                        if not _credential_version_revoked(confirmed, credential_version):
                            return CredentialReleaseOutcome(status="commit_unknown")
                    elif result.status != "committed":
                        return CredentialReleaseOutcome(status="not_committed")

                # 删除前复查：并发保存可能在撤销后新增对该凭据的引用（共享即保留）
                latest = cfg.ConfigHandler.read_model_management_fresh()["model_management"]
                if _credential_still_referenced(latest.get("connections"), credential_ref, credential_version):
                    return CredentialReleaseOutcome(status="shared")
                if item is None:
                    return CredentialReleaseOutcome(status="released")
                try:
                    cfg.keyring.delete_password(cfg.KEYRING_SERVICE_NAME, item)
                except Exception as del_err:  # 缺项 / keyring 不可用：撤销已生效，不阻断
                    cfg.logger.debug(
                        "Credential keyring item %s not deleted: %s",
                        item,
                        cfg.DataSanitizer.sanitize_error(del_err),
                    )
                    return CredentialReleaseOutcome(status="released", keyring_deleted=False)
                return CredentialReleaseOutcome(status="released", keyring_deleted=True)
            return CredentialReleaseOutcome(status="conflict")

        return await ThreadPoolManager().run_async(TaskType.IO, _release)

    # ------------------------------------------------------------------
    # 迁移切换（S6 D4，§12.2：begin / seal / activate 全经 compare_and_save CAS）
    # ------------------------------------------------------------------

    async def begin_migration(
        self,
        expected_revision: int,
        operation_id: str,
        owner_session_id: str,
        lease_seconds: int = 300,
    ) -> ConfigurationSaveOutcome:
        """开启 / 续租迁移屏障（§12.2）：pending → draining。

        - 无 transition → draining（transition_id 新建、epoch=1、租约 now+lease_seconds）；
        - 同 owner 租约未过期 → 续租（epoch+1、新租期）；
        - 异 owner 租约未过期 → :class:`MigrationTransitionError`（不抢占）；
        - 租约过期 → 接管（沿用原 transition_id，epoch 单调递增，R22）；
        - 已 sealed → 幂等：屏障数据不变，经 CAS 重写回执（sealed 不可回退）。
        """

        def _begin() -> ModelManagementSaveResult:
            fresh = cfg.ConfigHandler.read_model_management_fresh()
            mm = dict(fresh["model_management"])
            lease_expires_at = (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=lease_seconds)).isoformat()
            raw = mm.get("migration_transition")
            if raw is not None:
                transition = dict(raw)
                if transition.get("phase") == "sealed":
                    # sealed 不可回退：幂等重写屏障数据不变（epoch / transition_id 保持）
                    mm["migration_transition"] = transition
                    return cfg.ConfigHandler.compare_and_save_model_management(
                        expected_revision, mm, operation_id, update_security_state=False, update_migration_state=True
                    )
                if (
                    not _lease_expired(transition.get("lease_expires_at"))
                    and transition.get("owner_session_id") != owner_session_id
                ):
                    raise MigrationTransitionError(
                        f"迁移屏障租约未过期且 owner 不同，拒绝接管: owner={transition.get('owner_session_id')}"
                    )
                # 同 owner 续租 / 租约过期接管：epoch 单调递增，transition_id 保持稳定恢复锚
                transition["transition_epoch"] = int(transition["transition_epoch"]) + 1
                transition["owner_session_id"] = owner_session_id
                transition["lease_expires_at"] = lease_expires_at
                mm["migration_transition"] = transition
            else:
                mm["migration_transition"] = {
                    "transition_id": str(uuid.uuid4()),
                    "owner_session_id": owner_session_id,
                    "transition_epoch": 1,
                    "phase": "draining",
                    "lease_expires_at": lease_expires_at,
                    "source_fingerprint": _payload_fingerprint(mm),
                    "legacy_seals": [],
                }
            return cfg.ConfigHandler.compare_and_save_model_management(
                expected_revision, mm, operation_id, update_security_state=False, update_migration_state=True
            )

        return _outcome_from_cas(await ThreadPoolManager().run_async(TaskType.IO, _begin), expected_revision)

    async def seal_legacy(
        self,
        expected_revision: int,
        operation_id: str,
        month_seals: Mapping[str, str],
        owner_session_id: str,
        owner_epoch: int,
    ) -> ConfigurationSaveOutcome:
        """封存 legacy 累计并翻 sealed（§12.2）：phase 必须 draining 或 sealed 幂等。

        仅限屏障 owner（``begin_migration`` 的 ``owner_session_id``）调用：异 owner
        须先经 begin 接管（租约过期）后才能封口，防止其他进程绕过排水收敛直接封存
        （MM-10「两进程旧批次收敛」）。sealed 状态追加跨月封口时 owner 须与屏障
        记录一致（接管后 owner 已变更，以现值为准）。

        R03-D1 owner/lease fencing（与 F23 账本写入口同语义）：
        - ``owner_epoch`` 须与屏障当前 ``transition_epoch`` 一致——旧 epoch（失租
          期间被接管 / 续租推进过）的 in-flight 封口请求一律拒绝，epoch 变化后
          调用方必须重新 begin 并以现值重试；
        - ``phase=draining`` 时屏障租约须未过期（``_lease_expired``）——owner 失租
          （租约过期而尚未被接管）期间不得继续封口，须先 begin 接管 / 续租；
        - ``phase=sealed`` 豁免租约校验：sealed 是终态屏障（begin 幂等分支不再续租），
          追加跨月封口是终态内的幂等合并，owner / epoch 校验仍然生效。

        调用顺序契约：调用方先逐月 ``AIUsageDao.seal_legacy_month`` 取 seal_id，
        再一次性本方法全量封口（缺月不自动补，须显式提供）。month_seals 非空、
        month 形如 YYYY-MM、seal_id 非空；与既有 legacy_seals 合并：同月同 seal_id
        幂等（保留原 sealed_at）、同月异 seal_id 拒绝（:class:`MigrationTransitionError`）、
        新月追加（跨月分别封口）；成功后 phase=sealed。
        """
        if not month_seals:
            raise ValueError("month_seals 不能为空（缺月不自动补，须显式全量封口）")
        for month, seal_id in month_seals.items():
            if not _MONTH_SEAL_PATTERN.match(month):
                raise ValueError(f"month 形如 YYYY-MM: {month!r}")
            if not seal_id:
                raise ValueError(f"seal_id 不能为空: month={month!r}")
        if not isinstance(owner_epoch, int) or isinstance(owner_epoch, bool):
            raise ValueError(f"owner_epoch 须为 int: {owner_epoch!r}")

        def _seal() -> ModelManagementSaveResult:
            fresh = cfg.ConfigHandler.read_model_management_fresh()
            mm = dict(fresh["model_management"])
            raw = mm.get("migration_transition")
            if raw is None:
                raise MigrationTransitionError("未取得迁移屏障（migration_transition 为空），禁止 seal_legacy")
            transition = dict(raw)
            if transition.get("owner_session_id") != owner_session_id:
                raise MigrationTransitionError(
                    f"seal_legacy 仅限屏障 owner 调用: owner={transition.get('owner_session_id')!r}"
                )
            current_epoch = transition.get("transition_epoch")
            if not isinstance(current_epoch, int) or isinstance(current_epoch, bool) or current_epoch != owner_epoch:
                raise MigrationTransitionError(
                    "seal_legacy epoch 与屏障不一致，禁止旧 epoch 封口: "
                    f"transition_epoch={current_epoch!r} != owner_epoch={owner_epoch!r}"
                    "（失租被接管 / 续租后须重新 begin 并以现值重试）"
                )
            if transition.get("phase") != "sealed" and _lease_expired(transition.get("lease_expires_at")):
                raise MigrationTransitionError(
                    "seal_legacy 屏障租约已过期，禁止封口（owner 失租期间不得推进 sealed，"
                    "须先 begin_migration 接管 / 续租）"
                )
            existing: dict[str, dict[str, Any]] = {s["month"]: dict(s) for s in transition.get("legacy_seals", [])}
            for month, seal_id in month_seals.items():
                prior = existing.get(month)
                if prior is not None and prior.get("legacy_seal_id") != seal_id:
                    raise MigrationTransitionError(
                        f"月 {month} 已存在不同 seal_id 封口: {prior.get('legacy_seal_id')!r} != {seal_id!r}"
                    )
                if prior is None:
                    existing[month] = {"month": month, "legacy_seal_id": seal_id, "sealed_at": _utc_now_iso()}
            transition["legacy_seals"] = list(existing.values())
            transition["phase"] = "sealed"
            mm["migration_transition"] = transition
            return cfg.ConfigHandler.compare_and_save_model_management(
                expected_revision, mm, operation_id, update_security_state=False, update_migration_state=True
            )

        return _outcome_from_cas(await ThreadPoolManager().run_async(TaskType.IO, _seal), expected_revision)

    async def activate(
        self,
        expected_revision: int,
        operation_id: str,
    ) -> ConfigurationSaveOutcome:
        """激活新链（§12.2）：phase 必须 sealed → migration_state="active"。

        transition 保留作审计；CAS not_committed（及回执恢复 commit_unknown）时
        磁盘保持 sealed，由调用方重试（幂等：凭 transition_id / seal 锚重试，
        不重开旧写者、不双记）。
        """

        def _activate() -> ModelManagementSaveResult:
            fresh = cfg.ConfigHandler.read_model_management_fresh()
            mm = dict(fresh["model_management"])
            raw = mm.get("migration_transition")
            if raw is None:
                raise MigrationTransitionError("未取得迁移屏障（migration_transition 为空），禁止 activate")
            if raw.get("phase") != "sealed":
                raise MigrationTransitionError(f"phase={raw.get('phase')!r} 未封存，禁止 activate")
            mm["migration_state"] = "active"
            return cfg.ConfigHandler.compare_and_save_model_management(
                expected_revision, mm, operation_id, update_security_state=False, update_migration_state=True
            )

        return _outcome_from_cas(await ThreadPoolManager().run_async(TaskType.IO, _activate), expected_revision)

    # ------------------------------------------------------------------
    # 首次配置激活编排（F13：begin → seal → activate 一条链）
    # ------------------------------------------------------------------

    def _resolve_legacy_seal_dao(self) -> Any:
        """解析 legacy 封口 DAO（F13）：DI 优先，否则经 CacheManager 惰性获取。

        无法取得 DAO（engine 未初始化 / 属性缺失）时 fail-closed 抛
        :class:`MigrationTransitionError`——封口是激活的硬前提，不得静默跳过（R21）。
        """
        if self._legacy_seal_dao is not None:
            return self._legacy_seal_dao

        from data.cache.cache_manager import (
            CacheManager,
        )  # lazy-import: CacheManager 依赖重链（引擎/DAO 全量注册），仅激活编排需要，函数体内导入避免模块级连锁

        dao = getattr(CacheManager(), "ai_usage_dao", None)
        if dao is None:
            raise MigrationTransitionError("legacy seal dao unavailable: CacheManager engine not initialized")
        return dao

    async def _read_current_month_legacy_usage(self, when: dt.date) -> tuple[int, int, int]:
        """读取当月 legacy 用量三计数 ``(cost_cents, unpriced_calls, unpriced_tokens)``。

        DI 读取器优先（测试注入）；否则直查 ``app_state``：缺键 / 值为 None 按 0
        （与 DAO ``_read_app_state_int`` 及 usage_tracker 读侧同口径）；非整数值按
        0 并不阻断（封口基线复核仍 fail-closed 兜底）。async-native 查询不包线程池
        （CLAUDE.md §3.2 澄清）。

        Raises:
            MigrationTransitionError: engine 不可用（fail-closed，激活前置读取失败
                不得伪装为「无 legacy 用量」）。
            EngineDisposedError: engine 非 None 但已释放（R5：``CacheManager.close``
                在标记 disposed 后、置空引用前存在窗口，必须拒绝而非降级为零用量）。
        """
        if self._legacy_usage_reader is not None:
            return await self._legacy_usage_reader(when)

        from data.cache.cache_manager import (
            CacheManager,
        )  # lazy-import: 同 _resolve_legacy_seal_dao，避免模块级依赖重链
        from data.persistence import engine_provider
        from data.persistence.daos.base_dao import (
            EngineDisposedError,
        )  # lazy-import: base_dao 传递依赖 numpy/pandas，仅本函数异常路径需要

        engine = CacheManager().engine
        if engine is None:
            raise MigrationTransitionError("legacy usage read failed: CacheManager engine not initialized")
        # R5：close() 先 mark_disposed 再 await dispose、最后才置空 engine 引用，
        # 该窗口内 engine 非 None 但已不可用——直接 connect 会落到已释放引擎上。
        if engine_provider.is_disposed(engine):
            raise EngineDisposedError("legacy usage read failed: CacheManager engine disposed")
        keys = (
            f"{_LEGACY_COST_KEY_PREFIX}:{when:%Y%m}",
            f"{_LEGACY_UNPRICED_CALLS_KEY_PREFIX}:{when:%Y%m}",
            f"{_LEGACY_UNPRICED_TOKENS_KEY_PREFIX}:{when:%Y%m}",
        )
        result = await engine.connect()
        try:
            stmt = sa.select(AppState.config_key, AppState.config_value).where(AppState.config_key.in_(keys))
            rows = (await result.execute(stmt)).fetchall()
        finally:
            await result.close()
        values: dict[str, str | None] = {str(k): v for k, v in rows}
        counts: list[int] = []
        for key in keys:
            raw = values.get(key)
            if raw is None:
                counts.append(0)
                continue
            try:
                counts.append(int(raw))
            except (TypeError, ValueError):
                counts.append(0)
        return (counts[0], counts[1], counts[2])

    async def activate_fresh_setup(
        self,
        expected_revision: int,
        operation_id: str,
        owner_session_id: str,
        *,
        when: dt.date | None = None,
    ) -> ConfigurationSaveOutcome:
        """首次配置激活编排（F13）：pending 且零 legacy 用量时 begin → seal → activate。

        供「首次配置无法走到可用场景」的向导 / 设置页一键激活：全部预检通过后按
        §12.2 迁移链依次执行，任一 CAS 中间态（not_committed / commit_unknown）
        直接返回该结果交调用方处置（磁盘保持前一 phase，重试幂等：派生 operation_id
        ``{operation_id}:begin`` / ``:seal`` 防回执串扰，恢复链 resolve_save_outcome
        按 id 精确匹配）。

        预检与断点续走（任一预检不满足即抛 :class:`MigrationTransitionError`，
        不部分写入）：
        - 快照 ``migration_state == "active"`` → 已激活，重复激活非法；
        - ``migration_transition.phase == "sealed"`` → seal 步骤已 committed（唯一
          生产写入点 :meth:`seal_legacy` 的 CAS 回执），**断点续走**：跳过 begin /
          seal 直接 activate 收尾（sealed 后 legacy 写入被 :class:`LegacySealedError`
          同事务阻断，无需重检用量）——seal 与 activate 间故障的残留态由此自愈，
          不再要求调用方另寻「显式 activate」入口；
        - 当月 legacy 用量非零（cost / calls / tokens 任一）→ 存在旧链在途用量，
          禁止一键激活（须走排水流程）；
        - 封口回执基线非零（TOCTOU 双保险）→ 预检与封口间出现写入，中止且不回滚
          （保留 seal 行审计，由人工处置）。

        Raises:
            MigrationTransitionError: 预检不满足（含 engine 未初始化）。
            EngineDisposedError: 预检读取时 engine 已释放（R5，不降级为零用量）。

        Args:
            expected_revision: 调用方持有的 config_revision（CAS 基准）。
            operation_id: 本次编排根 operation_id（各步骤派生子 id）。
            owner_session_id: 屏障 owner（seal 的 owner 校验一致）。
            when: 封口月份锚（默认今天，与 AIUsageTracker 默认 clock 同口径）。

        Returns:
            各步骤 :class:`ConfigurationSaveOutcome`（最终为 activate 的结果）。
        """

        def _raise(message: str) -> MigrationTransitionError:
            return MigrationTransitionError(f"activate_fresh_setup ({operation_id}): {message}")

        # 封口月份锚取 CST 当日（utils.time_utils 统一时间源，防非东八区部署漂移）；
        # 显式传入 when 时按调用方口径（测试注入）。
        current = when or get_now().date()
        snapshot = await self.get_snapshot()
        if snapshot.migration_state == "active":
            raise _raise("migration_state already active")
        transition = snapshot.migration_transition
        sealed_resumed = transition is not None and transition.get("phase") == "sealed"

        revision = expected_revision
        if sealed_resumed:
            # 断点续走：seal 已落盘，仅剩 activate（不重检用量、不重开 begin/seal）
            return await self.activate(revision, f"{operation_id}:activate")

        cost_cents, unpriced_calls, unpriced_tokens = await self._read_current_month_legacy_usage(current)
        if cost_cents != 0 or unpriced_calls != 0 or unpriced_tokens != 0:
            raise _raise(
                "current month legacy usage non-zero: "
                f"cost_cents={cost_cents}, unpriced_calls={unpriced_calls}, unpriced_tokens={unpriced_tokens}"
            )

        begin_outcome = await self.begin_migration(revision, f"{operation_id}:begin", owner_session_id)
        if begin_outcome.status != "committed":
            return begin_outcome
        revision = begin_outcome.committed_revision or revision

        # R03-D1 fence 锚：begin 提交后重读屏障现值（owner / epoch / lease），以磁盘
        # 真实状态（而非调用方假设）作为封口链 fence 依据；owner 不一致说明 begin 与
        # 重读之间屏障已被他方接管（防御纵深，诚实失败不冒名续走，R21）。
        anchor = (await self.get_snapshot()).migration_transition
        if anchor is None or anchor.get("owner_session_id") != owner_session_id:
            raise _raise("migration transition owner mismatch after begin")
        anchor_epoch = anchor.get("transition_epoch")
        if not isinstance(anchor_epoch, int) or isinstance(anchor_epoch, bool):
            raise _raise(f"invalid transition_epoch after begin: {anchor_epoch!r}")
        try:
            anchor_lease = _parse_utc_lease(anchor.get("lease_expires_at"))
        except MigrationTransitionError as exc:
            raise _raise(f"invalid lease_expires_at after begin: {anchor.get('lease_expires_at')!r}") from exc

        dao = self._resolve_legacy_seal_dao()
        month = f"{current:%Y-%m}"
        record = await dao.seal_legacy_month(
            month=month,
            owner_session_id=owner_session_id,
            owner_epoch=anchor_epoch,
            owner_lease_expires_at=anchor_lease,
        )
        if not isinstance(record, dict) or not record.get("seal_id") or not record.get("month"):
            raise _raise(f"seal_legacy_month returned invalid record for {month}")
        if not _fresh_seal_baseline_is_zero(record):
            # 预检与封口间出现 legacy 写入（TOCTOU 双保险）：不回滚不静默，
            # seal 行保留审计，由调用方显式处置。
            raise _raise(f"seal baseline non-zero for {month}: cost_cny={record.get('cost_cny')!r}")

        seal_outcome = await self.seal_legacy(
            revision, f"{operation_id}:seal", {month: str(record["seal_id"])}, owner_session_id, anchor_epoch
        )
        if seal_outcome.status != "committed":
            return seal_outcome
        revision = seal_outcome.committed_revision or revision

        return await self.activate(revision, f"{operation_id}:activate")

    # ------------------------------------------------------------------
    # 逐次许可（§4.3 authorize_attempt：线程池内配置文件锁重读，锁内无网络 IO）
    # ------------------------------------------------------------------

    async def authorize_attempt(
        self,
        connection_id: str,
        target_fingerprint: str,
        purpose: str,
        scope_version: int,
        credential_version: str | None,
        attempt_id: str,
        *,
        requires_egress_grant: bool = True,
        connection_revision: int | None = None,
        local_target_user_scope: str | None = None,
    ) -> AttemptPermit:
        """逐次安全许可（MM-01/MM-02）：新鲜读取 security_state，撤销 / 缺失即拒绝。

        许可取得是尝试开始的线性化点；安全状态读取 / 校验失败禁止发放许可，
        不用旧缓存、默认值或冻结快照放行。

        M15：``connection_revision`` 为操作受理时冻结的连接版本。传入即按
        ``connection_id + connection_revision`` 精确授权——新鲜快照里同 ID 连接
        已是另一版本（替换瞬间）时抛 :class:`ConnectionRevisionChangedError`
        （瞬态拒绝，零许可），不得改用当前版本或快照里的替身连接顶替。
        ``None`` 表示调用方未冻结版本（旧直推链路），维持既有「未知版本不参与
        比对」政策；该宽松口径不得外推到 Agent 严格准入。

        F06：凭据版本撤销校验绑定**实际执行对象**——``credential_version`` 为
        快照冻结连接的版本（出站解析 ``credential_ref`` 即由该版本派生），而非
        磁盘当前连接版本：快照与磁盘可能已轮换（v1 快照 → 切 v2 → 撤销 v1），
        检查磁盘现值会让已撤销版本继续出站。``None`` 表示无版本化凭据
        （ref 缺失或 ``env:`` 形态），无撤销校验对象。

        F01：``requires_egress_grant`` 按真实执行位置声明——``litellm_chat``
        （网络出站）必须存在目标级 grant 严格匹配；设备内本地模型（``gguf_*``，
        不产生外发）免 grant 匹配，但仍校验连接存在与凭据撤销。默认 ``True``
        （安全默认：未声明本地的调用一律要求外发授权）。空用途 / 外发缺目标
        一律拒绝（授权服务拒绝空身份是正确安全行为，不因本地路径放宽）。

        M21：本地免 grant 路径不得信任调用方自报目标字符串。资料核权
        （:meth:`authorize_data_attempt`）传入 ``local_target_user_scope`` 时，
        按本次新鲜读取的冻结连接 ``connection_id + connection_revision`` 与
        真实 ``adapter_kind`` 经 :func:`local_target_fingerprint` 重算本地目标，
        与请求目标严格比对；非 ``gguf_chat``（含云端 kind）或未冻结版本一律
        拒绝——云端绑定声明本地免 grant 不因此放宽，仍要求原 grant 策略。
        ``None`` 表示旧直推本地链路（目标非 AR-09 本地目标），维持既有政策。
        """

        def _authorize() -> AttemptPermit:
            fresh = cfg.ConfigHandler.read_model_management_fresh()
            mm = fresh["model_management"]
            security = mm["security_state"]

            connection = next((c for c in mm["connections"] if c["connection_id"] == connection_id), None)
            if connection is None:
                raise PermissionError(f"连接不存在: {connection_id}")

            # M15：操作冻结版本精确匹配——同 ID 版本切换是瞬态竞态，不得以当前
            # 连接（或快照替身）顶替冻结对象，也不得误报为策略拒绝。
            if connection_revision is not None and connection.get("connection_revision") != connection_revision:
                raise ConnectionRevisionChangedError(
                    connection_id, connection_revision, connection.get("connection_revision")
                )

            # 凭据版本撤销立即阻止新许可（MM-02）：校验对象为实际执行版本（F06）
            if credential_version is not None:
                if any(r["credential_version"] == credential_version for r in security["revoked_credential_versions"]):
                    raise PermissionError(f"凭据版本已撤销，拒绝发放许可: {credential_version}")

            # F01：空身份拒绝（用途是许可的审计身份，外发目标缺失即无法匹配授权）
            if not purpose:
                raise PermissionError("用途缺失（purpose 为空），拒绝发放许可")

            if requires_egress_grant:
                if not target_fingerprint:
                    raise PermissionError(f"外发目标缺失（target_fingerprint 为空），拒绝发放许可: {connection_id}")

                # 目标级 grant：同连接、同目标、同用途、当前 scope_version 且未撤销（MM-01）
                matched = any(
                    g["connection_id"] == connection_id
                    and g["target_fingerprint"] == target_fingerprint
                    and g["purpose"] == purpose
                    and g["scope_version"] == scope_version
                    and g["revoked_at"] is None
                    for g in security["grants"]
                )
                if not matched:
                    raise PermissionError(
                        f"无匹配外发授权（connection={connection_id}, purpose={purpose}, "
                        f"scope_version={scope_version}），拒绝发放许可"
                    )
            elif local_target_user_scope is not None:
                # M21：本地资料目标由 owner 按权威输入重算，不信任自报字符串。
                adapter_kind = connection.get("adapter_kind")
                if adapter_kind != "gguf_chat":
                    raise PermissionError("本地资料目标仅限设备内聊天连接，拒绝发放许可")
                if connection_revision is None:
                    raise PermissionError("本地资料目标缺冻结连接版本，拒绝发放许可")
                expected_target = local_target_fingerprint(
                    local_target_user_scope, connection_id, connection_revision, adapter_kind
                )
                if target_fingerprint != expected_target:
                    raise PermissionError("本地资料目标与冻结连接重算结果不符，拒绝发放许可")

            return AttemptPermit(
                attempt_id=attempt_id,
                connection_id=connection_id,
                security_revision=security["security_revision"],
                granted_at=_utc_now_iso(),
                credential_version=credential_version,
            )

        return await ThreadPoolManager().run_async(TaskType.IO, _authorize)

    # ------------------------------------------------------------------
    # 凭据版本编排（§5.2：版本标识独立 UUID；同 operation_id 复用不重复创建）
    # ------------------------------------------------------------------

    async def prepare_credential_version(
        self, operation_id: str, api_key: str, *, temporary: bool = False
    ) -> tuple[str, str]:
        """写入版本化 keyring 项并返回 (credential_ref, credential_version)。

        同 operation_id 的安全重试复用该新引用，不重复创建版本（MM-12）；
        配置原子提交成功后才生效，not_committed 时调用方保留旧引用即可。

        ``temporary=True``（单次测试未保存草稿凭据，D6-03）：版本号在写入前登记，
        写入任务经 ``asyncio.shield`` 保活——调用方取消不会中断后台 keyring 写入，
        否则「清理先行、迟到写入落盘」会留下无法定位的孤儿密钥；调用方须在
        ``finally`` 经 :meth:`discard_prepared_credential` 幂等清除。

        T4 并发幂等：检查（lease）-创建-登记（lease）整体处于 per-operation_id
        锁内——查与写之间唯一的 await 点（keyring 线程池写入）期间，同 id 第二个
        并发调用在锁上等待而非并行穿透检查，进锁后命中 lease 返回同一版本，
        不重复创建 keyring 项。创建失败时 lease 未登记且锁随 ``async with`` 释放，
        无占位残留，后续同 id 调用可重新创建。锁经 ``get_loop_local`` 绑定当前
        事件循环（R11），锁内不触碰文件锁 / RWLock，不与既有锁顺序（F10）交互。

        R9（D6-04）：写入前将活跃密钥注册至 ``DataSanitizer``——含 ``-`` / ``_``
        的现代密钥无法被通用裸 token 规则覆盖，须经精确替换在日志 / traceback 中
        脱敏。
        """
        cfg.DataSanitizer.register_secret(api_key)
        async with self._get_prepare_lock(operation_id):
            existing = self._credential_leases.get(operation_id)
            if existing is not None:
                return existing

            version = str(uuid.uuid4())
            item = f"model-connection-{version}"

            def _write() -> None:
                cfg.keyring.set_password(cfg.KEYRING_SERVICE_NAME, item, api_key)

            if not temporary:
                await ThreadPoolManager().run_async(TaskType.IO, _write)
                ref_version = (f"keyring:{item}", version)
                self._credential_leases[operation_id] = ref_version
                return ref_version

            # D6-03：临时凭据——版本先行登记（取消后清理方可定位），写入 shield 保活
            self._temporary_credential_versions[operation_id] = version
            write_task: asyncio.Task[None] = asyncio.create_task(ThreadPoolManager().run_async(TaskType.IO, _write))
            self._pending_credential_writes[operation_id] = write_task
            try:
                await asyncio.shield(write_task)
            except asyncio.CancelledError:
                # R2：写入任务由 shield 保活，留给 discard_prepared_credential 等待并删除
                raise
            except BaseException:
                # 写入失败：本无落盘项，清除登记避免误导清理方
                self._pending_credential_writes.pop(operation_id, None)
                self._temporary_credential_versions.pop(operation_id, None)
                raise
            self._pending_credential_writes.pop(operation_id, None)
            ref_version = (f"keyring:{item}", version)
            self._credential_leases[operation_id] = ref_version
            return ref_version

    async def discard_prepared_credential(self, operation_id: str) -> None:
        """幂等清除 ``temporary=True`` 准备的临时版本化凭据（D6-03）。

        单次测试结束（成功 / 失败 / 取消）后调用，避免未保存草稿密钥永久残留在
        OS keyring。覆盖取消竞态：等待在途 keyring 写入任务完成后才删除，防止
        「先删后写」的迟到写入留下孤儿项；重复调用 / 无登记均为无操作。
        删除经 IO 线程池执行（R16），失败仅降级记录（不改变测试终态，R9 脱敏）。
        """
        async with self._get_prepare_lock(operation_id):
            write_task = self._pending_credential_writes.pop(operation_id, None)
            version = self._temporary_credential_versions.pop(operation_id, None)
            if version is not None:
                # 仅清理临时登记；保存路径（非 temporary）的凭据租约不受影响
                self._credential_leases.pop(operation_id, None)
        if write_task is not None:
            try:
                await asyncio.shield(write_task)
            except asyncio.CancelledError:
                if not write_task.cancelled():
                    raise  # R2：调用方取消须传播
                # 写入任务自身被取消：无可靠落盘结果，继续尝试删除
            except Exception:
                pass  # 写入失败：无落盘项可删
        if version is None:
            return
        item = f"model-connection-{version}"

        def _delete() -> None:
            try:
                cfg.keyring.delete_password(cfg.KEYRING_SERVICE_NAME, item)
            except Exception as del_err:  # 缺项 / keyring 不可用：不阻断测试终态
                cfg.logger.debug(
                    "Temporary credential keyring item %s not deleted: %s",
                    item,
                    cfg.DataSanitizer.sanitize_error(del_err),
                )

        await ThreadPoolManager().run_async(TaskType.IO, _delete)

    def _get_prepare_lock(self, operation_id: str) -> asyncio.Lock:
        """按 operation_id 取绑定当前事件循环的准备锁（R11：loop-local，
        不得作为类属性跨循环复用；同 task_manager 组锁的 dict 惰性创建先例）。"""
        locks: dict[str, asyncio.Lock] = get_loop_local("model_config_prepare_locks", dict)
        lock = locks.get(operation_id)
        if lock is None:
            lock = asyncio.Lock()
            locks[operation_id] = lock
        return lock

    # ------------------------------------------------------------------
    # 单次测试上下文（§4.4，MM-09：不写 grants、不改 config_revision、不落盘）
    # ------------------------------------------------------------------

    @staticmethod
    def is_egress_acknowledged(provider: str) -> bool:
        """SEC-01：该 provider 在当前外发范围版本下是否已由用户完成外发知情确认。

        供单次测试预检（VM 不直接触 ConfigHandler）；确认记录为持久配置，撤销即时
        生效；适配器出站前另有 ``verify_egress_ack_permit`` 对实际 provider 现场复查。
        """
        return cfg.ConfigHandler.is_ai_external_acknowledged(provider=provider)

    async def begin_synthetic_test(
        self,
        draft_connection: dict[str, Any],
        task_id: str,
        credential_version: str | None = None,
    ) -> SyntheticTestContext:
        """冻结当前草稿建立不可复用的单次测试上下文。

        新连接在草稿创建时取得 UUID，不要求已保存或已分配场景；配置归属使用
        新鲜读取的 config_revision；不提交连接、场景或业务授权。

        S6 D7 pending 费用型测试屏障：pending 状态下云端（``litellm_chat`` = 费用型）
        单次测试须存在未过期 draining 迁移屏障，防止绕过迁移流程继续产生云端费用；
        ``gguf_*``（本地，无云费用）与 active（新链接管）不受限。屏障判定在同一
        新鲜读取点完成，不加第二次读。

        F17-002：测试上下文直连适配器、不经业务 :meth:`authorize_attempt`，凭据撤销
        校验须在建立上下文时补齐——``credential_version`` 命中撤销列表即拒绝，
        否则已撤销凭据仍可经合成测试外发（MM-02）。
        """

        def _begin() -> SyntheticTestContext:
            fresh = cfg.ConfigHandler.read_model_management_fresh()
            mm = fresh["model_management"]
            # F17-002：合成测试路径无 authorize_attempt 把关，撤销校验在此补齐
            if credential_version is not None and any(
                r["credential_version"] == credential_version
                for r in mm["security_state"]["revoked_credential_versions"]
            ):
                raise PermissionError(f"凭据版本已撤销，拒绝发起单次测试: {credential_version}")
            if draft_connection.get("adapter_kind") == "litellm_chat" and mm["migration_state"] == "pending":
                transition = mm.get("migration_transition")
                if (
                    not isinstance(transition, dict)
                    or transition.get("phase") != "draining"
                    or _lease_expired(transition.get("lease_expires_at"))
                ):
                    raise MigrationTransitionError(
                        "pending 状态下的云端（费用型）单次测试须先暂停旧 AI 任务并取得"
                        "未过期的 draining 迁移屏障（先 begin_migration）"
                    )
            conn_id = draft_connection.get("connection_id") or str(uuid.uuid4())
            return SyntheticTestContext(
                test_operation_id=str(uuid.uuid4()),
                invocation_id=str(uuid.uuid4()),
                host_identity=socket.gethostname(),
                draft_connection_id=conn_id,
                draft_connection_revision=int(draft_connection.get("connection_revision", 1)),
                draft_fingerprint=_payload_fingerprint(draft_connection),
                task_id=task_id,
                credential_version=credential_version,
                config_revision=mm["config_revision"],
            )

        return await ThreadPoolManager().run_async(TaskType.IO, _begin)

    def create_synthetic_test_consent(
        self,
        ctx: SyntheticTestContext,
        target_fingerprint: str,
        deadline: float,
        scope_version: int = 1,
    ) -> SyntheticTestConsent:
        """用户明确点击后生成单次操作许可：仅存于该测试上下文，不写 security_state。

        F15：许可同时登记进实例级注册表（``test_operation_id`` 键），仅本实例的
        :meth:`consume_synthetic_test_consent` 可消费；业务授权通道不可见。
        """
        consent = SyntheticTestConsent(
            test_operation_id=ctx.test_operation_id,
            host_identity=ctx.host_identity,
            target_fingerprint=target_fingerprint,
            draft_fingerprint=ctx.draft_fingerprint,
            scope_version=scope_version,
            deadline=deadline,
        )
        self._pending_synthetic_consents[consent.test_operation_id] = consent
        return consent

    def consume_synthetic_test_consent(
        self,
        consent: SyntheticTestConsent,
        *,
        draft_connection: Mapping[str, Any],
        target_fingerprint: str,
    ) -> SyntheticTestConsent:
        """一次性消费单次测试许可（F15）：绑定目标与草稿身份，出示即失效。

        - 一次性：任何出示（无论校验通过与否）即从注册表移除——重放 / 已消费许可
          一律拒绝（消费即失效）；
        - 绑定：目标指纹与草稿指纹须与许可登记值严格一致——草稿指纹按全 payload
          重算（覆盖凭据与连接身份），换目标 / 换草稿即拒；
        - 隔离与持久化：业务授权通道（authorize_attempt）不读取测试许可注册表，
          业务调用不能借用；本方法不写配置、不写 grants（无隐式持久化授权）。

        须在事件循环上调用（deadline 为循环单调钟）；``create_synthetic_test_consent``
        与本方法之间不留 await 点即可保证出示事实即登记事实（无漂移窗口）。

        Raises:
            PermissionError: 许可未登记 / 已消费 / 身份非登记对象 / 主机不符 /
                已过期 / 目标或草稿绑定不符。
        """
        pending = self._pending_synthetic_consents.pop(consent.test_operation_id, None)
        if pending is None or pending is not consent:
            raise PermissionError(f"单次测试许可无效或已消费: {consent.test_operation_id}")
        if consent.host_identity != socket.gethostname():
            raise PermissionError("单次测试许可主机身份不符，拒绝消费")
        if asyncio.get_running_loop().time() > consent.deadline:
            raise PermissionError("单次测试许可已过期，拒绝消费")
        if target_fingerprint != consent.target_fingerprint:
            raise PermissionError("单次测试许可目标绑定不符，拒绝消费")
        if _payload_fingerprint(dict(draft_connection)) != consent.draft_fingerprint:
            raise PermissionError("单次测试许可草稿绑定不符，拒绝消费")
        return consent

    # ------------------------------------------------------------------
    # 迁移预览（§12.1：只读映射建议，needs_review 状态，不写配置）
    # ------------------------------------------------------------------

    async def build_migration_preview(self) -> dict[str, Any]:
        """旧配置 → 新对象 / 路由映射预览（S1 侧最小集）。

        七键情绪映射（§12.1）：news_sentiment_enabled / model_path / head_path /
        tokenizer_path / n_threads / max_length / timeout_s → 一个 gguf_sentiment
        连接，缺项沿 scorer 当前默认。预览只读，不提交、不改 migration_state。
        """

        def _preview() -> dict[str, Any]:
            loaded = cfg.ConfigHandler.load_config()
            main = {
                "adapter_kind": "litellm_chat",
                "provider": str(loaded.get("llm_provider", "") or ""),
                "model": str(loaded.get("llm_model", "") or ""),
                "api_base": loaded.get("llm_base_url"),
                "billing_mode_pending": True,  # 每连接要求确认 usage_only / estimate_cost
            }
            sentiment = {
                "adapter_kind": "gguf_sentiment",
                "enabled": bool(loaded.get("news_sentiment_enabled", False)),
                "model_path": loaded.get("news_sentiment_model_path"),
                "head_path": loaded.get("news_sentiment_head_path"),
                "tokenizer_path": loaded.get("news_sentiment_tokenizer_path"),
                "n_threads": loaded.get("news_sentiment_n_threads"),
                "max_length": loaded.get("news_sentiment_max_length"),
                "timeout_s": loaded.get("news_sentiment_timeout_s"),
                "billing_mode_pending": True,
            }
            return {
                "main_connection": main,
                "sentiment_connection": sentiment,
                "fallback_connections": [],  # 全局 fallbacks 分别建连接保持旧序（S5 UI 确认）
                "needs_review": True,  # 迁移草稿状态：billing / 授权需逐项确认，非第三种 mode
            }

        return await ThreadPoolManager().run_async(TaskType.IO, _preview)

    # ------------------------------------------------------------------
    # R04 资料许可 owner（§10.2 L1773：原 owner 内扩展四方法，C-02-4b）
    # ------------------------------------------------------------------

    def _resolve_agent_dao(self) -> Any:
        """解析资料许可 DAO（R04）：DI 优先，否则经 CacheManager 惰性获取。

        无法取得 DAO（engine 未初始化 / 属性缺失）时 fail-closed 抛
        PERSISTENCE_UNAVAILABLE——资料许可持久事实不得降级为内存态（§9.8）。
        """
        if self._agent_dao is not None:
            return self._agent_dao

        from data.cache.cache_manager import (
            CacheManager,
        )  # lazy-import: CacheManager 依赖重链（引擎/DAO 全量注册），仅资料许可路径需要，函数体内导入避免模块级连锁

        dao = getattr(CacheManager(), "agent_dao", None)
        if dao is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "agent dao unavailable: CacheManager engine not initialized",
                "model_configuration_service/data_consent",
            )
        return dao

    def _translate_validation(self, exc: AgentValidationError) -> AgentServiceError:
        """core 合同校验失败 → 服务边界 INPUT_INVALID（code/field_path 保留）。"""
        return AgentServiceError(AgentErrorCode.INPUT_INVALID, exc.code, exc.field_path)

    async def save_data_consent(self, command: DataConsentCommand) -> DataConsentBinding:
        """保存资料许可绑定（R04）：owner 状态机核转 + DAO 持久事务（§10.2）。

        状态迁移由可信调用上下文（本 owner）核定（§9.8「许可主体/用户域和状态
        迁移由可信调用上下文及原决定核定」）：建行仅 pending/approved；更新仅
        pending→approved（撤销走 :meth:`revoke_data_consent`；revoked/expired
        终态不可再迁移）。版本一致性由 DAO CAS 兜底（revision 失配
        REVISION_CONFLICT），本方法预检与 CAS 间的状态漂移由 revision 相等性
        传递保证（revision 变化必然伴随状态迁移）。

        重放顺序（检视 M15）：先按原命令身份（同键同完整输入）查回原回执并
        直接返回（零新增事实），再做状态迁移预检——批准已提交但回执丢失时，
        同命令重传不得被「仅 pending 可批准」预检拒绝；同键异输入
        ``INPUT_CONFLICT``；不同命令再批终态仍 ``POLICY_DENIED``。

        Raises:
            AgentServiceError: INPUT_INVALID（更新目标不存在）/ POLICY_DENIED
                （owner 状态机拒绝）/ 其余 DAO 事务错误码透传。
        """
        dao = self._resolve_agent_dao()
        try:
            # 预校验（含 consent ID/目标一致性），把 core 合同错误转译为服务边界错误。
            derive_data_consent_command_identity(command)
        except AgentValidationError as exc:
            raise self._translate_validation(exc) from exc
        identity = f"{command.command.user_scope}/{command.consent_id}"
        # 原命令同输入重放优先于迁移预检：回执丢失的重传必须查回原回执。
        replayed = await dao.read_data_consent_save_replay(command)
        if replayed is not None:
            return replayed
        if command.command.expected_revision >= 1:
            current = await dao.read_data_consent_decision(command.command.user_scope, command.consent_id)
            if current is None:
                raise AgentServiceError(
                    AgentErrorCode.INPUT_INVALID,
                    "data consent decision does not exist",
                    identity,
                )
            if current.state is not DataConsentState.PENDING:
                raise AgentServiceError(
                    AgentErrorCode.POLICY_DENIED,
                    "owner state machine: only pending consent can be approved",
                    identity,
                )
            if command.binding.state is not DataConsentState.APPROVED:
                raise AgentServiceError(
                    AgentErrorCode.POLICY_DENIED,
                    "owner state machine: update only allows pending -> approved",
                    identity,
                )
        elif command.binding.state not in (DataConsentState.PENDING, DataConsentState.APPROVED):
            raise AgentServiceError(
                AgentErrorCode.POLICY_DENIED,
                "owner state machine: creation state must be pending or approved",
                identity,
            )
        return await dao.save_data_consent_decision(command)

    async def read_data_consent(self, consent_id: str, *, user_scope: str) -> DataConsentBinding:
        """读取资料许可绑定（R04）：所有读写同时校验 user_scope（§9.1.6）。

        缺失即 INPUT_INVALID（读取面不虚构绑定）；payload 不可靠重读由 DAO
        fail-closed 抛 OPERATION_UNKNOWN（R21，不把坏数据伪装为无许可）。
        """
        binding = await self._resolve_agent_dao().read_data_consent_decision(user_scope, consent_id)
        if binding is None:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                "data consent does not exist",
                f"{user_scope}/{consent_id}",
            )
        return binding

    async def revoke_data_consent(self, command: DataConsentRevokeCommand) -> CommandReceipt:
        """撤销资料许可（R04）：入口校验后交 DAO CAS 事务（撤销立即阻止新许可）。"""
        try:
            derive_data_consent_revoke_identity(command)
        except AgentValidationError as exc:
            raise self._translate_validation(exc) from exc
        return await self._resolve_agent_dao().revoke_data_consent_decision(command)

    async def authorize_data_attempt(self, request: DataAttemptAuthorization) -> DataAttemptReceipt:
        """资料核权（R04，§10.2 L1774 可靠顺序）：新鲜重算摘要 → 既有
        authorize_attempt 新鲜核连接 → 绑定一致性/用途/目的地/期限核 → claim
        行锁单胜者 → 回执（allow/deny/unknown 分列，unknown 不当 allow）。

        - 摘要每次新鲜重算（§9.8「每 attempt 核权均重算，不信调用方 digest」），
          请求自带摘要与重算不一致 → INPUT_INVALID（调用方输入不自洽，不是核权
          拒绝）；授权判定一律使用重算值；
        - 连接核权按绑定 ``requires_egress_grant`` 参数化（本地免外发路径显式
          false，仍核连接存在与凭据撤销）；按受理冻结的 ``connection_id +
          connection_revision`` 精确匹配（M15）：同 ID 版本切换瞬间 →
          unknown ``connection_revision_transient``（瞬态、可重试，零出站），
          其余授权拒绝（PermissionError）→ deny ``connection_denied``；
        - 本地免 grant 路径的目标由 owner 重算（M21）：按冻结 ``connection_id +
          connection_revision`` 与真实 ``adapter_kind`` 重算
          :func:`local_target_fingerprint` 后与请求比对，伪摘要 / 错连接版 /
          非聊天 kind 一律 deny（云端绑定声明本地亦不放宽）；
        - claim 阶段撤销先胜（POLICY_DENIED）→ deny（脱敏原因码透传）；claim
          INPUT_CONFLICT / operation 缺失（INPUT_INVALID）→ 原样抛出（调用方
          违反先备后派发 / attempt 身份契约，不是核权拒绝路径）；
        - 绑定不可靠重读（DAO OPERATION_UNKNOWN）→ unknown ``consent_unreadable``
          （R21 fail-closed，不把坏数据当无许可放行）；
        - ``verified_connection_grant_id`` 记显式 null：AttemptPermit 不返回
          grant ID，不冒认已核对象（§9.8）。
        """
        try:
            recomputed = validate_data_attempt_authorization(request)
        except AgentValidationError as exc:
            raise self._translate_validation(exc) from exc
        dao = self._resolve_agent_dao()
        now = dt.datetime.now(dt.UTC)
        authorized_at = now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        def _receipt(
            outcome: DataAttemptOutcome,
            *,
            binding: DataConsentBinding | None = None,
            revision: int | None = None,
            reason: str | None = None,
        ) -> DataAttemptReceipt:
            return DataAttemptReceipt(
                outcome=outcome,
                operation_id=request.operation_id,
                attempt_id=request.attempt_id,
                consent_id=request.consent_id,
                consent_revision=revision,
                binding=binding,
                reason=reason,
                authorized_at=authorized_at,
            )

        try:
            binding = await dao.read_data_consent_decision(request.user_scope, request.consent_id)
        except AgentServiceError as exc:
            if exc.code is AgentErrorCode.OPERATION_UNKNOWN:
                return _receipt(DataAttemptOutcome.UNKNOWN, reason="consent_unreadable")
            raise
        if binding is None:
            return _receipt(DataAttemptOutcome.DENY, reason="consent_not_found")

        # §10.2 L1774 第 2 步：既有 authorize_attempt 新鲜核连接/凭据撤销。
        # M15：按受理冻结的连接 ID + revision 精确授权；同 ID 版本切换瞬间是
        # 瞬态竞态（可重试），回执 unknown 而非策略 deny，零出站不外推旧链回退。
        try:
            permit = await self.authorize_attempt(
                request.connection_id,
                request.target_fingerprint,
                request.purpose,
                request.scope_version,
                request.credential_version,
                request.attempt_id,
                requires_egress_grant=binding.requires_egress_grant,
                connection_revision=request.connection_revision,
                local_target_user_scope=request.user_scope,
            )
        except ConnectionRevisionChangedError:
            return _receipt(
                DataAttemptOutcome.UNKNOWN,
                binding=binding,
                revision=binding.consent_revision,
                reason="connection_revision_transient",
            )
        except PermissionError:
            return _receipt(
                DataAttemptOutcome.DENY,
                binding=binding,
                revision=binding.consent_revision,
                reason="connection_denied",
            )

        # 新鲜 permit 与请求声明值交叉核（调用方陈旧视图不得借道放行）：
        # 实际安全修订/凭据版本以本次核权为准，与声明分叉即拒绝（§9.8 L1520）。
        if permit.security_revision != request.security_revision:
            return _receipt(
                DataAttemptOutcome.DENY,
                binding=binding,
                revision=binding.consent_revision,
                reason="security_revision_mismatch",
            )
        if permit.credential_version != request.credential_version:
            return _receipt(
                DataAttemptOutcome.DENY,
                binding=binding,
                revision=binding.consent_revision,
                reason="credential_mismatch",
            )

        # 第 3 步：绑定准确集合/版/用途/目的地/寿命核（重算摘要参与判定）。
        deny_reason = evaluate_data_attempt(binding, request, now, recomputed_digest=recomputed)
        if deny_reason is not None:
            return _receipt(
                DataAttemptOutcome.DENY,
                binding=binding,
                revision=binding.consent_revision,
                reason=deny_reason,
            )

        # 第 4 步：claim 单胜者落定（decision 行锁下复核 + operation claims 追加）。
        claim = DataConsentClaim(
            schema_version=1,
            consent_id=request.consent_id,
            consent_revision=binding.consent_revision,
            connection_authorization_ref=ConnectionAuthorizationRef(
                connection_id=request.connection_id,
                target_fingerprint=request.target_fingerprint,
                purpose=request.purpose,
                scope_version=request.scope_version,
                verified_connection_grant_id=None,
            ),
            security_revision=request.security_revision,
            credential_version=request.credential_version,
            scope_version=request.scope_version,
            source_scope_digest=recomputed,
            purpose=request.purpose,
            target_fingerprint=request.target_fingerprint,
            attempt_id=request.attempt_id,
            operation_id=request.operation_id,
            owner_epoch=request.owner_epoch,
            run_epoch=request.run_epoch,
            authorized_at=authorized_at,
            outcome=DataAttemptOutcome.ALLOW,
        )
        try:
            await dao.claim_data_consent(request, claim)
        except AgentServiceError as exc:
            if exc.code is AgentErrorCode.POLICY_DENIED:
                return _receipt(
                    DataAttemptOutcome.DENY,
                    binding=binding,
                    revision=binding.consent_revision,
                    reason=exc.sanitized_message,
                )
            raise
        return _receipt(
            DataAttemptOutcome.ALLOW,
            binding=binding,
            revision=binding.consent_revision,
        )

    async def ensure_model_operation(
        self,
        *,
        user_scope: str,
        operation_id: str,
        execution_id: str,
        round_id: str,
        node_id: str,
    ) -> None:
        """确保本次模型调用的 operation 行存在（I43「先备后派发」）。

        幂等（DAO ``ON CONFLICT DO NOTHING``）：同一 ``operation_id``（= 模型调用
        身份）重放不新建事实；代次由 DAO 取 DB 权威值。DAO 缺失 → fail-closed
        ``PERSISTENCE_UNAVAILABLE``（不回退进程内派发身份）。
        """

        await self._resolve_agent_dao().ensure_model_operation(
            user_scope=user_scope,
            operation_id=operation_id,
            execution_id=execution_id,
            round_id=round_id,
            node_id=node_id,
        )
