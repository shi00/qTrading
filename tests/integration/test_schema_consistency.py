"""Schema consistency tests between metadata.create_all() and Alembic migrations.

This test suite ensures that:
1. ORM metadata.create_all() creates the same tables as Alembic migrations
2. Both approaches create identical column sets
3. Indexes are correctly created by both approaches

Uses isolated PostgreSQL databases for testing.
Each test creates isolated databases to compare the two approaches.
"""

import asyncio
import logging
import os
import uuid
from pathlib import Path
from urllib.parse import quote_plus

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from data.persistence.models import Base

pytestmark = pytest.mark.integration

EXCLUDED_COLS = set()

# ADR-0020 S1：harness 原生会话表由迁移 0054 预建、无 ORM 模型，
# metadata.create_all() 路径不会创建它们；表集合比对时与 alembic_version 同等排除。
_MIGRATION_ONLY_TABLES = {
    "step_persistence_conv_records",
    "step_persistence_conv_entries",
    "step_persistence_conv_messages",
    "step_persistence_conv_branches",
}

logger = logging.getLogger(__name__)


def _get_pg_connection_params() -> dict:
    """Get PostgreSQL connection parameters from environment or defaults."""
    host = os.environ.get("TEST_DB_HOST", "localhost")
    port = int(os.environ.get("TEST_DB_PORT", "5432"))
    user = os.environ.get("TEST_DB_USER", "postgres")
    password = os.environ.get("TEST_DB_PASSWORD") or os.environ.get("CI_PG_PASSWORD", "")
    return {"host": host, "port": port, "user": user, "password": password}


def _make_alembic_cfg(db_url: str) -> Config:
    """Create Alembic config.

    Note: Uses attributes['database_url'] to pass URL, bypassing ConfigParser
    interpolation which would fail on URLs containing percent-encoded characters.
    """
    project_root = Path(__file__).resolve().parents[2]
    cfg = Config(str(project_root / "alembic.ini"))
    # Use attributes to pass URL directly, avoiding ConfigParser interpolation issues
    # with special characters like '%40' (URL-encoded '@')
    cfg.attributes["database_url"] = db_url
    cfg.set_main_option("script_location", str(project_root / "alembic"))
    cfg.attributes["configure_logger"] = False
    return cfg


def _get_table_columns(engine, table_name: str) -> set[str]:
    """Get column names for a table."""
    inspector = inspect(engine)
    return {col["name"] for col in inspector.get_columns(table_name)}


def _get_table_names(engine) -> set[str]:
    """Get table names."""
    inspector = inspect(engine)
    return set(inspector.get_table_names())


def _get_index_names(engine, table_name: str) -> set[str]:
    """Get index names for a table."""
    inspector = inspect(engine)
    return {idx["name"] for idx in inspector.get_indexes(table_name) if idx["name"]}


@pytest.fixture(scope="module")
def pg_params():
    """Provide PostgreSQL connection parameters."""
    return _get_pg_connection_params()


@pytest.fixture(scope="module")
def metadata_db_engine(pg_params):
    """Create an isolated database and initialize with metadata.create_all()."""
    db_name = f"meta_test_{uuid.uuid4().hex[:8]}"
    params = pg_params
    created = False

    async def _create_db():
        nonlocal created
        conn = await asyncpg.connect(
            host=params["host"],
            port=params["port"],
            user=params["user"],
            password=params["password"],
            database="postgres",
        )
        try:
            await conn.execute(f'CREATE DATABASE "{db_name}"')
            # CREATE 执行成功即视为本测试拥有该库：即使随后 close 失败，
            # 清理阶段也应尝试 DROP，避免残留库。
            created = True
        finally:
            await conn.close()

    async def _drop_db():
        conn = await asyncpg.connect(
            host=params["host"],
            port=params["port"],
            user=params["user"],
            password=params["password"],
            database="postgres",
        )
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        finally:
            await conn.close()

    engine = None
    try:
        asyncio.run(_create_db())

        # Create engine and tables
        # D5.1: SQLAlchemy 2.1 起裸 postgresql:// 默认驱动为 psycopg3，同步路径显式 +psycopg2。
        db_url = (
            f"postgresql+psycopg2://{params['user']}:{params['password']}@{params['host']}:{params['port']}/{db_name}"
        )
        engine = create_engine(db_url)
        Base.metadata.create_all(engine)

        yield engine, db_name
    finally:
        # 清理项逐项捕获并告警：清理失败不得覆盖 setup/test 的原始异常（R7）。
        # DROP 仅在 CREATE 确实成功（created=True）时执行，避免误删非本测试拥有的库。
        if engine is not None:
            try:
                engine.dispose()
            except Exception as e:
                logger.warning("[metadata_db_engine] engine.dispose() failed during teardown: %s", e)
        if created:
            try:
                asyncio.run(_drop_db())
            except Exception as e:
                logger.warning("[metadata_db_engine] DROP DATABASE failed during teardown: %s", e)


