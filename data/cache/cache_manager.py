import asyncio
import datetime
import logging
import threading
import typing
from contextlib import asynccontextmanager

import pandas as pd
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from data.constants import get_health_depth_full_trade_days
from data.data_dictionary import TABLE_DEFINITIONS, columns_of
from data.persistence import engine_provider

# DAOs（__init__ 显式实例化以满足 R13 静态检查；注册清单见 DaoRegistry）
from data.persistence.daos.ai_usage_dao import AIUsageDao
from data.persistence.daos.agent_dao import AgentDao
from data.persistence.daos.backtest_dao import BacktestDAO
from data.persistence.daos.base_dao import (
    BaseDao,
    EngineDisposedError,
)  # Expose static helpers via BaseDao if needed, or keeping usage internal
from data.persistence.daos.express_dao import ExpressDao
from data.persistence.daos.financial_dao import FinancialDao
from data.persistence.daos.holder_dao import HolderDao
from data.persistence.daos.macro_dao import MacroDao
from data.persistence.daos.market_dao import MarketDao
from data.persistence.daos.pledge_detail_dao import PledgeDetailDao
from data.persistence.daos.quote_dao import QuoteDao
from data.persistence.daos.screener_dao import ScreenerDao
from data.persistence.daos.share_float_dao import ShareFloatDao
from data.persistence.daos.stk_holdertrade_dao import StkHoldertradeDao
from data.persistence.daos.stock_dao import StockDao
from data.persistence.daos.stk_limit_dao import StkLimitDao
from data.persistence.daos.sw_industry_dao import (
    StockNameHistoryDao,
    SwIndustryClassifyDao,
    SwIndustryMemberDao,
)
from data.persistence.daos.top_inst_dao import TopInstDao
from data.persistence.daos.watchlist_dao import WatchlistDao
from data.persistence.daos.sync_dao import SyncDao
from data.sync.base import safe_error
from utils.async_utils import gather_return_exceptions_propagating_cancel
from utils.db_utils import get_db_pool_config
from utils.error_classifier import classify_error, classify_severity
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.loop_local import del_loop_local, get_loop_local
from utils.time_utils import get_now, to_utc_for_db

logger = logging.getLogger(__name__)

# D1-07: 维护窗口等待在途长批分块事务排空的上限（秒）。超时仍继续维护并记录
# error——停机/清库不得被单个卡死的分块永久拖住；残留分块会因代际变化自行中止。
_MAINTENANCE_DRAIN_TIMEOUT_SECONDS = 30.0


from utils.singleton_registry import register_singleton

# review01-A4 Step2: 引擎生命周期与 DAO 注册清单拆分为组合对象
from data.cache.dao_registry import DaoRegistry
from data.cache.engine_manager import EngineManager

# D02-10：健康扫描并发上限。受监控表约 34 张，全量并发会同时抢占连接池
# （pool_size + max_overflow），业务查询只能在 pool_timeout 内排队甚至超时。
_HEALTH_SCAN_MAX_CONCURRENCY = 6


def _health_scan_concurrency_limit() -> int:
    """推导健康扫描并发上限 ``min(6, pool_size - 2)``，且至少为 1（D02-10）。

    ``pool_size`` 取既有连接池配置（与 ``EngineManager.create_engine`` 同源），
    不硬编码；预留 2 个池内连接给业务查询，避免健康检查把连接池占满。
    pool_size 极小时取 1：Semaphore 初值必须为正，且扫描本身不能被完全阻断。
    """
    pool_size = get_db_pool_config()["pool_size"]
    return max(1, min(_HEALTH_SCAN_MAX_CONCURRENCY, pool_size - 2))


