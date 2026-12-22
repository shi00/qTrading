from sqlalchemy import text

from data.persistence.data_explorer_query_client import DataExplorerQueryClient
from tests._helpers import create_test_engine
from tests.integration.test_infra_base import TEST_DB_URL, TestDatabaseBase
import pytest


pytestmark = pytest.mark.integration

_INSERT_DAILY_QUOTES_SQL = text(
    "INSERT INTO test_daily_quotes (ts_code, trade_date, close) VALUES (:ts_code, :trade_date, :close)"
)


class TestDataExplorerQueryClient(TestDatabaseBase):
    """Test data explorer query client using test_astock PostgreSQL database."""

    async def asyncSetUp(self):
        await super().asyncSetUp()

        self.db_manager = DataExplorerQueryClient()

        self._ddl_engine = create_test_engine(TEST_DB_URL, echo=False)

        async with self._ddl_engine.begin() as conn:
            await conn.execute(
                text("CREATE TABLE IF NOT EXISTS test_stock_basic (ts_code TEXT PRIMARY KEY, name TEXT)")
            )
            await conn.execute(text("DELETE FROM test_stock_basic"))
            await conn.execute(text("INSERT INTO test_stock_basic VALUES ('000001.SZ', 'PingAn')"))
            await conn.execute(text("INSERT INTO test_stock_basic VALUES ('600519.SH', 'Moutai')"))

            await conn.execute(
                text("CREATE TABLE IF NOT EXISTS test_daily_quotes (ts_code TEXT, trade_date TEXT, close REAL)")
            )
            await conn.execute(text("DELETE FROM test_daily_quotes"))
            for i in range(100):
                date = f"202301{i:02d}" if i < 31 else "20230201"
                await conn.execute(
                    _INSERT_DAILY_QUOTES_SQL,
                    {"ts_code": "000001.SZ", "trade_date": date, "close": 10.0 + i},
                )

    async def asyncTearDown(self):
        async with self._ddl_engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS test_stock_basic"))
            await conn.execute(text("DROP TABLE IF EXISTS test_daily_quotes"))
        if hasattr(self, "db_manager"):
            self.db_manager.close()
        DataExplorerQueryClient.close_all()
        if hasattr(self, "_ddl_engine"):
            await self._ddl_engine.dispose()
        await super().asyncTearDown()

    def test_get_all_tables(self):
        tables = self.db_manager.get_all_tables()
        self.assertIn("test_stock_basic", tables)
        self.assertIn("test_daily_quotes", tables)

    def test_get_table_schema(self):
        schema = self.db_manager.get_table_schema("test_stock_basic")
        cols = {col["name"]: col["type"] for col in schema}
        self.assertIn("ts_code", cols)
        self.assertIn("name", cols)

    def test_query_table_pagination(self):
        df = self.db_manager.query_table("test_daily_quotes", page=1, page_size=10)
        self.assertEqual(len(df), 10)

        df2 = self.db_manager.query_table("test_daily_quotes", page=2, page_size=10)
        self.assertEqual(len(df2), 10)

    def _require_readonly_console(self):
        """D02-01：SQL 控制台要求独立只读角色连接；未配置时 fail-closed，成功路径用例跳过。"""
        from utils.config.db import get_explorer_readonly_db_url

        if not get_explorer_readonly_db_url():
            pytest.skip(
                "SQL console is fail-closed: dedicated read-only role connection not configured "
                "(QTRADING_EXPLORER_READONLY_DATABASE_URL or keyring item explorer_readonly_db_url)"
            )

    def test_execute_sql_valid(self):
        self._require_readonly_console()
        result = self.db_manager.execute_sql(
            "SELECT * FROM test_stock_basic WHERE name = 'PingAn'",
        )
        self.assertTrue(result["success"])
        self.assertEqual(len(result["data"]), 1)

    def test_execute_sql_security_and_limits(self):
        result = self.db_manager.execute_sql("DELETE FROM test_stock_basic")
        self.assertFalse(result["success"])
        self.assertIn("Only SELECT", result.get("error", ""))

    def test_validate_table_name_security(self):
        # UIR-F13-002: 非法表名属执行失败, 必须传播而非返回空 DataFrame 冒充「无数据」
        with self.assertRaises(ValueError):
            self.db_manager.query_table("invalid_table")

    async def test_execute_sql_memory_limit(self):
        self._require_readonly_console()
        async with self._ddl_engine.begin() as conn:
            for i in range(2500):
                await conn.execute(
                    _INSERT_DAILY_QUOTES_SQL,
                    {"ts_code": "TMP", "trade_date": f"2023{i}", "close": float(i)},
                )

        result = self.db_manager.execute_sql("SELECT * FROM test_daily_quotes")
        self.assertTrue(result["success"])
        df = result["data"]
        self.assertEqual(len(df), 2000)
        self.assertIn("truncated", result["error"])
