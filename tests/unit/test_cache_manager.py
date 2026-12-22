import asyncio
import datetime
import inspect
import pytest
from unittest.mock import patch, MagicMock, AsyncMock, PropertyMock, call
import pandas as pd
from sqlalchemy.ext.asyncio import AsyncEngine

from data.cache.cache_manager import CacheManager
from data.cache.dao_registry import DaoRegistry
from data.cache.engine_manager import EngineManager
from data.persistence import engine_provider
from data.persistence.daos.stock_dao import StockDao
from data.persistence.daos.quote_dao import QuoteDao
from data.persistence.daos.financial_dao import FinancialDao
from data.persistence.daos.sync_dao import SyncDao
from data.persistence.daos.market_dao import MarketDao
from data.persistence.daos.screener_dao import ScreenerDao
from data.persistence.daos.macro_dao import MacroDao
from data.persistence.daos.holder_dao import HolderDao
from data.persistence.daos.backtest_dao import BacktestDAO
from data.persistence.daos.top_inst_dao import TopInstDao
from data.persistence.daos.stk_limit_dao import StkLimitDao
from data.persistence.daos.pledge_detail_dao import PledgeDetailDao
from data.persistence.daos.share_float_dao import ShareFloatDao
from data.persistence.daos.stk_holdertrade_dao import StkHoldertradeDao
from data.persistence.daos.sw_industry_dao import (
    StockNameHistoryDao,
    SwIndustryClassifyDao,
    SwIndustryMemberDao,
)
from data.persistence.daos.express_dao import ExpressDao
from data.persistence.daos.watchlist_dao import WatchlistDao
from data.persistence.daos.base_dao import BaseDao, EngineDisposedError

pytestmark = pytest.mark.unit


def _make_async_engine_ctx(mock_conn=None):
    if mock_conn is None:
        mock_conn = AsyncMock()
    # clear_all_cache 在 conn.begin_nested() 的 SAVEPOINT 内执行 DROP/CREATE SCHEMA。
    # AsyncMock 的默认子方法是协程，不能作为 async context manager（会被当作异常而
    # 退化到降级路径）；此处给出真实的异步上下文管理器替身，使 CASCADE 主路径可被覆盖。
    savepoint_ctx = AsyncMock()
    savepoint_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_conn.begin_nested = MagicMock(return_value=savepoint_ctx)
    mock_engine_ctx = AsyncMock()
    mock_engine_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_engine_ctx.__aexit__ = AsyncMock(return_value=None)
    return mock_engine_ctx, mock_conn


def _make_mgr():
    mgr = CacheManager.__new__(CacheManager)
    mgr._initialized = True
    mgr._schema_initialized = False
    mgr._disposed = False
    mgr.engine = MagicMock(spec=AsyncEngine)
    # review01-A4 Step2: 组合对象（__new__ 绕过 __init__，手动初始化）
    mgr._engine_manager = EngineManager()
    mgr._dao_registry = DaoRegistry()
    # 同步引擎引用（生产路径由 _create_engine 同步；测试手动构造需保持一致）
    mgr._engine_manager.engine = mgr.engine
    mgr.stock_dao = MagicMock(spec=StockDao)
    mgr.quote_dao = MagicMock(spec=QuoteDao)
    mgr.financial_dao = MagicMock(spec=FinancialDao)
    mgr.sync_dao = MagicMock(spec=SyncDao)
    mgr.market_dao = MagicMock(spec=MarketDao)
    mgr.screener_dao = MagicMock(spec=ScreenerDao)
    mgr.macro_dao = MagicMock(spec=MacroDao)
    mgr.holder_dao = MagicMock(spec=HolderDao)
    mgr.backtest_dao = MagicMock(spec=BacktestDAO)
    mgr.top_inst_dao = MagicMock(spec=TopInstDao)
    mgr.stk_limit_dao = MagicMock(spec=StkLimitDao)
    mgr.pledge_detail_dao = MagicMock(spec=PledgeDetailDao)
    # Phase 3D/3E：share_float + stk_holdertrade DAO（prefetch_auxiliary_data 引用）
    mgr.share_float_dao = MagicMock(spec=ShareFloatDao)
    mgr.share_float_dao.get_share_float_upcoming_batch = AsyncMock(return_value=pd.DataFrame())
    mgr.stk_holdertrade_dao = MagicMock(spec=StkHoldertradeDao)
    mgr.stk_holdertrade_dao.get_stk_holdertrade_batch = AsyncMock(return_value=pd.DataFrame())
    # Phase 3F-2：sw_industry DAO（prefetch_auxiliary_data 引用 get_sw_l2_mapping）
    mgr.sw_industry_classify_dao = MagicMock(spec=SwIndustryClassifyDao)
    mgr.sw_industry_member_dao = MagicMock(spec=SwIndustryMemberDao)
    mgr.sw_industry_member_dao.get_sw_l2_mapping = AsyncMock(return_value={})
    # DATA-04 L3：股票名称变更历史 DAO（_create_engine 经 sync_engines 类型发现同步 engine 引用）
    mgr.stock_name_history_dao = MagicMock(spec=StockNameHistoryDao)
    # Phase 3G §4.3.4：express DAO（prefetch_auxiliary_data 引用 get_express_batch）
    mgr.express_dao = MagicMock(spec=ExpressDao)
    mgr.express_dao.get_express_batch = AsyncMock(return_value=pd.DataFrame())
    # FR-UX-004, Task 4.2：watchlist DAO（_create_engine 经 sync_engines 类型发现同步 engine 引用）
    mgr.watchlist_dao = MagicMock(spec=WatchlistDao)
    return mgr


def _wire_barrier_engine(mgr, engine):
    """把 mgr / EngineManager / engine_provider 三处引擎引用对齐（生产路径由 _create_engine 同步）。"""
    engine_provider.reset_engine_provider()
    mgr.engine = engine
    mgr._engine_manager.engine = engine
    engine_provider.set_engine(engine)


class TestCacheManagerCreateEngine:
    @patch("data.cache.engine_manager.create_async_engine")
    @patch("data.cache.engine_manager.get_db_pool_config")
    def test_create_engine_defaults(
        self,
        mock_get_config,
        mock_create,
    ):
        mock_get_config.return_value = {
            "pool_size": 10,
            "max_overflow": 5,
            "pool_timeout": 30,
            "pool_recycle": 1800,
            "pool_pre_ping": True,
        }
        mock_engine = MagicMock()
        mock_create.return_value = mock_engine
        mgr = _make_mgr()
        # D02-03：create_engine 非空即拒；重建语义由本用例独立覆盖，先置空模拟「无引擎」
        mgr._engine_manager.engine = None
        mgr._create_engine("postgresql+asyncpg://user:pass@localhost/testdb")
        mock_get_config.assert_called_once_with()
        mock_create.assert_called_once_with(
            "postgresql+asyncpg://user:pass@localhost/testdb",
            echo=False,
            future=True,
            hide_parameters=True,
            pool_size=10,
            max_overflow=5,
            pool_timeout=30,
            pool_recycle=1800,
            pool_pre_ping=True,
        )
        assert mgr.engine == mock_engine

    @patch("data.cache.engine_manager.create_async_engine")
    @patch("data.cache.engine_manager.get_db_pool_config")
    def test_create_engine_invalid_config(
        self,
        mock_get_config,
        mock_create,
    ):
        # When ConfigHandler returns invalid values, get_typed (used internally
        # by get_db_pool_config) falls back to defaults. _create_engine just
        # passes the config dict through to create_async_engine.
        mock_get_config.return_value = {
            "pool_size": 10,
            "max_overflow": 5,
            "pool_timeout": 30,
            "pool_recycle": 1800,
            "pool_pre_ping": True,
        }
        mock_engine = MagicMock()
        mock_create.return_value = mock_engine
        mgr = _make_mgr()
        # D02-03：create_engine 非空即拒，先置空模拟「无引擎」的合法创建前置
        mgr._engine_manager.engine = None
        mgr._create_engine("postgresql+asyncpg://user:pass@localhost/testdb")
        mock_create.assert_called_once_with(
            "postgresql+asyncpg://user:pass@localhost/testdb",
            echo=False,
            future=True,
            hide_parameters=True,
            pool_size=10,
            max_overflow=5,
            pool_timeout=30,
            pool_recycle=1800,
            pool_pre_ping=True,
        )

    @patch("data.cache.engine_manager.create_async_engine")
    @patch("data.cache.engine_manager.get_db_pool_config")
    def test_create_engine_none_config(
        self,
        mock_get_config,
        mock_create,
    ):
        # When ConfigHandler returns None, get_typed (used internally by
        # get_db_pool_config) falls back to defaults.
        mock_get_config.return_value = {
            "pool_size": 10,
            "max_overflow": 5,
            "pool_timeout": 30,
            "pool_recycle": 1800,
            "pool_pre_ping": True,
        }
        mock_engine = MagicMock()
        mock_create.return_value = mock_engine
        mgr = _make_mgr()
        # D02-03：create_engine 非空即拒，先置空模拟「无引擎」的合法创建前置
        mgr._engine_manager.engine = None
        mgr._create_engine("postgresql+asyncpg://user:pass@localhost/testdb")
        mock_create.assert_called_once_with(
            "postgresql+asyncpg://user:pass@localhost/testdb",
            echo=False,
            future=True,
            hide_parameters=True,
            pool_size=10,
            max_overflow=5,
            pool_timeout=30,
            pool_recycle=1800,
            pool_pre_ping=True,
        )


class TestCacheManagerInitDb:
    @pytest.mark.asyncio
    async def test_init_db_already_initialized(self):
        mgr = _make_mgr()
        mgr._schema_initialized = True
        mock_lock = AsyncMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        with patch.object(
            CacheManager,
            "_init_lock",
            new_callable=PropertyMock,
            return_value=mock_lock,
        ):
            await mgr.init_db()

    @pytest.mark.asyncio
    async def test_init_db_force(self):
        mgr = _make_mgr()
        mgr._schema_initialized = True
        mock_lock = AsyncMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=mock_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_migrator.init_db = AsyncMock()
            await mgr.init_db(force=True)
            mock_migrator.init_db.assert_called_once_with(mgr.engine, auto_migrate=None)

    @pytest.mark.asyncio
    async def test_init_db_no_engine_no_connection(self):
        mgr = _make_mgr()
        mgr._schema_initialized = False
        mgr.engine = None
        mgr._engine_manager.get_connection_string = MagicMock(return_value=None)
        mock_lock = AsyncMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        with patch.object(
            CacheManager,
            "_init_lock",
            new_callable=PropertyMock,
            return_value=mock_lock,
        ):
            with pytest.raises(RuntimeError, match="not configured"):
                await mgr.init_db()

    @pytest.mark.asyncio
    async def test_init_db_no_engine_creates_engine(self):
        mgr = _make_mgr()
        mgr._schema_initialized = False
        mgr.engine = None
        mgr._engine_manager.get_connection_string = MagicMock(
            return_value="postgresql+asyncpg://user:pass@localhost/testdb"
        )
        mock_lock = AsyncMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=mock_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
            patch.object(mgr, "_create_engine") as mock_create,
        ):
            mock_migrator.init_db = AsyncMock()
            await mgr.init_db()
            mock_create.assert_called_once_with("postgresql+asyncpg://user:pass@localhost/testdb")

    @pytest.mark.asyncio
    async def test_init_db_migrator_failure(self):
        mgr = _make_mgr()
        mgr._schema_initialized = False
        mock_lock = AsyncMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=mock_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_migrator.init_db = AsyncMock(side_effect=Exception("migration failed"))
            with pytest.raises(Exception, match="migration failed"):
                await mgr.init_db(force=True)

    @pytest.mark.asyncio
    async def test_init_db_postcondition_failure_keeps_schema_uninitialized(self):
        """Post-upgrade verification failure must not mark the schema as initialized."""
        mgr = _make_mgr()
        mgr._schema_initialized = False
        mock_lock = AsyncMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=mock_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_migrator.init_db = AsyncMock(side_effect=RuntimeError("no schema version was recorded"))
            with pytest.raises(RuntimeError, match="no schema version"):
                await mgr.init_db(force=True)

        assert mgr._schema_initialized is False

    @pytest.mark.asyncio
    async def test_init_db_retries_after_postcondition_failure(self):
        """After a post-upgrade verification failure, init_db must be retryable."""
        mgr = _make_mgr()
        mgr._schema_initialized = False
        mock_lock = AsyncMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=mock_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_migrator.init_db = AsyncMock(side_effect=[RuntimeError("no schema version was recorded"), None])
            with pytest.raises(RuntimeError, match="no schema version"):
                await mgr.init_db()

            assert mgr._schema_initialized is False

            await mgr.init_db()

        assert mgr._schema_initialized is True
        assert mock_migrator.init_db.await_count == 2

    @pytest.mark.asyncio
    async def test_init_db_propagates_migration_needed(self):
        from data.persistence.db_migrator import DatabaseMigrationNeeded

        mgr = _make_mgr()
        mgr._schema_initialized = False
        mock_lock = AsyncMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=mock_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_migrator.init_db = AsyncMock(side_effect=DatabaseMigrationNeeded(current_rev="abc", head_rev="def"))
            with pytest.raises(DatabaseMigrationNeeded) as exc_info:
                await mgr.init_db(force=True)
            assert isinstance(exc_info.value, DatabaseMigrationNeeded)

            # DatabaseMigrationNeeded 不应设置 _schema_initialized=True，
            # 允许后续 init_db() 重试
            assert mgr._schema_initialized is False

    @pytest.mark.asyncio
    async def test_init_db_cancelled_error_propagates(self):
        """CancelledError must propagate for graceful shutdown (R2 compliance)."""
        mgr = _make_mgr()
        mgr._schema_initialized = False
        mock_lock = AsyncMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=mock_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_migrator.init_db = AsyncMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await mgr.init_db(force=True)
            assert isinstance(exc_info.value, asyncio.CancelledError)

    @pytest.mark.asyncio
    async def test_init_db_cancelled_error_logs_warning(self):
        """CancelledError should log a warning before propagating."""
        mgr = _make_mgr()
        mgr._schema_initialized = False
        mock_lock = AsyncMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=mock_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
            patch("data.cache.cache_manager.logger") as mock_logger,
        ):
            mock_migrator.init_db = AsyncMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await mgr.init_db(force=True)
            assert isinstance(exc_info.value, asyncio.CancelledError)

            # Verify warning was logged
            mock_logger.warning.assert_called_once_with("[CacheManager] Schema | Init cancelled during shutdown.")
            assert "cancelled" in mock_logger.warning.call_args[0][0].lower()


