from sqlalchemy import text

import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError

from data.persistence.data_explorer_query_client import DataExplorerQueryClient
from tests._helpers import create_test_engine
from tests.integration.test_infra_base import (
    TEST_DB_URL,
    _AssertionMixin,
    TestDatabaseBase,
)
from utils.config.db import get_explorer_readonly_db_url
from utils.db_utils import to_sync_db_url
import pytest


pytestmark = pytest.mark.integration


class TestDataExplorerQueryClientSecurity(TestDatabaseBase):
    """Test database security features using test_astock PostgreSQL database."""

    async def asyncSetUp(self):
        await super().asyncSetUp()

        self.db_manager = DataExplorerQueryClient()

        self._ddl_engine = create_test_engine(TEST_DB_URL, echo=False)

        async with self._ddl_engine.begin() as conn:
            await conn.execute(
                text("CREATE TABLE IF NOT EXISTS test_users (id SERIAL PRIMARY KEY, username TEXT, password TEXT)")
            )
            await conn.execute(text("DELETE FROM test_users"))
            await conn.execute(text("INSERT INTO test_users (username, password) VALUES ('admin', 'test_pwd_admin')"))
            await conn.execute(text("INSERT INTO test_users (username, password) VALUES ('guest', 'test_pwd_guest')"))

    async def asyncTearDown(self):
        if hasattr(self, "db_manager"):
            self.db_manager.close()
        DataExplorerQueryClient.close_all()
        if hasattr(self, "_ddl_engine"):
            await self._ddl_engine.dispose()
        await super().asyncTearDown()

    def test_query_table_sql_injection_in_filter(self):
        injection_payload = "' OR '1'='1"
        filters = [("username", "=", injection_payload)]
        df = self.db_manager.query_table("test_users", filters=filters)
        self.assertEqual(len(df), 0)

        df_valid = self.db_manager.query_table(
            "test_users",
            filters=[("username", "=", "admin")],
        )
        self.assertEqual(len(df_valid), 1)

    def test_execute_sql_chained_commands(self):
        sql = "SELECT * FROM test_users; DELETE FROM test_users;"
        result = self.db_manager.execute_sql(sql)
        self.assertFalse(result["success"])
        self.assertIn("Only a single SQL statement is allowed", result.get("error", ""))

        count = self.db_manager.get_table_count("test_users")
        self.assertEqual(count, 2)

    def test_execute_sql_non_select(self):
        result = self.db_manager.execute_sql(
            "INSERT INTO test_users (username, password) VALUES ('hacker', '123')",
        )
        self.assertFalse(result["success"])
        self.assertIn("Only SELECT statements are allowed", result.get("error", ""))

        result = self.db_manager.execute_sql(
            "UPDATE test_users SET password='hacked' WHERE id=1",
        )
        self.assertFalse(result["success"])
        self.assertIn("Only SELECT statements are allowed", result.get("error", ""))

        result = self.db_manager.execute_sql("DELETE FROM test_users")
        self.assertFalse(result["success"])
        self.assertIn("Only SELECT statements are allowed", result.get("error", ""))


class TestSqlConsoleReadOnlyRoleBoundary(TestDatabaseBase):
    """D02-01: 安全边界落在数据库层——控制台会话身份必须是专用只读 LOGIN 角色。

    未配置 ``QTRADING_EXPLORER_READONLY_DATABASE_URL`` / keyring 项
    ``explorer_readonly_db_url`` 时 SQL 控制台 fail-closed，本类用例如实跳过
    （不以「未执行」冒充通过）。
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._readonly_url = get_explorer_readonly_db_url()
        self.db_manager = DataExplorerQueryClient()

    async def asyncTearDown(self):
        if hasattr(self, "db_manager"):
            self.db_manager.close()
        DataExplorerQueryClient.close_all()
        await super().asyncTearDown()

    def _require_readonly_role(self) -> str:
        if not self._readonly_url:
            pytest.skip(
                "SQL console is fail-closed: dedicated read-only role connection not configured "
                "(QTRADING_EXPLORER_READONLY_DATABASE_URL or keyring item explorer_readonly_db_url)"
            )
        return self._readonly_url

    def test_console_session_user_is_dedicated_readonly_role(self):
        """控制台建连的 session_user/current_user 都是 qtrading_explorer_ro。"""
        self._require_readonly_role()
        result = self.db_manager.execute_sql("SELECT session_user AS su, current_user AS cu")
        self.assertTrue(result["success"])
        row = result["data"].iloc[0]
        self.assertEqual(row["su"], "qtrading_explorer_ro")
        self.assertEqual(row["cu"], "qtrading_explorer_ro")

    def test_set_config_role_none_cannot_escalate(self):
        """单条 SELECT 内 set_config('role','none',true) 只回到同一受限角色，读不到受管表。"""
        readonly_url = self._require_readonly_role()
        engine = sa.create_engine(to_sync_db_url(readonly_url), hide_parameters=True)
        try:
            with engine.connect() as conn:
                with conn.begin():
                    conn.execute(text("SELECT set_config('role','none',true)"))
                    rows = conn.execute(
                        text(
                            "SELECT session_user, current_user, "
                            "(SELECT rolsuper FROM pg_roles WHERE rolname = session_user)"
                        )
                    ).fetchall()
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0][0], "qtrading_explorer_ro")
                    self.assertEqual(rows[0][1], "qtrading_explorer_ro")
                    self.assertFalse(rows[0][2])
            with engine.connect() as conn:
                with self.assertRaises(ProgrammingError):
                    with conn.begin():
                        conn.execute(text("SELECT count(*) FROM agent_message"))
        finally:
            engine.dispose()


class TestSafeIdentifier(_AssertionMixin):
    """Test _is_safe_identifier validation for SQL injection prevention."""

    def test_valid_identifiers(self):
        from data.persistence.daos.quote_dao import _is_safe_identifier

        self.assertTrue(_is_safe_identifier("daily_quotes"))
        self.assertTrue(_is_safe_identifier("trade_date"))
        self.assertTrue(_is_safe_identifier("table_1"))
        self.assertTrue(_is_safe_identifier("a"))

    def test_invalid_identifiers(self):
        from data.persistence.daos.quote_dao import _is_safe_identifier

        self.assertFalse(_is_safe_identifier(""))
        self.assertFalse(_is_safe_identifier("DROP TABLE"))
        self.assertFalse(_is_safe_identifier("1; DROP TABLE"))
        self.assertFalse(_is_safe_identifier("table; DROP TABLE users"))
        self.assertFalse(_is_safe_identifier("table--comment"))
        self.assertFalse(_is_safe_identifier("table' OR '1'='1"))
        self.assertFalse(_is_safe_identifier("UPPERCASE"))
        self.assertFalse(_is_safe_identifier("table name"))

    def test_cached_dates_whitelist_rejection(self):
        from data.persistence.daos.quote_dao import _is_safe_identifier

        malicious_names = [
            "daily_quotes; DROP TABLE users--",
            "1; DELETE FROM daily_quotes",
            "daily_quotes' UNION SELECT * FROM users--",
        ]
        for name in malicious_names:
            self.assertFalse(_is_safe_identifier(name), f"Should reject: {name}")
