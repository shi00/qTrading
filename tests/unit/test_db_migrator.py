import asyncio
import threading

import pytest
from unittest.mock import patch, MagicMock, AsyncMock

import asyncpg
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError, ProgrammingError

from data.persistence.db_migrator import (
    DatabaseMigrator,
    DatabaseMigrationNeeded,
    OrphanedRevisionError,
    _CONNECTION_EXCEPTIONS,
    _RELATION_NOT_FOUND_KEYWORDS,
)

pytestmark = pytest.mark.unit


class TestDatabaseMigrationNeeded:
    def test_exception_message(self):
        exc = DatabaseMigrationNeeded("old_rev", "new_rev")
        assert exc.current_rev == "old_rev"
        assert exc.head_rev == "new_rev"
        assert "old_rev" in str(exc)
        assert "new_rev" in str(exc)

    def test_exception_with_none_current_rev(self):
        exc = DatabaseMigrationNeeded(None, "new_rev")
        assert exc.current_rev is None
        assert exc.head_rev == "new_rev"


class TestShouldAutoMigrate:
    def test_auto_migrate_env_1(self, monkeypatch):
        monkeypatch.setenv("AUTO_MIGRATE", "1")
        result = DatabaseMigrator._should_auto_migrate()
        assert result is True

    def test_auto_migrate_env_true(self, monkeypatch):
        monkeypatch.setenv("AUTO_MIGRATE", "true")
        result = DatabaseMigrator._should_auto_migrate()
        assert result is True

    def test_auto_migrate_env_yes(self, monkeypatch):
        monkeypatch.setenv("AUTO_MIGRATE", "yes")
        result = DatabaseMigrator._should_auto_migrate()
        assert result is True

    def test_auto_migrate_env_false(self, monkeypatch):
        monkeypatch.setenv("AUTO_MIGRATE", "false")
        result = DatabaseMigrator._should_auto_migrate()
        assert result is False

    def test_auto_migrate_env_empty(self, monkeypatch):
        monkeypatch.delenv("AUTO_MIGRATE", raising=False)
        result = DatabaseMigrator._should_auto_migrate()
        assert result is False

    def test_auto_migrate_env_random(self, monkeypatch):
        monkeypatch.setenv("AUTO_MIGRATE", "random")
        result = DatabaseMigrator._should_auto_migrate()
        assert result is False


class TestGetAlembicConfig:
    """Tests for _get_alembic_config shared method (P6 fix)."""

    def test_returns_config_with_correct_paths(self):
        cfg = DatabaseMigrator._get_alembic_config()
        script_location = cfg.get_main_option("script_location")
        assert script_location is not None
        assert "alembic" in script_location

    def test_config_file_name_set(self):
        cfg = DatabaseMigrator._get_alembic_config()
        assert cfg.config_file_name is not None
        assert cfg.config_file_name.endswith("alembic.ini")

    def test_uses_config_resource_root(self, monkeypatch, tmp_path):
        """B09: _get_alembic_config 应从 config.RESOURCE_ROOT 解析 alembic.ini 与 script_location。"""
        import os

        import config

        fake_ini = tmp_path / "alembic.ini"
        fake_ini.write_text("[alembic]\nscript_location = alembic\n", encoding="utf-8")
        monkeypatch.setattr(config, "RESOURCE_ROOT", str(tmp_path))

        cfg = DatabaseMigrator._get_alembic_config()
        assert cfg.config_file_name == os.path.join(str(tmp_path), "alembic.ini")
        assert cfg.get_main_option("script_location") == os.path.join(str(tmp_path), "alembic")


class TestCheckSchemaStatus:
    @pytest.mark.asyncio
    async def test_check_schema_status_returns_tuple(self):
        mock_engine = MagicMock()

        with patch.object(DatabaseMigrator, "_get_head_revision", AsyncMock(return_value="head_rev")):
            with patch.object(
                DatabaseMigrator,
                "_get_current_revision",
                AsyncMock(return_value="current_rev"),
            ):
                current, head, needs = await DatabaseMigrator.check_schema_status(mock_engine)
                assert current == "current_rev"
                assert head == "head_rev"
                assert needs is True

    @pytest.mark.asyncio
    async def test_check_schema_status_no_migration_needed(self):
        mock_engine = MagicMock()

        with patch.object(DatabaseMigrator, "_get_head_revision", AsyncMock(return_value="same_rev")):
            with patch.object(
                DatabaseMigrator,
                "_get_current_revision",
                AsyncMock(return_value="same_rev"),
            ):
                current, head, needs = await DatabaseMigrator.check_schema_status(mock_engine)
                assert current == "same_rev"
                assert head == "same_rev"
                assert needs is False