class TestCacheManagerClose:
    @pytest.mark.asyncio
    async def test_close_disposes_engine(self):
        mgr = _make_mgr()
        mock_engine = MagicMock()
        mock_engine.dispose = AsyncMock()
        mgr.engine = mock_engine
        # review01-A4 Step2: EngineManager 持有引擎引用（生产路径由 _create_engine 同步）
        mgr._engine_manager.engine = mock_engine
        with (
            patch("utils.loop_local.get_loop_local") as mock_gll,
            patch("utils.loop_local.del_loop_local"),
            patch("data.persistence.daos.base_dao.BaseDao._get_maintenance_event") as mock_evt,
        ):
            mock_evt.return_value = MagicMock()
            mock_evt.return_value.set = MagicMock()
            mock_gll.return_value = MagicMock()
            mock_gll.return_value.is_set = MagicMock(return_value=True)
            mock_gll.return_value.set = MagicMock()
            await mgr.close()
            assert mgr._disposed is True
            mock_engine.dispose.assert_called_once_with()
            assert mgr.engine is None

    @pytest.mark.asyncio
    async def test_close_marks_disposed_before_awaiting_engine_dispose(self):
        """R5/#M5-005 顺序保证：close() 必须先写 _disposed 与 provider 标记，再 await dispose。

        以 dispose() 入口回读状态的自定义引擎替身取证：若两处标记先于 ``await
        engine.dispose()`` 写入（阻塞新查询），probe 进入 dispose 时应观测到已标记；
        顺序被调换（先 dispose 后标记）时本用例失败。dispose 期间的查询因此不会
        落到仍在关闭的连接池。D12-R03 防回归。
        """
        engine_provider.reset_engine_provider()
        mgr = _make_mgr()
        observed: dict[str, object] = {}

        probe_engine = MagicMock(spec=AsyncEngine)

        def _capture_dispose_entry() -> None:
            observed["cache_disposed"] = mgr._disposed
            observed["provider_disposed"] = engine_provider.is_disposed(probe_engine)

        probe_engine.dispose = AsyncMock(side_effect=_capture_dispose_entry)
        mgr.engine = probe_engine
        mgr._engine_manager.engine = probe_engine
        engine_provider.set_engine(probe_engine)
        with (
            patch("utils.loop_local.get_loop_local") as mock_gll,
            patch("utils.loop_local.del_loop_local"),
            patch("data.persistence.daos.base_dao.BaseDao._get_maintenance_event") as mock_evt,
        ):
            mock_evt.return_value = MagicMock()
            mock_evt.return_value.set = MagicMock()
            mock_gll.return_value = MagicMock()
            mock_gll.return_value.is_set = MagicMock(return_value=True)
            mock_gll.return_value.set = MagicMock()
            await mgr.close()

        assert observed == {"cache_disposed": True, "provider_disposed": True}
        probe_engine.dispose.assert_awaited_once_with()
        assert mgr.engine is None
        assert engine_provider.is_disposed(probe_engine) is True

    @pytest.mark.asyncio
    async def test_close_retries_dispose_when_engine_left_alive(self):
        """上次 dispose 中途抛错后 _disposed=True 但 engine 仍存活，再次 close() 必须重试释放。"""
        mgr = _make_mgr()
        mock_engine = MagicMock()
        mock_engine.dispose = AsyncMock()
        mgr._disposed = True  # 模拟上次 close 失败后的残留状态
        mgr.engine = mock_engine
        mgr._engine_manager.engine = mock_engine
        with (
            patch("utils.loop_local.get_loop_local") as mock_gll,
            patch("utils.loop_local.del_loop_local"),
            patch("data.persistence.daos.base_dao.BaseDao._get_maintenance_event") as mock_evt,
        ):
            mock_evt.return_value = MagicMock()
            mock_evt.return_value.set = MagicMock()
            mock_gll.return_value = MagicMock()
            mock_gll.return_value.is_set = MagicMock(return_value=True)
            mock_gll.return_value.set = MagicMock()
            await mgr.close()
            mock_engine.dispose.assert_called_once_with()
            assert mgr.engine is None

    @pytest.mark.asyncio
    async def test_close_no_engine(self):
        mgr = _make_mgr()
        mgr.engine = None
        with (
            patch("utils.loop_local.get_loop_local") as mock_gll,
            patch("utils.loop_local.del_loop_local"),
            patch("data.persistence.daos.base_dao.BaseDao._get_maintenance_event") as mock_evt,
        ):
            mock_evt.return_value = MagicMock()
            mock_evt.return_value.set = MagicMock()
            mock_gll.return_value = MagicMock()
            mock_gll.return_value.is_set = MagicMock(return_value=True)
            mock_gll.return_value.set = MagicMock()
            await mgr.close()
            assert mgr._disposed is True

    @pytest.mark.asyncio
    async def test_close_maintenance_event_failure(self):
        mgr = _make_mgr()
        mgr.engine = MagicMock()
        mgr.engine.dispose = AsyncMock()
        # review01-A4 Step2: EngineManager 持有引擎引用（同步）
        mgr._engine_manager.engine = mgr.engine
        with (
            patch("utils.loop_local.get_loop_local") as mock_gll,
            patch("utils.loop_local.del_loop_local"),
            patch(
                "data.persistence.daos.base_dao.BaseDao._get_maintenance_event",
                side_effect=Exception("no event"),
            ),
        ):
            mock_gll.return_value = MagicMock()
            mock_gll.return_value.is_set = MagicMock(return_value=True)
            mock_gll.return_value.set = MagicMock()
            await mgr.close()
            assert mgr._disposed is True


class TestCacheManagerHardReset:
    @pytest.mark.asyncio
    async def test_hard_reset_success(self):
        mgr = _make_mgr()
        with patch.object(mgr, "clear_all_cache", new_callable=AsyncMock):
            await mgr.hard_reset()

    @pytest.mark.asyncio
    async def test_hard_reset_failure(self):
        mgr = _make_mgr()
        with patch.object(
            mgr,
            "clear_all_cache",
            new_callable=AsyncMock,
            side_effect=Exception("reset failed"),
        ):
            with pytest.raises(Exception, match="reset failed"):
                await mgr.hard_reset()


