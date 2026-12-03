"""AI 用量落账 Recorder（S3，ADR-0014 §6.1/§10，方案 D6）。

职责：Executor 与账本 DAO 之间的唯一落账边界——
- ``observe_usage``：适配器返回前同步转移不可变用量快照，按 attempt_id 幂等；
  F33 修订语义：同 attempt 后续观察携带更大 ``usage_revision`` 时作为修订接收
  （覆盖快照 + 推进水位 + 刷新窗口），重复 / 乱序旧修订（revision ≤ 水位）幂等忽略；
- ``mark_dispatched`` / ``submit_terminal``：每次落账 ``wait_for`` 限时（默认 5s），
  失败/超时/引擎不可用一律降级为 ``persisted=False`` + 脱敏错误码，缺失不伪装（R21）；
- F33：``usage_revision`` 不再固定 1——结算按 per-attempt 修订水位推进（窗口内
  新修订经 DAO 水位差额落账，不双计），窗口截止（``usage_window_expires_at``）
  由本层真实计算持久化（修复前恒 None，DAO 关闭条件对 NULL 永不成立）；
- 60s 用量窗口惰性扫描（无后台 timer）：``submit_terminal`` 顺带批量收口到期窗口
  （DAO ``close_expired_usage_windows``，含重启后遗留与 NULL 历史行兜底），
  **确认关闭才移除内存扫描项**（收口失败保留下轮重试）；
- F20：``submit_terminal`` 落账失败（persisted=False）不丢弃观察——可恢复失败
  （账本不可用 / 超时）的终态记录进入**有界内存重试队列**，挂靠后续成功落账
  与 ``aclose`` 重放（成功或确认不可恢复才移除，防双计由 DAO usage_revision
  水位兜底）；``aclose`` 停机前全量 flush（失败如实告警，R21 不伪装已结算）；
- ``dao_provider`` 惰性解析账本 DAO（engine 未就绪 → ``DB_UNAVAILABLE``）。

用量落账不阻塞推理主链路：所有 DAO 异常在本层收敛为 PersistenceOutcome。
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any
from collections.abc import Callable

from data.persistence.daos.base_dao import EngineDisposedError
from core.model_management_types import (
    BudgetReservation,
    NormalizedLLMUsage,
    PersistenceOutcome,
)
from services.ai_service.connection_pricing import compute_cost_cny, pricing_from_metadata

logger = logging.getLogger(__name__)

# 默认单次落账限时（秒）：账本不可用时快速降级，不拖垮推理链路
_DEFAULT_SETTLE_TIMEOUT_S = 5.0
# 用量确认窗口（秒）：终态落账后仍允许迟到修订推进的时间窗（§10）
_DEFAULT_WINDOW_SECONDS = 60.0

_DB_UNAVAILABLE = "DB_UNAVAILABLE"
_DB_SETTLE_TIMEOUT = "DB_SETTLE_TIMEOUT"
# 预留被拒（F16）：try_reserve 返回 None = 余额不足 **或** owner 失权（D2/D3+F23
# 语义统一按「不可派发」处置，DAO 层不可区分，错误码合并表达）。
_RESERVE_REJECTED = "RESERVE_REJECTED"
# D13-005：限额已配置但金额未知（价格 / 用量不可估算）——预算门无法判定，
# fail-closed 拒绝，不静默降级为不占预算的 usage_only。
_RESERVE_AMOUNT_UNKNOWN = "RESERVE_AMOUNT_UNKNOWN"
# T-06：operation 行缺失 / 不可更新——费用投影引用无法落库（非 owner 失权，
# 独立错误码避免把「行缺失」误报为失权）。
_OPERATION_ROW_MISSING = "OPERATION_ROW_MISSING"

# F20：可恢复失败错误码（保留重放）。其余错误码确认为不可恢复——
# METADATA_INCOMPLETE：重放无新元数据来源（观察 / 记录不可变）；
# OWNER_LEASE_LOST：DAO 返回 False = 旧修订或已结算（事实已在账本）或缺行
# 无活跃预留背书（F23 确定性拒绝），重放结果不变。
_RETAINABLE_ERROR_CODES = frozenset({_DB_UNAVAILABLE, _DB_SETTLE_TIMEOUT})
# F20：结算失败重试队列上限（有界内存；溢出 FIFO 逐出最旧并如实告警，R21）
_MAX_PENDING_SETTLE = 64
# F20：单次挂靠重放上限（无后台 timer，D6；限制单次 submit_terminal 追加延迟）
_MAX_DRAIN_PER_SWEEP = 8
# F20：重放指数退避（2s 起 ×2 递增，上限 30s；防止账本抖动时高频无效重试）
_RETRY_BACKOFF_BASE_S = 2.0
_RETRY_BACKOFF_CAP_S = 30.0
# D06-02：指数截断（2^0..2^10 × 2s 已达上限 30s）——无上限时 attempts 达 1025
# （2 ** 1024）float 转换抛 OverflowError，后续落账全部中断
_RETRY_BACKOFF_MAX_EXPONENT = 10


def _naive_utc_now() -> datetime.datetime:
    """F33：窗口截止域时钟缺省实现——naive UTC 墙钟（与 DAO 侧
    ``now() AT TIME ZONE 'UTC'`` 同域，时间列统一 naive UTC 惯例）。"""
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


@dataclass(frozen=True, slots=True)
class ReservationOutcome:
    """预算预留结果（F16）：封装 DAO ``try_reserve`` 的三态。

    - ``persisted=True`` + ``reservation`` 非 None：预留成功（月锁内原子登记）；
    - ``persisted=True`` + ``reservation=None``（``error_code=RESERVE_REJECTED``）：
      预算门拒绝（余额不足）或 owner 失权（F23 rowcount 贯穿检查），调用方
      统一按「不可派发」处置（D5：费用型零出站）；
    - ``persisted=False``：账本不可用 / 超时（脱敏错误码），费用型同样零出站。
    """

    persisted: bool
    error_code: str | None = None
    reservation: BudgetReservation | None = None


@dataclass(frozen=True, slots=True)
class AttemptUsageObservation:
    """一次尝试的用量观察（适配器返回前同步转移的不可变快照）。

    ``usage_revision``（F33）：修订序号——首次观察缺省 1；窗口内迟到修订由
    修订源显式递增（2, 3, ...），Recorder 按 per-attempt 水位单调接收（R22），
    重复 / 乱序旧修订（≤ 水位）幂等忽略，防双计由 DAO 既有 revision 水位兜底。
    """

    attempt_id: str
    invocation_id: str
    usage: NormalizedLLMUsage | None
    actual_model: str | None
    metadata: dict[str, Any]
    usage_revision: int = 1


@dataclass(frozen=True, slots=True)
class AttemptTerminalRecord:
    """尝试终态记录：由 Executor 收敛提交（§6.1）。

    ``reservation_id``（F16）：该尝试绑定的预算预留 ID——非 None 时 DAO 结算
    同事务将预留转换为 ``settled``（F22 预留转换），且 attempt 行缺失时的
    补记以该活跃预留为背书（F23 fencing）；None = 无预留（usage_only 降级 /
    预留未建立），结算行为与既有完全一致。

    ``metadata``（F18）：无用量观察（obs 缺失）终态的落账元数据回退来源——
    适配器异常 / 授权失败等失败路径没有 ``observe_usage`` 先行，终态需自带
    归属月 / retry_index / 连接身份等结算参数，否则被 METADATA_INCOMPLETE
    守卫阻断，该次尝试的失败事实与预留收敛不可达账本。有观察时观察元数据
    仍为权威（本字段内容与其同源一致）。

    ``insert_if_missing``（T-04）：``False`` = attempt 行缺失时只转换预留
    （settled），**不得**以预留背书补写 attempt 行——严格路径（Agent 聊天回合）
    的尝试登记只能由显式 ``begin_attempt`` 写入；默认 ``True`` 保持既有
    旧直推链 F23 补记语义。
    """

    attempt_id: str
    invocation_id: str
    status: str
    usage: NormalizedLLMUsage | None
    error_code: str | None
    duration_ms: float | None
    reservation_id: str | None = None
    actual_model: str | None = None
    metadata: dict[str, Any] | None = None
    insert_if_missing: bool = True


@dataclass(frozen=True, slots=True)
class _PendingSettle:
    """F20 结算失败保留条目：原始终态记录 + 重试退避状态（不可变快照）。

    ``record`` 保留 executor 提交的原始终态（含 reservation_id），重放语义与
    首次提交完全一致；``attempts`` 驱动指数退避；``next_retry_at`` 为下次重放
    的单调时刻（重放仅处理到期条目）。
    """

    record: AttemptTerminalRecord
    attempts: int
    next_retry_at: float


class UsageRecorder:
    """用量落账边界（DI 单实例；owner Task 强引用由 Executor 侧持有）。"""

    def __init__(
        self,
        *,
        dao_provider: Callable[[], Any],
        clock: Callable[[], float] = time.monotonic,
        settle_timeout_s: float = _DEFAULT_SETTLE_TIMEOUT_S,
        window_seconds: float = _DEFAULT_WINDOW_SECONDS,
        max_pending_settle: int = _MAX_PENDING_SETTLE,
        wall_clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self._dao_provider = dao_provider
        self._clock = clock
        self._settle_timeout_s = settle_timeout_s
        self._window_seconds = window_seconds
        self._max_pending_settle = max_pending_settle
        # F33：窗口截止域时钟（naive UTC 墙钟，与 DAO 侧 now() AT TIME ZONE 'UTC'
        # 同域）——内存扫描判定与持久化截止（usage_window_expires_at）判定一致，
        # 避免 monotonic / 墙钟跨域导致「内存已到期而 DB 未关闭」的滞留偏差。
        self._wall_clock: Callable[[], datetime.datetime] = wall_clock if wall_clock is not None else _naive_utc_now
        # attempt_id → 不可变用量快照（首次观察建档；修订观察经水位单调覆盖）
        self._observations: dict[str, AttemptUsageObservation] = {}
        # F33：attempt_id → 修订水位（R22 单调；结算 revision 依此推进，不再固定 1）
        # NOTE(lazy): 运行期不做逐窗口水位回收（仅成功 aclose 时全量清空）.
        # ceiling: 条目数 = 停机前历史 attempt 总量（每条目 str + int，千次尝试约 KB 级）.
        # upgrade: 核实 DAO 已关闭窗口的修订拒绝契约（usage_window_closed_at 是否参与
        # settle_attempt_usage 拒绝判定）后改为窗口确认关闭时逐项移除；或长期持有
        # Recorder 的进程实测水位内存增长显著时.
        self._revision_watermarks: dict[str, int] = {}
        # attempt_id → 窗口到期墙钟时刻（惰性扫描用；F33 起与持久化截止同域）
        self._windows: dict[str, datetime.datetime] = {}
        # F20：结算失败保留队列（插入序 = 首次失败序，FIFO 逐出最旧）
        self._pending_settle: OrderedDict[str, _PendingSettle] = OrderedDict()
        self._closed = False

    # ------------------------------------------------------------------
    # 用量观察（D6：同步转移；F33 修订按水位单调接收）
    # ------------------------------------------------------------------

    def observe_usage(self, observation: AttemptUsageObservation) -> None:
        """适配器返回前同步持有用量快照。

        F33 修订语义：同 attempt 首次观察建档；后续观察携带更大
        ``usage_revision`` 时作为修订接收（覆盖快照 + 推进水位 + 刷新窗口）；
        重复 / 乱序旧修订（revision ≤ 水位）幂等忽略——不回退已接收的最新事实
        （R22：水位写入单调，乱序最终值保持最大）。
        """
        watermark = self._revision_watermarks.get(observation.attempt_id)
        if watermark is not None and observation.usage_revision <= watermark:
            return
        # 浅拷贝 metadata：转移后调用方修改原 mapping 不影响已观察数据
        self._observations[observation.attempt_id] = AttemptUsageObservation(
            attempt_id=observation.attempt_id,
            invocation_id=observation.invocation_id,
            usage=observation.usage,
            actual_model=observation.actual_model,
            metadata=dict(observation.metadata),
            usage_revision=observation.usage_revision,
        )
        self._revision_watermarks[observation.attempt_id] = observation.usage_revision
        # 首次建档与修订均登记 / 刷新确认窗口（修订后仍有完整确认期）
        self._windows[observation.attempt_id] = self._wall_clock() + datetime.timedelta(seconds=self._window_seconds)

    def pending_observation_count(self) -> int:
        return len(self._observations)

    @property
    def settle_timeout_s(self) -> float:
        """单次落账限时（秒）：供上层取消边界清理预算推导（F19-003）。

        清理预算必须 ≥ 本超时 + 余量，否则会在落账完成前取消它（记录既未
        落账也未进入重放队列）。
        """
        return self._settle_timeout_s

    def observed_usage(self, attempt_id: str) -> dict[str, Any] | None:
        obs = self._observations.get(attempt_id)
        if obs is None:
            return None
        # 平铺视图：metadata 键与标准字段同层，便于调用方直读
        view: dict[str, Any] = {
            "attempt_id": obs.attempt_id,
            "invocation_id": obs.invocation_id,
            "usage": obs.usage,
            "actual_model": obs.actual_model,
        }
        view.update(obs.metadata)
        view["metadata"] = dict(obs.metadata)
        return view

    # ------------------------------------------------------------------
    # 父请求建立与预算预留（F16：场景链父子账目入口）
    # ------------------------------------------------------------------

    async def ensure_invocation(
        self,
        *,
        invocation_id: str,
        scenario_id: str,
        trigger: str,
        owner_session_id: str,
        owner_epoch: int,
        owner_lease_expires_at: Any,
        budget_policy_snapshot: dict[str, Any] | None,
        run_id: str | None = None,
    ) -> PersistenceOutcome:
        """建立 / 幂等复用父请求行（F16，先于候选遍历——零尝试请求亦可查）。

        账本不可用 / 超时收敛为 ``persisted=False``（不伪装已建立，R21）；
        费用型候选随后的预算预留同样失败 → 零派发（D5），语义自洽。
        ``run_id``（R2-I05）为调用方业务批次身份（如股票研究请求的
        ``operation_id``），随父请求落库后按批次查回全部单股研究请求费用事实。
        """

        async def _run() -> bool:
            dao = self._dao_provider()
            if dao is None:
                raise _DaoUnavailable()
            return bool(
                await dao.create_invocation(
                    invocation_id=invocation_id,
                    scenario_id=scenario_id,
                    trigger=trigger,
                    owner_session_id=owner_session_id,
                    owner_epoch=owner_epoch,
                    owner_lease_expires_at=owner_lease_expires_at,
                    budget_policy_snapshot=budget_policy_snapshot,
                    run_id=run_id,
                )
            )

        return await self._guarded_outcome(_run, db_timeout_code=_DB_SETTLE_TIMEOUT)

    async def try_reserve(
        self,
        *,
        invocation_id: str,
        scenario_id: str,
        task_id: str,
        trigger: str,
        month: str,
        reservation_id: str,
        attempt_id: str | None,
        candidate_index: int,
        retry_index: int,
        amount_cny: str | None,
        budget_limit_cny: str | None,
        budget_policy_snapshot: dict[str, Any] | None,
        owner_session_id: str,
        owner_epoch: int,
        owner_lease_expires_at: Any,
    ) -> ReservationOutcome:
        """逐实际尝试原子预算预留（F16，D3 月锁内原子）。

        ``amount_cny`` 非 None 且 ``budget_limit_cny`` 非 None 时执行预算门
        判定（已结算 + 在途 + 本次 > 上限 → 拒绝）；两者均 None（usage_only）
        时仅登记 NULL 金额预留（不占预算）。

        D13-005：``budget_limit_cny`` 非 None 而 ``amount_cny`` 为 None（价格 /
        用量不可估算）时**拒绝预留**（``RESERVE_AMOUNT_UNKNOWN``）——DAO 预算门
        仅在双非 None 时判定，放行等于无上限消耗，不得静默降级 usage_only。
        返回 :class:`ReservationOutcome` 三态（见其 docstring），调用方按费用型 /
        usage_only 各自语义处置。
        """

        if budget_limit_cny is not None and amount_cny is None:
            # D13-005：限额已配置但单次金额未知 = 预算不可判定，fail-closed。
            # 零 DB 副作用（不登记不占预算的 NULL 金额预留），原因可观测（R21）。
            logger.warning(
                "[UsageRecorder] reserve rejected: budget limit configured but amount unestimable "
                "(invocation=%s..., scenario=%s)",
                invocation_id[:8],
                scenario_id,
            )
            return ReservationOutcome(persisted=True, error_code=_RESERVE_AMOUNT_UNKNOWN, reservation=None)

        async def _run() -> BudgetReservation | None:
            dao = self._dao_provider()
            if dao is None:
                raise _DaoUnavailable()
            return await dao.try_reserve(
                invocation_id=invocation_id,
                scenario_id=scenario_id,
                task_id=task_id,
                trigger=trigger,
                month=month,
                reservation_id=reservation_id,
                attempt_id=attempt_id,
                candidate_index=candidate_index,
                retry_index=retry_index,
                amount_cny=amount_cny,
                budget_limit_cny=budget_limit_cny,
                budget_policy_snapshot=budget_policy_snapshot,
                owner_session_id=owner_session_id,
                owner_epoch=owner_epoch,
                owner_lease_expires_at=owner_lease_expires_at,
                lease_expires_at=owner_lease_expires_at,
            )

        result = await self._guarded_run(_run, db_timeout_code=_DB_SETTLE_TIMEOUT)
        if isinstance(result, _GuardedFailure):
            return ReservationOutcome(persisted=False, error_code=result.error_code)
        if result is None:
            # F23：None = 余额不足或 owner 失权（不返回非持久预留），统一「不可派发」
            return ReservationOutcome(persisted=True, error_code=_RESERVE_REJECTED, reservation=None)
        return ReservationOutcome(persisted=True, error_code=None, reservation=result)

    # ------------------------------------------------------------------
    # 派发绑定（D4 owner 条件写入的落账包装）
    # ------------------------------------------------------------------

    async def mark_dispatched(
        self,
        *,
        invocation_id: str,
        reservation_id: str | None,
        owner_session_id: str,
        owner_epoch: int,
    ) -> PersistenceOutcome:
        """绑定派发（预留 reserved→dispatched）：账本不可用/失权均不伪装成功
        （D5 调用方据 persisted 处置）。不建立实际尝试记录（方案 §6.2 步骤 3）。"""

        async def _run() -> bool:
            dao = self._dao_provider()
            if dao is None:
                raise _DaoUnavailable()
            return bool(
                await dao.mark_dispatched(
                    invocation_id=invocation_id,
                    reservation_id=reservation_id,
                    owner_session_id=owner_session_id,
                    owner_epoch=owner_epoch,
                )
            )

        return await self._guarded_outcome(_run, db_timeout_code=_DB_SETTLE_TIMEOUT)

    async def begin_attempt(
        self,
        *,
        attempt_id: str,
        invocation_id: str,
        configured_model: str,
        attempt_row: dict[str, Any] | None = None,
        owner_session_id: str | None = None,
        owner_epoch: int | None = None,
    ) -> PersistenceOutcome:
        """建立实际尝试记录（方案 §6.2 步骤 4：真正进入适配器执行时调用）。

        幂等（ON CONFLICT DO NOTHING）：同一次写账的持久化重放沿用已绑定身份；
        外部真实重试（新的实际调用）由调用方生成新 attempt 身份（F18），
        不共用。
        ``owner_session_id`` / ``owner_epoch`` 齐传启用 F23 owner 身份强门
        （失权 owner 不得建立新的 attempt 事实）。

        必需登记语义（DD SQ-02 / F27「必需记录失败 0 出站」）：
        ``persisted=True`` = 尝试行已建立（新建或幂等沿用，登记结果取 DAO
        真实返回，不硬编码成功）；``persisted=False``（账本不可用 / 超时 /
        owner 失权）= **不可登记**——调用方必须零出站并明确失败，不得降级
        为进程内继续执行（出站无账本事实背书即违反必需登记契约）。
        """

        async def _run() -> bool:
            dao = self._dao_provider()
            if dao is None:
                raise _DaoUnavailable()
            return bool(
                await dao.insert_attempt(
                    attempt_id=attempt_id,
                    invocation_id=invocation_id,
                    configured_model=configured_model,
                    attempt_row=attempt_row,
                    owner_session_id=owner_session_id,
                    owner_epoch=owner_epoch,
                )
            )

        return await self._guarded_outcome(_run, db_timeout_code=_DB_SETTLE_TIMEOUT)

    async def record_operation_ledger_refs(
        self,
        *,
        user_scope: str,
        operation_id: str,
        invocation_id: str,
        attempt_ids: tuple[str, ...] = (),
    ) -> PersistenceOutcome:
        """把模型 operation 行的原账本引用写回（T-06：费用投影接线）。

        ``persisted=True`` = 引用已落库（费用投影可经 operation 行反查原账本）；
        ``persisted=False`` = 引用不可核（账本不可用 / 超时 / 无该 operation 行）——
        调用方必须零出站并明确失败，不得把「无引用」当成「无费用」（R21）。
        """

        async def _run() -> bool:
            dao = self._dao_provider()
            if dao is None:
                raise _DaoUnavailable()
            return bool(
                await dao.record_operation_ledger_refs(
                    user_scope=user_scope,
                    operation_id=operation_id,
                    invocation_id=invocation_id,
                    attempt_ids=attempt_ids,
                )
            )

        result = await self._guarded_run(_run, db_timeout_code=_DB_SETTLE_TIMEOUT)
        if isinstance(result, _GuardedFailure):
            return PersistenceOutcome(persisted=False, error_code=result.error_code)
        # False 与 owner 失权无关：语义 = operation 行缺失/不可更新，独立错误码
        return PersistenceOutcome(persisted=bool(result), error_code=None if result else _OPERATION_ROW_MISSING)

    # ------------------------------------------------------------------
    # 终态落账（§10：迟到差额幂等整体推进由 DAO 保证）
    # ------------------------------------------------------------------

    async def submit_terminal(self, record: AttemptTerminalRecord) -> PersistenceOutcome:
        """终态落账：usage 缺失标 unavailable（R21），顺带惰性扫描到期窗口。

        F17：成本在此计算——usage 确定后按 metadata 携带的连接计价冻结快照
        （executor 连接解析点冻结）经 ``connection_pricing.compute_cost_cny``
        以 Decimal 计算，cost 与 usage 同源（观察时点计价会在重试场景与成功
        attempt 的用量失配）。不可计价（usage_only / 配置缺失 / 单价或用量
        未知）→ ``cost_cny=None``（未知语义直通，R21 禁止填 0 伪装）；唯一
        合法零 = 价格事实为 0（免费，已知零）。

        F20：落账失败（persisted=False）不丢弃观察——可恢复失败（账本不可用 /
        超时）进入有界重试队列待重放；不可恢复失败（METADATA_INCOMPLETE /
        OWNER_LEASE_LOST）确认丢弃并如实告警。返回值语义不变（R21 诚实）。

        F19-003：落账被取消（上层取消边界清理预算耗尽 / 停机取消）同样不丢弃
        终态事实——记录进入待重放队列（下一次成功落账时按 revision 水位幂等
        重放），CancelledError 仍裸传播（R2）。
        """
        try:
            outcome = await self._settle_record(record)
        except asyncio.CancelledError:
            self._retain(record)
            raise
        if outcome.persisted:
            self._observations.pop(record.attempt_id, None)
            # F20：同 attempt 迟到重提交成功（如 F19 executor 幂等重提交）→
            # 保留条目一并清除（事实已落账，无需重放）
            self._pending_settle.pop(record.attempt_id, None)
        elif outcome.error_code in _RETAINABLE_ERROR_CODES:
            self._retain(record)
        else:
            # F20：不可恢复失败确认丢弃（原实现无条件 pop 观察即丢数据）——
            # 重试无新事实来源（METADATA_INCOMPLETE）或事实已在账本（
            # OWNER_LEASE_LOST = DAO False = 旧修订或已结算 / 无背书确定性拒绝）
            self._observations.pop(record.attempt_id, None)
            logger.warning(
                "[UsageRecorder] terminal settle not recoverable (%s), dropping observation attempt=%s...",
                outcome.error_code,
                record.attempt_id[:8],
            )
        # 终态进入用量确认窗口（未 observe 的直接登记；修订路径 observe 已刷新，
        # setdefault 不重置），随后惰性批量收口到期项
        self._windows.setdefault(
            record.attempt_id, self._wall_clock() + datetime.timedelta(seconds=self._window_seconds)
        )
        # F20：本次落账成功 = 账本刚证明可达，顺带重放历史失败条目（无后台 timer，D6）
        if outcome.persisted and self._pending_settle:
            await self._drain_pending_settle()
        await self._scan_expired_windows()
        return outcome

    async def _settle_record(self, record: AttemptTerminalRecord) -> PersistenceOutcome:
        """单条终态结算（F20 自 submit_terminal 提取，供失败重放 / 停机 flush 复用）。

        无副作用：不触碰观察缓冲 / 窗口登记 / 重试队列，仅执行 DAO 结算调用并
        收敛结果；观察元数据仍为权威来源。
        """
        obs = self._observations.get(record.attempt_id)
        # F33：修订水位——存在修订（>1）时修订快照为权威 usage 来源（record 是
        # 修订前提交的终态，其 usage 为旧事实）；无修订时 record 优先（F18/F19
        # 幂等重提交语义不变，revision 恒 1 由 DAO 水位防双计）。
        watermark = self._revision_watermarks.get(record.attempt_id, 0)
        usage = record.usage if record.usage is not None else (obs.usage if obs else None)
        if obs is not None and watermark > 1 and obs.usage is not None:
            usage = obs.usage
        if obs is not None:
            # 观察元数据为权威（适配器返回前同步转移的不可变快照）
            actual_model = obs.actual_model
            metadata = dict(obs.metadata)
        else:
            # F18：无观察终态（适配器异常 / 授权失败等失败路径）回退记录自带
            # 元数据——失败事实与预留收敛仍可达账本，不再被 METADATA_INCOMPLETE
            # 阻断（字段缺省 None 时行为与既有一致：仍按缺失拦截）
            actual_model = record.actual_model
            metadata = dict(record.metadata) if record.metadata is not None else {}
        # 缺失不伪装：无用量即 unavailable，禁止填 0（R21）
        usage_status = "reported" if usage is not None else "unavailable"
        # F17：按冻结计价快照 × 真实 usage 计算成本；无用量 → 不可计价（None）
        cost_cny = (
            compute_cost_cny(
                pricing_from_metadata(metadata.get("pricing")),
                usage,
                encoder_input_tokens=metadata.get("encoder_input_tokens"),
            )
            if usage is not None
            else None
        )
        # 归属月缺失 = observe 未先行（编程契约违规），不进账本也不误报 DB 超时
        if not metadata.get("month"):
            logger.warning(
                "[UsageRecorder] submit_terminal without observation metadata (attempt=%s...)",
                record.attempt_id[:8],
            )
            return PersistenceOutcome(persisted=False, error_code="METADATA_INCOMPLETE")

        async def _run() -> bool:
            dao = self._dao_provider()
            if dao is None:
                raise _DaoUnavailable()
            return bool(
                await dao.settle_attempt_usage(
                    attempt_id=record.attempt_id,
                    invocation_id=record.invocation_id,
                    status=record.status,
                    usage_status=usage_status,
                    usage=usage,
                    # F33：按修订水位推进（不再固定 1）——窗口内新修订经 DAO
                    # revision 水位差额落账；幂等重提交水位不变，防双计不变。
                    # 无观察失败路径（水位 0）回落首结算语义 1。
                    usage_revision=max(watermark, 1),
                    error_code=record.error_code,
                    duration_ms=record.duration_ms,
                    cost_cny=cost_cny,
                    actual_model=actual_model,
                    connection_id=metadata.get("connection_id", ""),
                    connection_revision=int(metadata.get("connection_revision", 0)),
                    adapter_kind=metadata.get("adapter_kind", "litellm_chat"),
                    configured_model=metadata.get("configured_model", actual_model or ""),
                    scenario_id=metadata.get("scenario_id", ""),
                    task_id=metadata.get("task_id", ""),
                    trigger=metadata.get("trigger", "manual"),
                    candidate_index=int(metadata.get("candidate_index", 0)),
                    retry_index=int(metadata.get("retry_index", 0)),
                    security_revision=int(metadata.get("security_revision", 0)),
                    month=metadata.get("month", ""),
                    encoder_input_tokens=metadata.get("encoder_input_tokens"),
                    text_count=metadata.get("text_count"),
                    # F33：窗口截止由本层真实计算持久化（修复前 metadata 透传恒
                    # None → DAO 关闭条件对 NULL 永不成立，窗口永久滞留未关闭）
                    usage_window_expires_at=self._wall_clock() + datetime.timedelta(seconds=self._window_seconds),
                    usage_fingerprint=metadata.get("usage_fingerprint"),
                    reservation_id=record.reservation_id,
                    insert_if_missing=record.insert_if_missing,
                )
            )

        return await self._guarded_outcome(_run, db_timeout_code=_DB_SETTLE_TIMEOUT)

    def _retain(self, record: AttemptTerminalRecord) -> None:
        """F20 结算失败条目入有限重试队列（溢出 FIFO 逐出最旧并如实告警，R21）。

        同 attempt 重复失败（如 F19 幂等重提交同样失败）沿用既有条目的失败
        次数推进退避，不重复占位。
        """
        existing = self._pending_settle.get(record.attempt_id)
        attempts = 1 if existing is None else existing.attempts + 1
        if existing is None:
            while self._pending_settle and len(self._pending_settle) >= self._max_pending_settle:
                evicted_id, _evicted = self._pending_settle.popitem(last=False)
                self._observations.pop(evicted_id, None)
                logger.warning(
                    "[UsageRecorder] settle retry queue full (%d): dropping oldest unresolved usage fact attempt=%s...",
                    self._max_pending_settle,
                    evicted_id[:8],
                )
        exponent = min(attempts - 1, _RETRY_BACKOFF_MAX_EXPONENT)
        backoff = min(_RETRY_BACKOFF_BASE_S * (2**exponent), _RETRY_BACKOFF_CAP_S)
        self._pending_settle[record.attempt_id] = _PendingSettle(
            record=record,
            attempts=attempts,
            next_retry_at=self._clock() + backoff,
        )

    async def _drain_pending_settle(self) -> None:
        """F20 顺带重放：重试队列中退避到期的条目逐条重试（无后台 timer，D6）。

        分支语义与 ``submit_terminal`` 对齐（D06-02）：仅可恢复失败
        （``_RETAINABLE_ERROR_CODES``）重新入队；不可恢复错误（如
        ``OWNER_LEASE_LOST`` 事实已在账本 / 确定性拒绝）出队并如实告警——
        修复前无条件重排让不可恢复条目永久占满队列并 FIFO 挤出可恢复记录。

        取消安全（R2）：不预先移除条目——CancelledError 中途到达时未处理条目
        保留在队列；并发 / 重复重放由 DAO usage_revision 水位幂等兜底（F19 防双计）。
        """
        # NOTE(lazy): 重放挂靠成功落账而非独立后台任务（与 D6 无后台 timer 惯例一致）.
        # ceiling: 单轮 _MAX_DRAIN_PER_SWEEP 条 × settle_timeout_s，且仅在当前落账刚成功的时刻发生；
        # 当前记录先于重放落定，取消仅中断重放（条目保留）.
        # upgrade: 实测落账延迟影响推理链路 P95 或取消清理超时率上升时，改为独立后台任务重放.
        now = self._clock()
        due = [aid for aid, pending in self._pending_settle.items() if pending.next_retry_at <= now]
        for attempt_id in due[:_MAX_DRAIN_PER_SWEEP]:
            pending = self._pending_settle.get(attempt_id)
            if pending is None:
                continue
            outcome = await self._settle_record(pending.record)
            if outcome.persisted:
                self._pending_settle.pop(attempt_id, None)
                self._observations.pop(attempt_id, None)
            elif outcome.error_code in _RETAINABLE_ERROR_CODES:
                self._retain(pending.record)
            else:
                # D06-02：不可恢复重放失败与 submit_terminal 同分支处理——
                # 重试结果不变（事实已在账本 / 确定性拒绝 / 无新事实来源），
                # 出队防 64 槽饿死，如实告警不伪装
                self._pending_settle.pop(attempt_id, None)
                self._observations.pop(attempt_id, None)
                logger.warning(
                    "[UsageRecorder] pending settle not recoverable (%s), dropping attempt=%s...",
                    outcome.error_code,
                    attempt_id[:8],
                )

    async def _scan_expired_windows(self) -> None:
        """惰性扫描：批量收口到期用量窗口（无后台 timer，D6）。

        F33：改为 DAO 批量收口（``close_expired_usage_windows``）——单条 UPDATE
        关闭**全部**到期未关闭窗口，同时覆盖重启后内存登记已失的遗留行与修复前
        NULL 截止的历史行（恢复扫描语义）；**确认关闭（SQL 成功执行）才移除内存
        到期项**，失败保留下轮重试（修复前先 pop 后 close，失败即永久滞留未关闭）。
        内存窗口与持久化截止同域（墙钟），到期判定一致。
        """
        dao = self._dao_provider()
        if dao is None:
            return
        try:
            await asyncio.wait_for(dao.close_expired_usage_windows(), timeout=self._settle_timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[UsageRecorder] close_expired_usage_windows failed: %s", type(e).__name__)
            return
        # 收口成功 = DB 侧所有到期未关闭行已确认关闭 → 移除内存已到期项
        # （未到期项保留——保护期内的窗口不得提前关闭，其截止已持久化，
        # 重启后仍由下次启动的批量收口按期关闭）
        now = self._wall_clock()
        for attempt_id in [aid for aid, expires_at in self._windows.items() if expires_at <= now]:
            self._windows.pop(attempt_id, None)

    # ------------------------------------------------------------------
    # 关闭兜底（D6：aclose 成功后幂等；F20 停机前全量 flush；取消保留事实可重试）
    # ------------------------------------------------------------------

    async def aclose(self) -> None:
        """停机兜底（F20）：全量 flush 未落账事实后再清理缓冲（顺序关闭协议）。

        ``_closed`` 只表示「flush/关闭完成」：完成标记位于 flush 之后的最终清理
        块（该块无 await，不可被取消打断）。flush 被 CancelledError 打断时取消
        传播不吞（R2），完成标记与缓冲清空均不发生——未落账事实保留在内存缓冲
        并明确告警，下次顺序 aclose 重试 flush（重放原始失败队列与未结算观察；
        重试失败仍保留并告警，R21 不伪装已结算、不宣称 DB 未确认数据已落账）。
        S-UREC-02：成功关闭的最终清理块同步回收修订水位（``_revision_watermarks``）
        ——已入账事实的防双计由 DAO 侧 ``accounted_usage_revision`` 持久水位兜底
        （旧修订重放被拒绝），内存水位无长期保留价值，随其余缓冲一并清空；
        运行期逐窗口回收不在本次范围（见 ``_revision_watermarks`` 处 NOTE(lazy)）。
        成功关闭后二次 aclose 幂等返回，不新增写账（尽力而为不变：flush 内失败
        仍如实告警后随最终清理释放，留痕见日志）。

        并发语义：本实现为顺序关闭协议（shutdown cleanup 回调按序调用），**不是**
        并发 aclose 的序列化协议——并发关闭归属尚待 shutdown 依赖复核（S-UREC-01）。
        """
        if self._closed:
            return
        try:
            await self._flush_before_close()
        except asyncio.CancelledError:
            logger.warning(
                "[UsageRecorder] aclose flush cancelled: %d observation(s) / %d retained "
                "settle(s) kept in memory for retry at next aclose",
                len(self._observations),
                len(self._pending_settle),
            )
            raise
        self._observations.clear()
        self._pending_settle.clear()
        self._windows.clear()
        self._revision_watermarks.clear()
        self._closed = True

    async def _flush_before_close(self) -> None:
        """停机前全量 flush（F20），顺序：

        ① 重放保留队列——原始终态记录（status / reservation_id 语义最完整）；
        ② 从未提交终态的观察合成 ``cancelled`` 终态补交——用量已观察 = 消费事实，
          停机中断 = 未完成事实，均非伪装（R21）；无预留转换（reservation_id
          不可知，预留经租约到期退出）；
        ③ 常规批量收口到期窗口（F33：未到期窗口的截止已持久化，跨重启由下次
          启动的惰性批量收口按期关闭，不再永久滞留——原 force 强关未到期窗口
          在 DAO expires 条件下本就不成立，行为等价且窗口保护跨重启延续）。
        """
        for attempt_id, pending in list(self._pending_settle.items()):
            outcome = await self._settle_record(pending.record)
            if outcome.persisted:
                self._pending_settle.pop(attempt_id, None)
                self._observations.pop(attempt_id, None)
            else:
                logger.warning(
                    "[UsageRecorder] aclose flush: retained settle still failed (%s), "
                    "usage fact dropped at shutdown attempt=%s...",
                    outcome.error_code,
                    attempt_id[:8],
                )
        for attempt_id, obs in list(self._observations.items()):
            if attempt_id in self._pending_settle:
                # ① 已对原始终态记录尽力重放且失败——不覆盖为合成 cancelled 二次结算
                continue
            if not obs.metadata.get("month"):
                logger.warning(
                    "[UsageRecorder] aclose flush: observation without month metadata, "
                    "usage fact dropped at shutdown attempt=%s...",
                    attempt_id[:8],
                )
                continue
            record = AttemptTerminalRecord(
                attempt_id=obs.attempt_id,
                invocation_id=obs.invocation_id,
                status="cancelled",
                usage=obs.usage,
                error_code=None,
                duration_ms=None,
                actual_model=obs.actual_model,
                metadata=dict(obs.metadata),
            )
            outcome = await self._settle_record(record)
            if outcome.persisted:
                self._observations.pop(attempt_id, None)
            else:
                logger.warning(
                    "[UsageRecorder] aclose flush: observation settle failed (%s), "
                    "usage fact dropped at shutdown attempt=%s...",
                    outcome.error_code,
                    attempt_id[:8],
                )
        await self._scan_expired_windows()

    # ------------------------------------------------------------------
    # 内部：受限落账 + 结果收敛
    # ------------------------------------------------------------------

    async def _guarded_run(self, coro_factory: Callable[[], Any], *, db_timeout_code: str) -> Any:
        """限时执行 DAO 调用：成功返回原始值，失败返回 :class:`_GuardedFailure` 哨兵
        （异常表单一来源，:meth:`_guarded_outcome` 与 :meth:`try_reserve` 共用）。"""
        try:
            return await asyncio.wait_for(coro_factory(), timeout=self._settle_timeout_s)
        except asyncio.CancelledError:
            raise
        except _DaoUnavailable:
            return _GuardedFailure(_DB_UNAVAILABLE)
        except EngineDisposedError:
            return _GuardedFailure(_DB_UNAVAILABLE)
        except TimeoutError:
            return _GuardedFailure(db_timeout_code)
        except Exception as e:
            logger.warning("[UsageRecorder] ledger write failed: %s", type(e).__name__)
            return _GuardedFailure(db_timeout_code)

    async def _guarded_outcome(self, coro_factory: Callable[[], Any], *, db_timeout_code: str) -> PersistenceOutcome:
        """限时执行 DAO 调用，异常/超时/不可用统一收敛为 PersistenceOutcome。"""
        result = await self._guarded_run(coro_factory, db_timeout_code=db_timeout_code)
        if isinstance(result, _GuardedFailure):
            return PersistenceOutcome(persisted=False, error_code=result.error_code)
        return PersistenceOutcome(persisted=bool(result), error_code=None if result else "OWNER_LEASE_LOST")


class _GuardedFailure:
    """受限落账失败哨兵（内部）：携带脱敏错误码，与 DAO 成功返回值显式区分。"""

    __slots__ = ("error_code",)

    def __init__(self, error_code: str) -> None:
        self.error_code = error_code


class _DaoUnavailable(RuntimeError):
    """dao_provider 返回 None（engine 未就绪 / 账本 DAO 未组装）。"""