class TestInitDbFreshDatabase:
    """Tests for fresh database initialization through Alembic."""

    @pytest.mark.asyncio
    async def test_fresh_database_runs_alembic_upgrade(self):
        """Fresh database (no alembic_version) should run Alembic from base to head."""
        mock_engine = MagicMock()

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value=None)):
            with patch.object(DatabaseMigrator, "_run_alembic_upgrade", AsyncMock(return_value=None)) as mock_upgrade:
                await DatabaseMigrator.init_db(mock_engine, auto_migrate=True)

                mock_upgrade.assert_awaited_once_with(mock_engine)

    @pytest.mark.asyncio
    async def test_fresh_database_does_not_require_auto_migrate_flag(self):
        """Fresh database creation is required bootstrap work even when auto_migrate is disabled."""
        mock_engine = MagicMock()

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value=None)):
            with patch.object(DatabaseMigrator, "_run_alembic_upgrade", AsyncMock(return_value=None)) as mock_upgrade:
                await DatabaseMigrator.init_db(mock_engine, auto_migrate=False)

                mock_upgrade.assert_awaited_once_with(mock_engine)


class TestOrphanedRevisionFailClosed:
    """Unknown/multiple alembic_version states must stop startup without writes."""

    @pytest.mark.asyncio
    async def test_orphaned_revision_raises_without_modifying_cursor(self):
        mock_engine = MagicMock()
        head_rev = await DatabaseMigrator._get_head_revision()

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value="9999_orphaned")):
            with patch.object(DatabaseMigrator, "_get_version_rows", AsyncMock(return_value=["9999_orphaned"])):
                with pytest.raises(OrphanedRevisionError) as exc_info:
                    await DatabaseMigrator._assert_no_orphaned_revision(mock_engine)

        assert exc_info.value.current_rev == "9999_orphaned"
        assert exc_info.value.head_rev == head_rev
        assert exc_info.value.version_rows == ("9999_orphaned",)
        assert "alembic stamp" in str(exc_info.value)
        mock_engine.begin.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("auto_migrate", [True, False])
    async def test_orphan_fails_closed_regardless_of_auto_migrate(self, auto_migrate):
        mock_engine = MagicMock()

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value="9999_orphaned")):
            with patch.object(DatabaseMigrator, "_get_version_rows", AsyncMock(return_value=["9999_orphaned"])):
                with patch.object(DatabaseMigrator, "_run_alembic_upgrade", AsyncMock(return_value=None)) as upgrade:
                    with pytest.raises(OrphanedRevisionError) as exc_info:
                        await DatabaseMigrator.init_db(mock_engine, auto_migrate=auto_migrate)

        assert exc_info.value.current_rev == "9999_orphaned"
        assert "fail-closed" in str(exc_info.value)
        upgrade.assert_not_awaited()
        mock_engine.begin.assert_not_called()

    @pytest.mark.asyncio
    async def test_unknown_second_version_row_fails_closed(self):
        mock_engine = MagicMock()
        head_rev = await DatabaseMigrator._get_head_revision()

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value=head_rev)):
            with patch.object(
                DatabaseMigrator, "_get_version_rows", AsyncMock(return_value=[head_rev, "9999_orphaned"])
            ):
                with pytest.raises(OrphanedRevisionError) as exc_info:
                    await DatabaseMigrator._assert_no_orphaned_revision(mock_engine)

        assert exc_info.value.current_rev == head_rev
        assert exc_info.value.version_rows == (head_rev, "9999_orphaned")
        mock_engine.begin.assert_not_called()

    @pytest.mark.asyncio
    async def test_multiple_known_version_rows_fail_closed(self):
        mock_engine = MagicMock()
        head_rev = await DatabaseMigrator._get_head_revision()

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value=head_rev)):
            with patch.object(DatabaseMigrator, "_get_version_rows", AsyncMock(return_value=[head_rev, "0055"])):
                with pytest.raises(OrphanedRevisionError) as exc_info:
                    await DatabaseMigrator._assert_no_orphaned_revision(mock_engine)

        assert "多行" in exc_info.value.reason
        assert exc_info.value.version_rows == (head_rev, "0055")
        mock_engine.begin.assert_not_called()

    @pytest.mark.asyncio
    async def test_fresh_database_is_no_op(self):
        mock_engine = MagicMock()

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value=None)):
            await DatabaseMigrator._assert_no_orphaned_revision(mock_engine)

        mock_engine.begin.assert_not_called()