@pytest.fixture(scope="module")
def alembic_db_engine(pg_params):
    """Create an isolated database and initialize with Alembic migrations."""
    db_name = f"alembic_test_{uuid.uuid4().hex[:8]}"
    params = pg_params
    created = False

    async def _create_db():
        nonlocal created
        conn = await asyncpg.connect(
            host=params["host"],
            port=params["port"],
            user=params["user"],
            password=params["password"],
            database="postgres",
        )
        try:
            await conn.execute(f'CREATE DATABASE "{db_name}"')
            # CREATE 执行成功即视为本测试拥有该库：即使随后 close 失败，
            # 清理阶段也应尝试 DROP，避免残留库。
            created = True
        finally:
            await conn.close()

    async def _drop_db():
        conn = await asyncpg.connect(
            host=params["host"],
            port=params["port"],
            user=params["user"],
            password=params["password"],
            database="postgres",
        )
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        finally:
            await conn.close()

    engine = None
    try:
        asyncio.run(_create_db())

        # Create engine and run Alembic migration
        # URL-encode password to handle special characters like '@', ':', '/' etc.
        # D5.1: 同步 engine 显式 +psycopg2（SQLAlchemy 2.1 默认 driver 改为 psycopg 3）。
        encoded_pwd = quote_plus(params["password"]) if params.get("password") else ""
        db_url = f"postgresql+psycopg2://{params['user']}:{encoded_pwd}@{params['host']}:{params['port']}/{db_name}"
        engine = create_engine(db_url)

        # 统一使用 override_db_url 覆盖 DB URL（P2-4）
        from data.persistence.db_url_override import override_db_url

        with override_db_url(db_url):
            cfg = _make_alembic_cfg(db_url)
            command.upgrade(cfg, "head")
            yield engine, db_name
    finally:
        # 清理项逐项捕获并告警：清理失败不得覆盖 setup/test 的原始异常（R7）。
        # DROP 仅在 CREATE 确实成功（created=True）时执行，避免误删非本测试拥有的库。
        if engine is not None:
            try:
                engine.dispose()
            except Exception as e:
                logger.warning("[alembic_db_engine] engine.dispose() failed during teardown: %s", e)
        if created:
            try:
                asyncio.run(_drop_db())
            except Exception as e:
                logger.warning("[alembic_db_engine] DROP DATABASE failed during teardown: %s", e)


class TestMetadataVsAlembicConsistency:
    """Verify that metadata.create_all() produces the same schema as Alembic."""

    def test_both_approaches_create_same_tables(self, metadata_db_engine, alembic_db_engine):
        """Verify both approaches create the same set of tables."""
        meta_engine, _ = metadata_db_engine
        alembic_engine, _ = alembic_db_engine

        meta_tables = _get_table_names(meta_engine)
        alembic_tables = _get_table_names(alembic_engine)

        # Exclude alembic_version and migration-only tables from comparison
        alembic_tables.discard("alembic_version")
        alembic_tables -= _MIGRATION_ONLY_TABLES

        missing_in_meta = alembic_tables - meta_tables
        extra_in_meta = meta_tables - alembic_tables

        assert not missing_in_meta, f"Metadata missing tables: {missing_in_meta}"
        assert not extra_in_meta, f"Metadata has extra tables: {extra_in_meta}"

    # 从 Base.metadata 动态生成参数化列表，确保全覆盖
    @pytest.mark.parametrize(
        "table_name",
        sorted(Base.metadata.tables.keys()),
    )
    def test_both_approaches_create_same_columns(self, metadata_db_engine, alembic_db_engine, table_name):
        """Verify both approaches create the same columns for key tables."""
        meta_engine, _ = metadata_db_engine
        alembic_engine, _ = alembic_db_engine

        meta_cols = _get_table_columns(meta_engine, table_name) - EXCLUDED_COLS
        alembic_cols = _get_table_columns(alembic_engine, table_name) - EXCLUDED_COLS

        missing_in_meta = alembic_cols - meta_cols
        extra_in_meta = meta_cols - alembic_cols

        assert not missing_in_meta, f"Metadata missing columns in {table_name}: {missing_in_meta}"
        assert not extra_in_meta, f"Metadata has extra columns in {table_name}: {extra_in_meta}"

    def test_screening_history_indexes(self, metadata_db_engine, alembic_db_engine):
        """Verify key indexes exist in both approaches."""
        meta_engine, _ = metadata_db_engine
        alembic_engine, _ = alembic_db_engine

        meta_indexes = _get_index_names(meta_engine, "screening_history")
        alembic_indexes = _get_index_names(alembic_engine, "screening_history")

        # 关键索引/唯一约束断言
        # DAT-15: idx_sh_run_id 已被删除（冗余）。
        # RV-03: 唯一约束由 uq_screening_history_dat_strategy_code(trade_date, strategy_name, ts_code)
        # 改为 uq_screening_history_dat_strategy_code_run(trade_date, strategy_name, ts_code, run_id)，
        # 研究记录 append-only（同天多次运行各自成行）。
        key_indexes = {"idx_sh_date_strategy", "idx_sh_date_code", "uq_screening_history_dat_strategy_code_run"}
        for idx in key_indexes:
            assert idx in meta_indexes, f"Metadata missing index: {idx}"
            assert idx in alembic_indexes, f"Alembic missing index: {idx}"

    def test_jsonb_columns_exist(self, metadata_db_engine, alembic_db_engine):
        """Verify JSONB columns are created correctly in both approaches."""
        meta_engine, _ = metadata_db_engine
        alembic_engine, _ = alembic_db_engine

        # Check screening_history.params_snapshot exists
        meta_cols = _get_table_columns(meta_engine, "screening_history")
        assert "params_snapshot" in meta_cols, "params_snapshot column missing in metadata"

        alembic_cols = _get_table_columns(alembic_engine, "screening_history")
        assert "params_snapshot" in alembic_cols, "params_snapshot column missing in Alembic"

        # Check backtest_results JSONB columns
        for col in [
            "params_snapshot",
            "nav_curve_json",
            "trades_json",
            "period_stats_json",
        ]:
            assert col in _get_table_columns(meta_engine, "backtest_results"), (
                f"{col} missing in backtest_results (metadata)"
            )
            assert col in _get_table_columns(alembic_engine, "backtest_results"), (
                f"{col} missing in backtest_results (Alembic)"
            )