class TestCacheManagerClearAllCache:
    @pytest.mark.asyncio
    async def test_clear_all_cache_success(self):
        mgr = _make_mgr()
        mock_engine_ctx, mock_conn = _make_async_engine_ctx()
        mgr.engine = MagicMock()
        mgr.engine.begin = MagicMock(return_value=mock_engine_ctx)

        with (
            patch("utils.loop_local.get_loop_local") as mock_gll,
            patch("data.persistence.daos.base_dao.BaseDao._get_maintenance_event") as mock_evt,
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_gll.return_value = MagicMock()
            mock_gll.return_value.is_set = MagicMock(return_value=True)
            mock_gll.return_value.clear = MagicMock()
            mock_gll.return_value.set = MagicMock()
            mock_evt.return_value = MagicMock()
            mock_evt.return_value.clear = MagicMock()
            mock_evt.return_value.set = MagicMock()
            mock_migrator.init_db = AsyncMock()
            await mgr.clear_all_cache()

        # CASCADE 主路径：SAVEPOINT 内执行，且不进入 metadata.drop_all 降级分支
        mock_conn.begin_nested.assert_called_once_with()
        mock_conn.run_sync.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_clear_all_cache_sets_maintenance_event(self):
        mgr = _make_mgr()
        mock_event = MagicMock()
        mock_event.is_set = MagicMock(return_value=True)
        mock_event.clear = MagicMock()
        mock_event.set = MagicMock()

        with (
            patch.object(
                CacheManager,
                "_maintenance_event",
                new_callable=PropertyMock,
                return_value=mock_event,
            ),
            patch("data.persistence.daos.base_dao.BaseDao._get_maintenance_event") as mock_evt,
            # D02-03：clear_all_cache 已持 _init_lock，重建走不取锁的 _init_db_locked
            patch.object(mgr, "_init_db_locked", new_callable=AsyncMock),
        ):
            mock_evt.return_value = MagicMock()
            mock_evt.return_value.clear = MagicMock()
            mock_evt.return_value.set = MagicMock()

            mgr.engine = MagicMock()
            mock_engine_ctx, mock_conn = _make_async_engine_ctx()
            mgr.engine.begin = MagicMock(return_value=mock_engine_ctx)

            await mgr.clear_all_cache()
            mock_event.clear.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_clear_all_cache_maintenance_event_set_failure(self):
        """P3-M5-ClassifyError-System-Gap: finally 块 BaseDao._get_maintenance_event().set() 抛异常时走 classify_severity 分支。"""
        mgr = _make_mgr()
        mock_engine_ctx, _ = _make_async_engine_ctx()
        mgr.engine = MagicMock()
        mgr.engine.begin = MagicMock(return_value=mock_engine_ctx)

        with (
            patch("utils.loop_local.get_loop_local") as mock_gll,
            patch("data.persistence.daos.base_dao.BaseDao._get_maintenance_event") as mock_evt,
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_gll.return_value = MagicMock()
            mock_gll.return_value.is_set = MagicMock(return_value=True)
            mock_gll.return_value.clear = MagicMock()
            mock_gll.return_value.set = MagicMock()
            # .clear() 正常但 .set() 抛异常，触发 finally 块 except 路径 (L437-438)
            mock_evt.return_value = MagicMock()
            mock_evt.return_value.clear = MagicMock()
            mock_evt.return_value.set = MagicMock(side_effect=RuntimeError("event set failed"))
            mock_migrator.init_db = AsyncMock()
            await mgr.clear_all_cache()

    @pytest.mark.asyncio
    async def test_clear_all_cache_cascade_failure_uses_savepoint_before_fallback(self):
        """CASCADE 失败降级必须经 SAVEPOINT 隔离（PostgreSQL aborted 事务语义）。

        未加 SAVEPOINT 时，DROP SCHEMA 权限失败会让事务进入 aborted 状态，
        紧随其后的 ``metadata.drop_all()`` 会在同一个已中止事务上执行而失败，
        降级分支实际不可用。本测试以「begin_nested 被调用且降级路径仍执行」锁定该修复。
        """
        mgr = _make_mgr()
        mock_conn = AsyncMock()
        mock_engine_ctx = AsyncMock()
        mock_engine_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_engine_ctx.__aexit__ = AsyncMock(return_value=None)
        mgr.engine = MagicMock()
        mgr.engine.begin = MagicMock(return_value=mock_engine_ctx)

        savepoint_ctx = AsyncMock()
        # __aexit__ 必须返回 falsy，否则 savepoint 会「吞掉」DROP SCHEMA 异常
        savepoint_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_conn.begin_nested = MagicMock(return_value=savepoint_ctx)
        # 第 1 条语句（DROP SCHEMA）失败触发降级；第 2 条为降级路径的 DROP TABLE alembic_version
        mock_conn.execute = AsyncMock(side_effect=[RuntimeError("insufficient privilege"), None])

        mock_event = MagicMock()
        with (
            patch.object(
                CacheManager,
                "_maintenance_event",
                new_callable=PropertyMock,
                return_value=mock_event,
            ),
            patch("data.persistence.daos.base_dao.BaseDao._get_maintenance_event") as mock_evt,
            # D02-03：clear_all_cache 已持 _init_lock，重建走不取锁的 _init_db_locked
            patch.object(mgr, "_init_db_locked", new_callable=AsyncMock),
        ):
            mock_evt.return_value = MagicMock()
            await mgr.clear_all_cache()

        mock_conn.begin_nested.assert_called_once_with()
        mock_conn.run_sync.assert_awaited_once()
        mock_event.set.assert_called_once_with()


class TestCacheManagerWaitForMaintenance:
    @pytest.mark.asyncio
    async def test_already_set(self):
        mgr = _make_mgr()
        mock_event = MagicMock()
        mock_event.is_set = MagicMock(return_value=True)
        with patch.object(
            CacheManager,
            "_maintenance_event",
            new_callable=PropertyMock,
            return_value=mock_event,
        ):
            await mgr.wait_for_maintenance()

    @pytest.mark.asyncio
    async def test_waits_then_set(self):
        mgr = _make_mgr()
        mock_event = MagicMock()
        mock_event.is_set = MagicMock(return_value=False)
        mock_event.wait = AsyncMock()
        with patch.object(
            CacheManager,
            "_maintenance_event",
            new_callable=PropertyMock,
            return_value=mock_event,
        ):
            await mgr.wait_for_maintenance()
            mock_event.wait.assert_called_once_with()


class TestCacheManagerWriteReadDb:
    @pytest.mark.asyncio
    async def test_write_db(self):
        mgr = _make_mgr()
        mock_dao = MagicMock()
        mock_dao._write_db = AsyncMock(return_value=1)
        with patch("data.cache.cache_manager.BaseDao", return_value=mock_dao):
            await mgr.write_db("INSERT INTO test VALUES (?)", ("val",))
            # review03-C12: 默认不再吞错（suppress_errors=False）
            mock_dao._write_db.assert_called_once_with("INSERT INTO test VALUES (?)", ("val",), suppress_errors=False)

    @pytest.mark.asyncio
    async def test_write_db_suppress_optin(self):
        """review03-C12: 显式 suppress_errors=True 仍被透传（如记录清理等可容忍失败路径）。"""
        mgr = _make_mgr()
        mock_dao = MagicMock()
        mock_dao._write_db = AsyncMock(return_value=-1)
        with patch("data.cache.cache_manager.BaseDao", return_value=mock_dao):
            await mgr.write_db("DELETE FROM test", (), suppress_errors=True)
            mock_dao._write_db.assert_called_once_with("DELETE FROM test", (), suppress_errors=True)

    @pytest.mark.asyncio
    async def test_read_db(self):
        mgr = _make_mgr()
        mock_dao = MagicMock()
        mock_dao._read_db = AsyncMock(return_value=pd.DataFrame())
        with patch("data.cache.cache_manager.BaseDao", return_value=mock_dao):
            await mgr.read_db("SELECT * FROM test")
            mock_dao._read_db.assert_called_once_with("SELECT * FROM test", None, suppress_errors=True)


class TestCacheManagerPublicWriteReadDb:
    """Q-P2-1: CacheManager.write_db/read_db are public methods
    (renamed from _write_db/_read_db which were called externally)."""

    @pytest.mark.asyncio
    async def test_write_db_public_method(self):
        mgr = _make_mgr()
        mock_dao = MagicMock()
        mock_dao._write_db = AsyncMock(return_value=1)
        with patch("data.cache.cache_manager.BaseDao", return_value=mock_dao):
            result = await mgr.write_db("INSERT INTO test VALUES (?)", ("val",))
            mock_dao._write_db.assert_called_once_with("INSERT INTO test VALUES (?)", ("val",), suppress_errors=False)
            assert result == 1

    @pytest.mark.asyncio
    async def test_read_db_public_method(self):
        mgr = _make_mgr()
        mock_dao = MagicMock()
        mock_dao._read_db = AsyncMock(return_value=pd.DataFrame({"a": [1]}))
        with patch("data.cache.cache_manager.BaseDao", return_value=mock_dao):
            result = await mgr.read_db("SELECT * FROM test")
            mock_dao._read_db.assert_called_once_with("SELECT * FROM test", None, suppress_errors=True)
            assert len(result) == 1


class TestCacheManagerCheckComprehensiveHealth:
    def _make_health_conn(self):
        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_result = MagicMock()
        mock_result.scalar = MagicMock(return_value=50)
        mock_conn.execute = AsyncMock(return_value=mock_result)
        return mock_conn

    @pytest.mark.asyncio
    async def test_basic_health_check(self):
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=("20240101", "20240614"))
        mgr.stock_dao.count_trade_days = AsyncMock(return_value=100)
        mgr.stock_dao.count_expected_rows = AsyncMock(return_value=5000)

        mock_conn = self._make_health_conn()
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "daily_quotes": {
                        "type": "stock",
                        "quality_config": {"monitor": True, "frequency": "daily"},
                        "sync_config": {"keys": ["ts_code"], "date_col": "trade_date"},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()
            assert "total_stocks" in result
            assert "tables" in result

    @pytest.mark.asyncio
    async def test_health_check_no_date_range(self):
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = self._make_health_conn()
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "daily_quotes": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"], "date_col": "trade_date"},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()
            assert result["global_trade_days"] == 0

    @pytest.mark.asyncio
    async def test_health_check_global_table(self):
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = self._make_health_conn()
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "macro_economy": {
                        "type": "global",
                        "quality_config": {"monitor": True},
                        "sync_config": {},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()

        stats = result["tables"]["macro_economy"]
        assert stats["type"] == "global"
        assert stats["covered"] == 50
        assert stats["ratio"] == 1.0
        # R21：global 表不推断新鲜度，有数据时必须是「未知」(None)，不得伪报 1.0 满分
        assert stats["fresh_ratio"] is None

    @pytest.mark.asyncio
    async def test_health_check_global_table_empty_reports_zero_freshness(self):
        """空 global 表：无数据是已知状态，ratio 与 fresh_ratio 均明确为 0.0。"""
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_result = MagicMock()
        mock_result.scalar = MagicMock(return_value=0)
        mock_conn.execute = AsyncMock(return_value=mock_result)
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "macro_economy": {
                        "type": "global",
                        "quality_config": {"monitor": True},
                        "sync_config": {},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()

        stats = result["tables"]["macro_economy"]
        assert stats["covered"] == 0
        assert stats["ratio"] == 0.0
        assert stats["fresh_ratio"] == 0.0

    @pytest.mark.asyncio
    async def test_health_check_sw_industry_classify_as_global(self):
        """D2-12：sw_industry_classify 为无 ts_code 的全局快照，按 global 检查存在性，
        不得执行 count(DISTINCT ts_code)（原实现会抛 UndefinedColumnError 并计为缺失表）。"""
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = self._make_health_conn()
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "sw_industry_classify": {
                        "type": "global",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["index_code", "sw_level"]},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()

        stats = result["tables"]["sw_industry_classify"]
        assert stats["type"] == "global"
        assert stats["covered"] == 50
        assert stats["ratio"] == 1.0
        assert stats["fresh_ratio"] is None
        # 仅一条 count(*) 查询；不得触发 distinct(ts_code) 探测
        assert mock_conn.execute.await_count == 1
        sql = str(mock_conn.execute.await_args.args[0])
        assert "ts_code" not in sql
        assert "distinct" not in sql.lower()

    @pytest.mark.asyncio
    async def test_health_check_low_freq_dimension_uses_sync_status_freshness(self):
        """D2-12：stock_name_history 的 ann_date 不是同步新鲜度日期，应按 sync_status
        成功同步时点评估新鲜度（此处最近同步 → 1.0），且不探测 ann_date。"""
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        cnt_result = MagicMock()
        cnt_result.scalar = MagicMock(return_value=50)
        sync_result = MagicMock()
        sync_result.first = MagicMock(return_value=(datetime.date.today(), "success"))

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_conn.execute = AsyncMock(side_effect=[cnt_result, sync_result])
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "stock_name_history": {
                        "quality_config": {"monitor": True, "freshness_source": "sync_status"},
                        "sync_config": {"keys": ["ts_code", "start_date"]},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()

        stats = result["tables"]["stock_name_history"]
        assert stats["fresh_ratio"] == 1.0
        assert mock_conn.execute.await_count == 2
        sqls = [str(c.args[0]) for c in mock_conn.execute.await_args_list]
        assert any("sync_status" in s and "last_sync_date" in s for s in sqls)
        # ann_date 不得被当作新鲜度探测列
        assert all("ann_date" not in s for s in sqls)

    @pytest.mark.asyncio
    async def test_health_check_low_freq_dimension_without_success_reports_zero(self):
        """D2-12：sync_status 无成功同步记录时，低频维度表新鲜度为 0.0（未证实新鲜）。"""
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        cnt_result = MagicMock()
        cnt_result.scalar = MagicMock(return_value=50)
        sync_result = MagicMock()
        sync_result.first = MagicMock(return_value=(datetime.date.today(), "skipped_permission"))

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_conn.execute = AsyncMock(side_effect=[cnt_result, sync_result])
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "stock_name_history": {
                        "quality_config": {"monitor": True, "freshness_source": "sync_status"},
                        "sync_config": {"keys": ["ts_code", "start_date"]},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()

        assert result["tables"]["stock_name_history"]["fresh_ratio"] == 0.0

    @pytest.mark.asyncio
    async def test_health_check_skips_missing_stock_code_column(self):
        """D2-12：stock 类型表若无 ts_code/con_code 列，直接判 ratio=0，
        不得发出必抛 UndefinedColumnError 的查询。"""
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_conn.execute = AsyncMock()
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "trade_cal": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["cal_date"]},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()

        stats = result["tables"]["trade_cal"]
        assert stats["covered"] == 0
        assert stats["ratio"] == 0.0
        assert mock_conn.execute.await_count == 0

    @pytest.mark.asyncio
    async def test_health_check_date_candidates_filtered_by_orm_columns(self):
        """D2-12：日期候选列先按 ORM 实际列集合过滤，不存在的列（trade_date）不得被探测；
        repurchase 仅 end_date/ann_date 存在，应直接对 end_date 取 max。"""
        from utils.time_utils import get_now

        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        cnt_result = MagicMock()
        cnt_result.scalar = MagicMock(return_value=50)
        date_result = MagicMock()
        date_result.scalar = MagicMock(return_value=get_now().date())

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_conn.execute = AsyncMock(side_effect=[cnt_result, date_result])
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "repurchase": {
                        "quality_config": {"monitor": True},
                        # 配置了一个 repurchase 不存在的列，应被 ORM 列集合过滤掉
                        "sync_config": {"keys": ["ts_code", "ann_date"], "date_col": "trade_date"},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()

        stats = result["tables"]["repurchase"]
        assert stats["fresh_ratio"] == 1.0
        sqls = [str(c.args[0]) for c in mock_conn.execute.await_args_list]
        assert all("trade_date" not in s for s in sqls)
        assert any("end_date" in s for s in sqls)

    @pytest.mark.asyncio
    async def test_health_check_table_error(self):
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_conn.execute = AsyncMock(side_effect=Exception("no such table: test"))

        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "test_table": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"]},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()
            assert "test_table" in result["tables"]
            assert result["tables"]["test_table"]["ratio"] == 0

    @pytest.mark.asyncio
    async def test_health_check_baseline_failure(self):
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(side_effect=Exception("db error"))

        mock_conn = self._make_health_conn()
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "daily_quotes": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"]},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()
            assert result["global_trade_days"] == 0

    @pytest.mark.asyncio
    async def test_health_check_active_stock_count_failure_is_unknown_not_full(self):
        """R21：活跃股票数查询失败时基线未知，不得以 1 兜底使覆盖率伪造成 100%。"""
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(side_effect=Exception("count failed"))
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = self._make_health_conn()  # count scalar = 50
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "daily_quotes": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"]},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()

        assert result["total_stocks"] == 0
        assert result["tables"]["daily_quotes"]["ratio"] == 0.0

    @pytest.mark.asyncio
    async def test_health_check_baseline_calc_failure(self):
        """P3-M5-ClassifyError-System-Gap: count_trade_days 抛异常时走 classify_severity 分支 (L681)。

        get_date_range 返回有效元组使 baseline try 块被进入，但 count_trade_days 抛异常，
        触发 except 块的 classify_severity 调用。
        """
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=("20240101", "20240614"))
        mgr.stock_dao.count_trade_days = AsyncMock(side_effect=Exception("count failed"))

        mock_conn = self._make_health_conn()
        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {},
            ),
        ):
            result = await mgr.check_comprehensive_health()
            assert result["global_trade_days"] == 0

    @pytest.mark.asyncio
    async def test_health_check_table_query_not_found_error(self):
        """P3-M5-ClassifyError-System-Gap: 表查询抛 'no such table' 时走 classify_error not_found 分支 (L870-L871)。

        使用真实模型表名 'daily_quotes' 使 tbl 非空（进入 try 块），
        conn.execute 抛 'no such table' 异常触发 classify_error code='not_found' 分支。
        """
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_conn.execute = AsyncMock(side_effect=Exception("no such table: daily_quotes"))

        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "daily_quotes": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"]},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()
            assert "daily_quotes" in result["tables"]
            assert result["tables"]["daily_quotes"]["ratio"] == 0

    @pytest.mark.asyncio
    async def test_health_check_table_query_generic_error(self):
        """P3-M5-ClassifyError-System-Gap: 表查询抛非 not_found 异常时走 else 分支 (L877)。

        conn.execute 抛 'connection reset' 异常，classify_error code 非 'not_found'，
        触发 else 分支的 classify_severity 调用。
        """
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_conn.execute = AsyncMock(side_effect=Exception("connection reset by peer"))

        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "daily_quotes": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"]},
                    },
                },
            ),
        ):
            result = await mgr.check_comprehensive_health()
            assert "daily_quotes" in result["tables"]
            assert result["tables"]["daily_quotes"]["ratio"] == 0

    @pytest.mark.asyncio
    async def test_health_check_table_query_interrupted_raises_engine_disposed(self):
        """P1-4: 表查询抛 'connection was closed' (interrupted) 时必须抛 EngineDisposedError。

        竞态场景：close() 在 check_comprehensive_health 期间执行，引擎被释放。
        原行为：异常被吞没，返回 ratio=0 误导健康报告为"表不健康"。
        修复后：抛出 EngineDisposedError 触发上层调用方异常处理，避免静默降级。
        """
        from data.persistence.daos.base_dao import EngineDisposedError

        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        # classify_error 对 "connection was closed" 识别为 interrupted
        mock_conn.execute = AsyncMock(side_effect=Exception("connection was closed in the middle of operation"))

        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "daily_quotes": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"]},
                    },
                },
            ),
        ):
            with pytest.raises(EngineDisposedError, match="Engine disposed during check"):
                await mgr.check_comprehensive_health()

    @pytest.mark.asyncio
    async def test_health_check_engine_disposed_message_is_sanitized(self):
        """R9：EngineDisposedError 消息随异常上抛，不得携带原始异常中的 token 明文。"""
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_conn.execute = AsyncMock(
            side_effect=Exception("connection was closed token=abcdef123456789"),
        )

        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "daily_quotes": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"], "date_col": "trade_date"},
                    },
                },
            ),
        ):
            with pytest.raises(EngineDisposedError) as exc_info:
                await mgr.check_comprehensive_health()

        assert "abcdef123456789" not in str(exc_info.value)
        assert "Engine disposed during check" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_health_check_engine_disposed_propagates_through_gather(self):
        """P1-4: 多表并发检查中某表抛 EngineDisposedError 时必须优先传播。

        场景：两个 monitored 表，表A 的 conn 正常，表B 的 conn 在 count 查询时抛 interrupted。
        修复前：gather 收集异常后当作普通失败 continue，返回部分健康报告。
        修复后：检测到 EngineDisposedError 优先 raise，避免误导性健康报告。
        """
        from data.persistence.daos.base_dao import EngineDisposedError

        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        # 表A 正常 conn
        mock_conn_ok = MagicMock()
        mock_conn_ok.execution_options = AsyncMock(return_value=mock_conn_ok)
        mock_result_ok = MagicMock()
        mock_result_ok.scalar = MagicMock(return_value=10)
        mock_conn_ok.execute = AsyncMock(return_value=mock_result_ok)

        # 表B 异常 conn：count 查询抛 interrupted
        mock_conn_bad = MagicMock()
        mock_conn_bad.execution_options = AsyncMock(return_value=mock_conn_bad)
        mock_conn_bad.execute = AsyncMock(side_effect=Exception("connection was closed in the middle of operation"))

        # engine.connect() 每次返回独立 ctx：第 1 次表A，第 2 次表B
        mock_engine_ctx_ok, _ = _make_async_engine_ctx(mock_conn_ok)
        mock_engine_ctx_bad, _ = _make_async_engine_ctx(mock_conn_bad)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(side_effect=[mock_engine_ctx_ok, mock_engine_ctx_bad])

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "daily_quotes": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"], "date_col": "trade_date"},
                    },
                    "stock_basic": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"]},
                    },
                },
            ),
        ):
            with pytest.raises(EngineDisposedError, match="Engine disposed during check"):
                await mgr.check_comprehensive_health()

    @pytest.mark.asyncio
    async def test_health_check_raises_cancelled_error_when_cancel_event_set(self):
        """P3-M5: 传入 cancel_event 且在 DB 操作期间被 set 时，健康检查及时中止并抛 CancelledError。

        场景：DB 操作（conn.execute）执行期间 cancel_event 被 set，随后的 _check_cancel()
        检测到取消信号立即 raise asyncio.CancelledError，经 gather 封装重新抛出。
        """
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        cancel_event = asyncio.Event()

        async def _execute_that_set_cancel(*args, **kwargs):
            cancel_event.set()
            mock_result = MagicMock()
            mock_result.scalar = MagicMock(return_value=50)
            return mock_result

        mock_conn = MagicMock()
        mock_conn.execution_options = AsyncMock(return_value=mock_conn)
        mock_conn.execute = AsyncMock(side_effect=_execute_that_set_cancel)

        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            patch(
                "data.cache.cache_manager.TABLE_DEFINITIONS",
                {
                    "daily_quotes": {
                        "type": "stock",
                        "quality_config": {"monitor": True},
                        "sync_config": {"keys": ["ts_code"], "date_col": "trade_date"},
                    },
                },
            ),
        ):
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await mgr.check_comprehensive_health(cancel_event=cancel_event)
            # P3-M5: 强断言——抛出的确为取消信号（CancelledError），而非其它异常被包装
            assert isinstance(exc_info.value, asyncio.CancelledError)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("pool_size", "expected_limit"), [(10, 6), (5, 3), (2, 1)])
    async def test_health_check_limits_table_scan_concurrency(self, pool_size, expected_limit):
        """D02-10：受监控表并发扫描必须按 min(6, pool_size-2) 限流（且至少 1）。

        探针在 ``engine.connect()`` 上下文进入/退出时计数——即同时持有的连接数，
        这正是连接池争抢的真实度量。未限流时 8 张表会同时占 8 条连接，
        业务查询只能在 pool_timeout 内排队。
        """
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        probe_conn = MagicMock()
        probe_conn.execution_options = AsyncMock(return_value=probe_conn)
        probe_result = MagicMock()
        probe_result.scalar = MagicMock(return_value=50)
        probe_conn.execute = AsyncMock(return_value=probe_result)

        active = 0
        max_active = 0

        class _ProbeCtx:
            async def __aenter__(self):
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                # 让出事件循环：使并发协程真正重叠，探针才能观测到并发峰值
                await asyncio.sleep(0)
                return probe_conn

            async def __aexit__(self, *_exc):
                nonlocal active
                active -= 1
                return None

        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(side_effect=_ProbeCtx)

        probe_tables = {
            name: {"type": "global", "quality_config": {"monitor": True}, "sync_config": {}}
            for name in (
                "stock_basic",
                "stock_concepts",
                "daily_quotes",
                "daily_indicators",
                "top_list",
                "sync_status",
                "index_daily",
                "dividend",
            )
        }
        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock) as wait_mock,
            patch("data.cache.cache_manager.get_db_pool_config", return_value={"pool_size": pool_size}),
            patch("data.cache.cache_manager.TABLE_DEFINITIONS", probe_tables),
        ):
            result = await mgr.check_comprehensive_health()

        assert set(result["tables"]) == set(probe_tables)
        assert max_active <= expected_limit
        # 限流值未被过度收紧（否则扫描会退化为串行甚至卡死）
        assert max_active >= min(expected_limit, len(probe_tables))
        assert active == 0
        # 每张表建连前都要重新等待维护窗口（D02-10）：1 次入口等待 + N 次子协程等待
        assert wait_mock.await_count == len(probe_tables) + 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mutation", ["engine_replaced", "manager_disposed", "provider_disposed"])
    async def test_health_check_rechecks_engine_before_connect(self, mutation):
        """D02-10/R5：排队等待许可期间引擎被替换/释放，建连前复检必须抛 EngineDisposedError。

        场景：第一张表检查期间发生 close()/引擎替换，第二张表拿到许可后不得在
        已释放引擎上建连，也不得静默降级为「表不健康」（污染健康指标）。
        """
        mgr = _make_mgr()
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=100)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))

        cnt_result = MagicMock()
        cnt_result.scalar = MagicMock(return_value=50)

        first_conn = MagicMock()
        first_conn.execution_options = AsyncMock(return_value=first_conn)

        async def _mutate_engine(*_args, **_kwargs):
            if mutation == "engine_replaced":
                replacement = MagicMock()
                mgr.engine = replacement
                mgr._engine_manager.engine = replacement
            elif mutation == "manager_disposed":
                mgr._disposed = True
            else:
                engine_provider.set_engine(mgr.engine)
                engine_provider.mark_disposed(True)
            return cnt_result

        first_conn.execute = AsyncMock(side_effect=_mutate_engine)
        first_ctx, _ = _make_async_engine_ctx(first_conn)

        idle_conn = MagicMock()
        idle_conn.execution_options = AsyncMock(return_value=idle_conn)
        idle_conn.execute = AsyncMock(return_value=cnt_result)
        idle_ctx, _ = _make_async_engine_ctx(idle_conn)

        mgr.engine = MagicMock()
        mgr._engine_manager.engine = mgr.engine
        mgr.engine.connect = MagicMock(side_effect=[first_ctx, idle_ctx, idle_ctx])

        two_tables = {
            name: {"type": "global", "quality_config": {"monitor": True}, "sync_config": {}}
            for name in ("stock_basic", "daily_quotes")
        }
        try:
            with (
                patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
                # pool_size=3 → 限流 1：串行执行，保证第一张表先完成变更
                patch("data.cache.cache_manager.get_db_pool_config", return_value={"pool_size": 3}),
                patch("data.cache.cache_manager.TABLE_DEFINITIONS", two_tables),
            ):
                with pytest.raises(EngineDisposedError, match="Engine replaced/disposed before checking"):
                    await mgr.check_comprehensive_health()
        finally:
            engine_provider.reset_engine_provider()