class TestOrphanedRevisionErrorMessage:
    def test_message_contains_context_and_remediation(self):
        known = [f"{i:04d}" for i in range(1, 45)]
        exc = OrphanedRevisionError(
            "9999_orphaned",
            "0044",
            known,
            reason="alembic_version 记录了未知 revision",
            version_rows=["9999_orphaned"],
        )

        message = str(exc)

        assert exc.current_rev == "9999_orphaned"
        assert exc.head_rev == "0044"
        assert len(exc.known_revisions) == 44
        assert exc.version_rows == ("9999_orphaned",)
        assert "9999_orphaned" in message
        assert "0044" in message
        assert "fail-closed" in message
        assert "已知 revision 概要" in message
        assert "alembic stamp" in message
        assert "未修改 alembic_version" in message

    def test_known_revision_summary_is_bounded(self):
        known = [f"rev{i}" for i in range(30)]
        exc = OrphanedRevisionError("unknown", "head", known, reason="未知 revision", version_rows=["unknown"])

        message = str(exc)

        assert "共 30 个" in message
        assert "其余 20 个已省略" in message
        assert "rev20" not in message

    def test_message_handles_empty_head_and_known_revisions(self):
        exc = OrphanedRevisionError(
            "9999_orphaned",
            "",
            [],
            reason="alembic/versions/ 中没有可识别的 revision",
            version_rows=["9999_orphaned"],
        )

        message = str(exc)

        assert "head=<none>" in message
        assert "已知 revision 概要：<none>" in message


class TestGetVersionRows:
    @pytest.mark.asyncio
    async def test_returns_all_rows(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        sync_conn = MagicMock()
        sync_conn.execute.return_value.fetchall.return_value = [("0055",), ("0002",)]

        def _run_sync(fn):
            return fn(sync_conn)

        mock_conn.run_sync = AsyncMock(side_effect=_run_sync)
        mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_conn.__aexit__ = AsyncMock(return_value=False)
        mock_engine.connect = MagicMock(return_value=mock_conn)

        with patch("data.persistence.db_migrator.inspect") as mock_inspect:
            mock_inspect.return_value.get_table_names.return_value = ["alembic_version"]

            result = await DatabaseMigrator._get_version_rows(mock_engine)

        assert result == ["0055", "0002"]

    @pytest.mark.asyncio
    async def test_returns_none_when_table_absent(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        sync_conn = MagicMock()

        def _run_sync(fn):
            return fn(sync_conn)

        mock_conn.run_sync = AsyncMock(side_effect=_run_sync)
        mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_conn.__aexit__ = AsyncMock(return_value=False)
        mock_engine.connect = MagicMock(return_value=mock_conn)

        with patch("data.persistence.db_migrator.inspect") as mock_inspect:
            mock_inspect.return_value.get_table_names.return_value = ["stock_basic"]

            result = await DatabaseMigrator._get_version_rows(mock_engine)

        assert result is None


class TestSyncDatabaseUrl:
    def test_converts_asyncpg_url_to_sync_url(self):
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/app_db"

        result = DatabaseMigrator._get_sync_database_url(mock_engine)

        assert result == "postgresql+psycopg2://user:pass@localhost:5432/app_db"

    def test_converts_sqlalchemy_url_without_hiding_password(self):
        mock_engine = MagicMock()
        mock_engine.url = URL.create(
            "postgresql+asyncpg",
            username="user",
            password="secret",
            host="localhost",
            port=5432,
            database="app_db",
        )

        result = DatabaseMigrator._get_sync_database_url(mock_engine)

        assert result == "postgresql+psycopg2://user:secret@localhost:5432/app_db"

    def test_raises_when_engine_has_no_url(self):
        mock_engine = MagicMock()
        del mock_engine.url

        with pytest.raises(RuntimeError, match="does not expose a URL"):
            DatabaseMigrator._get_sync_database_url(mock_engine)


class TestInitDbExistingDatabase:
    """Tests for existing database with alembic_version table."""

    @pytest.mark.asyncio
    async def test_schema_up_to_date_no_upgrade(self):
        """Database already at latest version should skip upgrade."""
        mock_engine = MagicMock()

        with patch.object(DatabaseMigrator, "_get_head_revision", AsyncMock(return_value="0055")):
            with patch.object(
                DatabaseMigrator,
                "_get_current_revision",
                AsyncMock(return_value="0055"),
            ):
                with patch.object(DatabaseMigrator, "_get_version_rows", AsyncMock(return_value=["0055"])):
                    with patch("data.persistence.db_migrator.logger") as mock_logger:
                        await DatabaseMigrator.init_db(mock_engine, auto_migrate=True)

                    # Should log "up to date"
                    found = False
                    for call in mock_logger.info.call_args_list:
                        if "up to date" in str(call.args):
                            found = True
                            break
                    assert found

    @pytest.mark.asyncio
    async def test_raises_migration_needed_when_auto_migrate_disabled(self):
        """Existing database needing migration should raise if auto_migrate=False."""
        mock_engine = MagicMock()

        with patch.object(DatabaseMigrator, "_get_head_revision", AsyncMock(return_value="0002")):
            with patch.object(
                DatabaseMigrator,
                "_get_current_revision",
                AsyncMock(return_value="0055"),
            ):
                with patch.object(DatabaseMigrator, "_get_version_rows", AsyncMock(return_value=["0055"])):
                    with pytest.raises(DatabaseMigrationNeeded) as exc_info:
                        await DatabaseMigrator.init_db(mock_engine, auto_migrate=False)

                    assert exc_info.value.current_rev == "0055"
                    assert exc_info.value.head_rev == "0002"

    @pytest.mark.asyncio
    async def test_existing_database_runs_alembic_upgrade(self):
        """Existing database needing migration should run Alembic upgrade."""
        mock_engine = MagicMock()

        with patch.object(DatabaseMigrator, "_get_head_revision", AsyncMock(return_value="0002")):
            with patch.object(
                DatabaseMigrator,
                "_get_current_revision",
                AsyncMock(return_value="0055"),
            ):
                with patch.object(DatabaseMigrator, "_get_version_rows", AsyncMock(return_value=["0055"])):
                    with patch.object(
                        DatabaseMigrator,
                        "_run_alembic_upgrade",
                        AsyncMock(return_value=None),
                    ):
                        await DatabaseMigrator.init_db(mock_engine, auto_migrate=True)


class TestInitDbErrorHandling:
    @pytest.mark.asyncio
    async def test_get_head_revision_failure_raises(self):
        mock_engine = MagicMock()

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value="0055")):
            with patch.object(DatabaseMigrator, "_get_version_rows", AsyncMock(return_value=["0055"])):
                with patch.object(
                    DatabaseMigrator,
                    "_get_head_revision",
                    AsyncMock(side_effect=Exception("failed")),
                ):
                    with pytest.raises(Exception, match="failed"):
                        await DatabaseMigrator.init_db(mock_engine, auto_migrate=True)


