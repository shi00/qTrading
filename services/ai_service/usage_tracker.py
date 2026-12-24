"""LLM 云端调用累计成本追踪（review04 AI-03 完整版）。

把每次 LLM 调用的估算货币成本按月累计写入 ``app_state`` 表，支撑「本月累计 +
月度预算」的 UI 展示与超限软停。设计约定：

- 存储：``AppState`` 表，key 形如 ``ai_cost:{YYYYMM}``，value 为本月累计成本的
  **整数分**（pricing 计算的浮点元经 ``add_cost_cny`` / ``add_cost_cents`` 转分后累计，
  避免浮点误差）。``add_cost_cny`` 维护「本分以下余数」，跨批次/跨单股重试进位，
  不逐次舍入丢余数（D06-11）。
- 跨月轮换：key 含年月，进入新月自然落到新 key；旧月数据保留供历史参考。
- 原子累加：并发写（多策略/多批次）用 ``on_conflict_do_update`` 在 SQL 侧
  ``cast(value as bigint) + delta`` 递增，杜绝「读-改-写」竞态丢数（对抗审查修正）。
- S6 D6 写入口封口检查：每次写入在既有 ``engine.begin()`` 事务内、写入执行前
  先查同月封口行 ``ai_legacy_seal:{YYYYMM}``（与 AIUsageDao 封口行同表同键），
  命中即 raise ``LegacySealedError``（月度封口后基线冻结，不静默丢账 R21）；
  封口行缺失才执行原累加，竞态窗口由 DAO ``legacy_tail`` 尾写兜底。
- engine 注入：经 ``configure(engine)`` 注入，不反向依赖 ``CacheManager`` 单例
  （对抗审查修正）；未注入 engine 时读写均为 no-op（降级为不持久化，不阻断流程）。
- 单例：``@register_singleton`` + ``_reset_singleton`` 供测试隔离（R15）。
"""

from __future__ import annotations

import logging
import math
import threading
from datetime import date
from typing import Any
from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

from core.model_management_types import LegacySealedError
from data.persistence.models import AppState
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.sanitizers import DataSanitizer
from utils.singleton_registry import register_singleton

logger = logging.getLogger(__name__)

# app_state key 前缀；month key = f"{_AI_COST_KEY_PREFIX}:{YYYYMM}"。
_AI_COST_KEY_PREFIX = "ai_cost"
# 不可计价调用计数 key 前缀（AI-01）：模型不在 litellm 价格表时无法计价，
# 计数其 calls/tokens 以避免 "不可计量" 被呈现为 "零成本"（R21）。
_AI_UNPRICED_CALLS = "ai_unpriced_calls"
_AI_UNPRICED_TOKENS = "ai_unpriced_tokens"
# legacy 封口行 key 前缀（S6 D1/D6）：与 AIUsageDao 封口行同表同键约定
# （data 层禁入 services（R1），此处以 Final 常量对齐，勿改）。
_AI_LEGACY_SEAL_KEY_PREFIX = "ai_legacy_seal:"


def month_key(when: date) -> str:
    """生成某年月的成本累计 key（含年月，天然实现跨月轮换）。"""
    return f"{_AI_COST_KEY_PREFIX}:{when:%Y%m}"


def month_unpriced_calls_key(when: date) -> str:
    """生成某年月的不可计价调用次数 key。"""
    return f"{_AI_UNPRICED_CALLS}:{when:%Y%m}"


def month_unpriced_tokens_key(when: date) -> str:
    """生成某年月的不可计价 token 数 key。"""
    return f"{_AI_UNPRICED_TOKENS}:{when:%Y%m}"


def month_seal_key(when: date) -> str:
    """生成某年月的 legacy 封口行 key（S6 D6 写入口检查用，YYYYMM 紧凑形态）。"""
    return f"{_AI_LEGACY_SEAL_KEY_PREFIX}{when:%Y%m}"


