# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import logging
from contextlib import ExitStack

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine

logger = logging.getLogger(__name__)

from tests.integration.conftest import TEST_DB_URL
from data.cache.cache_manager import CacheManager
from data.persistence.db_url_override import override_db_url
from data.persistence.models import Base

pytestmark = pytest.mark.integration

# 动态从 ORM metadata 生成 truncate 表清单，避免与 schema 真相源脱钩（P1-1）。
# 排除 alembic_version（迁移版本表，不应被清空）。
_EXCLUDED_TABLES = frozenset({"alembic_version"})
TABLE_NAMES = [t.name for t in reversed(Base.metadata.sorted_tables) if t.name not in _EXCLUDED_TABLES]


async def _truncate_all_tables(engine: AsyncEngine):
    """Delete all table rows for test isolation (ORM Table objects, no SQL string interpolation)."""
    try:
        async with engine.begin() as conn:
            for table in TABLE_NAMES:
                await conn.execute(Base.metadata.tables[table].delete())
        return
    except (OperationalError, ProgrammingError) as e:
        logger.warning("[TestDB] DELETE all tables failed, falling back to per-table: %s", e)
    for table in TABLE_NAMES:
        try:
            async with engine.begin() as conn:
                await conn.execute(Base.metadata.tables[table].delete())
        except Exception as e:  # noqa: BLE001
            logger.warning("[TestDB] DELETE %s failed: %s", table, e)


def make_clean_db_fixture(tables: list[str] | None = None):
    """工厂函数：创建 clean_db autouse fixture，DELETE 模式清理表。

    Args:
        tables: 指定表名列表；若为 None 则从 ORM metadata 动态生成（排除 alembic_version）。

    清理时机：setup 前 + teardown 后双重清理。
    - setup 前清理：确保当前测试拿到干净库
    - teardown 后清理：确保末尾测试不残留数据，避免影响同 worker 后续不同 fixture 的测试
      （根因：test_quote_dao 的 clean_db 仅 setup 清理，末尾测试残留 stock_basic 导致
      后续 mvd_data fixture INSERT 时 UniqueViolationError）
    """
    table_list = tables if tables is not None else TABLE_NAMES

    async def _cleanup(test_engine: AsyncEngine):
        async with test_engine.begin() as conn:
            for table in table_list:
                try:
                    await conn.execute(Base.metadata.tables[table].delete())
                except Exception as e:  # noqa: BLE001
                    logger.warning("[TestDB] DELETE %s failed: %s", table, e, exc_info=True)

    @pytest_asyncio.fixture(autouse=True)
    async def clean_db(test_engine: AsyncEngine):
        """每个测试前后清理数据库表（容错处理表不存在）。"""
        await _cleanup(test_engine)
        yield
        await _cleanup(test_engine)

    return clean_db


@pytest.fixture
def mock_singletons():
    """Mock all Singletons to prevent real execution by setting their _instances.

    合并自 test_graceful_shutdown.py 与 test_shutdown_step_failure_recovery.py（INT-P2-2）。
    teardown 完整恢复被替换的 scheduler 对象与 stop 属性（R7），
    避免 mock 泄漏到后续测试。
    """
    from unittest.mock import AsyncMock, MagicMock

    from data.cache.cache_manager import CacheManager
    from data.data_processor import DataProcessor
    from data.domain_services.market_data_service import MarketDataService
    from services.local_model_manager import LocalModelManager
    from services.news_subscription_service import NewsSubscriptionService
    from services.task_manager import TaskManager
    from utils.scheduler_service import SchedulerService
    from utils.thread_pool import ThreadPoolManager

    orig_tm = TaskManager._instance
    orig_news = NewsSubscriptionService._instance
    orig_dp = DataProcessor._instance
    orig_cache = CacheManager._instance
    orig_mds = MarketDataService._instance
    orig_llm = LocalModelManager._instance
    orig_tp = ThreadPoolManager._instance
    orig_svc_instance = SchedulerService._instance
    svc = SchedulerService()
    orig_scheduler = svc.scheduler
    had_stop_attr = "stop" in svc.__dict__
    orig_stop = svc.__dict__.get("stop")

    try:
        TaskManager._instance = AsyncMock()
        # close_admission 是同步方法（utils/shutdown.py 的 Step 0 直接调用，不 await）；
        # 裸 AsyncMock 会返回未被 await 的 coroutine，GC 期报
        # RuntimeWarning: coroutine 'AsyncMockMixin._execute_mock_call' was never awaited。
        TaskManager._instance.close_admission = MagicMock()
        NewsSubscriptionService._instance = AsyncMock()
        DataProcessor._instance = AsyncMock()
        CacheManager._instance = AsyncMock()
        CacheManager._instance.engine = AsyncMock()
        MarketDataService._instance = AsyncMock()
        LocalModelManager._instance = MagicMock()
        LocalModelManager._instance._llm = MagicMock()
        LocalModelManager._instance._worker_ready = True
        ThreadPoolManager._instance = MagicMock()
        svc.scheduler = MagicMock()
        svc.scheduler.running = True
        svc.stop = MagicMock()

        yield {
            "TaskManager": TaskManager,
            "scheduler": svc,
            "NewsSubscriptionService": NewsSubscriptionService,
            "DataProcessor": DataProcessor,
            "CacheManager": CacheManager,
            "MarketDataService": MarketDataService,
            "LocalModelManager": LocalModelManager,
            "ThreadPoolManager": ThreadPoolManager,
        }
    finally:
        TaskManager._instance = orig_tm
        NewsSubscriptionService._instance = orig_news
        DataProcessor._instance = orig_dp
        CacheManager._instance = orig_cache
        MarketDataService._instance = orig_mds
        LocalModelManager._instance = orig_llm
        ThreadPoolManager._instance = orig_tp
        # 完整恢复被替换的对象/属性：仅恢复 .running 会让 MagicMock 继续挂在单例上（R7）。
        svc.scheduler = orig_scheduler
        if had_stop_attr:
            svc.stop = orig_stop
        else:
            svc.__dict__.pop("stop", None)
        # fixture 首次创建的单例实例归位，避免实例级跨测试污染。
        if orig_svc_instance is None:
            SchedulerService._reset_singleton()