class TestDatabaseMigratorGetRevision:
    @pytest.mark.asyncio
    async def test_get_current_revision_returns_revision(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()

        mock_conn.run_sync = AsyncMock(return_value="0055")
        mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_conn.__aexit__ = AsyncMock(return_value=False)
        mock_engine.connect = MagicMock(return_value=mock_conn)

        result = await DatabaseMigrator._get_current_revision(mock_engine)
        assert result == "0055"

    @pytest.mark.asyncio
    async def test_get_current_revision_returns_none_on_programming_error(self):
        """ProgrammingError (table not found) should return None (fresh database)."""
        mock_engine = MagicMock()
        mock_engine.connect = MagicMock(side_effect=ProgrammingError("relation does not exist", {}, Exception("orig")))  # type: ignore[reportArgumentType]

        result = await DatabaseMigrator._get_current_revision(mock_engine)
        assert result is None

    @pytest.mark.asyncio
    async def test_get_current_revision_raises_on_non_relation_programming_error(self):
        """ProgrammingError not related to missing relation (e.g., syntax error) must be raised."""
        mock_engine = MagicMock()
        mock_engine.connect = MagicMock(
            side_effect=ProgrammingError("syntax error at or near SELECT", {}, Exception("orig"))  # type: ignore[reportArgumentType]
        )

        with pytest.raises(ProgrammingError):
            await DatabaseMigrator._get_current_revision(mock_engine)

    @pytest.mark.asyncio
    async def test_get_current_revision_raises_on_permission_programming_error(self):
        """ProgrammingError for permission denied must be raised, not swallowed."""
        mock_engine = MagicMock()
        mock_engine.connect = MagicMock(
            side_effect=ProgrammingError("permission denied for table alembic_version", {}, Exception("orig"))  # type: ignore[reportArgumentType]
        )

        with pytest.raises(ProgrammingError):
            await DatabaseMigrator._get_current_revision(mock_engine)

    @pytest.mark.asyncio
    async def test_relation_not_found_keywords_cover_common_cases(self):
        """Verify _RELATION_NOT_FOUND_KEYWORDS covers common PostgreSQL error messages."""
        for keyword in _RELATION_NOT_FOUND_KEYWORDS:
            assert isinstance(keyword, str)
            assert len(keyword) > 0
        # "does not exist" matches PostgreSQL "relation ... does not exist"
        assert "does not exist" in _RELATION_NOT_FOUND_KEYWORDS

    @pytest.mark.asyncio
    async def test_get_current_revision_raises_on_operational_error(self):
        """OperationalError (permission/structure issues) must be raised, not swallowed."""
        mock_engine = MagicMock()
        mock_engine.connect = MagicMock(side_effect=OperationalError("permission denied", {}, Exception("orig")))  # type: ignore[reportArgumentType]

        with pytest.raises(OperationalError):
            await DatabaseMigrator._get_current_revision(mock_engine)

    @pytest.mark.asyncio
    async def test_get_current_revision_raises_on_unexpected_error(self):
        """Unexpected errors (e.g., RuntimeError) must be raised, not swallowed as fresh database."""
        mock_engine = MagicMock()
        mock_engine.connect = MagicMock(side_effect=RuntimeError("unexpected schema error"))

        with pytest.raises(RuntimeError, match="unexpected schema error"):
            await DatabaseMigrator._get_current_revision(mock_engine)

    @pytest.mark.asyncio
    async def test_get_current_revision_no_alembic_table(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        sync_conn = MagicMock()

        def _run_sync(fn):
            # 真实执行回调，确保 inspect 分支被覆盖（而非直接返回 None 的假通过）
            return fn(sync_conn)

        mock_conn.run_sync = AsyncMock(side_effect=_run_sync)
        mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_conn.__aexit__ = AsyncMock(return_value=False)
        mock_engine.connect = MagicMock(return_value=mock_conn)

        with patch("data.persistence.db_migrator.inspect") as mock_inspect:
            mock_inspector = MagicMock()
            mock_inspector.get_table_names.return_value = ["stock_basic"]
            mock_inspect.return_value = mock_inspector

            result = await DatabaseMigrator._get_current_revision(mock_engine)
            assert result is None
            mock_inspect.assert_called_once_with(sync_conn)

    @pytest.mark.asyncio
    async def test_get_current_revision_raises_on_connection_error(self):
        """Connection-level errors (OSError, ConnectionError, asyncpg) must be raised, not swallowed."""
        mock_engine = MagicMock()
        mock_engine.connect = MagicMock(side_effect=ConnectionError("connection refused"))

        with pytest.raises(ConnectionError, match="connection refused"):
            await DatabaseMigrator._get_current_revision(mock_engine)

    @pytest.mark.asyncio
    async def test_get_current_revision_raises_on_os_error(self):
        """OSError must be raised, not swallowed as fresh database."""
        mock_engine = MagicMock()
        mock_engine.connect = MagicMock(side_effect=OSError("network unreachable"))

        with pytest.raises(OSError, match="network unreachable"):
            await DatabaseMigrator._get_current_revision(mock_engine)

    @pytest.mark.asyncio
    async def test_get_current_revision_raises_on_asyncpg_connection_error(self):
        """asyncpg.PostgresConnectionError must be raised, not swallowed."""
        mock_engine = MagicMock()
        mock_engine.connect = MagicMock(side_effect=asyncpg.PostgresConnectionError("server closed the connection"))

        with pytest.raises(asyncpg.PostgresConnectionError):
            await DatabaseMigrator._get_current_revision(mock_engine)

    @pytest.mark.asyncio
    async def test_connection_exceptions_tuple_includes_expected_types(self):
        """Verify _CONNECTION_EXCEPTIONS includes all expected types."""
        assert asyncpg.PostgresConnectionError in _CONNECTION_EXCEPTIONS
        assert ConnectionError in _CONNECTION_EXCEPTIONS
        assert OSError in _CONNECTION_EXCEPTIONS


class TestRunAlembicUpgradeConfig:
    """Tests for Alembic URL binding."""

    @pytest.mark.asyncio
    async def test_upgrade_passes_engine_url_to_alembic_config(self):
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/target_db"
        captured_cfg = MagicMock()
        captured_cfg.attributes = {}  # Use real dict to allow __setitem__/__getitem__ to work

        async def run_task(_task_type, func):
            func()

        with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
            mock_instance = MagicMock()
            mock_tp.return_value = mock_instance
            mock_instance.run_async = AsyncMock(side_effect=run_task)

            with patch.object(DatabaseMigrator, "_get_alembic_config", return_value=captured_cfg):
                with patch("data.persistence.db_migrator.command.upgrade") as mock_upgrade:
                    with patch.object(
                        DatabaseMigrator,
                        "_get_current_revision",
                        AsyncMock(return_value="0002"),
                    ):
                        with patch.object(
                            DatabaseMigrator,
                            "_get_head_revision",
                            AsyncMock(return_value="0002"),
                        ):
                            await DatabaseMigrator._run_alembic_upgrade(mock_engine)

        # Verify that database_url is set in attributes (new implementation)
        # D5.1: 同步路径必须显式 +psycopg2（SQLAlchemy 2.1 裸 postgresql:// 默认走 psycopg 3）
        assert captured_cfg.attributes["database_url"] == "postgresql+psycopg2://user:pass@localhost:5432/target_db"
        # Verify configure_logger is set to False
        assert captured_cfg.attributes["configure_logger"] is False
        mock_upgrade.assert_called_once_with(captured_cfg, "head")


class TestRunAlembicUpgradeErrorClassification:
    """Tests for _run_alembic_upgrade using standard error classification (E1 fix)."""

    @pytest.mark.asyncio
    async def test_upgrade_failure_uses_error_classifier(self):
        """Migration failure should use log_classified and re-raise."""
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/test_db"

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value="0055")):
            with patch.object(DatabaseMigrator, "_get_version_rows", AsyncMock(return_value=["0055"])):
                with patch.object(
                    DatabaseMigrator,
                    "_get_head_revision",
                    AsyncMock(return_value="0002"),
                ):
                    with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
                        mock_instance = MagicMock()
                        mock_tp.return_value = mock_instance
                        mock_instance.run_async = AsyncMock(side_effect=OSError("connection lost"))

                        with patch(
                            "data.persistence.db_migrator.log_classified",
                            return_value={
                                "code": "refused",
                                "message_key": "db_err_refused",
                            },
                        ) as mock_log_classified:
                            with pytest.raises(OSError, match="connection lost"):
                                await DatabaseMigrator.init_db(mock_engine, auto_migrate=True)

                            # Verify log_classified was called with db context and original error
                            call_args = mock_log_classified.call_args.args
                            assert call_args[2] == "db"
                            assert isinstance(call_args[1], OSError)