class TestCacheManagerCheckTableHasData:
    @pytest.mark.asyncio
    async def test_invalid_table_name(self):
        mgr = _make_mgr()
        result = await mgr.check_table_has_data("invalid_table")
        assert result is False

    @pytest.mark.asyncio
    async def test_valid_table_with_data(self):
        mgr = _make_mgr()
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.first = MagicMock(return_value=(1,))
        mock_conn.execute = AsyncMock(return_value=mock_result)

        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with patch("data.persistence.daos.quote_dao._SAFE_TABLE_NAMES", {"daily_quotes"}):
            result = await mgr.check_table_has_data("daily_quotes")
            assert result is True

    @pytest.mark.asyncio
    async def test_valid_table_no_data(self):
        mgr = _make_mgr()
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.first = MagicMock(return_value=None)
        mock_conn.execute = AsyncMock(return_value=mock_result)

        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with patch("data.persistence.daos.quote_dao._SAFE_TABLE_NAMES", {"daily_quotes"}):
            result = await mgr.check_table_has_data("daily_quotes")
            assert result is False

    @pytest.mark.asyncio
    async def test_table_query_exception(self):
        mgr = _make_mgr()
        mock_conn = AsyncMock()
        mock_conn.execute = AsyncMock(side_effect=Exception("query error"))

        mock_engine_ctx, _ = _make_async_engine_ctx(mock_conn)
        mgr.engine = MagicMock()
        mgr.engine.connect = MagicMock(return_value=mock_engine_ctx)

        with patch("data.persistence.daos.quote_dao._SAFE_TABLE_NAMES", {"daily_quotes"}):
            result = await mgr.check_table_has_data("daily_quotes")
            assert result is False

    @pytest.mark.asyncio
    async def test_disposed_engine_propagates_not_false(self):
        """R5：引擎已释放时不得把 EngineDisposedError 吞成 False（伪装成「表无数据」）。"""
        mgr = _make_mgr()
        mgr._disposed = True

        with patch("data.persistence.daos.quote_dao._SAFE_TABLE_NAMES", {"daily_quotes"}):
            with pytest.raises(EngineDisposedError) as exc_info:
                await mgr.check_table_has_data("daily_quotes")
        assert str(exc_info.value) == "CacheManager disposed during check_table_has_data"


class TestCacheManagerGetConnectionString:
    """连接串获取逻辑（review01-A4 Step2 移入 EngineManager）。"""

    @patch("config.DB_URL", "postgresql+asyncpg://user:pass@localhost/fallbackdb")
    def test_fallback_to_config(self):
        em = EngineManager()
        with patch("utils.config_handler.ConfigHandler.get_db_url", return_value=None):
            result = em.get_connection_string()
            assert result == "postgresql+asyncpg://user:pass@localhost/fallbackdb"

    @patch("config.DB_URL", None)
    def test_no_url_available(self):
        em = EngineManager()
        with patch("utils.config_handler.ConfigHandler.get_db_url", return_value=None):
            result = em.get_connection_string()
            assert result is None

    def test_config_handler_has_url(self):
        em = EngineManager()
        with patch(
            "utils.config_handler.ConfigHandler.get_db_url",
            return_value="postgresql://user:pass@host/db",
        ):
            result = em.get_connection_string()
            assert result == "postgresql://user:pass@host/db"