class TestFreshDatabaseInitialization:
    """Test the fresh database initialization flow using PostgreSQL."""

    @pytest.mark.asyncio
    async def test_init_fresh_database_with_real_engine(self, test_engine):
        """Integration test: verify _init_fresh_database creates correct schema."""
        from data.persistence.db_migrator import DatabaseMigrator
        from sqlalchemy import text

        # Create a fresh isolated database for this test
        params = _get_pg_connection_params()
        db_name = f"fresh_init_{uuid.uuid4().hex[:8]}"

        # Create database
        created = False
        conn = await asyncpg.connect(
            host=params["host"],
            port=params["port"],
            user=params["user"],
            password=params["password"],
            database="postgres",
        )
        try:
            await conn.execute(f'CREATE DATABASE "{db_name}"')
            created = True
        finally:
            try:
                await conn.close()
            except Exception as e:
                logger.warning("[test_init_fresh_database_with_real_engine] close after CREATE failed: %s", e)

        try:
            # Create async engine for the new database
            from tests._helpers import create_test_engine

            db_url = f"postgresql+asyncpg://{params['user']}:{params['password']}@{params['host']}:{params['port']}/{db_name}"
            schema_engine = create_test_engine(db_url)

            # Initialize fresh database via init_db (handles fresh DB detection internally)
            await DatabaseMigrator.init_db(schema_engine, auto_migrate=True)

            # Get expected head revision
            head_rev = await DatabaseMigrator._get_head_revision()

            # Verify alembic_version table exists with correct version
            async with schema_engine.connect() as conn:
                result = await conn.execute(text("SELECT version_num FROM alembic_version"))
                row = result.fetchone()
                assert row is not None
                assert row[0] == head_rev, f"Expected version {head_rev}, got {row[0]}"

            # Verify key tables exist
            async with schema_engine.connect() as conn:
                tables_result = await conn.execute(
                    text("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
                )
                tables = {row[0] for row in tables_result}

            assert "stock_basic" in tables
            assert "daily_quotes" in tables
            assert "financial_reports" in tables
            assert "screening_history" in tables
            assert "alembic_version" in tables

            await schema_engine.dispose()

        finally:
            # 清理失败不得覆盖测试断言/业务异常；仅对 CREATE 成功的库执行 DROP。
            if created:
                try:
                    conn = await asyncpg.connect(
                        host=params["host"],
                        port=params["port"],
                        user=params["user"],
                        password=params["password"],
                        database="postgres",
                    )
                    try:
                        await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
                    finally:
                        await conn.close()
                except Exception as e:
                    logger.warning(
                        "[test_init_fresh_database_with_real_engine] DROP DATABASE failed during teardown: %s", e
                    )