class TestRunAlembicUpgradePostVerification:
    """Tests for post-upgrade version verification."""

    @pytest.mark.asyncio
    async def test_upgrade_raises_on_version_mismatch(self):
        """If upgrade completes but version doesn't match head, raise RuntimeError."""
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/test_db"

        with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
            mock_instance = MagicMock()
            mock_tp.return_value = mock_instance
            mock_instance.run_async = AsyncMock(return_value=None)

            with patch.object(
                DatabaseMigrator,
                "_get_current_revision",
                AsyncMock(return_value="0055"),
            ):
                with patch.object(
                    DatabaseMigrator,
                    "_get_head_revision",
                    AsyncMock(return_value="0002"),
                ):
                    with pytest.raises(RuntimeError, match="version mismatch"):
                        await DatabaseMigrator._run_alembic_upgrade(mock_engine)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing_rev", [None, ""])
    async def test_upgrade_fails_closed_on_missing_revision(self, missing_rev):
        """A None/empty revision after upgrade must raise (fail-closed), not only warn."""
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/test_db"

        with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
            mock_instance = MagicMock()
            mock_tp.return_value = mock_instance
            mock_instance.run_async = AsyncMock(return_value=None)

            with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value=missing_rev)):
                with patch.object(
                    DatabaseMigrator,
                    "_get_head_revision",
                    AsyncMock(return_value="0002"),
                ):
                    with pytest.raises(RuntimeError, match="no schema version") as exc_info:
                        await DatabaseMigrator._run_alembic_upgrade(mock_engine)

        message = str(exc_info.value)
        assert "expected head=0002" in message
        assert "retry" in message

    @pytest.mark.asyncio
    async def test_upgrade_succeeds_when_version_matches_head(self):
        """If upgrade completes and version matches head, no error."""
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/test_db"

        with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
            mock_instance = MagicMock()
            mock_tp.return_value = mock_instance
            mock_instance.run_async = AsyncMock(return_value=None)

            with patch.object(
                DatabaseMigrator,
                "_get_current_revision",
                AsyncMock(return_value="0002"),
            ):
                with patch.object(
                    DatabaseMigrator,
                    "_get_head_revision",
                    AsyncMock(return_value="0002"),
                ):
                    await DatabaseMigrator._run_alembic_upgrade(mock_engine)