class TestCacheManagerPrefetchAuxiliaryData:
    @pytest.mark.asyncio
    async def test_prefetch_with_all_data(self):
        mgr = _make_mgr()
        mgr.financial_dao.get_fina_audit_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "audit": ["clean"]})
        )
        mgr.financial_dao.get_dividend_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "dividend": ["1.0"]})
        )
        mgr.financial_dao.get_pledge_stat_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "pledge": ["5.0"]})
        )
        mgr.holder_dao.get_top10_holders_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holder": ["张三"]})
        )
        mgr.financial_dao.get_fina_mainbz_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "mainbz": ["银行"]})
        )
        mgr.financial_dao.get_financial_reports_history_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "revenue": [100]})
        )
        mgr.holder_dao.get_stk_holdernumber_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holdernumber": [50000]})
        )

        result = await mgr.prefetch_auxiliary_data(["000001.SZ"])
        assert "000001.SZ" in result
        assert "audit" in result["000001.SZ"]
        assert "dividend" in result["000001.SZ"]
        assert "pledge" in result["000001.SZ"]
        assert "holders" in result["000001.SZ"]
        assert "mainbz" in result["000001.SZ"]
        assert "financial_history" in result["000001.SZ"]
        assert "holdernumber" in result["000001.SZ"]

    @pytest.mark.asyncio
    async def test_prefetch_multiple_codes(self):
        mgr = _make_mgr()
        mgr.financial_dao.get_fina_audit_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "audit": ["clean", "clean"]})
        )
        mgr.financial_dao.get_dividend_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_pledge_stat_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.holder_dao.get_top10_holders_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_fina_mainbz_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_financial_reports_history_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.holder_dao.get_stk_holdernumber_batch = AsyncMock(return_value=pd.DataFrame())

        result = await mgr.prefetch_auxiliary_data(["000001.SZ", "000002.SZ"])
        assert "000001.SZ" in result
        assert "000002.SZ" in result
        assert "audit" in result["000001.SZ"]
        assert "audit" in result["000002.SZ"]

    @pytest.mark.asyncio
    async def test_prefetch_uses_gather_not_sequential(self):
        """并发性判据：7 路慢查询同时在飞（max_active == 7）而非串行（max_active == 1）。

        原实现以 wall-clock 阈值（elapsed < 0.5s）间接推断并发，且 mock 未接
        ``as_of_date`` kwarg，7 路慢查询从未执行——度量到的只是异常路径的日志/脱敏
        开销（Windows CI 覆盖率下实测 0.65s），负载一变即抖（2026-09-24 CI 失败）。
        改为直接观测在飞路数：与机器负载无关，串行实现必然失败。
        """
        mgr = _make_mgr()

        active = 0
        max_active = 0

        async def slow_query(ts_codes, **kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            active -= 1
            return pd.DataFrame({"ts_code": ts_codes, "val": [1] * len(ts_codes)})

        mgr.financial_dao.get_fina_audit_batch = AsyncMock(side_effect=slow_query)
        mgr.financial_dao.get_dividend_batch = AsyncMock(side_effect=slow_query)
        mgr.financial_dao.get_pledge_stat_batch = AsyncMock(side_effect=slow_query)
        mgr.holder_dao.get_top10_holders_batch = AsyncMock(side_effect=slow_query)
        mgr.financial_dao.get_fina_mainbz_batch = AsyncMock(side_effect=slow_query)
        mgr.financial_dao.get_financial_reports_history_batch = AsyncMock(side_effect=slow_query)
        mgr.holder_dao.get_stk_holdernumber_batch = AsyncMock(side_effect=slow_query)

        result = await mgr.prefetch_auxiliary_data(["000001.SZ"])

        assert active == 0, f"全部请求结束后在飞计数应归零，实际仍为 {active} 路（请求未释放/计数泄漏）"
        assert max_active == 7, f"应 7 路并发（gather），实际最大在飞 {max_active} 路"
        assert "000001.SZ" in result
        assert "audit" in result["000001.SZ"], "慢查询结果应被消费（mock 未被调用即签名漂移）"

    @pytest.mark.asyncio
    async def test_prefetch_auxiliary_data_partial_failure(self):
        mgr = _make_mgr()
        mgr.financial_dao.get_fina_audit_batch = AsyncMock(side_effect=RuntimeError("DB error"))
        mgr.financial_dao.get_dividend_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "div": [1.0]})
        )
        mgr.financial_dao.get_pledge_stat_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.holder_dao.get_top10_holders_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_fina_mainbz_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_financial_reports_history_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.holder_dao.get_stk_holdernumber_batch = AsyncMock(return_value=pd.DataFrame())

        result = await mgr.prefetch_auxiliary_data(["000001.SZ"])
        assert "000001.SZ" in result
        assert "dividend" in result["000001.SZ"]
        assert "audit" not in result["000001.SZ"]

    @pytest.mark.asyncio
    async def test_prefetch_engine_disposed_propagates(self):
        """R5：引擎已释放时不得降级为「该辅助表无数据」，必须向上传播。"""
        mgr = _make_mgr()
        mgr.financial_dao.get_fina_audit_batch = AsyncMock(side_effect=EngineDisposedError("disposed"))

        with pytest.raises(EngineDisposedError) as exc_info:
            await mgr.prefetch_auxiliary_data(["000001.SZ"])
        assert str(exc_info.value) == "disposed"

    @pytest.mark.asyncio
    async def test_prefetch_auxiliary_data_missing_ts_code_column(self):
        mgr = _make_mgr()
        mgr.financial_dao.get_fina_audit_batch = AsyncMock(return_value=pd.DataFrame({"other_col": [1]}))
        mgr.financial_dao.get_dividend_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_pledge_stat_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.holder_dao.get_top10_holders_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_fina_mainbz_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_financial_reports_history_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.holder_dao.get_stk_holdernumber_batch = AsyncMock(return_value=pd.DataFrame())

        result = await mgr.prefetch_auxiliary_data(["000001.SZ"])
        assert "000001.SZ" in result
        assert "audit" not in result["000001.SZ"]

    @pytest.mark.asyncio
    async def test_prefetch_with_as_of_date(self):
        mgr = _make_mgr()
        mgr.financial_dao.get_fina_audit_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "audit": ["clean"]})
        )
        mgr.financial_dao.get_dividend_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "dividend": ["1.0"]})
        )
        mgr.financial_dao.get_pledge_stat_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "pledge": ["5.0"]})
        )
        mgr.holder_dao.get_top10_holders_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holder": ["张三"]})
        )
        mgr.financial_dao.get_fina_mainbz_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "mainbz": ["银行"]})
        )
        mgr.financial_dao.get_financial_reports_history_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "revenue": [100]})
        )
        mgr.holder_dao.get_stk_holdernumber_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holdernumber": [50000]})
        )

        result = await mgr.prefetch_auxiliary_data(["000001.SZ"], as_of_date="20240701")
        assert "000001.SZ" in result
        mgr.financial_dao.get_fina_audit_batch.assert_called_with(["000001.SZ"], as_of_date="20240701")
        mgr.financial_dao.get_dividend_batch.assert_called_with(["000001.SZ"], as_of_date="20240701")
        mgr.financial_dao.get_pledge_stat_batch.assert_called_with(["000001.SZ"], as_of_date="20240701")
        mgr.holder_dao.get_top10_holders_batch.assert_called_with(["000001.SZ"], as_of_date="20240701")
        mgr.financial_dao.get_fina_mainbz_batch.assert_called_with(["000001.SZ"], as_of_date="20240701")
        mgr.financial_dao.get_financial_reports_history_batch.assert_called_with(["000001.SZ"], as_of_date="20240701")
        mgr.holder_dao.get_stk_holdernumber_batch.assert_called_with(["000001.SZ"], as_of_date="20240701")
        # D6-09/R24：申万 L2 行业映射必须透传 as_of_date，防止历史回放注入当前行业
        mgr.sw_industry_member_dao.get_sw_l2_mapping.assert_called_with(["000001.SZ"], as_of_date="20240701")

    @pytest.mark.asyncio
    async def test_prefetch_without_as_of_date(self):
        mgr = _make_mgr()
        mgr.financial_dao.get_fina_audit_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "audit": ["clean"]})
        )
        mgr.financial_dao.get_dividend_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_pledge_stat_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.holder_dao.get_top10_holders_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_fina_mainbz_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.financial_dao.get_financial_reports_history_batch = AsyncMock(return_value=pd.DataFrame())
        mgr.holder_dao.get_stk_holdernumber_batch = AsyncMock(return_value=pd.DataFrame())

        result = await mgr.prefetch_auxiliary_data(["000001.SZ"], as_of_date=None)
        assert "000001.SZ" in result
        mgr.financial_dao.get_fina_audit_batch.assert_called_with(["000001.SZ"], as_of_date=None)
        # D6-09：无时点约束时显式透传 None，保持既有「当前有效」回退语义
        mgr.sw_industry_member_dao.get_sw_l2_mapping.assert_called_with(["000001.SZ"], as_of_date=None)


class TestCacheManagerMaintenanceEvent:
    def test_maintenance_event_property(self):
        mgr = _make_mgr()
        mock_event = MagicMock()
        with patch("data.cache.cache_manager.get_loop_local", return_value=mock_event):
            result = mgr._maintenance_event
            assert result == mock_event

    def test_init_lock_property(self):
        mgr = _make_mgr()
        mock_lock = MagicMock()
        with patch("data.cache.cache_manager.get_loop_local", return_value=mock_lock):
            result = mgr._init_lock
            assert result == mock_lock


class TestCacheManagerInit:
    @patch("data.cache.engine_manager.ConfigHandler.get_db_url", return_value=None)
    @patch("config.DB_URL", None)
    def test_init_no_connection_string(self, mock_url):
        CacheManager._instance = None
        CacheManager._initialized = False
        mgr = CacheManager()
        assert mgr.engine is None

    @patch(
        "data.cache.engine_manager.ConfigHandler.get_db_url",
        return_value="postgresql+asyncpg://user:pass@localhost/testdb",
    )
    @patch("data.cache.engine_manager.create_async_engine")
    def test_init_with_connection_string(self, mock_create, mock_url):
        CacheManager._instance = None
        CacheManager._initialized = False
        mock_engine = MagicMock()
        mock_create.return_value = mock_engine
        with (
            patch(
                "utils.config_handler.ConfigHandler.get_db_connection_pool_size",
                return_value="10",
            ),
            patch(
                "utils.config_handler.ConfigHandler.get_db_max_overflow",
                return_value="5",
            ),
            patch(
                "utils.config_handler.ConfigHandler.get_db_pool_timeout",
                return_value="30",
            ),
            patch(
                "utils.config_handler.ConfigHandler.get_db_pool_recycle",
                return_value="1800",
            ),
            patch(
                "utils.config_handler.ConfigHandler.get_db_pool_pre_ping",
                return_value=True,
            ),
        ):
            mgr = CacheManager()
            assert mgr.engine == mock_engine


class TestCacheManagerDelegationsWithWait:
    @pytest.mark.asyncio
    async def test_get_bulk_table_counts(self):
        mgr = CacheManager.__new__(CacheManager)
        mgr._initialized = True
        mgr.quote_dao = MagicMock()
        mgr.quote_dao.get_bulk_table_counts = AsyncMock(return_value={})
        result = await mgr.get_bulk_table_counts("daily_quotes", "2024-01-01", "2024-06-14")
        assert result == {}
        mgr.quote_dao.get_bulk_table_counts.assert_called_once_with("daily_quotes", "2024-01-01", "2024-06-14")

    @pytest.mark.asyncio
    async def test_get_bulk_expected_stock_counts(self):
        mgr = CacheManager.__new__(CacheManager)
        mgr._initialized = True
        mgr.quote_dao = MagicMock()
        mgr.quote_dao.get_bulk_expected_stock_counts = AsyncMock(return_value={})
        result = await mgr.get_bulk_expected_stock_counts("2024-01-01", "2024-06-14")
        assert result == {}
        mgr.quote_dao.get_bulk_expected_stock_counts.assert_called_once_with("2024-01-01", "2024-06-14")

    @pytest.mark.asyncio
    async def test_get_bulk_sync_quality_scores(self):
        mgr = CacheManager.__new__(CacheManager)
        mgr._initialized = True
        mgr.quote_dao = MagicMock()
        mgr.quote_dao.get_bulk_sync_quality_scores = AsyncMock(return_value={})
        result = await mgr.get_bulk_sync_quality_scores("2024-01-01", "2024-06-14")
        assert result == {}
        mgr.quote_dao.get_bulk_sync_quality_scores.assert_called_once_with("2024-01-01", "2024-06-14", None)

    @pytest.mark.asyncio
    async def test_get_expected_stock_count(self):
        mgr = CacheManager.__new__(CacheManager)
        mgr._initialized = True
        mgr.quote_dao = MagicMock()
        mgr.quote_dao.get_expected_stock_count = AsyncMock(return_value=5000)
        result = await mgr.get_expected_stock_count("2024-06-14")
        assert result == 5000

    @pytest.mark.asyncio
    async def test_get_sync_quality_score(self):
        mgr = CacheManager.__new__(CacheManager)
        mgr._initialized = True
        mgr.quote_dao = MagicMock()
        mgr.quote_dao.get_sync_quality_score = AsyncMock(return_value={})
        result = await mgr.get_sync_quality_score("2024-06-14")
        assert result == {}
        mgr.quote_dao.get_sync_quality_score.assert_called_once_with("2024-06-14")

    @pytest.mark.asyncio
    async def test_get_field_completeness(self):
        mgr = CacheManager.__new__(CacheManager)
        mgr._initialized = True
        mgr.quote_dao = MagicMock()
        mgr.quote_dao.get_field_completeness = AsyncMock(return_value={})
        with patch("utils.loop_local.get_loop_local") as mock_gll:
            mock_gll.return_value = MagicMock()
            mock_gll.return_value.is_set = MagicMock(return_value=True)
            result = await mgr.get_field_completeness("2024-06-14")
            assert result == {}
            mgr.quote_dao.get_field_completeness.assert_called_once_with("2024-06-14")