def seal_month_iso(when: date) -> str:
    """生成封口记录口径的月份标识（``YYYY-MM``，与 DAO 封口记录 month 字段一致）。"""
    return f"{when:%Y-%m}"


async def _raise_if_month_sealed(conn: Any, when: date) -> None:
    """同事务封口检查（S6 D6 写入口）：命中封口行即 raise :class:`LegacySealedError`。

    与后续累加共用同一 conn / 同一事务（线性化观察）；封口行缺失才放行原累加，
    竞态窗口（SELECT 未命中后封口落库）由 DAO ``legacy_tail`` 尾写兜底（D5）。
    """
    result = await conn.execute(sa.select(AppState.config_value).where(AppState.config_key == month_seal_key(when)))
    if result.fetchone() is not None:
        raise LegacySealedError(seal_month_iso(when))


@register_singleton
class AIUsageTracker:
    """按月累计 LLM 调用成本（单位：分）的单例追踪器。

    线程模型：``engin`` 在 ``configure`` / ``__init__`` 中设置，之后只读；
    读写走 asyncpg（异步、事件循环线程安全），无需额外锁。成本为单调累加，
    天然满足 R22 单调性；跨月轮换由 key 含年月保证。
    """

    _instance = None
    _initialized = False
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
        return cls._instance

    def __init__(
        self,
        *,
        engine: Any | None = None,
        clock: Callable[[], date] | None = None,
    ):
        """可选注入 engine 与时钟（依赖注入，便于测试隔离）。

        Args:
            engine: 数据库引擎。为 None 时读写 no-op（未就绪或未注入）。
            clock: 可注入时钟，返回 ``date``，用于决定当前月份（默认 ``date.today``）。
        """
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            self._engine: Any = engine
            self._clock: Callable[[], date] = clock or date.today
            # D06-11：按月累计「不足 1 分的未落账余数」（单位：分，浮点）。
            # 逐批/逐次把元转分后直接四舍五入会丢弃 <0.5 分余数，低价模型小批与
            # 单股重试累计后账单系统性偏低甚至归零；此处保留余数供下次进位。
            self._cost_remainder_cents: dict[str, float] = {}
            self._initialized = True

    @classmethod
    def _reset_singleton(cls) -> None:
        """Reset singleton for testing only. NEVER call in production."""
        with cls._lock:
            cls._instance = None
            cls._initialized = False

    def configure(self, *, engine: Any | None = None) -> None:
        """注入数据库引擎（runtime 就绪后由调用方配置）。"""
        if engine is not None:
            self._engine = engine

    def _resolve_engine(self) -> Any:
        return self._engine

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def get_month_cost_cents(self, when: date | None = None) -> int:
        """读取某月累计成本（分）。engine 未注入或无记录时返回 0。"""
        engine = self._resolve_engine()
        if engine is None:
            return 0
        key = month_key(when or self._clock())
        try:
            async with engine.connect() as conn:
                result = await conn.execute(sa.select(AppState.config_value).where(AppState.config_key == key))
                row = result.fetchone()
                if row is None or row[0] is None:
                    return 0
                return int(row[0])
        except Exception as e:
            # R9 (UT-D1)：异常消息可能携带连接串凭据/敏感路径，先脱敏再入日志
            logger.debug("[AIUsageTracker] Failed to read key='%s': %s", key, DataSanitizer.sanitize_error(e))
            return 0

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def add_cost_cents(self, cents: int, when: date | None = None) -> None:
        """原子累加某月累计成本（分）。

        注入 engine 或较小时才写库；否则 no-op（不持久化，成本仅内存累计）。
        ``cents`` 为负时记录告警并忽略（成本不允许为负）。
        """
        engine = self._resolve_engine()
        if engine is None:
            return
        if cents < 0:
            logger.warning("[AIUsageTracker] Ignored negative cost delta: %s", cents)
            return
        if cents == 0:
            return
        base = when or self._clock()
        key = month_key(base)
        try:
            async with engine.begin() as conn:
                # S6 D6 写入口封口检查（同事务先读封口行 = 线性化观察）：已封口即
                # raise（不静默丢账，R21）；except LegacySealedError: raise 保证
                # 不落入下方 except Exception 日志分支被吞（LegacySealedError
                # 是「明确不可用」信号，非可降级故障）。
                await _raise_if_month_sealed(conn, base)
                stmt = pg_insert(AppState).values(config_key=key, config_value=str(cents))
                stmt = stmt.on_conflict_do_update(
                    index_elements=["config_key"],
                    set_={
                        "config_value": sa.cast(
                            sa.cast(AppState.config_value, sa.BigInteger) + cents,
                            sa.String,
                        ),
                        "updated_at": sa.func.now(),
                    },
                )
                await conn.execute(stmt)
        except LegacySealedError:
            raise
        except Exception as e:
            # R9 (UT-D1)：异常消息先经 DataSanitizer 脱敏再入日志（降级告警不携带明文凭据）
            logger.warning(
                "[AIUsageTracker] Failed to accumulate cost on key='%s': %s", key, DataSanitizer.sanitize_error(e)
            )

    async def add_cost_cny(self, cost_cny: float, when: date | None = None) -> int:
        """按「元」累加成本：分以下余数跨次进位，仅把整分落账（D06-11）。

        逐批/逐次 ``round(元 * 100)`` 会丢弃 <0.5 分余数，低价模型小批与单股重试
        累计后账单系统性偏低甚至归零（把「已计量成本」伪装成「零成本」，R21）。
        本入口维护**按月**的未落账余数（单位：分）：

        ``total = 余数 + cost_cny * 100`` → ``delta = floor(total + 0.5)``（四舍五入）
        → 余数前移为 ``total - delta``（可为负，属记账中正常的分以下偏差，长期自平衡）
        → ``delta > 0`` 时经 :meth:`add_cost_cents` 原子累加。

        并发安全：余数「读-改-写」之间无 ``await``，多批次/多任务共享同一 tracker
        实例时不会把同一份余数重复计费。跨月按 ``month_key`` 分桶，余数不跨月挪用。
        同一入口同时服务批量差量落账与单股重试落账，重试不会重置余数。

        Args:
            cost_cny: 本次耗用成本（元）。仅接受非 ``bool`` 的有限数值且不为负；
                ``None``/NaN/inf/负数/非数值一律拒绝，且不动余数（``0`` 为免费模型，
                运算后落账量为 0，不写库）。
            when: 归属月份基准日，缺省取注入时钟。

        Returns:
            本次实际落账的整数分。0 表示本次没有整分入账：余数未满 1 分（已累积待下次
            进位）、成本为 0/非法被拒绝，或未注入 engine（未持久化）。

        Raises:
            LegacySealedError: 该月已封口时由 :meth:`add_cost_cents` 透传（不静默丢账）。
        """
        if isinstance(cost_cny, bool) or not isinstance(cost_cny, (int, float)):
            logger.warning("[AIUsageTracker] Ignored non-numeric cost_cny: %r", cost_cny)
            return 0
        value = float(cost_cny)
        if not math.isfinite(value) or value < 0:
            # 非有限/负成本属异常数值：拒绝入账并保留余数原状（NaN 参与 floor 会抛错）。
            logger.warning("[AIUsageTracker] Ignored invalid cost_cny: %r", cost_cny)
            return 0
        if self._resolve_engine() is None:
            # 未注入 engine 时与 add_cost_cents 同语义（不持久化）；同时不推进余数，
            # 避免「未落账」被记成已消费，engine 就绪后仍可如实补记。
            return 0
        base = when or self._clock()
        key = month_key(base)
        total_cents = self._cost_remainder_cents.get(key, 0.0) + value * 100.0
        delta_cents = math.floor(total_cents + 0.5)
        # 先推进余数再 await（读-改-写之间不可有让步点，否则并发重复计同一余数）。
        self._cost_remainder_cents[key] = total_cents - delta_cents
        if delta_cents <= 0:
            return 0
        try:
            await self.add_cost_cents(delta_cents, base)
        except LegacySealedError:
            # 封口拒绝发生在 upsert 执行之前（该分必定未入账）：把已推进的分退回未落账
            # 余数，避免「已知未入账」被当成已计费（R21）。退回仍是同步读-改-写（对当前
            # 值自增），不覆盖并发更新；迟到结算由 DAO legacy_tail 兜底。
            self._cost_remainder_cents[key] = self._cost_remainder_cents.get(key, 0.0) + delta_cents
            raise
        return delta_cents

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def get_month_unpriced(self, when: date | None = None) -> tuple[int, int]:
        """读取某月不可计价调用次数与 token 数 (calls, tokens)。

        AI-01：不可计价调用（模型不在 litellm 价格表）须计数，否则「不可计量」被
        呈现为「零成本」（R21）。engine 未注入或无记录时返回 (0, 0)。
        """
        engine = self._resolve_engine()
        if engine is None:
            return (0, 0)
        base = when or self._clock()
        calls_key = month_unpriced_calls_key(base)
        tokens_key = month_unpriced_tokens_key(base)
        values: dict[str, int] = {}
        try:
            async with engine.connect() as conn:
                for k in (calls_key, tokens_key):
                    result = await conn.execute(sa.select(AppState.config_value).where(AppState.config_key == k))
                    row = result.fetchone()
                    values[k] = int(row[0]) if row is not None and row[0] is not None else 0
        except Exception as e:
            # R9 (UT-D1)：异常消息先经 DataSanitizer 脱敏再入日志
            logger.debug(
                "[AIUsageTracker] Failed to read unpriced keys '%s'/'%s': %s",
                calls_key,
                tokens_key,
                DataSanitizer.sanitize_error(e),
            )
            return (0, 0)
        return (values.get(calls_key, 0), values.get(tokens_key, 0))

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def add_unpriced(self, calls: int, tokens: int, when: date | None = None) -> None:
        """原子累加某月不可计价调用次数与 token 数。

        AI-01：与 ``add_cost_cents`` 同款 ``cast(BigInteger) + delta`` 原子累加，
        calls/tokens 各一个 key，同事务写入避免部分成功不一致。不可计价量为月度
        累计量，多批次/多策略并发必须累加而非覆盖。
        engine 未注入或调用/token 均非正时 no-op（不持久化）。
        """
        engine = self._resolve_engine()
        if engine is None:
            return
        if calls <= 0 and tokens <= 0:
            return
        base = when or self._clock()
        updates = [
            (month_unpriced_calls_key(base), calls),
            (month_unpriced_tokens_key(base), tokens),
        ]
        try:
            async with engine.begin() as conn:  # 单事务，两 key 一致性
                # S6 D6 写入口封口检查：同事务先查封口行，已封口 raise
                # LegacySealedError（同 add_cost_cents，不落 except Exception 被吞）。
                await _raise_if_month_sealed(conn, base)
                for key, delta in updates:
                    if delta <= 0:
                        continue
                    stmt = pg_insert(AppState).values(config_key=key, config_value=str(delta))
                    stmt = stmt.on_conflict_do_update(
                        index_elements=["config_key"],
                        set_={
                            "config_value": sa.cast(
                                sa.cast(AppState.config_value, sa.BigInteger) + delta,
                                sa.String,
                            ),
                            "updated_at": sa.func.now(),
                        },
                    )
                    await conn.execute(stmt)
        except LegacySealedError:
            raise
        except Exception as e:
            # R9 (UT-D1)：异常消息先经 DataSanitizer 脱敏再入日志（降级告警不携带明文凭据）
            logger.warning("[AIUsageTracker] Failed to accumulate unpriced on key: %s", DataSanitizer.sanitize_error(e))