class TestRunAlembicUpgradeCancelledError:
    """Tests for CancelledError propagation in _run_alembic_upgrade (R2 compliance).

    R2: CancelledError must propagate for graceful shutdown.
    """

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        """CancelledError must propagate for graceful shutdown."""
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/test_db"

        with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
            mock_instance = MagicMock()
            mock_tp.return_value = mock_instance
            # Simulate CancelledError from run_async
            mock_instance.run_async = AsyncMock(side_effect=asyncio.CancelledError())

            with pytest.raises(asyncio.CancelledError):
                await DatabaseMigrator._run_alembic_upgrade(mock_engine)

    @pytest.mark.asyncio
    async def test_cancelled_error_logs_warning(self):
        """CancelledError should log a warning before propagating."""
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/test_db"

        with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
            mock_instance = MagicMock()
            mock_tp.return_value = mock_instance
            mock_instance.run_async = AsyncMock(side_effect=asyncio.CancelledError())

            with patch("data.persistence.db_migrator.logger") as mock_logger:
                with pytest.raises(asyncio.CancelledError):
                    await DatabaseMigrator._run_alembic_upgrade(mock_engine)

                # Verify warning was logged
                mock_logger.warning.assert_called_once()
                assert "cancelled" in mock_logger.warning.call_args[0][0].lower()

    @pytest.mark.asyncio
    async def test_cancellation_does_not_release_lock_held_by_inflight_worker(self):
        """取消 await 时 worker 线程可能仍在迁移：进程内锁必须继续被持有。"""
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/test_db"
        started = threading.Event()
        release = threading.Event()

        def _hold_lock() -> None:
            with DatabaseMigrator._alembic_lock:
                started.set()
                release.wait(5)

        holder = threading.Thread(target=_hold_lock, daemon=True)
        holder.start()
        assert started.wait(5), "lock holder thread did not start"

        try:
            with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
                mock_tp.return_value.run_async = AsyncMock(side_effect=asyncio.CancelledError())
                with pytest.raises(asyncio.CancelledError):
                    await DatabaseMigrator._run_alembic_upgrade(mock_engine)

            # 取消路径不得强行释放他人持有的锁（否则同进程可再次发起迁移）。
            assert DatabaseMigrator._alembic_lock.locked() is True
        finally:
            release.set()
            holder.join(5)

        assert DatabaseMigrator._alembic_lock.locked() is False

    @pytest.mark.asyncio
    async def test_cancellation_after_worker_completion_releases_lock(self):
        """worker 已完成（finally 已释放锁）后再取消：锁为未持有态。"""
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/test_db"

        async def _run_then_cancel(_task_type, func):
            func()
            raise asyncio.CancelledError()

        with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
            mock_tp.return_value.run_async = _run_then_cancel
            with patch("data.persistence.db_migrator.command.upgrade"):
                with pytest.raises(asyncio.CancelledError):
                    await DatabaseMigrator._run_alembic_upgrade(mock_engine)

        assert DatabaseMigrator._alembic_lock.locked() is False

    @pytest.mark.asyncio
    async def test_cancellation_during_post_verification_is_not_classified(self):
        """校验阶段被取消时，CancelledError 不得进入 SQL 异常分类/日志降级路径。"""
        mock_engine = MagicMock()
        mock_engine.url = "postgresql+asyncpg://user:pass@localhost:5432/test_db"

        async def _run_func(_task_type, func):
            func()

        with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
            mock_tp.return_value.run_async = _run_func
            with patch("data.persistence.db_migrator.command.upgrade") as mock_upgrade:
                with patch.object(
                    DatabaseMigrator,
                    "_get_current_revision",
                    AsyncMock(side_effect=asyncio.CancelledError()),
                ):
                    with patch("data.persistence.db_migrator.log_classified") as mock_log_classified:
                        with pytest.raises(asyncio.CancelledError) as exc_info:
                            await DatabaseMigrator._run_alembic_upgrade(mock_engine)

        # 取消发生在「升级已执行、校验未完成」之后：upgrade 必须真的跑过一次（目标 head），
        # 否则本用例证明不了「取消只影响校验与日志，不影响已发出的迁移」。
        assert exc_info.type is asyncio.CancelledError
        assert mock_upgrade.call_count == 1
        assert mock_upgrade.call_args.args[1] == "head"
        mock_log_classified.assert_not_called()