class TestCacheManagerDelegations:
    def _make_mgr(self):
        mgr = CacheManager.__new__(CacheManager)
        mgr._initialized = True
        mgr.engine = MagicMock()
        mgr.stock_dao = MagicMock()
        mgr.quote_dao = MagicMock()
        mgr.financial_dao = MagicMock()
        mgr.sync_dao = MagicMock()
        mgr.market_dao = MagicMock()
        mgr.screener_dao = MagicMock()
        mgr.macro_dao = MagicMock()
        mgr.holder_dao = MagicMock()
        return mgr

    @pytest.mark.asyncio
    async def test_get_concepts(self):
        mgr = self._make_mgr()
        mgr.stock_dao.get_concepts = AsyncMock(return_value={})
        result = await mgr.get_concepts()
        assert result == {}
        mgr.stock_dao.get_concepts.assert_called_once_with(None)

    @pytest.mark.asyncio
    async def test_get_trade_cal_range(self):
        mgr = self._make_mgr()
        mgr.stock_dao.get_trade_cal_range = AsyncMock(return_value=(None, None))
        result = await mgr.get_trade_cal_range()
        assert result == (None, None)
        mgr.stock_dao.get_trade_cal_range.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_get_financial_reports_history(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_financial_reports_history = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_financial_reports_history("000001.SZ")
        assert result is not None
        mgr.financial_dao.get_financial_reports_history.assert_called_once_with("000001.SZ", 8, as_of_date=None)

    @pytest.mark.asyncio
    async def test_get_financial_reports_history_with_as_of_date(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_financial_reports_history = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_financial_reports_history("000001.SZ", as_of_date="2024-07-01")
        assert result is not None
        mgr.financial_dao.get_financial_reports_history.assert_called_once_with("000001.SZ", 8, as_of_date="2024-07-01")

    @pytest.mark.asyncio
    async def test_get_fina_audit(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_fina_audit_batch = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_fina_audit("000001.SZ")
        assert result is not None
        mgr.financial_dao.get_fina_audit_batch.assert_called_once_with(["000001.SZ"], as_of_date=None)

    @pytest.mark.asyncio
    async def test_get_fina_audit_with_as_of_date(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_fina_audit_batch = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_fina_audit("000001.SZ", as_of_date="2024-07-01")
        assert result is not None
        mgr.financial_dao.get_fina_audit_batch.assert_called_once_with(["000001.SZ"], as_of_date="2024-07-01")

    @pytest.mark.asyncio
    async def test_get_fina_mainbz(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_fina_mainbz = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_fina_mainbz("000001.SZ")
        assert result is not None
        mgr.financial_dao.get_fina_mainbz.assert_called_once_with("000001.SZ", as_of_date=None)

    @pytest.mark.asyncio
    async def test_get_fina_mainbz_with_as_of_date(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_fina_mainbz = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_fina_mainbz("000001.SZ", as_of_date="2024-07-01")
        assert result is not None
        mgr.financial_dao.get_fina_mainbz.assert_called_once_with("000001.SZ", as_of_date="2024-07-01")

    @pytest.mark.asyncio
    async def test_get_dividend(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_dividend_batch = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_dividend("000001.SZ")
        assert result is not None
        mgr.financial_dao.get_dividend_batch.assert_called_once_with(["000001.SZ"], as_of_date=None)

    @pytest.mark.asyncio
    async def test_get_dividend_with_as_of_date(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_dividend_batch = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_dividend("000001.SZ", as_of_date="2024-07-01")
        assert result is not None
        mgr.financial_dao.get_dividend_batch.assert_called_once_with(["000001.SZ"], as_of_date="2024-07-01")

    @pytest.mark.asyncio
    async def test_get_pledge_stat(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_pledge_stat_batch = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_pledge_stat("000001.SZ")
        assert result is not None
        mgr.financial_dao.get_pledge_stat_batch.assert_called_once_with(["000001.SZ"], as_of_date=None)

    @pytest.mark.asyncio
    async def test_get_pledge_stat_with_as_of_date(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_pledge_stat_batch = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_pledge_stat("000001.SZ", as_of_date="2024-07-01")
        assert result is not None
        mgr.financial_dao.get_pledge_stat_batch.assert_called_once_with(["000001.SZ"], as_of_date="2024-07-01")

    @pytest.mark.asyncio
    async def test_get_top10_holders(self):
        mgr = self._make_mgr()
        mgr.holder_dao.get_top10_holders = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_top10_holders("000001.SZ")
        assert result is not None
        mgr.holder_dao.get_top10_holders.assert_called_once_with("000001.SZ", as_of_date=None)

    @pytest.mark.asyncio
    async def test_get_top10_holders_with_as_of_date(self):
        mgr = self._make_mgr()
        mgr.holder_dao.get_top10_holders = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_top10_holders("000001.SZ", as_of_date="2024-07-01")
        assert result is not None
        mgr.holder_dao.get_top10_holders.assert_called_once_with("000001.SZ", as_of_date="2024-07-01")

    @pytest.mark.asyncio
    async def test_get_stk_holdernumber(self):
        mgr = self._make_mgr()
        mgr.holder_dao.get_stk_holdernumber = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_stk_holdernumber("000001.SZ")
        assert result is not None
        mgr.holder_dao.get_stk_holdernumber.assert_called_once_with("000001.SZ", as_of_date=None)

    @pytest.mark.asyncio
    async def test_get_stk_holdernumber_with_as_of_date(self):
        mgr = self._make_mgr()
        mgr.holder_dao.get_stk_holdernumber = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_stk_holdernumber("000001.SZ", as_of_date="2024-07-01")
        assert result is not None
        mgr.holder_dao.get_stk_holdernumber.assert_called_once_with("000001.SZ", as_of_date="2024-07-01")

    @pytest.mark.asyncio
    async def test_get_existing_top10_ts_codes(self):
        mgr = self._make_mgr()
        mgr.holder_dao.get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await mgr.get_existing_top10_ts_codes("20240331")
        assert result == set()
        mgr.holder_dao.get_existing_top10_ts_codes.assert_called_once_with("20240331")

    @pytest.mark.asyncio
    async def test_get_macro_economy(self):
        mgr = self._make_mgr()
        mgr.macro_dao.get_macro_economy_latest = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_macro_economy()
        assert result is not None
        mgr.macro_dao.get_macro_economy_latest.assert_called_once_with(as_of_date=None)

    @pytest.mark.asyncio
    async def test_get_shibor_latest(self):
        mgr = self._make_mgr()
        mgr.macro_dao.get_shibor_latest = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_shibor_latest()
        assert result is not None
        mgr.macro_dao.get_shibor_latest.assert_called_once_with(as_of_date=None)

    @pytest.mark.asyncio
    async def test_get_concept_count(self):
        mgr = self._make_mgr()
        mgr.stock_dao.get_concept_count = AsyncMock(return_value=100)
        result = await mgr.get_concept_count()
        assert result == 100

    @pytest.mark.asyncio
    async def test_get_concept_count_propagates_engine_disposed(self):
        """UIR-F15-004：CacheManager 只转发，不得把生命周期故障改写成 COUNT=0。"""
        mgr = self._make_mgr()
        mgr.stock_dao.get_concept_count = AsyncMock(side_effect=EngineDisposedError("Engine disposed, read rejected."))
        with pytest.raises(EngineDisposedError, match="Engine disposed, read rejected\\."):
            await mgr.get_concept_count()
        mgr.stock_dao.get_concept_count.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_get_incomplete_financial_stocks(self):
        mgr = self._make_mgr()
        mgr.financial_dao.get_incomplete_financial_stocks = AsyncMock(return_value=set())
        result = await mgr.get_incomplete_financial_stocks()
        assert result == set()
        mgr.financial_dao.get_incomplete_financial_stocks.assert_called_once_with(4, 1)

    @pytest.mark.asyncio
    async def test_get_daily_indicators_bulk(self):
        mgr = self._make_mgr()
        mgr.market_dao.get_daily_indicators_bulk = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_daily_indicators_bulk(["000001.SZ"])
        assert result is not None
        mgr.market_dao.get_daily_indicators_bulk.assert_called_once_with(["000001.SZ"], None, None)

    @pytest.mark.asyncio
    async def test_get_index_daily_range(self):
        mgr = self._make_mgr()
        mgr.quote_dao.get_index_daily_range = AsyncMock(return_value=pd.DataFrame())
        result = await mgr.get_index_daily_range(["399300.SZ"])
        assert result is not None
        mgr.quote_dao.get_index_daily_range.assert_called_once_with(["399300.SZ"], None, None)


class TestCacheManagerNormalizeNewsItem:
    def test_with_time_string(self):
        item = {"content": "test news", "time": "2024-06-14 10:00:00"}
        result = CacheManager.normalize_news_item(item)
        assert result["content"] == "test news"
        assert result["source"] == "CLS"

    def test_with_publish_time(self):
        item = {"content": "test", "publish_time": "2024-06-14 10:00:00"}
        result = CacheManager.normalize_news_item(item)
        assert result["content"] == "test"

    def test_without_time(self):
        item = {"content": "test"}
        result = CacheManager.normalize_news_item(item)
        assert isinstance(result["publish_time"], datetime.datetime)

    def test_with_invalid_time(self):
        item = {"content": "test", "time": "invalid_date"}
        result = CacheManager.normalize_news_item(item)
        assert isinstance(result["publish_time"], datetime.datetime)

    def test_publish_time_default_is_utc_tz_naive(self):
        """M1 举一反三 fix: 默认 publish_time 应为 UTC tz-naive，与 server_default=now() 时区一致"""
        item = {"content": "test"}
        result = CacheManager.normalize_news_item(item)
        pt = result["publish_time"]
        assert isinstance(pt, datetime.datetime)
        assert pt.tzinfo is None  # tz-naive
        # 验证近似当前 UTC 时间（避免 8 小时偏差导致写库时间错误）
        utc_now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        diff = abs((pt - utc_now).total_seconds())
        assert diff < 60  # 1 分钟内

    def test_publish_time_fallback_on_parse_error_is_utc_tz_naive(self):
        """M1 举一反三 fix: publish_time 解析失败 fallback 也应为 UTC tz-naive"""
        item = {"content": "test", "time": "invalid_date"}
        result = CacheManager.normalize_news_item(item)
        pt = result["publish_time"]
        assert isinstance(pt, datetime.datetime)
        assert pt.tzinfo is None
        utc_now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        diff = abs((pt - utc_now).total_seconds())
        assert diff < 60

    def test_with_tags(self):
        item = {"content": "test", "tags": "【政策】"}
        result = CacheManager.normalize_news_item(item)
        assert result["tags"] == "【政策】"

    def test_with_source(self):
        item = {"content": "test", "source": "SINA"}
        result = CacheManager.normalize_news_item(item, default_source="SINA")
        assert result["source"] == "SINA"

    def test_content_strip(self):
        item = {"content": "  test  "}
        result = CacheManager.normalize_news_item(item)
        assert result["content"] == "test"

    def test_content_none_normalized_to_empty(self):
        """外部源可能给出 content=None（仅标题条目），不得因 None.strip() 中断入库。"""
        result = CacheManager.normalize_news_item({"content": None})
        assert result["content"] == ""

    def test_sentiment_passthrough(self):
        """N3-5：item 带 sentiment 时透传入库 code。"""
        item = {"content": "test", "sentiment": "Positive"}
        result = CacheManager.normalize_news_item(item)
        assert result["sentiment"] == "Positive"

    def test_sentiment_missing_defaults_none(self):
        """N3-5/R21：item 无 sentiment 键（初始同步等未打分路径）→ None，不伪装为中性。"""
        item = {"content": "test"}
        result = CacheManager.normalize_news_item(item)
        assert result["sentiment"] is None

    def test_sentiment_score_columns_passthrough(self):
        """N5-2：item 带三打分键（score/conf/model）时透传入库 code。"""
        item = {
            "content": "test",
            "sentiment_score": 0.87,
            "sentiment_conf": 0.92,
            "sentiment_model": "finbert2-news-q8_0",
        }
        result = CacheManager.normalize_news_item(item)
        assert result["sentiment_score"] == 0.87
        assert result["sentiment_conf"] == 0.92
        assert result["sentiment_model"] == "finbert2-news-q8_0"

    def test_sentiment_score_columns_missing_defaults_none(self):
        """N5-2/R21：item 无三打分键（未打分路径）→ None，不伪装为 0 分/0 置信度。"""
        item = {"content": "test"}
        result = CacheManager.normalize_news_item(item)
        assert result["sentiment_score"] is None
        assert result["sentiment_conf"] is None
        assert result["sentiment_model"] is None

    def test_cst_string_normalized_to_utc_tz_naive(self):
        """UIR-F04-005：源站 CST 10:00 字符串 → 入库绑定 02:00 UTC tz-naive（仅一次换算）。"""
        result = CacheManager.normalize_news_item({"content": "test", "time": "2026-10-12 10:00:00"})
        assert result["publish_time"] == datetime.datetime(2026, 10, 12, 2, 0, 0)
        assert result["publish_time"].tzinfo is None

    def test_aware_utc_input_normalized_by_own_timezone(self):
        """UIR-F04-005：aware UTC 输入按自身时区规范化为 UTC tz-naive。"""
        aware = datetime.datetime(2026, 10, 12, 2, 0, tzinfo=datetime.UTC)
        result = CacheManager.normalize_news_item({"content": "test", "publish_time": aware})
        assert result["publish_time"] == datetime.datetime(2026, 10, 12, 2, 0, 0)
        assert result["publish_time"].tzinfo is None

    def test_aware_cst_input_normalized_by_own_timezone(self):
        """UIR-F04-005：aware CST 输入按自身时区规范化（10:00 CST → 02:00 UTC）。"""
        from utils.time_utils import CST_TZ

        aware = datetime.datetime(2026, 10, 12, 10, 0, tzinfo=CST_TZ)
        result = CacheManager.normalize_news_item({"content": "test", "publish_time": aware})
        assert result["publish_time"] == datetime.datetime(2026, 10, 12, 2, 0, 0)
        assert result["publish_time"].tzinfo is None

    def test_normalized_naive_datetime_not_converted_again(self):
        """UIR-F04-005：已规范化 UTC-naive datetime 输入契约 → 透传，不二次减 8 小时。"""
        already_normalized = datetime.datetime(2026, 10, 12, 2, 0, 0)
        result = CacheManager.normalize_news_item({"content": "test", "publish_time": already_normalized})
        assert result["publish_time"] == already_normalized
        assert result["publish_time"].tzinfo is None


class TestCacheManagerSanitizeUrl:
    """URL 脱敏逻辑（review01-A4 Step2 移入 EngineManager.sanitize_url 静态方法）。"""

    def test_empty_url(self):
        assert EngineManager.sanitize_url("") == "None"

    def test_url_with_password(self):
        result = EngineManager.sanitize_url("postgresql://user:secret@localhost/db")
        assert "secret" not in result
        assert "****" in result

    def test_url_without_password(self):
        result = EngineManager.sanitize_url("postgresql+asyncpg://user@localhost/testdb")
        assert "testdb" in result


class TestCacheManagerUsesMetadataTables:
    def test_check_table_has_data_uses_metadata_not_sa_table(self):
        from data.cache.cache_manager import CacheManager

        assert hasattr(CacheManager, "check_table_has_data")
        sig = inspect.signature(CacheManager.check_table_has_data)
        assert "table_name" in sig.parameters

    def test_health_check_uses_metadata_not_sa_table(self):
        from data.cache.cache_manager import CacheManager

        assert hasattr(CacheManager, "check_comprehensive_health")
        sig = inspect.signature(CacheManager.check_comprehensive_health)
        assert len(sig.parameters) >= 1


class TestSuppressErrorsDefaultFalse:
    """E-P1-5: Verify write operations default suppress_errors=False."""

    def test_market_dao_save_daily_indicators_default_is_false(self):
        import inspect
        from data.persistence.daos.market_dao import MarketDao

        sig = inspect.signature(MarketDao.save_daily_indicators)
        default = sig.parameters["suppress_errors"].default
        assert default is False, (
            f"E-P1-5: MarketDao.save_daily_indicators suppress_errors should default to False, got {default!r}"
        )

    def test_quote_dao_save_daily_quotes_default_is_false(self):
        import inspect
        from data.persistence.daos.quote_dao import QuoteDao

        sig = inspect.signature(QuoteDao.save_daily_quotes)
        default = sig.parameters["suppress_errors"].default
        assert default is False, (
            f"E-P1-5: QuoteDao.save_daily_quotes suppress_errors should default to False, got {default!r}"
        )


class TestConcurrentInitDb:
    """Verify that CacheManager.init_db() is protected by _init_lock so concurrent
    calls don't cause double initialization."""

    @pytest.mark.asyncio
    async def test_concurrent_init_db_calls_migrator_only_once(self):
        mgr = _make_mgr()
        mgr._schema_initialized = False

        # Use a real asyncio.Lock so concurrent gather actually contends
        real_lock = asyncio.Lock()

        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=real_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_migrator.init_db = AsyncMock()

            # Fire 5 concurrent init_db calls
            results = await asyncio.gather(
                *[mgr.init_db() for _ in range(5)],
                return_exceptions=True,
            )

            # No exceptions should have been raised
            for r in results:
                assert not isinstance(r, Exception), f"Unexpected exception: {r}"

            # The migrator's init_db should have been called exactly once
            mock_migrator.init_db.assert_called_once_with(mgr.engine, auto_migrate=None)


class TestFinancialTransaction:
    """Verify financial_transaction delegates to financial_dao._guarded_begin."""

    @pytest.mark.asyncio
    async def test_yields_connection_from_guarded_begin(self):
        mgr = _make_mgr()
        mock_conn = AsyncMock()
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_ctx.__aexit__ = AsyncMock(return_value=None)
        mgr.financial_dao._guarded_begin = MagicMock(return_value=mock_ctx)

        async with mgr.financial_transaction() as conn:
            assert conn is mock_conn

        mgr.financial_dao._guarded_begin.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_propagates_engine_disposed_error(self):
        from data.persistence.daos.base_dao import EngineDisposedError

        mgr = _make_mgr()
        mgr.financial_dao._guarded_begin = MagicMock(side_effect=EngineDisposedError("disposed"))

        with pytest.raises(EngineDisposedError) as exc_info:
            async with mgr.financial_transaction():
                pass
        assert isinstance(exc_info.value, EngineDisposedError)


class TestConcurrentInitDbForce:
    """When force=True, each call re-runs the migrator, but the lock
    ensures they execute serially (no concurrent migration overlap)."""

    @pytest.mark.asyncio
    async def test_concurrent_init_db_with_force_is_serialized(self):
        mgr = _make_mgr()
        # 已初始化状态：若 force 被忽略，迁移调用次数断言会直接失败
        mgr._schema_initialized = True

        real_lock = asyncio.Lock()
        active = 0
        max_active = 0

        async def tracked_init_db(engine, auto_migrate=None):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                # 让出事件循环：若锁未生效，后续 gather 任务会在此处重叠进入迁移
                await asyncio.sleep(0)
            finally:
                active -= 1

        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=real_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_migrator.init_db = AsyncMock(side_effect=tracked_init_db)

            results = await asyncio.gather(
                *[mgr.init_db(force=True, auto_migrate=True) for _ in range(5)],
                return_exceptions=True,
            )

            for r in results:
                assert not isinstance(r, Exception), f"Unexpected exception: {r}"

            # force=True 必须实际触发迁移，并原样转发 engine 与 auto_migrate
            assert mock_migrator.init_db.await_args_list == [call(mgr.engine, auto_migrate=True)] * 5
            # 迁移执行期间不存在重叠：锁把 5 次调用串行化
            assert max_active == 1
            # 全部调用结束后在飞计数必须归零，否则说明有调用未释放/计数泄漏
            assert active == 0, f"全部调用结束后在飞计数应归零，实际仍为 {active} 次"

    @pytest.mark.asyncio
    async def test_concurrent_init_db_with_force_propagates_migration_failure(self):
        mgr = _make_mgr()
        mgr._schema_initialized = False

        real_lock = asyncio.Lock()
        attempts: list[tuple[object, bool | None]] = []

        async def failing_init_db(engine, auto_migrate=None):
            attempts.append((engine, auto_migrate))
            await asyncio.sleep(0)
            raise RuntimeError("migration failed")

        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=real_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_migrator.init_db = AsyncMock(side_effect=failing_init_db)

            results = await asyncio.gather(
                *[mgr.init_db(force=True) for _ in range(5)],
                return_exceptions=True,
            )

            # 每次并发调用都实际尝试了迁移（既未去重，也未吞没）
            assert attempts == [(mgr.engine, None)] * 5
            assert mock_migrator.init_db.await_args_list == [call(mgr.engine, auto_migrate=None)] * 5
            # 迁移失败必须传播到每个调用方，而不是静默成功
            assert all(isinstance(r, RuntimeError) for r in results)
            assert [str(r) for r in results] == ["migration failed"] * 5
            # 失败不得把初始化标记为成功，后续调用仍可重试
            assert mgr._schema_initialized is False

    @pytest.mark.asyncio
    async def test_concurrent_init_db_first_wins_second_skips(self):
        mgr = _make_mgr()
        mgr._schema_initialized = False

        real_lock = asyncio.Lock()
        call_count = 0

        async def slow_init_db(engine, auto_migrate=None):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.05)

        with (
            patch.object(
                CacheManager,
                "_init_lock",
                new_callable=PropertyMock,
                return_value=real_lock,
            ),
            patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator,
        ):
            mock_migrator.init_db = AsyncMock(side_effect=slow_init_db)

            results = await asyncio.gather(
                mgr.init_db(),
                mgr.init_db(),
                mgr.init_db(),
                return_exceptions=True,
            )

            for r in results:
                assert not isinstance(r, Exception), f"Unexpected exception: {r}"

            # Only the first call should execute the migrator; the rest see _schema_initialized=True
            assert call_count == 1


class TestCacheManagerDisposeBarrier:
    """T01：以 asyncio.Event 受控屏障验证 close/dispose 与查询、取消、重建的交错顺序。

    所有时序均由事件编排决定，不使用 sleep 或时间窗口猜测；``asyncio.wait_for``
    仅作为缺陷导致用例挂死时的兜底，超时本身不参与任何时序断言。
    """

    @pytest.mark.asyncio
    async def test_query_rejected_when_close_marked_before_dispose_completes(self):
        """close() 已写标记、dispose 尚未完成时，并发查询必须被拒绝。

        屏障：engine.dispose() 进入即 set ``dispose_entered`` 并挂起，close()
        因此停留在「标记已写、dispose 未完成」的窗口内；放行前断言守卫拒绝查询。
        """
        mgr = _make_mgr()
        engine = MagicMock(spec=AsyncEngine)
        dispose_entered = asyncio.Event()
        release_dispose = asyncio.Event()

        async def _blocking_dispose() -> None:
            dispose_entered.set()
            await release_dispose.wait()

        engine.dispose = AsyncMock(side_effect=_blocking_dispose)
        _wire_barrier_engine(mgr, engine)

        close_task = asyncio.create_task(mgr.close())
        try:
            await asyncio.wait_for(dispose_entered.wait(), timeout=5)
            assert mgr._disposed is True
            assert engine_provider.is_disposed(engine) is True
            # 窗口内 mgr 仍持有旧引擎引用，但守卫必须先行拒绝查询
            assert mgr.engine is engine
            with pytest.raises(EngineDisposedError, match="disposed"):
                await mgr.check_table_has_data("stock_basic")
            with pytest.raises(EngineDisposedError, match="Engine disposed"):
                BaseDao(engine)._check_engine(context="probe")
        finally:
            release_dispose.set()
            await close_task

        assert mgr.engine is None
        assert mgr._maintenance_event.is_set() is True
        assert BaseDao._get_maintenance_event().is_set() is True

    @pytest.mark.asyncio
    async def test_query_preacquired_engine_is_rechecked_after_close_window(self):
        """查询先取得引擎引用、再被维护屏障挡入 close 窗口时，唤醒后必须重新判活。

        屏障：查询在维护事件 wait 上挂起（事件预先 clear），close() 在 dispose 内
        挂起；放行 dispose 后维护事件 set，查询必须经 DAT-01 式复查拒绝旧引擎，
        而不是携带过期引用继续执行。
        """
        mgr = _make_mgr()
        engine = MagicMock(spec=AsyncEngine)
        dispose_entered = asyncio.Event()
        release_dispose = asyncio.Event()

        async def _blocking_dispose() -> None:
            dispose_entered.set()
            await release_dispose.wait()

        engine.dispose = AsyncMock(side_effect=_blocking_dispose)
        _wire_barrier_engine(mgr, engine)

        # 先清维护事件，确保查询必然停在 wait 上，而不是与 close 抢跑
        mgr._maintenance_event.clear()
        BaseDao._get_maintenance_event().clear()

        captured: list[object] = []
        captured_event = asyncio.Event()

        async def _query() -> None:
            captured.append(engine_provider.get_engine())
            captured_event.set()
            await BaseDao(engine)._wait_maintenance_guard(context="read")

        query_task = asyncio.create_task(_query())
        await asyncio.wait_for(captured_event.wait(), timeout=5)
        close_task = asyncio.create_task(mgr.close())
        try:
            await asyncio.wait_for(dispose_entered.wait(), timeout=5)
            assert captured == [engine]
            assert mgr._disposed is True
            assert engine_provider.is_disposed(captured[0]) is True
            # close 已进入 dispose 窗口且维护事件尚未 set：查询仍在等待
            assert query_task.done() is False
        finally:
            release_dispose.set()
            results = await asyncio.gather(close_task, query_task, return_exceptions=True)

        assert results[0] is None
        assert isinstance(results[1], EngineDisposedError)
        assert mgr._maintenance_event.is_set() is True
        assert BaseDao._get_maintenance_event().is_set() is True

    @pytest.mark.parametrize("dispose_stage", ["before_dispose", "after_dispose"])
    @pytest.mark.asyncio
    async def test_cancelled_waiter_propagates_and_maintenance_event_still_set(self, dispose_stage):
        """等待任务在 dispose 完成前/后被取消，都必须结束且 CancelledError 向上传播。

        屏障：``_engine_manager.dispose`` 被包装为在「完成前」或「完成后」挂起，
        使 cancel 精确落在目标时序；取消后放行 close()，其 finally 必须 set 维护
        事件，等待任务不得悬挂，R2 不被吞没。
        """
        mgr = _make_mgr()
        engine = MagicMock(spec=AsyncEngine)
        stage_reached = asyncio.Event()
        release_stage = asyncio.Event()
        real_dispose = mgr._engine_manager.dispose

        async def _instrumented_dispose() -> None:
            if dispose_stage == "before_dispose":
                stage_reached.set()
                await release_stage.wait()
                await real_dispose()
            else:
                await real_dispose()
                stage_reached.set()
                await release_stage.wait()

        _wire_barrier_engine(mgr, engine)
        mgr._maintenance_event.clear()
        BaseDao._get_maintenance_event().clear()
        waiter_started = asyncio.Event()

        async def _waiter() -> None:
            waiter_started.set()
            await BaseDao(engine)._wait_maintenance_guard(context="read")

        waiter_task = asyncio.create_task(_waiter())
        await asyncio.wait_for(waiter_started.wait(), timeout=5)

        with patch.object(mgr._engine_manager, "dispose", new=_instrumented_dispose):
            close_task = asyncio.create_task(mgr.close())
            try:
                await asyncio.wait_for(stage_reached.wait(), timeout=5)
                assert waiter_task.done() is False
                waiter_task.cancel()
                waiter_results = await asyncio.gather(waiter_task, return_exceptions=True)
                assert len(waiter_results) == 1
                assert isinstance(waiter_results[0], asyncio.CancelledError)
                assert waiter_task.done() is True
                assert waiter_task.cancelled() is True
            finally:
                release_stage.set()
                close_result = await close_task

            assert close_result is None

        assert mgr._disposed is True
        assert mgr.engine is None
        assert engine_provider.is_disposed(engine) is True
        assert mgr._maintenance_event.is_set() is True
        assert BaseDao._get_maintenance_event().is_set() is True

    @pytest.mark.asyncio
    @patch("data.cache.engine_manager.create_async_engine")
    @patch("data.cache.engine_manager.get_db_pool_config")
    async def test_create_engine_rebuilds_new_object_after_old_disposed(self, mock_get_config, mock_create):
        """缓存切换/重建：必须先释放旧引擎再重建，旧引擎永久留在 `_disposed_engines`。

        D02-03：create_engine 对非空引擎直接抛错，重建的前置条件是旧引擎已 dispose，
        否则旧连接池会被静默覆写而泄漏。本用例锁定「dispose → 重建」的合法序列。
        """
        mock_get_config.return_value = {}
        mgr = _make_mgr()
        old_engine = MagicMock(spec=AsyncEngine)
        old_engine.dispose = AsyncMock()
        _wire_barrier_engine(mgr, old_engine)
        mgr._schema_initialized = True

        await mgr.close()
        old_engine.dispose.assert_awaited_once_with()

        new_engine = MagicMock(spec=AsyncEngine)
        mock_create.return_value = new_engine
        mgr._create_engine("postgresql+asyncpg://user:pass@localhost/testdb")

        assert mgr._disposed is False
        assert new_engine is not old_engine
        assert mgr.engine is new_engine
        assert mgr._engine_manager.engine is new_engine
        assert engine_provider.get_engine() is new_engine
        assert engine_provider.is_disposed(old_engine) is True
        assert engine_provider.is_disposed(new_engine) is False
        # 切换后查询走新引擎；旧引擎仍被守卫拒绝
        BaseDao(new_engine)._check_engine(context="post-rebuild")
        with pytest.raises(EngineDisposedError, match="Engine disposed"):
            BaseDao(old_engine)._check_engine(context="stale")

    @patch("data.cache.engine_manager.create_async_engine")
    def test_create_engine_rejects_live_engine_without_overwrite(self, mock_create):
        """D02-03：已有未释放引擎时禁止覆写（旧连接池会泄漏，且生命周期标记被误改）。"""
        mgr = _make_mgr()
        live_engine = MagicMock(spec=AsyncEngine)
        _wire_barrier_engine(mgr, live_engine)
        engine_provider.mark_disposed(True)

        with pytest.raises(RuntimeError, match="already alive"):
            mgr._create_engine("postgresql+asyncpg://user:pass@localhost/testdb")

        # 旧引擎引用未被覆写，也未被新引擎替换；provider 的 disposed 状态不得被复位
        assert mgr.engine is live_engine
        assert mgr._engine_manager.engine is live_engine
        assert engine_provider.get_engine() is live_engine
        assert engine_provider.is_disposed(live_engine) is True
        mock_create.assert_not_called()


class TestCacheManagerDaoDelegations:
    """Facade 委托：缓存管理器的转发方法必须原样透传参数（不得静默降级）。"""

    @pytest.mark.asyncio
    async def test_get_cached_dates_for_table_delegates_to_quote_dao(self):
        mgr = _make_mgr()
        mgr.wait_for_maintenance = AsyncMock()
        mgr.quote_dao.get_cached_dates_for_table = AsyncMock(return_value={"20260101", "20260102"})

        result = await mgr.get_cached_dates_for_table("daily_quote")

        assert result == {"20260101", "20260102"}
        mgr.quote_dao.get_cached_dates_for_table.assert_awaited_once_with("daily_quote")

    @pytest.mark.asyncio
    async def test_search_stocks_delegates_with_limit(self):
        mgr = _make_mgr()
        expected = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"]})
        mgr.stock_dao.search_stocks = AsyncMock(return_value=expected)

        result = await mgr.search_stocks("平安", limit=5)

        assert result is expected
        mgr.stock_dao.search_stocks.assert_awaited_once_with("平安", limit=5)

    def test_prepare_data_params_delegates_to_base_dao(self):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": [datetime.date(2026, 1, 5)]})

        with patch.object(BaseDao, "_prepare_data_params", return_value={"ts_code": ["000001.SZ"]}) as mock_prep:
            result = CacheManager._prepare_data_params(df, ["ts_code"], "daily_quote")

        assert result == {"ts_code": ["000001.SZ"]}
        mock_prep.assert_called_once_with(df, ["ts_code"], "daily_quote")


class TestCacheManagerEngineGuards:
    """R5：disposed / 未初始化引擎上的维护流程必须显式失败，不做静默降级。"""

    @pytest.mark.asyncio
    async def test_clear_all_cache_rejects_disposed_engine(self):
        mgr = _make_mgr()
        mgr._disposed = True
        with (
            patch.object(CacheManager, "_enter_maintenance", new_callable=AsyncMock),
            patch.object(CacheManager, "_exit_maintenance", new_callable=AsyncMock),
            pytest.raises(EngineDisposedError, match="disposed during clear_all_cache"),
        ):
            await mgr.clear_all_cache()

    @pytest.mark.asyncio
    async def test_clear_all_cache_rejects_missing_engine(self):
        mgr = _make_mgr()
        mgr.engine = None
        with (
            patch.object(CacheManager, "_enter_maintenance", new_callable=AsyncMock),
            patch.object(CacheManager, "_exit_maintenance", new_callable=AsyncMock),
            pytest.raises(RuntimeError, match="engine not initialized"),
        ):
            await mgr.clear_all_cache()

    @pytest.mark.asyncio
    async def test_health_check_rejects_missing_engine(self):
        mgr = _make_mgr()
        mgr.engine = None
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=0)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))
        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            pytest.raises(RuntimeError, match="engine not initialized"),
        ):
            await mgr.check_comprehensive_health()

    @pytest.mark.asyncio
    async def test_health_check_rejects_disposed_manager(self):
        mgr = _make_mgr()
        mgr._disposed = True
        mgr.stock_dao.get_active_stock_count = AsyncMock(return_value=0)
        mgr.quote_dao.get_date_range = AsyncMock(return_value=(None, None))
        with (
            patch.object(CacheManager, "wait_for_maintenance", new_callable=AsyncMock),
            pytest.raises(EngineDisposedError, match="disposed during health check"),
        ):
            await mgr.check_comprehensive_health()

    @pytest.mark.asyncio
    async def test_enter_maintenance_logs_drain_timeout(self):
        """在途分块写入未在超时内排空：记录错误日志后继续维护（写入方下次代际检查自中止）。"""
        mgr = _make_mgr()
        barrier = MagicMock()
        barrier.bump_epoch = MagicMock()
        barrier.wait_drained = AsyncMock(return_value=False)
        with (
            patch.object(BaseDao, "_get_maintenance_barrier", return_value=barrier),
            patch.object(BaseDao, "_get_maintenance_event", return_value=MagicMock()),
            patch("data.cache.cache_manager.logger") as mock_logger,
        ):
            await mgr._enter_maintenance()

        assert any("drain timeout" in str(call.args[0]) for call in mock_logger.error.call_args_list)


class TestMaintenanceDepth:
    """D02-03：维护窗口深度改 loop-local 引用计数（R11），仅归零时放行写入。"""

    @pytest.mark.asyncio
    async def test_nested_maintenance_holds_event_until_outermost_exit(self):
        """两层维护窗口：内层退出不得 set() 维护事件（否则业务写会进入外层维护窗口）。"""
        mgr = _make_mgr()
        await mgr._enter_maintenance()
        await mgr._enter_maintenance()
        assert mgr._maint_depth == [2]
        assert mgr._maintenance_event.is_set() is False

        await mgr._exit_maintenance()
        assert mgr._maint_depth == [1]
        assert mgr._maintenance_event.is_set() is False, "内层退出不得提前放行业务写入"
        assert BaseDao._get_maintenance_event().is_set() is False

        await mgr._exit_maintenance()
        assert mgr._maint_depth == [0]
        assert mgr._maintenance_event.is_set() is True
        assert BaseDao._get_maintenance_event().is_set() is True

    @pytest.mark.asyncio
    async def test_cancelled_enter_still_balances_depth_on_exit(self):
        """进入维护被取消：entered 已登记，调用方 finally 的 _exit 必须归零并放行。"""
        mgr = _make_mgr()
        barrier = BaseDao._get_maintenance_barrier()
        barrier.begin_write()  # 让 _enter_maintenance 停在排空等待
        try:
            enter_task = asyncio.create_task(mgr._enter_maintenance())
            await asyncio.sleep(0.02)
            assert enter_task.done() is False
            enter_task.cancel()
            cancelled = await asyncio.gather(enter_task, return_exceptions=True)
            assert isinstance(cancelled[0], asyncio.CancelledError), "R2：取消必须原样传播"
            # entered 在任何 await 之前同步登记，取消后仍可与 finally 退出配对
            assert mgr._maint_depth == [1]
        finally:
            barrier.end_write()

        await mgr._exit_maintenance()
        assert mgr._maint_depth == [0]
        assert mgr._maintenance_event.is_set() is True
        assert BaseDao._get_maintenance_event().is_set() is True


class TestConcurrentClearAllCacheAndClose:
    """D02-03：clear_all_cache() 与 close() 经同一把 _init_lock 串行，不得复活已 dispose 引擎。"""

    @pytest.mark.asyncio
    async def test_close_waits_for_clear_all_cache_and_engine_not_resurrected(self):
        """清库事务进行中 close() 必须排队；结束态引擎为 None（无复活、无池泄漏）。

        无此串行的旧行为：close() 会在 DROP SCHEMA 事务中途 dispose 引擎并提前 set()
        维护事件，随后清库末尾的重建又创建新引擎 → 复活已 dispose 连接池（R5）。
        """
        mgr = _make_mgr()
        engine = MagicMock(spec=AsyncEngine)
        engine_ctx, conn = _make_async_engine_ctx()
        drop_started = asyncio.Event()
        release_drop = asyncio.Event()

        async def _aenter():
            drop_started.set()
            await release_drop.wait()
            return conn

        engine_ctx.__aenter__ = AsyncMock(side_effect=_aenter)
        engine.begin = MagicMock(return_value=engine_ctx)
        engine.dispose = AsyncMock()
        _wire_barrier_engine(mgr, engine)
        mgr._schema_initialized = True
        results: tuple[object, ...] = ()

        with patch("data.persistence.db_migrator.DatabaseMigrator") as mock_migrator:
            mock_migrator.init_db = AsyncMock()
            clear_task = asyncio.create_task(mgr.clear_all_cache())
            try:
                await asyncio.wait_for(drop_started.wait(), timeout=5)
                close_task = asyncio.create_task(mgr.close())
                try:
                    await asyncio.sleep(0.02)
                    assert close_task.done() is False, "clear_all_cache 持锁期间 close() 必须排队"
                    engine.dispose.assert_not_awaited()
                    # 维护窗口仍生效：不得因 close() 排队而提前放行业务写入
                    assert mgr._maintenance_event.is_set() is False
                    assert BaseDao._get_maintenance_event().is_set() is False
                finally:
                    release_drop.set()
                    results = await asyncio.gather(clear_task, close_task, return_exceptions=True)
            finally:
                if not clear_task.done():
                    clear_task.cancel()
                    await asyncio.gather(clear_task, return_exceptions=True)

        assert results[0] is None, f"clear_all_cache 不应失败: {results[0]!r}"
        assert results[1] is None, f"close 不应失败: {results[1]!r}"
        # 清库后重建只迁移一次；引擎只被 close() 释放一次（无覆写泄漏）
        mock_migrator.init_db.assert_awaited_once_with(engine, auto_migrate=True)
        engine.dispose.assert_awaited_once_with()
        assert mgr.engine is None, "close() 之后不得复活已 dispose 的引擎（R5）"
        assert mgr._engine_manager.engine is None
        assert mgr._disposed is True
        assert mgr._maintenance_event.is_set() is True
        assert BaseDao._get_maintenance_event().is_set() is True
        assert mgr._maint_depth == [0]