@register_singleton
class CacheManager:
    _instance = None
    _initialized = False
    _lock = threading.Lock()  # Thread-safe singleton

    def __new__(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._initialized = False
        return cls._instance

    @classmethod
    def _reset_singleton(cls):
        """Reset singleton for testing only. NEVER call in production."""
        with cls._lock:
            cls._instance = None
            cls._initialized = False

        del_loop_local("cache_maint_event")
        del_loop_local("cache_init_lock")
        # D02-03：维护窗口嵌套深度同为 loop-local 状态，测试隔离须一并清理
        del_loop_local("cache_maint_depth")
        # D1-07: 维护代际/排空屏障同为 loop-local 状态，测试隔离须一并清理
        del_loop_local("basedao_maint_barrier")

        # review03-C11 Step2: 清空 engine_provider 模块级状态，保证跨用例隔离
        engine_provider.reset_engine_provider()

    @classmethod
    def _atexit_cleanup(cls):
        """C-P2-3: Centralized atexit cleanup via singleton_registry.
        Disposes SQLAlchemy engine synchronously as a last-resort fallback
        when the normal async shutdown path is not taken (e.g. SIGKILL, crash).
        """
        inst = cls._instance
        if inst is not None and not inst._disposed:
            try:
                if hasattr(inst, "engine") and inst.engine is not None:
                    # R5 修复 #M5-005：先标记 _disposed 阻塞新查询，再 dispose 引擎，
                    # 避免 dispose 期间新查询进入导致 ConnectionRefusedError
                    inst._disposed = True
                    # review03-C11 Step2: 同步 engine_provider，DAO 侧 R5 守卫即时生效
                    engine_provider.mark_disposed(True)
                    inst.engine.sync_engine.dispose()
            except Exception as e:
                # P3-M5-ClassifyError-System-Gap: 接入 classify_severity 统一分类
                severity = classify_severity(e, "db")
                # P3-24: warning 与 data_processor.py:79 同级 atexit cleanup 场景对齐
                # （atexit 异常属资源释放失败，需可见而非静默吞没）
                logger.warning(
                    "CacheManager atexit cleanup failed (severity=%s): %s",
                    severity,
                    safe_error(e),
                    exc_info=True,
                )

    def __init__(self):
        with self._lock:
            if self.__class__._initialized:
                return

            # review01-A4 Step2: 组合引擎生命周期与 DAO 注册清单（EngineManager / DaoRegistry）
            self._engine_manager = EngineManager()
            self._dao_registry = DaoRegistry()

            connection_string = self._engine_manager.get_connection_string()

            self.engine: AsyncEngine | None = None
            self._disposed = False

            self.stock_dao = StockDao(self.engine)
            self.quote_dao = QuoteDao(self.engine)
            self.financial_dao = FinancialDao(self.engine)
            self.sync_dao = SyncDao(self.engine)
            self.market_dao = MarketDao(self.engine)
            self.screener_dao = ScreenerDao(self.engine)
            self.macro_dao = MacroDao(self.engine)
            self.holder_dao = HolderDao(self.engine)
            self.backtest_dao = BacktestDAO(self.engine)
            self.top_inst_dao = TopInstDao(self.engine)
            self.stk_limit_dao = StkLimitDao(self.engine)
            self.pledge_detail_dao = PledgeDetailDao(self.engine)
            self.share_float_dao = ShareFloatDao(self.engine)
            self.stk_holdertrade_dao = StkHoldertradeDao(self.engine)
            self.sw_industry_classify_dao = SwIndustryClassifyDao(self.engine)
            self.sw_industry_member_dao = SwIndustryMemberDao(self.engine)
            # DATA-04 L3：股票名称变更历史 DAO
            self.stock_name_history_dao = StockNameHistoryDao(self.engine)
            # Phase 3G §4.3.4：业绩快报 DAO
            self.express_dao = ExpressDao(self.engine)
            # FR-UX-004, Task 4.2：关注列表 DAO
            self.watchlist_dao = WatchlistDao(self.engine)
            # S3 统一模型计量（ADR-0014 §10）：AI 用量账本 DAO
            self.ai_usage_dao = AIUsageDao(self.engine)
            # Agent 运行时（C-01，设计 §9.13）：Agent 应用表事务/查询 DAO
            # （事务方法族随 C-02/C-03/C-04 分片实现，见 agent_dao.py 契约基线）
            self.agent_dao = AgentDao(self.engine)

            self._schema_initialized = False

            if not connection_string:
                logger.debug(
                    "[CacheManager] No DB_URL configured, skipping engine creation. "
                    "Engine will be created after onboarding wizard completes."
                )
                self.__class__._initialized = True
                return

            self._create_engine(connection_string)
            self.__class__._initialized = True
            logger.debug(
                "[CacheManager] Initialized with AsyncEngine: %s",
                self._engine_manager.sanitize_url(connection_string),
            )

    def _create_engine(self, connection_string: str):
        """Create async engine and update DAO references (delegate to EngineManager/DaoRegistry)."""
        # EngineManager.create_engine 内部同步 engine_provider（mark_disposed/set_engine）
        # D02-03：已在引擎存活时 create_engine 会抛错，故 _disposed 复位放在创建成功之后，
        # 避免「重建被拒」却把生命周期标记改写为可用（R5）。
        self._engine_manager.create_engine(connection_string)
        self.engine = self._engine_manager.engine
        self._disposed = False
        # 由 DaoRegistry 驱动 DAO.engine 同步，消除 17 行重复手写赋值
        self._dao_registry.sync_engines(self, self.engine)

    @property
    def _maintenance_event(self):
        """Get or create maintenance event dynamically per event loop."""

        def _factory():
            evt = asyncio.Event()
            evt.set()
            return evt

        return get_loop_local("cache_maint_event", _factory)

    @property
    def _init_lock(self):
        """Get or create initialization lock dynamically per event loop to avoid cross-loop binding deadlocks."""

        def _factory():
            return asyncio.Lock()

        return get_loop_local("cache_init_lock", _factory)

    @property
    def _maint_depth(self) -> list[int]:
        """维护窗口嵌套深度（loop-local 引用计数，R11：禁止跨事件循环共享）。

        ``get_loop_local`` 只负责按事件循环隔离实例；容器用可变 list 以便在
        同一循环内同步增减（进入/退出之间不含 await 间隙）。
        """
        return get_loop_local("cache_maint_depth", lambda: [0])

    async def close(self):
        """Dispose the engine"""
        logger.debug("[CacheManager] State | Disposing engine...")
        # P2 并发保护 #M5-010/#M5-011：避免并发 close() 重复 dispose
        async with self._init_lock:
            # 上次 dispose 若中途抛错，_disposed 已置 True 但 engine 仍存活；此时必须
            # 重试释放，否则 early-return 会让引擎/连接池泄漏到进程退出（atexit 亦跳过）。
            if self._disposed and self.engine is None:
                return
            try:
                # R5 修复 #M5-001：与 clear_all_cache 对称，先阻塞后续查询进入 DAO 路径；
                # D1-07：同时递增维护代际并等待在途长批分块事务排空。
                # 放在 try 内：取消/异常路径由 finally 放行维护事件，避免写入永久阻塞。
                await self._enter_maintenance()
                self._disposed = True
                # review03-C11 Step2: 同步 engine_provider，DAO 侧 R5 守卫即时生效
                engine_provider.mark_disposed(True)
                if self.engine is not None:
                    # review01-A4 Step2: 引擎 dispose + provider 引用清空委托 EngineManager
                    await self._engine_manager.dispose()
                    self.engine = self._engine_manager.engine  # None
                    # 由 DaoRegistry 驱动 DAO.engine 清空，消除 17 行重复手写赋值
                    self._dao_registry.sync_engines(self, self.engine)
                # 重置 schema 标志，使下次 init_db() 能重新初始化引擎。
                # 桌面模式下 close() 后进程退出，此重置不会被观测到；
                # web 模式下多 session 共享进程，必须重置以允许新 session 重建连接。
                self._schema_initialized = False
            finally:
                # R5 修复 #M5-001：与 clear_all_cache 对称，dispose 完成后 set 事件放行等待方
                await self._exit_maintenance()

        # P3-M5-Close-DelLoopLocal-Risk 修复：close() 不删除 loop-local 锁实例。
        # 测试隔离已由 _reset_singleton 方法处理（该方法调用 del_loop_local）；
        # 生产路径 close() 删锁会导致 web 模式下 close → init_db 重新创建锁实例，
        # 与旧锁引用不是同一对象，破坏 _init_lock 的并发保护语义。
        # _maintenance_event 同样在 close() 内被 clear()/set() 访问，删锁后会破坏
        # web 模式 event 实例一致性，故一并移除两个 del_loop_local 调用。

    # --- Maintenance & Helpers ---
    async def wait_for_maintenance(self):
        if not self._maintenance_event.is_set():
            pass  # logger.info("[CacheManager] Waiting for maintenance...") removed
            await self._maintenance_event.wait()

    async def _enter_maintenance(self) -> None:
        """进入维护窗口：阻塞新写入、递增维护代际、等待在途长批分块排空（D1-07）。

        调用方必须在 ``try/finally`` 中配对调用 :meth:`_exit_maintenance`，否则维护
        事件不会重新 set，所有 DAO 写入将永久阻塞。

        顺序要点：先 clear 事件（同一事件循环内同步生效，无 await 间隙），再递增代际，
        最后等待排空——若反过来，写入可能在「等待排空」与「递增代际」之间登记为在途，
        导致维护与分块抢写。代际递增放在排空之前，使被阻塞的写入恢复后必定观察到变化。

        嵌套计数（D02-03）：entered 在任何 await 之前同步登记，保证本方法被取消时
        调用方 finally 的 :meth:`_exit_maintenance` 仍能配对减计数；只有最外层退出才
        放行写入，避免内层提前 ``set()`` 把业务写放行到另一维护窗口内。
        """
        self._maint_depth[0] += 1
        self._maintenance_event.clear()
        try:
            BaseDao._get_maintenance_event().clear()
        except Exception as e:
            # P3-M5-ClassifyError-System-Gap: 接入 classify_severity 统一分类
            severity = classify_severity(e, "db")
            logger.debug(
                "[CacheManager] Maintenance event clear failed (severity=%s): %s",
                severity,
                safe_error(e),
            )
        barrier = BaseDao._get_maintenance_barrier()
        barrier.bump_epoch()
        if not await barrier.wait_drained(_MAINTENANCE_DRAIN_TIMEOUT_SECONDS):
            logger.error(
                "[CacheManager] Maintenance drain timeout (%.0fs): in-flight chunked writes still "
                "active; proceeding with maintenance. Those writers will abort on their next epoch check.",
                _MAINTENANCE_DRAIN_TIMEOUT_SECONDS,
            )

    async def _exit_maintenance(self) -> None:
        """退出维护窗口：重新 set 维护事件放行等待的写入（D1-07）。

        与 :meth:`_enter_maintenance` 配对；内部无 await，取消路径下 await 本方法仍会
        完整执行，保证事件不会被遗留在 clear 状态。嵌套计数（D02-03）：仅当深度归零
        时才 ``set()``，存在未退出的维护窗口时直接返回（不得提前放行业务写入）。
        """
        depth = self._maint_depth
        if depth[0] > 0:
            depth[0] -= 1
        if depth[0] > 0:
            return
        try:
            BaseDao._get_maintenance_event().set()
        except Exception as e:
            # P3-M5-ClassifyError-System-Gap: 接入 classify_severity 统一分类
            severity = classify_severity(e, "db")
            logger.debug(
                "[CacheManager] Maintenance event set failed (severity=%s): %s",
                severity,
                safe_error(e),
            )
        self._maintenance_event.set()

    @staticmethod
    def _prepare_data_params(df: pd.DataFrame, cols: list, table_name: str | None = None):
        # Facade: Delegate to BaseDao static method
        return BaseDao._prepare_data_params(df, cols, table_name)

    @staticmethod
    def normalize_news_item(item: dict, default_source: str = "CLS"):
        """Normalize news item dictionary for DB Insertion.

        publish_time 输入契约（UIR-F04-005，market_news.publish_time 为 UTC tz-naive 列）：
        - None / 无法解析：取当前时刻并以 ``to_utc_for_db`` 转 UTC tz-naive；
        - str：源站时刻串按 **CST（Asia/Shanghai）** 解释，经 ``to_utc_for_db`` 一次规范化为
          UTC tz-naive（aware 串按其自身时区换算）；
        - aware datetime：按其自身时区经 ``to_utc_for_db`` 规范化；
        - naive datetime：视为**已规范化的 UTC tz-naive** 输入，原样透传，禁止二次转换。
        """
        publish_time = item.get("time", item.get("publish_time"))
        if publish_time is None:
            # H1 举一反三 fix: 与 server_default=now() 时区一致，写库使用 UTC tz-naive
            publish_time = typing.cast(datetime.datetime, to_utc_for_db(get_now()))
        elif isinstance(publish_time, str):
            try:
                parsed = pd.to_datetime(publish_time).to_pydatetime()
            except (ValueError, TypeError) as e:
                logger.debug("[CacheManager] Failed to parse publish_time '%s': %s", publish_time, safe_error(e))
                # H1 举一反三 fix: 与 server_default=now() 时区一致，写库使用 UTC tz-naive
                publish_time = typing.cast(datetime.datetime, to_utc_for_db(get_now()))
            else:
                # UIR-F04-005: 源站字符串为 CST 本地时刻，此处一次规范化为 UTC tz-naive；
                # 漏转会让情绪窗口/交易日归属整体偏移 8 小时。
                publish_time = typing.cast(datetime.datetime, to_utc_for_db(parsed))
        elif isinstance(publish_time, datetime.datetime) and publish_time.tzinfo is not None:
            # UIR-F04-005: aware 输入按自身时区规范化；naive 输入走上面的
            # 「已规范化 UTC tz-naive」契约直通，避免二次减 8 小时。
            publish_time = typing.cast(datetime.datetime, to_utc_for_db(publish_time))

        return {
            # 外部新闻源可能给出 content=None（仅标题条目），None.strip() 会抛
            # AttributeError 中断整批入库；归一为空串后由调用方/DB 约束处理。
            "content": (item.get("content") or "").strip(),
            "tags": item.get("tags", ""),
            "publish_time": publish_time,
            "source": item.get("source", default_source),
            # N3-5：透传情感入库 code（利好→Positive/中性→Neutral/利空→Negative）；
            # item 未带 sentiment 时为 None（R21：缺失不伪装为中性）。
            "sentiment": item.get("sentiment"),
            # N5-2：三打分列透传（初始同步等未打分路径为 None，R21 不伪装）。
            "sentiment_score": item.get("sentiment_score"),
            "sentiment_conf": item.get("sentiment_conf"),
            "sentiment_model": item.get("sentiment_model"),
        }

    # Backward compatibility for direct SQL usage if any
    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def write_db(self, sql: str, params: tuple | list | None = None, *, suppress_errors: bool = False):
        dao = BaseDao(self.engine)
        # review03-C12: 默认不再吞错——写入失败应传播（数据写丢失不可静默）。
        # 调用方如确认失败可容忍（如记录清理），显式传 suppress_errors=True + 注释说明。
        return await dao._write_db(sql, params, suppress_errors=suppress_errors)

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def read_db(self, sql: str, params: tuple | list | None = None):
        dao = BaseDao(self.engine)
        return await dao._read_db(sql, params, suppress_errors=True)

    # --- Init & Reset ---
    @log_async_operation(
        operation_name="CacheManager.init_db",
        threshold_ms=PerfThreshold.GLOBAL_INIT,
    )
    async def init_db(self, force: bool = False, auto_migrate: bool | None = None):
        """Initialize Tables

        Args:
            force: Force re-initialization even if already initialized
            auto_migrate: Override for AUTO_MIGRATE env var. If True, automatically run migrations.
        """
        # D02-03：_init_lock 仅在公开入口获取一次；持锁调用方（clear_all_cache）走
        # _init_db_locked()，不得在锁内再次获取同一把不可重入锁（自锁死）。
        async with self._init_lock:
            await self._init_db_locked(force=force, auto_migrate=auto_migrate)

    async def _init_db_locked(self, force: bool = False, auto_migrate: bool | None = None):
        """``init_db`` 的持锁核心；调用方必须已持有 ``self._init_lock``。"""
        if self._schema_initialized and not force and self.engine is not None:
            return

        if self.engine is None:
            connection_string = self._engine_manager.get_connection_string()
            if not connection_string:
                raise RuntimeError("Database URL not configured. Please complete the onboarding wizard first.")
            self._create_engine(connection_string)

        logger.debug("[CacheManager] Schema | Delegating to DatabaseMigrator...")

        from data.persistence.db_migrator import DatabaseMigrator, DatabaseMigrationNeeded

        try:
            await DatabaseMigrator.init_db(self.engine, auto_migrate=auto_migrate)

            self._schema_initialized = True
            logger.debug("[CacheManager] Schema | Init completed without errors.")
        except asyncio.CancelledError:
            logger.warning("[CacheManager] Schema | Init cancelled during shutdown.")
            raise  # R2: CancelledError must propagate for graceful shutdown
        except DatabaseMigrationNeeded:
            # 不设置 _schema_initialized = True，允许后续 init_db() 重试
            logger.info(
                "[CacheManager] Schema | Database needs migration but AUTO_MIGRATE is disabled. "
                "Propagating to caller for UI handling."
            )
            raise
        except Exception as e:
            # P3-M5-ClassifyError-System-Gap: 接入 classify_severity 统一分类
            severity = classify_severity(e, "db")
            logger.error(
                "[CacheManager] Schema | Init failed critically (severity=%s): %s",
                severity,
                safe_error(e, show_traceback=True),
            )
            raise

    @log_async_operation(
        operation_name="CacheManager.hard_reset",
        threshold_ms=PerfThreshold.DB_BULK_IO,
    )
    async def hard_reset(self):
        """Hard reset by clearing all tables (dropping them) and reinitializing via Alembic."""
        try:
            await self.clear_all_cache()
            logger.info("[CacheManager] Wipe | Hard reset completed.")
        except Exception as e:
            # P3-M5-ClassifyError-System-Gap: 接入 classify_severity 统一分类
            severity = classify_severity(e, "db")
            logger.error(
                "[CacheManager] Wipe | ❌ Error during hard reset (severity=%s): %s",
                severity,
                safe_error(e, show_traceback=True),
            )
            raise

    @log_async_operation(
        operation_name="CacheManager.clear_all_cache",
        threshold_ms=PerfThreshold.DB_BULK_IO,
    )
    async def clear_all_cache(self):
        """Drop all user tables using CASCADE and re-initialize schema.

        Uses DROP SCHEMA ... CASCADE to ensure no residual tables remain,
        including those not managed by SQLAlchemy ORM (e.g., manually created
        tables, materialized views). Falls back to metadata.drop_all() if
        the database user lacks OWNER/SUPERUSER privileges.
        """
        from data.persistence.models import metadata

        # D02-03：与 close() 共用同一把 _init_lock，串行化「清库 + 重建」与「dispose」。
        # 无锁时并发 close() 会在清库事务中途 dispose 引擎并提前 set() 维护事件，随后
        # 本方法的 _init_db_locked 又会重建引擎（复活已 dispose 的连接池，R5）。
        async with self._init_lock:
            # D1-07：清库前阻塞新写入、递增维护代际并等待在途长批分块排空，
            # 避免分块事务与 DROP SCHEMA 抢写、或把清库前的数据写入新库。
            # 放在 try 内：取消/异常路径由 finally 放行维护事件，避免写入永久阻塞。
            try:
                await self._enter_maintenance()
                # R5 修复 #M5-002：在 None 检查之前加 _disposed 守卫，防止 disposed 引擎被复用
                if self._disposed:
                    raise EngineDisposedError("CacheManager disposed during clear_all_cache")
                if self.engine is None:
                    raise RuntimeError("Database engine not initialized")
                async with self.engine.begin() as conn:
                    try:
                        # 优先使用 CASCADE 删除整个 public schema 并重建，确保无残留表。
                        # 必须包在 SAVEPOINT 内：PostgreSQL 中任一语句失败会使当前事务进入
                        # aborted 状态，之后的语句一律报 "current transaction is aborted"。
                        # 若直接在事务内 catch 后执行降级路径，metadata.drop_all() 必然失败，
                        # 降级分支实际不可用。回滚到 SAVEPOINT 后连接恢复可用，降级路径才能执行。
                        async with conn.begin_nested():
                            await conn.execute(sa.text("DROP SCHEMA public CASCADE"))
                            await conn.execute(sa.text("CREATE SCHEMA public"))
                        logger.debug("[CacheManager] Wipe | Dropped and recreated public schema via CASCADE.")
                    except Exception as cascade_err:
                        # 权限不足时降级到 metadata.drop_all()
                        logger.warning(
                            "[CacheManager] CASCADE drop failed (%s), falling back to metadata.drop_all()",
                            safe_error(cascade_err),
                        )
                        await conn.run_sync(metadata.drop_all)
                        await conn.execute(sa.text("DROP TABLE IF EXISTS alembic_version"))
                        logger.debug("[CacheManager] Wipe | Dropped all tables via SQLAlchemy DDL API (fallback).")

                self._schema_initialized = False
                # 已持有 _init_lock：走不取锁的核心，避免不可重入锁自锁死（D02-03）
                await self._init_db_locked(force=True, auto_migrate=True)
            finally:
                await self._exit_maintenance()

    # --- DELAGATIONS START HERE ---

    # --- Stock Basic ---

    # --- Concepts ---

    async def get_concepts(self, ts_codes: list | None = None):
        """
        Get concepts for stock list.
        Returns: Dict[ts_code, List[concept_name]]
        """
        return await self.stock_dao.get_concepts(ts_codes)  # type: ignore[return-value]  # DAO return type may vary from expected dict structure

    async def search_stocks(self, keyword: str, limit: int = 10) -> pd.DataFrame:
        """按代码/名称模糊搜索上市股票（供关注列表「添加关注」搜索框）。"""
        return await self.stock_dao.search_stocks(keyword, limit=limit)

    # --- Daily Quotes ---

    # --- Daily Indicators ---

    async def get_daily_indicators_bulk(
        self,
        ts_code_list: list,
        start_date: datetime.date | str | None = None,
        end_date: datetime.date | str | None = None,
    ):
        """
        批量获取多只股票的 daily_indicators 数据。
        解决 N+1 查询问题。
        """
        return await self.market_dao.get_daily_indicators_bulk(
            ts_code_list,
            start_date,
            end_date,
        )

    async def get_cached_dates_for_table(self, table_name: str) -> set:
        """Proxy method for breakpoint resume check."""
        await self.wait_for_maintenance()
        return await self.quote_dao.get_cached_dates_for_table(table_name)

    # --- Indicators ---

    # --- Financial Reports ---

    @asynccontextmanager
    async def financial_transaction(self):
        """Public guarded transaction context for financial sync operations.

        Yields a transaction connection that ensures:
        - Engine disposal guard (raises EngineDisposedError if disposed)
        - Maintenance event wait
        - Automatic connection-closed-to-EngineDisposedError conversion
        """
        async with self.financial_dao._guarded_begin() as conn:
            yield conn

    # --- Other Data Types ---

    # --- Screening Data ---

    # --- Sync Stats & Misc ---

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def check_comprehensive_health(self, cancel_event: asyncio.Event | None = None):
        """Check coverage and freshness of all HEALTH_CHECK_TABLES.

        Args:
            cancel_event: 可选取消信号（通常来自关停/取消请求）。传入时，
                在每次 DB 操作后检查该事件，若已 set 立即 raise
                ``asyncio.CancelledError`` 以及时响应关停（避免 monitored_tables
                较多时整体检查 >30s 才响应取消）。未传时行为与现状一致（无回归）。
        """
        await self.wait_for_maintenance()
        results = {}

        logger.debug("[CacheManager] Health | Starting comprehensive check...")

        # === Step 1: All DAO calls outside async with (avoid connection nesting) ===
        total_stocks_result, date_range_result = await gather_return_exceptions_propagating_cancel(
            self.stock_dao.get_active_stock_count(),
            self.quote_dao.get_date_range(),
        )
        # R21：活跃股票数查询失败时基线为「未知」，不得以 1 兜底——否则任一有数据的
        # 股票表 ratio = min(1.0, cnt/1) 恒为 1.0，健康报告会把未知基线伪装成全覆盖。
        # 以 0 表示基线不可用，_check_single_table 对 total_stocks <= 0 统一给 ratio=0
        # （未知 ≠ 健康），供上层保守判定。
        if isinstance(total_stocks_result, BaseException):
            logger.warning(
                "[CacheManager] Health | ⚠️ Active stock count query failed (non-fatal): %s",
                # gather 封装已重抛 CancelledError，剩余 BaseException 实为 Exception
                safe_error(typing.cast(Exception, total_stocks_result)),
            )
            total_stocks = 0
        else:
            total_stocks = total_stocks_result
        if isinstance(date_range_result, BaseException):
            logger.warning(
                "[CacheManager] Health | ⚠️ Date range query failed (non-fatal): %s",
                safe_error(typing.cast(Exception, date_range_result)),
            )
        logger.debug(
            "[CacheManager] Health | Active stocks baseline: %s",
            total_stocks,
        )

        global_trade_days = 0
        global_expected_rows = None
        try:
            if not isinstance(date_range_result, BaseException):
                g_min, g_max = date_range_result
                if g_min and g_max:
                    global_trade_days, global_expected_rows = await asyncio.gather(
                        self.stock_dao.count_trade_days(g_min, g_max),
                        self.stock_dao.count_expected_rows(g_min, g_max),
                    )
                    logger.debug(
                        "[CacheManager] Health | Baseline: trade_days=%s, expected_rows=%s",
                        global_trade_days,
                        global_expected_rows,
                    )
        except Exception as e:
            # P3-M5-ClassifyError-System-Gap: 接入 classify_severity 统一分类
            severity = classify_severity(e, "db")
            logger.warning(
                "[CacheManager] Health | ⚠️ Baseline calc failed (non-fatal, severity=%s): %s",
                severity,
                safe_error(e),
            )

        # Tables Check (Dynamic iteration based on registry)
        # Filter for quality monitored tables
        monitored_tables = {k: v for k, v in TABLE_DEFINITIONS.items() if v.get("quality_config", {}).get("monitor")}

        from data.persistence.models import Base as ModelsBase

        # === Step 2: Parallel table health checks (each with own connection) ===
        if self.engine is None:
            raise RuntimeError("Database engine not initialized")
        # R5 修复 #M5-003：捕获 engine 引用后立即检查 _disposed，防止并发 close() 期间使用已释放引擎
        if self._disposed:
            raise EngineDisposedError("CacheManager disposed during health check")
        engine = self.engine
        # D02-10：按连接池容量限流。信号量在本次调用内创建，不得作为类属性
        # （R11：跨事件循环复用同步原语会在多 loop 场景下绑错循环）。
        scan_semaphore = asyncio.Semaphore(_health_scan_concurrency_limit())

        async def _check_single_table(table: str, meta: dict) -> tuple[str, dict]:
            """限流 + 建连前复查引擎状态（D02-10/R5）；检查逻辑见 ``_check_table_body``。"""
            async with scan_semaphore:
                # 排队等待许可期间 close()/clear_all_cache() 可能已进入维护窗口，
                # 建连前必须重新等待维护结束并复查引擎：否则会在已释放引擎上取连接，
                # 或在清库窗口内读到中间态并污染健康指标。
                await self.wait_for_maintenance()
                if self._disposed or self.engine is not engine or engine_provider.is_disposed(engine):
                    # R9：消息只含表名，不携带连接串/凭证。
                    raise EngineDisposedError(
                        f"[CacheManager] Health | Engine replaced/disposed before checking table {table}"
                    )
                return await _check_table_body(table, meta)

        async def _check_table_body(table: str, meta: dict) -> tuple[str, dict]:
            table_type = meta.get("type", "stock")
            is_stock_table = table_type != "global"
            quality_config = meta.get("quality_config", {})
            is_sparse = quality_config.get("sparse", False)

            def _check_cancel() -> None:
                # P3-M5: 关停/取消请求时及时中止健康检查，避免整体 >30s 才响应取消
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError("cancel_event set during comprehensive health check")

            def _fresh_ratio_from_date(value) -> float:
                """按日期距今衰减计算新鲜度：<=7 天 1.0，<=30 天线性衰减，否则 0.0。"""
                from utils.time_utils import parse_date

                try:
                    age_days = (get_now() - parse_date(value)).days
                except (ValueError, TypeError) as exc:
                    logger.debug(
                        "[CacheManager] Health | Unparsable freshness date for %s: %s",
                        table,
                        safe_error(exc),
                    )
                    return 0.0
                if age_days <= 7:
                    return 1.0
                if age_days <= 30:
                    return max(0.0, 1.0 - (age_days - 7) / 23.0)
                return 0.0

            tbl = ModelsBase.metadata.tables.get(table)
            if tbl is None:
                logger.warning("[CacheManager] Health | Unknown table: %s", table)
                return table, {
                    "covered": 0,
                    "ratio": 0,
                    "fresh_ratio": 0,
                    "depth_ratio": None,
                    "breadth_ratio": None,
                    "type": table_type,
                }

            try:
                async with engine.connect() as conn:
                    await conn.execution_options(isolation_level="AUTOCOMMIT")

                    if not is_stock_table:
                        r = await conn.execute(
                            sa.select(sa.func.count()).select_from(tbl),
                        )
                        _check_cancel()
                        cnt = r.scalar() or 0
                        ratio = 1.0 if cnt > 0 else 0.0
                        # R21：global 表（宏观/交易日历/北向资金等）发布频率各异，无统一
                        # 新鲜度阈值，仅凭「存在历史数据」无法推断数据是否新鲜；有数据时
                        # 以 None 表示「未知」，避免把未知伪装成 1.0 满分。无数据时明确为 0.0。
                        fresh_ratio = None if cnt > 0 else 0.0
                    else:
                        # OSS-01：列集合从 ORM 派生（纯结构，不触发 I18n）
                        cols = columns_of(table)
                        # D2-12：code 列必须是 ORM 真实存在的列；sync_config.keys 声明的列
                        # 不保证物理存在（如 sw_industry_classify 无 ts_code），禁止先发查询再靠
                        # UndefinedColumnError 探测列是否存在。
                        code_col = "con_code" if "con_code" in cols else "ts_code"
                        cnt = 0
                        ratio = 0.0
                        fresh_ratio = 0.0
                        if code_col not in cols:
                            logger.warning(
                                "[CacheManager] Health | Table %s has no stock code column (ts_code/con_code); "
                                "coverage treated as unknown (ratio=0)",
                                table,
                            )
                        else:
                            r = await conn.execute(
                                sa.select(
                                    sa.func.count(sa.distinct(sa.column(code_col))),
                                ).select_from(tbl),
                            )
                            _check_cancel()
                            cnt = r.scalar() or 0
                            ratio = min(1.0, cnt / total_stocks) if total_stocks > 0 else 0

                            # D2-12：低频维度表（sw_industry_member / stock_name_history 等）
                            # 数据日期不代表同步新鲜度（长期无变动属正常），改按 sync_status
                            # 成功同步时点评估；无成功记录时保持 0.0（未证实新鲜，不伪装）。
                            if quality_config.get("freshness_source") == "sync_status":
                                sync_tbl = ModelsBase.metadata.tables.get("sync_status")
                                if sync_tbl is not None:
                                    try:
                                        r2 = await conn.execute(
                                            sa.select(
                                                sync_tbl.c.last_sync_date,
                                                sync_tbl.c.status,
                                            ).where(sync_tbl.c.table_name == table),
                                        )
                                        _check_cancel()
                                        sync_row = r2.first()
                                    except Exception as exc:
                                        logger.debug(
                                            "[CacheManager] Health | Sync-status freshness probe failed for %s: %s",
                                            table,
                                            safe_error(exc),
                                        )
                                        sync_row = None
                                    if sync_row is not None:
                                        sync_date, sync_status = sync_row[0], sync_row[1]
                                        if sync_date and sync_status not in (
                                            "failed",
                                            "cancelled",
                                            "skipped_permission",
                                        ):
                                            fresh_ratio = _fresh_ratio_from_date(sync_date)
                            else:
                                date_col_candidates = []
                                configured_col = meta.get("sync_config", {}).get("date_col")
                                if configured_col:
                                    date_col_candidates.append(configured_col)
                                date_col_candidates.extend(
                                    ["trade_date", "end_date", "ann_date"],
                                )
                                # D2-12：先按 ORM 实际列集合过滤，再对存在的列取 max，
                                # 不存在的候选列直接跳过（不再靠 SQL 异常探测）。
                                valid_date_cols = [dc for dc in date_col_candidates if dc in cols]
                                max_date = None
                                for dc in valid_date_cols:
                                    try:
                                        r2 = await conn.execute(
                                            sa.select(
                                                sa.func.max(sa.column(dc)),
                                            ).select_from(tbl),
                                        )
                                        _check_cancel()
                                        val = r2.scalar()
                                        if val:
                                            max_date = val
                                            break
                                    except Exception as exc:
                                        logger.debug(
                                            "[CacheManager] Health | Date probe failed for %s.%s: %s",
                                            table,
                                            dc,
                                            safe_error(exc),
                                        )
                                        continue
                                if max_date:
                                    fresh_ratio = _fresh_ratio_from_date(max_date)

                            if ratio < 0.01:
                                fresh_ratio = 0.0

                    depth_ratio = None
                    if is_stock_table and global_trade_days > 0:
                        depth_ratio = min(
                            1.0,
                            global_trade_days / get_health_depth_full_trade_days(),
                        )

                    breadth_ratio = None
                    is_daily_freq = quality_config.get("frequency") == "daily"
                    if is_daily_freq and global_expected_rows and global_expected_rows > 0:
                        try:
                            r_total = await conn.execute(
                                sa.select(sa.func.count()).select_from(tbl),
                            )
                            _check_cancel()
                            actual_rows = r_total.scalar() or 0
                            breadth_ratio = min(1.0, actual_rows / global_expected_rows)
                        except Exception as exc:
                            logger.debug(
                                "[CacheManager] Health | Breadth calc failed for %s: %s",
                                table,
                                safe_error(exc),
                            )

                    result = {
                        "covered": cnt,
                        "ratio": ratio,
                        "fresh_ratio": fresh_ratio,
                        "depth_ratio": depth_ratio,
                        "breadth_ratio": breadth_ratio,
                        "type": table_type,
                        "sparse": is_sparse,
                    }

                    if ratio < 0.1:
                        if is_sparse:
                            logger.debug(
                                "[CacheManager] Health | Table %s (sparse): %d/%d (%.1f%%)",
                                table,
                                cnt,
                                total_stocks,
                                ratio * 100,
                            )
                        elif is_stock_table:
                            logger.warning(
                                "[CacheManager] Health | ⚠️ Table %s coverage CRITICAL: %d/%d (%.1f%%)",
                                table,
                                cnt,
                                total_stocks,
                                ratio * 100,
                            )
                        else:
                            logger.warning(
                                "[CacheManager] Health | ⚠️ Table %s (global) CRITICAL: %d records",
                                table,
                                cnt,
                            )
                    elif is_stock_table:
                        d_str = f", depth={depth_ratio:.1%}" if depth_ratio is not None else ""
                        b_str = f", breadth={breadth_ratio:.1%}" if breadth_ratio is not None else ""
                        logger.debug(
                            "[CacheManager] Health | Table %s: %d/%d (%.1f%%), fresh=%.0f%%%s%s",
                            table,
                            cnt,
                            total_stocks,
                            ratio * 100,
                            # stock 分支的 fresh_ratio 恒为 float（global 分支才可能为 None）
                            typing.cast(float, fresh_ratio) * 100,
                            d_str,
                            b_str,
                        )
                    else:
                        logger.debug(
                            "[CacheManager] Health | Table %s (global): %d records",
                            table,
                            cnt,
                        )

                    return table, result
            except Exception as e:
                # P3-M5-ClassifyError-System-Gap: 用 classify_error 替代手写字符串匹配
                classified = classify_error(e, "db")
                # P1-4: 引擎被释放（竞态：close() 在 check_comprehensive_health 期间执行）
                # 抛出 EngineDisposedError 以触发上层调用方异常处理，
                # 避免静默降级为"表不健康"误导健康报告。
                if classified["code"] == "interrupted":
                    # R9：异常消息会随 EngineDisposedError 上抛至日志/UI，原始 e 可能含
                    # DSN/凭证明文，须经 safe_error 脱敏后再拼接。
                    raise EngineDisposedError(
                        f"[CacheManager] Health | Engine disposed during check for table {table}: {safe_error(e)}"
                    ) from e
                if classified["code"] == "not_found":
                    logger.warning(
                        "[CacheManager] Health | ⚠️ Table %s missing/not created yet.",
                        table,
                    )
                else:
                    severity = classify_severity(e, "db")
                    logger.error(
                        "[CacheManager] Health | ❌ Failed to check table %s (severity=%s): %s",
                        table,
                        severity,
                        safe_error(e),
                    )
                return table, {
                    "covered": 0,
                    "ratio": 0,
                    "fresh_ratio": 0,
                    "depth_ratio": None,
                    "breadth_ratio": None,
                    "type": table_type,
                }

        check_coros = [_check_single_table(t, m) for t, m in monitored_tables.items()]
        gather_results = await gather_return_exceptions_propagating_cancel(*check_coros)
        for item in gather_results:
            # P1-4: 引擎释放异常优先传播，避免静默降级误导健康报告
            if isinstance(item, EngineDisposedError):
                raise item
            if isinstance(item, BaseException):
                logger.warning("[CacheManager] Health | Table check failed: %s", safe_error(item))
                continue
            table_name, table_result = item  # type: ignore[misc]
            results[table_name] = table_result

        return {"total_stocks": total_stocks, "tables": results, "global_trade_days": global_trade_days}

    async def get_concept_count(self):
        """Get total count of stock concept mappings."""
        return await self.stock_dao.get_concept_count()

    # --- Extra Savers (Boilerplate) ---

    # Phase 3G §4.3.4：业绩快报

    async def save_pledge_detail(self, df: pd.DataFrame):
        """Phase 3B：股权质押明细入库。"""
        return await self.pledge_detail_dao.save_pledge_detail(df)

    async def save_share_float(self, df: pd.DataFrame):
        """Phase 3D：限售解禁入库。"""
        return await self.share_float_dao.save_share_float(df)

    async def save_stk_holdertrade(self, df: pd.DataFrame):
        """Phase 3E：股东增减持入库。"""
        return await self.stk_holdertrade_dao.save_stk_holdertrade(df)

    async def save_sw_industry_classify(self, df: pd.DataFrame):
        """Phase 3F-1：申万行业分类入库。"""
        return await self.sw_industry_classify_dao.save_sw_industry_classify(df)

    async def save_sw_industry_member(self, df: pd.DataFrame):
        """Phase 3F-1：申万行业成分股映射入库。"""
        return await self.sw_industry_member_dao.save_sw_industry_member(df)

    async def get_sw_industry_by_ts_code(self, ts_code: str) -> pd.DataFrame:
        """Phase 3F-1：按 ts_code 反查所属申万行业（v1.10.0 P2-6 命名）。

        代理到 ``SwIndustryMemberDao.get_sw_industry_by_ts_code``，返回该
        ts_code 关联的所有申万行业成分记录（含 L1/L2/L3 行业代码与名称）。
        """
        return await self.sw_industry_member_dao.get_sw_industry_by_ts_code(ts_code)

    async def get_sw_l2_mapping(self, ts_codes: list[str] | None = None) -> dict[str, str]:
        """批量查询 ts_code → 申万二级行业名映射。

        用于 ``prefetch_auxiliary_data`` 批量预取 AI 行业上下文（DAT-08③ 后不再
        覆写 ``stock_basic.industry``，两套行业分类由 screener 查询时拆列输出）。
        """
        return await self.sw_industry_member_dao.get_sw_l2_mapping(ts_codes)

    async def get_index_daily_range(
        self,
        ts_code_list: list,
        start_date: datetime.date | str | None = None,
        end_date: datetime.date | str | None = None,
    ):
        """
        批量获取多只指数的日线数据。
        """
        return await self.quote_dao.get_index_daily_range(
            ts_code_list,
            start_date,
            end_date,
        )

    async def save_top_inst(self, df: pd.DataFrame):
        """Phase 2E：top_inst 龙虎榜机构席位明细入库。"""
        return await self.top_inst_dao.save_top_inst(df)

    async def get_top_inst_batch(self, ts_codes: list[str], as_of_date=None):
        """Phase 2E：批量查询 top_inst 数据。"""
        return await self.top_inst_dao.get_top_inst_batch(ts_codes, as_of_date)

    async def save_stk_limit(self, df: pd.DataFrame):
        """Phase 2G：stk_limit 每日涨跌停价格入库（仅数据层，不注入 AI）。"""
        return await self.stk_limit_dao.save_stk_limit(df)

    # --- Screening History ---

    # --- Sync Status Step 4 ---

    # --- Trade Calendar Logic ---
    async def get_trade_cal_range(self):
        """Get the min and max calendar dates from DB"""
        return await self.stock_dao.get_trade_cal_range()

    # --- Policy-Driven AI Extensions ---

    # Macro

    # Holders

    # === Phase 1.5: Cache 层新增方法（AI Prompt 数据注入）===

    # --- 财务数据方法 ---
    async def get_financial_reports_history(self, ts_code: str, periods: int = 8, as_of_date=None) -> pd.DataFrame:
        """获取多期财务报告历史"""
        return await self.financial_dao.get_financial_reports_history(ts_code, periods, as_of_date=as_of_date)

    async def get_financial_reports_history_batch(
        self, ts_codes: list[str], periods: int = 8, as_of_date=None
    ) -> pd.DataFrame:
        """批量获取多期财务报告历史（避免逐股 N+1 查询）"""
        return await self.financial_dao.get_financial_reports_history_batch(ts_codes, periods, as_of_date=as_of_date)

    async def get_fina_audit(self, ts_code: str, as_of_date=None) -> pd.DataFrame:
        """获取审计意见"""
        return await self.financial_dao.get_fina_audit_batch([ts_code], as_of_date=as_of_date)

    async def get_fina_mainbz(self, ts_code: str, as_of_date=None) -> pd.DataFrame:
        """获取主营业务构成"""
        return await self.financial_dao.get_fina_mainbz(ts_code, as_of_date=as_of_date)

    async def get_dividend(self, ts_code: str, as_of_date=None) -> pd.DataFrame:
        """获取分红记录"""
        return await self.financial_dao.get_dividend_batch([ts_code], as_of_date=as_of_date)

    async def get_pledge_stat(self, ts_code: str, as_of_date=None) -> pd.DataFrame:
        """获取股权质押统计"""
        return await self.financial_dao.get_pledge_stat_batch([ts_code], as_of_date=as_of_date)

    async def get_pledge_detail(self, ts_code: str, as_of_date=None) -> pd.DataFrame:
        """Phase 3B：获取股权质押明细"""
        return await self.pledge_detail_dao.get_pledge_detail_batch([ts_code], as_of_date=as_of_date)

    async def get_share_float_upcoming(self, ts_code: str, as_of_date=None, days: int = 90) -> pd.DataFrame:
        """Phase 3D：获取未来解禁记录"""
        return await self.share_float_dao.get_share_float_upcoming_batch([ts_code], as_of_date=as_of_date, days=days)

    async def get_stk_holdertrade(self, ts_code: str, as_of_date=None, days: int = 180) -> pd.DataFrame:
        """Phase 3E：获取近期股东增减持记录"""
        return await self.stk_holdertrade_dao.get_stk_holdertrade_batch([ts_code], as_of_date=as_of_date, days=days)

    async def get_fina_forecast(self, ts_code: str, as_of_date=None) -> pd.DataFrame:
        """获取业绩预告"""
        return await self.financial_dao.get_fina_forecast_batch([ts_code], as_of_date=as_of_date)

    # Phase 3G §4.3.4：业绩快报
    async def get_express(self, ts_code: str, as_of_date=None) -> pd.DataFrame:
        """获取业绩快报"""
        return await self.express_dao.get_express_batch([ts_code], as_of_date=as_of_date)

    # --- 股东数据方法 ---
    async def get_top10_holders(self, ts_code: str, as_of_date=None) -> pd.DataFrame:
        """获取前十大股东"""
        return await self.holder_dao.get_top10_holders(ts_code, as_of_date=as_of_date)

    async def get_stk_holdernumber(self, ts_code: str, as_of_date=None) -> pd.DataFrame:
        """获取股东人数"""
        return await self.holder_dao.get_stk_holdernumber(ts_code, as_of_date=as_of_date)

    async def get_existing_top10_ts_codes(self, period: str) -> set[str]:
        """获取指定报告期已有 top10_holders 数据的股票代码集合"""
        return await self.holder_dao.get_existing_top10_ts_codes(period)

    # --- 宏观数据方法 ---
    async def get_macro_economy(self, as_of_date=None) -> pd.DataFrame:
        """获取宏观经济数据"""
        return await self.macro_dao.get_macro_economy_latest(as_of_date=as_of_date)

    async def get_shibor_latest(self, as_of_date=None) -> pd.DataFrame:
        """获取最新 Shibor 利率"""
        return await self.macro_dao.get_shibor_latest(as_of_date=as_of_date)

    # === Phase 2: 批量质量评分方法 ===

    async def get_bulk_table_counts(
        self,
        table_name: str,
        start_date: datetime.date | str,
        end_date: datetime.date | str,
    ) -> dict:
        """批量获取表记录数"""
        return await self.quote_dao.get_bulk_table_counts(table_name, start_date, end_date)

    async def get_bulk_expected_stock_counts(
        self,
        start_date: datetime.date | str,
        end_date: datetime.date | str,
    ) -> dict:
        """批量获取理论存活股票数"""
        return await self.quote_dao.get_bulk_expected_stock_counts(start_date, end_date)

    async def get_bulk_sync_quality_scores(
        self,
        start_date: datetime.date | str,
        end_date: datetime.date | str,
        tables: list | None = None,
    ) -> dict:
        """批量获取同步质量评分"""
        return await self.quote_dao.get_bulk_sync_quality_scores(start_date, end_date, tables)

    async def get_expected_stock_count(self, trade_date: datetime.date | str) -> int:
        """获取指定日期的理论存活股票数"""
        return await self.quote_dao.get_expected_stock_count(trade_date)

    async def get_sync_quality_score(self, trade_date: datetime.date | str) -> dict:
        """获取单个日期的同步质量评分"""
        return await self.quote_dao.get_sync_quality_score(trade_date)

    async def get_field_completeness(self, trade_date: str | datetime.date) -> dict[str, float]:
        """获取字段级基本面完整度"""
        await self.wait_for_maintenance()
        return await self.quote_dao.get_field_completeness(trade_date)

    # === L2 批量预取方法（避免 N+1 查询）===

    async def prefetch_auxiliary_data(self, ts_codes: list[str], as_of_date=None) -> dict:
        """
        批量预取辅助数据，避免在分析循环中逐只股票查询。

        对于 30 只候选股票的批量分析，可将 180-240 次独立 DB 查询
        减少为 6-8 次批量查询。

        Args:
            ts_codes: 股票代码列表
            as_of_date: 截止日期（含），None 表示不限制，防止前视偏差

        Returns:
            {ts_code: {"audit": df, "dividend": df, ...}} 结构
        """
        result = {code: {} for code in ts_codes}

        gather_results = await gather_return_exceptions_propagating_cancel(
            self.financial_dao.get_fina_audit_batch(ts_codes, as_of_date=as_of_date),
            self.financial_dao.get_dividend_batch(ts_codes, as_of_date=as_of_date),
            self.financial_dao.get_pledge_stat_batch(ts_codes, as_of_date=as_of_date),
            self.holder_dao.get_top10_holders_batch(ts_codes, as_of_date=as_of_date),
            self.financial_dao.get_fina_mainbz_batch(ts_codes, as_of_date=as_of_date),
            self.financial_dao.get_financial_reports_history_batch(ts_codes, as_of_date=as_of_date),
            self.holder_dao.get_stk_holdernumber_batch(ts_codes, as_of_date=as_of_date),
            self.financial_dao.get_fina_forecast_batch(ts_codes, as_of_date=as_of_date),
            # Phase 3B：pledge_detail 双预取（与 pledge_stat 互补）
            self.pledge_detail_dao.get_pledge_detail_batch(ts_codes, as_of_date=as_of_date),
            # Phase 3D：share_float 预取（未来解禁记录）
            self.share_float_dao.get_share_float_upcoming_batch(ts_codes, as_of_date=as_of_date),
            # Phase 3E：stk_holdertrade 预取（近期增减持记录）
            self.stk_holdertrade_dao.get_stk_holdertrade_batch(ts_codes, as_of_date=as_of_date),
            # Phase 3F-2：申万二级行业名预取（双保险，与轨道 B 读时 JOIN 互补）
            self.sw_industry_member_dao.get_sw_l2_mapping(ts_codes, as_of_date=as_of_date),
            # Phase 3G §4.3.4：业绩快报预取（早于正式财报 30-60 天）
            self.express_dao.get_express_batch(ts_codes, as_of_date=as_of_date),
        )

        batch_keys = [
            "audit",
            "dividend",
            "pledge",
            "holders",
            "mainbz",
            "financial_history",
            "holdernumber",
            "forecast",
            "pledge_detail",
            "share_float",
            "holdertrade",
            "sw_industry",
            "express",
        ]
        batch_results = {}
        for key, raw in zip(batch_keys, gather_results, strict=False):
            # R5：引擎已释放必须优先传播，不得降级为「该辅助表无数据」误导下游。
            if isinstance(raw, EngineDisposedError):
                raise raw
            if isinstance(raw, Exception):
                logger.warning("[CacheManager] prefetch_auxiliary_data: %s query failed: %s", key, safe_error(raw))
                batch_results[key] = None
            else:
                batch_results[key] = raw

        for key, df in batch_results.items():
            if df is None:
                continue
            # Phase 3F-2：sw_industry 预取返回 dict[str, str]（ts_code → sw_l2_name），
            # 不参与 DataFrame groupby 路径，单独按 ts_code 分发。
            if isinstance(df, dict):
                for code in ts_codes:
                    if code in df:
                        result[code][key] = df[code]
                continue
            if df.empty:
                continue
            if "ts_code" not in df.columns:
                logger.warning(
                    "[CacheManager] prefetch_auxiliary_data: %s missing ts_code column, skipping",
                    key,
                )
                continue
            grouped = df.groupby("ts_code")
            for code in ts_codes:
                try:
                    code_df = grouped.get_group(code)
                    result[code][key] = code_df
                except KeyError:
                    pass

        return result

    async def get_incomplete_financial_stocks(self, min_periods: int = 4, sync_version: int = 1) -> set:
        """
        获取财务数据不完整的股票集合。

        用于断点续传时，将这些"伪完成"或"半残"的股票剔除出完成列表，进行强制重试。

        Args:
            min_periods: 最小报告期数量（默认4个季度）
            sync_version: 同步版本号（默认1）

        Returns:
            财务数据不完整的股票代码集合
        """
        return await self.financial_dao.get_incomplete_financial_stocks(min_periods, sync_version)

    async def check_table_has_data(self, table_name: str) -> bool:
        """
        检查指定表是否有数据（安全白名单校验）。

        用于 Prompt 声明校验器验证辅助表数据是否已同步。

        Args:
            table_name: 表名（必须在安全白名单中）

        Returns:
            True 如果表中有至少一条记录
        """
        from data.persistence.daos.quote_dao import _SAFE_TABLE_NAMES

        if table_name not in _SAFE_TABLE_NAMES:
            logger.warning("[CacheManager] Invalid table name rejected: %s", table_name)
            return False

        try:
            from data.persistence.models import Base as ModelsBase

            tbl = ModelsBase.metadata.tables.get(table_name)
            if tbl is None:
                logger.warning("[CacheManager] Unknown table in check_table_has_data: %s", table_name)
                return False
            # R5 修复 #M5-004：在 None 检查之前加 _disposed 守卫，防止 disposed 引擎被复用
            if self._disposed:
                raise EngineDisposedError("CacheManager disposed during check_table_has_data")
            if self.engine is None:
                raise RuntimeError("Database engine not initialized")
            async with self.engine.connect() as conn:
                result = await conn.execute(sa.select(1).select_from(tbl).limit(1))
                return result.first() is not None
        except EngineDisposedError:
            # R5：已释放引擎不得降级为「表无数据」（False），须向上传播供调用方
            # 区分「关机中」与「确实为空表」。
            raise
        except Exception as e:
            # P3-M5-ClassifyError-System-Gap: 接入 classify_severity 统一分类
            severity = classify_severity(e, "db")
            logger.warning(
                "[CacheManager] check_table_has_data failed for %s (severity=%s): %s",
                table_name,
                severity,
                safe_error(e),
            )
            return False

    # --- Watchlist (FR-UX-004, Task 4.2) ---

    async def add_to_watchlist(self, ts_code: str, stock_name: str, note: str | None = None) -> int:
        """加入关注列表（upsert by ts_code，保留首次加入日期）。"""
        return await self.watchlist_dao.add_to_watchlist(ts_code, stock_name, note)

    async def add_to_watchlist_checked(
        self,
        ts_code: str,
        stock_name: str,
        note: str | None = None,
        *,
        expected_note: str,
    ) -> int:
        """按写入前原备注 CAS 加入关注（并发变化即拒写）。"""
        return await self.watchlist_dao.add_to_watchlist_checked(ts_code, stock_name, note, expected_note=expected_note)

    async def remove_from_watchlist(self, ts_code: str) -> int:
        """移除关注。"""
        return await self.watchlist_dao.remove_from_watchlist(ts_code)

    async def get_watchlist(self) -> pd.DataFrame:
        """查询全部关注列表（按 added_at desc）。"""
        return await self.watchlist_dao.get_watchlist()

    async def is_in_watchlist(self, ts_code: str) -> bool:
        """检查是否已关注。"""
        return await self.watchlist_dao.is_in_watchlist(ts_code)

    async def get_watchlist_note(self, ts_code: str) -> str | None:
        """按 ts_code 读取已有备注（R2-I13：重复关注/改备注前的影响告知）。"""
        return await self.watchlist_dao.get_watchlist_note(ts_code)

    # --- Watchlist Quotes / Stock Detail by code (UX-09 MAJOR-04) ---

    async def get_latest_quotes_bulk(self, ts_codes: list[str]) -> pd.DataFrame:
        """批量取多只股票各自最新交易日行情（价/涨跌幅/量额），规避 N+1。"""
        return await self.quote_dao.get_latest_quotes_bulk(ts_codes)

    async def get_recent_quotes(self, ts_code: str, days: int = 365) -> pd.DataFrame:
        """取该股最近 N 个交易日行情（升序），供按代码详情 K 线。"""
        return await self.quote_dao.get_recent_quotes(ts_code, days)

    async def get_latest_indicators_bulk(self, ts_codes: list[str]) -> pd.DataFrame:
        """批量取多只股票各自最新交易日估值/换手指标。"""
        return await self.market_dao.get_latest_indicators_bulk(ts_codes)

    async def get_latest_financials_bulk(self, ts_codes: list[str]) -> pd.DataFrame:
        """批量取多只股票最新报告期财务指标。"""
        return await self.financial_dao.get_latest_financials_bulk(ts_codes)

    async def get_stock_basic_bulk(self, ts_codes: list[str]) -> pd.DataFrame:
        """批量取多只股票基础信息（名称/行业/上市日期）。"""
        return await self.stock_dao.get_stock_basic_bulk(ts_codes)

    async def get_latest_ai_reviews_bulk(self, ts_codes: list[str]) -> pd.DataFrame:
        """批量取多只股票最近一次落库的 AI 评分与理由。"""
        return await self.screener_dao.get_latest_ai_reviews_bulk(ts_codes)