class TestLegacyChainResolution:
    """D02-11 迁移合一前旧库（如已发布版本 v0.11.7, rev=0045）的兼容判定。"""

    def test_legacy_chain_head_equals_current_baseline(self):
        """旧链必须正好停在当前链基线上：这是「旧链跑完 == 基线 schema」的静态证据。"""
        known_legacy, legacy_head = DatabaseMigrator._walk_revisions(DatabaseMigrator._get_legacy_alembic_config())
        baseline = DatabaseMigrator._get_baseline_revision()

        assert "0045" in known_legacy, "旧链必须包含已发布版本的 revision 0045"
        assert legacy_head == baseline

    def test_legacy_config_points_at_legacy_versions_dir(self):
        cfg = DatabaseMigrator._get_legacy_alembic_config()

        assert cfg.get_main_option("script_location", "").replace("\\", "/").endswith("alembic/legacy_versions")

    def test_pre_squash_revision_resolves_to_baseline(self):
        assert DatabaseMigrator._resolve_legacy_upgrade_target("0045") == DatabaseMigrator._get_baseline_revision()

    @pytest.mark.parametrize("revision", ["0055", "0056", "9999_orphaned", "not-a-revision"])
    def test_current_or_unknown_revision_is_not_treated_as_legacy(self, revision):
        """当前链 revision 走既有流程；陌生 revision 必须留给 fail-closed，不得被旧链放行。"""
        assert DatabaseMigrator._resolve_legacy_upgrade_target(revision) is None

    def test_legacy_head_mismatch_raises(self):
        """旧链 head 与基线不一致时不得放行（否则会得到「自称基线、实际缺表」的库）。"""
        with patch.object(
            DatabaseMigrator,
            "_walk_revisions",
            side_effect=[({"0056"}, "0057"), ({"0045", "0054"}, "0054")],
        ):
            with pytest.raises(RuntimeError, match="旧链 head 与当前链基线不一致"):
                DatabaseMigrator._resolve_legacy_upgrade_target("0045")