class _AssertionMixin:
    def assertEqual(self, a, b, msg=None):
        assert a == b, msg or f"{a!r} != {b!r}"

    def assertNotEqual(self, a, b, msg=None):
        assert a != b, msg or f"{a!r} == {b!r}"

    def assertTrue(self, x, msg=None):
        assert x, msg or f"{x!r} is not truthy"

    def assertFalse(self, x, msg=None):
        assert not x, msg or f"{x!r} is not falsy"

    def assertIn(self, a, b, msg=None):
        assert a in b, msg or f"{a!r} not in {b!r}"

    def assertNotIn(self, a, b, msg=None):
        assert a not in b, msg or f"{a!r} in {b!r}"

    def assertIsNone(self, x, msg=None):
        assert x is None, msg or f"{x!r} is not None"

    def assertIsNotNone(self, x, msg=None):
        assert x is not None, msg or f"{x!r} is None"

    def assertGreater(self, a, b, msg=None):
        assert a > b, msg or f"{a!r} <= {b!r}"

    def assertGreaterEqual(self, a, b, msg=None):
        assert a >= b, msg or f"{a!r} < {b!r}"

    def assertLess(self, a, b, msg=None):
        assert a < b, msg or f"{a!r} >= {b!r}"

    def assertLessEqual(self, a, b, msg=None):
        assert a <= b, msg or f"{a!r} > {b!r}"

    def assertAlmostEqual(self, a, b, places=7, msg=None):
        assert round(abs(a - b), places) == 0, msg or f"{a!r} != {b!r} within {places} places"

    def assertCountEqual(self, a, b, msg=None):
        assert sorted(a) == sorted(b), msg or "counts not equal"

    def assertIsInstance(self, obj, cls, msg=None):
        assert isinstance(obj, cls), msg or f"{obj!r} is not instance of {cls!r}"

    def assertNotIsInstance(self, obj, cls, msg=None):
        assert not isinstance(obj, cls), msg or f"{obj!r} is instance of {cls!r}"

    def assertRaises(self, expected_exception):
        import pytest

        return pytest.raises(expected_exception)


class TestDatabaseBase(_AssertionMixin):
    """Base class for all tests that need database access.

    Uses pytest-asyncio fixtures with session-scoped test_engine,
    eliminating the cross-event-loop deadlock that occurred with
    unittest.IsolatedAsyncioTestCase + manual loop management.

    Subclasses can still use self.assertEqual / self.assertIn etc.
    via _AssertionMixin, and override asyncSetUp / asyncTearDown
    while calling await super().asyncSetUp().
    """

    engine: AsyncEngine
    cache: CacheManager

    @pytest_asyncio.fixture(autouse=True, loop_scope="function")
    async def _setup_base(self):
        await self.asyncSetUp()
        yield
        await self.asyncTearDown()

    async def asyncSetUp(self):
        self._url_stack = ExitStack()
        self._url_stack.enter_context(override_db_url(TEST_DB_URL))

        CacheManager._instance = None
        CacheManager._initialized = False

        self.cache = CacheManager()
        await self.cache.init_db(auto_migrate=True)

        self.engine = self.cache.engine

        await _truncate_all_tables(self.cache.engine)

    async def asyncTearDown(self):
        if hasattr(self, "cache"):
            await self.cache.close()

        self._url_stack.close()

        CacheManager._instance = None
        CacheManager._initialized = False


@pytest.mark.asyncio
async def test_test_engine_connects_with_utc_timezone(test_engine: AsyncEngine) -> None:
    """集成基建冒烟：test_engine 可连接且会话时区强制为 UTC。

    本文件此前只有基类/夹具定义，``pytest tests/integration/test_infra_base.py``
    收集不到用例（exit 5），无法作为基建可用性的冒烟关卡。本用例直接复用
    ``test_engine`` fixture，覆盖 DB 创建（test_astock_*）、连接凭据与 UTC 时区契约。
    """
    async with test_engine.connect() as conn:
        assert await conn.scalar(text("SELECT 1")) == 1
        timezone_name = await conn.scalar(text("SHOW TimeZone"))
    assert timezone_name == "UTC"


@pytest.mark.asyncio
async def test_db_schema_ready_migrates_core_tables(test_engine: AsyncEngine) -> None:
    """集成基建冒烟：db_schema_ready autouse fixture 已通过 alembic 建出核心表。"""
    async with test_engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "AND tablename IN ('alembic_version', 'daily_quotes', 'stock_basic', 'trade_cal')"
            )
        )
        tables = {row[0] for row in result}
    assert tables == {"alembic_version", "daily_quotes", "stock_basic", "trade_cal"}