class TestLegacyChainUpgrade:
    """旧库沿旧链走到基线、再切回当前链升级的执行路径。"""

    @pytest.mark.asyncio
    async def test_legacy_upgrade_requires_auto_migrate(self):
        mock_engine = MagicMock()
        expected_head_rev = await DatabaseMigrator._get_head_revision()

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value="0045")):
            with patch.object(DatabaseMigrator, "_run_legacy_chain_upgrade", AsyncMock()) as legacy_upgrade:
                with pytest.raises(DatabaseMigrationNeeded) as exc_info:
                    await DatabaseMigrator.init_db(mock_engine, auto_migrate=False)

        # 未放行自动迁移时只抛「需要升级」，把旧链 cursor 与 head 原样交给 UI 的升级入口。
        assert exc_info.value.current_rev == "0045"
        assert exc_info.value.head_rev == expected_head_rev
        legacy_upgrade.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_legacy_upgrade_then_current_chain(self):
        """旧库：先沿旧链到基线，再按既有流程升级到 head（顺序不可颠倒）。"""
        mock_engine = MagicMock()
        baseline = DatabaseMigrator._get_baseline_revision()
        calls: list[str] = []

        async def _legacy(_engine, target):
            calls.append(f"legacy:{target}")

        async def _current(_engine):
            calls.append("current")

        with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(side_effect=["0045", baseline])):
            with patch.object(DatabaseMigrator, "_get_version_rows", AsyncMock(return_value=[baseline])):
                with patch.object(DatabaseMigrator, "_run_legacy_chain_upgrade", side_effect=_legacy):
                    with patch.object(DatabaseMigrator, "_run_alembic_upgrade", side_effect=_current):
                        await DatabaseMigrator.init_db(mock_engine, auto_migrate=True)

        assert calls == [f"legacy:{baseline}", "current"]

    @pytest.mark.asyncio
    async def test_legacy_upgrade_verifies_recorded_baseline(self):
        """旧链跑完但 alembic_version 未停在基线时，必须抛错而不是继续升级。"""
        mock_engine = MagicMock()
        mock_engine.url = URL.create(
            "postgresql+asyncpg", username="user", password="pwd", host="localhost", database="db"
        )

        class _ImmediatePool:
            async def run_async(self, _task_type, func, *args, **kwargs):
                func(*args, **kwargs)

        with patch("data.persistence.db_migrator.ThreadPoolManager", _ImmediatePool):
            with patch("data.persistence.db_migrator.command.upgrade"):
                with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock(return_value="0054")):
                    with pytest.raises(RuntimeError, match="未停在基线 revision"):
                        await DatabaseMigrator._run_legacy_chain_upgrade(mock_engine, "0055")

    @pytest.mark.asyncio
    async def test_legacy_upgrade_cancellation_propagates(self):
        """R2：取消必须上抛，且不得释放进程内迁移锁（IO 线程可能仍在跑）。"""
        mock_engine = MagicMock()
        mock_engine.url = URL.create(
            "postgresql+asyncpg", username="user", password="pwd", host="localhost", database="db"
        )

        async def _run_then_cancel(_task_type, _func, *_args, **_kwargs):
            raise asyncio.CancelledError()

        with patch("data.persistence.db_migrator.ThreadPoolManager") as mock_tp:
            mock_tp.return_value.run_async = _run_then_cancel
            with patch("data.persistence.db_migrator.command.upgrade"):
                with patch.object(DatabaseMigrator, "_get_current_revision", AsyncMock()) as get_rev:
                    with pytest.raises(asyncio.CancelledError):
                        await DatabaseMigrator._run_legacy_chain_upgrade(mock_engine, "0055")

        # 取消时不得做「升级后版本核验」：IO 线程里的 upgrade 可能仍在跑，核验只会得出错误结论。
        get_rev.assert_not_awaited()
