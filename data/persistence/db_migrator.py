"""
Database Migration Module.

Encapsulates schema initialization and migration logic.
All schema creation and upgrades go through Alembic so fresh installs and
incremental upgrades use the same version-controlled DDL path.
"""

import asyncio
import logging
import os
import threading
import typing

import asyncpg
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError, ProgrammingError

from alembic import command
from data.sync.base import safe_error
from utils.db_utils import to_sync_db_url
from utils.error_classifier import log_classified
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)

# 连接级异常：这些异常表示数据库不可达或认证失败，
# 必须上抛而不能被吞没为"全新数据库"。
_CONNECTION_EXCEPTIONS: tuple[type[Exception], ...] = (
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,
    ConnectionError,
    OSError,
)

# ProgrammingError 中表示"表/关系不存在"的关键词，
# 仅这些情况才应返回 None（视为全新数据库）。
# 其他 ProgrammingError（语法错误、权限不足等）必须上抛。
_RELATION_NOT_FOUND_KEYWORDS = ("does not exist", "not found", "no such")

# 异常消息中展示的已知 revision 数量上限，避免超长迁移链把消息撑爆。
_MAX_KNOWN_REVISIONS_IN_MESSAGE = 10

# D02-11 迁移合一的遗留兼容：合一前的 0001…0055 迁移链原样保留在
# alembic/legacy_versions/versions/，只服务「已发布版本（如 v0.11.7, rev=0045）的旧库」，
# 让其走到合一基线（schema 等价）后再切回当前链升级到 head。
_LEGACY_CHAIN_DIRNAME = "legacy_versions"


def _summarize_revisions(revisions: typing.Iterable[str]) -> str:
    """Return a bounded, sorted summary of known revisions for error messages."""
    ordered = sorted(revisions)
    if not ordered:
        return "<none>"
    if len(ordered) <= _MAX_KNOWN_REVISIONS_IN_MESSAGE:
        return ", ".join(ordered)
    shown = ", ".join(ordered[:_MAX_KNOWN_REVISIONS_IN_MESSAGE])
    omitted = len(ordered) - _MAX_KNOWN_REVISIONS_IN_MESSAGE
    return f"{shown} …（共 {len(ordered)} 个，其余 {omitted} 个已省略）"


class OrphanedRevisionError(RuntimeError):
    """Raised when alembic_version cannot be verified against alembic/versions/.

    Fail-closed: a recorded revision that is absent from the script directory
    (or multiple version rows in a single-chain setup) does not prove what the
    actual schema contains. Callers must not silently stamp the database; the
    operator has to restore the missing script or verify the schema manually.
    """

    def __init__(
        self,
        current_rev: str | None,
        head_rev: str,
        known_revisions: typing.Iterable[str],
        *,
        reason: str,
        version_rows: typing.Iterable[str] | None = None,
    ):
        self.current_rev = current_rev
        self.head_rev = head_rev
        self.known_revisions = tuple(sorted(known_revisions))
        self.version_rows = tuple(version_rows) if version_rows is not None else ()
        self.reason = reason
        rows_desc = ", ".join(self.version_rows) if self.version_rows else (current_rev or "<none>")
        super().__init__(
            "数据库 alembic_version 状态无法核验，已拒绝自动修正（fail-closed）。"
            f"原因：{reason}；current={current_rev or '<none>'}；head={head_rev or '<none>'}；"
            f"version_rows=[{rows_desc}]；已知 revision 概要：{_summarize_revisions(self.known_revisions)}。"
            "未修改 alembic_version，也未改动 schema。"
            "人工处置建议：恢复缺失的迁移脚本（使 current revision 重新可加载）后重启；"
            "或在人工核验实际 schema 与目标 head 一致后，显式执行 alembic stamp <head> 修正游标。"
            "若该库是旧版本遗留且没有需要保留的数据，可关闭应用后清空数据库"
            "（例如 DROP SCHEMA public CASCADE; CREATE SCHEMA public;），"
            "再次启动时会由当前初始基线重建全部表。"
        )


class DatabaseMigrationNeeded(Exception):
    """Raised when database needs migration but AUTO_MIGRATE is disabled."""

    def __init__(self, current_rev: str | None, head_rev: str):
        self.current_rev = current_rev
        self.head_rev = head_rev
        super().__init__(f"Database needs migration from {current_rev} to {head_rev}")


class DatabaseMigrator:
    """Handles database schema initialization and migration.

    For fresh installations (no alembic_version table), runs Alembic from
    base to head. Existing databases with pending revisions also run Alembic
    to head.
    """

    # 仅进程内互斥（防止同进程两个入口并发起 Alembic 线程）。
    # 跨进程互斥由 alembic/env.py 在迁移连接上取得的 PostgreSQL advisory lock
    # 保证（见 data/persistence/migration_lock.py），因此 CLI `alembic upgrade head`
    # 与其他应用实例也会串行化。
    _alembic_lock = threading.Lock()

    @classmethod
    def _get_alembic_config(cls) -> Config:
        """Create Alembic config with correct project paths.

        Shared by _get_head_revision and _run_alembic_upgrade to avoid
        duplicate path construction. Uses config.RESOURCE_ROOT so frozen
        builds (_MEIPASS) and source runs share a single canonical root.
        """
        import config

        project_root = os.path.normpath(config.RESOURCE_ROOT)
        alembic_ini_path = os.path.join(project_root, "alembic.ini")
        cfg = Config(alembic_ini_path)
        cfg.set_main_option("script_location", os.path.join(project_root, "alembic"))
        return cfg

    @classmethod
    def _get_legacy_alembic_config(cls) -> Config:
        """合一前旧链（alembic/legacy_versions）的 Alembic 配置。

        旧链只用于 upgrade，不参与 autogenerate / `alembic check`，因此不读 alembic.ini，
        仅指定 script_location；URL 经 attributes 传入（与主链一致，避开 ConfigParser
        对 URL 编码字符的插值问题）。
        """
        import config

        project_root = os.path.normpath(config.RESOURCE_ROOT)
        cfg = Config()
        cfg.set_main_option("script_location", os.path.join(project_root, "alembic", _LEGACY_CHAIN_DIRNAME))
        return cfg

    @classmethod
    def _walk_revisions(cls, cfg: Config) -> tuple[set[str], str]:
        """返回某条链的 (全部 revision 集合, 当前 head)。"""
        script_dir = ScriptDirectory.from_config(cfg)
        revisions = {rev.revision for rev in script_dir.walk_revisions()}
        return revisions, (script_dir.get_current_head() or "")

    @classmethod
    def _get_baseline_revision(cls) -> str:
        """当前链的基线 revision（down_revision 为 None 的唯一根）。"""
        script_dir = ScriptDirectory.from_config(cls._get_alembic_config())
        roots = [rev.revision for rev in script_dir.walk_revisions() if rev.down_revision is None]
        if len(roots) != 1:
            raise RuntimeError(
                "当前迁移链必须只有一个基线 revision（down_revision=None），"
                f"实际为 {sorted(roots)}；旧库升级目标无法确定。"
            )
        return roots[0]

    @classmethod
    def _resolve_legacy_upgrade_target(cls, current_rev: str) -> str | None:
        """判断 current_rev 是否属于合一前旧链，返回应到达的基线 revision。

        None 表示当前链自己能解释该 revision（继续走既有流程）。返回基线需三条同时成立，
        任一不成立都交回既有 fail-closed 路径（不猜测、不放行）：
          1. current_rev 不在当前链脚本集中；
          2. current_rev 在旧链脚本集中；
          3. 旧链 head 与当前链基线是同一 revision——否则旧链推到的 schema 与基线不等价，
             继续升级会得到「自称在基线、实际缺表」的库。
        """
        known_current, _ = cls._walk_revisions(cls._get_alembic_config())
        if current_rev in known_current:
            return None
        known_legacy, legacy_head = cls._walk_revisions(cls._get_legacy_alembic_config())
        if current_rev not in known_legacy:
            return None
        baseline_rev = cls._get_baseline_revision()
        if legacy_head != baseline_rev:
            raise RuntimeError(
                "旧链 head 与当前链基线不一致，拒绝沿旧链升级："
                f"legacy_head={legacy_head or '<none>'}，baseline={baseline_rev}。"
                "旧链必须正好停在基线 revision 上（其净 DDL 是基线的来源）。"
            )
        return baseline_rev

    @classmethod
    def _should_auto_migrate(cls) -> bool:
        """Check if automatic migration should be performed.

        Returns:
            True if AUTO_MIGRATE environment variable is "1" or "true" (case-insensitive)
        """
        auto_migrate = os.environ.get("AUTO_MIGRATE", "").lower()
        return auto_migrate in ("1", "true", "yes")

    @classmethod
    @log_async_operation(threshold_ms=PerfThreshold.GLOBAL_INIT)
    async def init_db(cls, engine: typing.Any, auto_migrate: bool | None = None):
        """Initialize and optionally upgrade database schema.

        For fresh databases and existing databases with pending revisions,
        runs Alembic upgrade to head.

        Args:
            engine: SQLAlchemy async engine instance
            auto_migrate: Optional override for whether to auto-migrate
                (takes precedence over env var)

        Raises:
            DatabaseMigrationNeeded: If schema needs migration and auto-migrate is disabled
        """
        logger.info("[DatabaseMigrator] Checking database schema state (auto_migrate=%s)...", auto_migrate)

        if auto_migrate is None:
            auto_migrate = cls._should_auto_migrate()

        logger.info("[DatabaseMigrator] Getting current revision from DB...")
        current_rev = await cls._get_current_revision(engine)
        logger.info("[DatabaseMigrator] Current revision: %s", current_rev)

        # Fresh database: run the full Alembic chain from base to head.
        if current_rev is None:
            logger.info("[DatabaseMigrator] Fresh database, starting Alembic upgrade to head...")
            await cls._run_alembic_upgrade(engine)
            logger.info("[DatabaseMigrator] Alembic upgrade completed for fresh database.")
            return

        # D02-11 迁移合一前的旧库（如 v0.11.7, rev=0045）不在当前脚本集中：先沿旧链
        # 走到当前链基线（schema 等价，见 0055_initial_schema_baseline.py 的生成依据），
        # 再走下面的既有流程升级到 head。其余未知 revision 仍由
        # _assert_no_orphaned_revision fail-closed，不做任何 stamp 推测。
        legacy_target = cls._resolve_legacy_upgrade_target(current_rev)
        if legacy_target is not None:
            if not auto_migrate:
                head_rev = await cls._get_head_revision()
                logger.warning(
                    "[DatabaseMigrator] Pre-squash database (rev=%s) needs the legacy chain to %s, "
                    "but AUTO_MIGRATE is disabled.",
                    current_rev,
                    legacy_target,
                )
                raise DatabaseMigrationNeeded(current_rev, head_rev)
            await cls._run_legacy_chain_upgrade(engine, legacy_target)
            current_rev = await cls._get_current_revision(engine)
            if current_rev is None:
                raise RuntimeError("旧链升级后读不到 alembic_version（schema 状态无法核验），已拒绝继续升级。")

        # Fail closed before any head comparison: a recorded revision absent
        # from alembic/versions/ cannot be repaired by stamping, and this must
        # also apply when auto_migrate is disabled.
        await cls._assert_no_orphaned_revision(engine, current_rev)

        # Existing database: check for pending migrations
        head_rev = await cls._get_head_revision()

        if current_rev == head_rev:
            logger.info("[DatabaseMigrator] Database schema is up to date (rev=%s).", current_rev)
            return

        logger.info("[DatabaseMigrator] Schema state: current=%s, head=%s", current_rev, head_rev)

        if not auto_migrate:
            logger.warning(
                "[DatabaseMigrator] Database needs migration from %s to %s, "
                "but AUTO_MIGRATE is disabled. Set AUTO_MIGRATE=1 to enable automatic upgrades.",
                current_rev,
                head_rev,
            )
            raise DatabaseMigrationNeeded(current_rev, head_rev)

        await cls._run_alembic_upgrade(engine)

    @classmethod
    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _assert_no_orphaned_revision(cls, engine: typing.Any, current_rev: str | None = None) -> None:
        """Fail closed when alembic_version cannot be verified against the script chain.

        When a migration script is deleted from alembic/versions/ but the
        database still records that revision in alembic_version, Alembic
        cannot locate the revision. Previously this method silently stamped
        the database to head; linear order alone does not prove that the
        stored schema is a subset/superset of head (e.g. revision 0038 drops
        a table). This method is read-only and raises OrphanedRevisionError
        instead, leaving both alembic_version and the schema untouched.

        Multiple version rows are also rejected: the project uses a strict
        single-head chain, so more than one row cannot identify a unique
        current revision. Introducing multiple Alembic heads requires
        revisiting this fail-closed rule.
        """
        if current_rev is None:
            current_rev = await cls._get_current_revision(engine)
        if current_rev is None:
            return  # Fresh database, nothing to verify

        cfg = cls._get_alembic_config()
        script_dir = ScriptDirectory.from_config(cfg)
        known_revisions = sorted(rev.revision for rev in script_dir.walk_revisions())
        known_set = set(known_revisions)
        head_rev = script_dir.get_current_head() or ""

        version_rows = await cls._get_version_rows(engine) or [current_rev]
        unknown_rows = [rev for rev in version_rows if rev not in known_set]
        if unknown_rows:
            logger.error(
                "[DatabaseMigrator] Orphaned revision detected (fail-closed): "
                "version_rows=%s, head=%s. Refusing to modify alembic_version.",
                version_rows,
                head_rev,
            )
            raise OrphanedRevisionError(
                current_rev,
                head_rev,
                known_revisions,
                reason="alembic_version 记录了 alembic/versions/ 中不存在的 revision",
                version_rows=version_rows,
            )

        if len(version_rows) > 1:
            logger.error(
                "[DatabaseMigrator] Multiple alembic_version rows detected (fail-closed): %s. "
                "Refusing to guess the current revision.",
                version_rows,
            )
            raise OrphanedRevisionError(
                current_rev,
                head_rev,
                known_revisions,
                reason="alembic_version 存在多行，单链迁移无法确定唯一的当前版本",
                version_rows=version_rows,
            )

    @classmethod
    async def _get_version_rows(cls, engine: typing.Any) -> list[str] | None:
        """Read every row in alembic_version; return None when the table is absent.

        Used only by the read-only orphan check, so any database error
        propagates instead of being reclassified as a fresh database.
        """
        async with engine.connect() as conn:

            def _sync_get_rows(c: typing.Any) -> list[str] | None:
                inspector = inspect(c)
                if "alembic_version" not in inspector.get_table_names():
                    return None
                result = c.execute(text("SELECT version_num FROM alembic_version"))
                return [row[0] for row in result.fetchall()]

            return await conn.run_sync(_sync_get_rows)

    @classmethod
    def _get_sync_database_url(cls, engine: typing.Any) -> str:
        """Build a sync SQLAlchemy URL for Alembic from the checked async engine."""
        engine_url = getattr(engine, "url", None)
        if engine_url is None:
            raise RuntimeError("Database engine does not expose a URL for Alembic migration.")

        if isinstance(engine_url, URL):
            # SQLAlchemy 2.1 起光秃 postgresql:// 默认驱动为 psycopg 3，同步迁移路径
            # 依赖 psycopg2-binary，故显式落到 +psycopg2。
            driver_name = engine_url.drivername.replace("postgresql+asyncpg", "postgresql+psycopg2")
            if driver_name == "postgresql":
                driver_name = "postgresql+psycopg2"
            return engine_url.set(drivername=driver_name).render_as_string(hide_password=False)

        return to_sync_db_url(str(engine_url))

    @classmethod
    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _get_head_revision(cls) -> str:
        """Get the latest Alembic revision."""
        alembic_cfg = cls._get_alembic_config()
        script_dir = ScriptDirectory.from_config(alembic_cfg)
        head = script_dir.get_current_head()
        return head if head else ""

    @classmethod
    @log_async_operation(threshold_ms=PerfThreshold.GLOBAL_INIT)
    async def _run_alembic_upgrade(cls, engine: typing.Any) -> None:
        """Run Alembic upgrade to head.

        Uses standard error classification to distinguish system-level
        failures from recoverable errors.

        Uses the URL from the already-checked engine instead of letting env.py
        resolve configuration again. This keeps schema status checks and Alembic
        writes bound to the same database.

        Postcondition (fail-closed): after the upgrade, alembic_version must expose a
        non-empty revision equal to the current head. A missing/empty revision raises
        RuntimeError instead of only logging, because the resulting schema state cannot
        be verified (partial migration or an uncommitted upgrade transaction). Callers
        must not treat initialization as successful in that case.

        Raises:
            RuntimeError: The upgrade finished but the recorded revision is missing/empty
                or does not match head.
        """
        sync_database_url = cls._get_sync_database_url(engine)
        logger.info("[DatabaseMigrator] Starting Alembic upgrade to head...")

        def run_upgrade() -> None:
            cfg = cls._get_alembic_config()
            # Use attributes to pass URL directly, avoiding ConfigParser interpolation issues
            # with special characters like '%40' (URL-encoded '@')
            cfg.attributes["database_url"] = sync_database_url
            cfg.attributes["configure_logger"] = False
            with cls._alembic_lock:
                command.upgrade(cfg, "head")

        try:
            await ThreadPoolManager().run_async(TaskType.IO, run_upgrade)
            logger.info("[DatabaseMigrator] Alembic upgrade completed successfully.")
        except asyncio.CancelledError:
            # R2: CancelledError 必须上抛。取消 ``run_async`` 的 await 只取消等待，
            # IO worker 线程仍会继续执行 ``command.upgrade``（见
            # ThreadPoolManager.run_async 的取消语义），因此这里既不能释放
            # _alembic_lock（否则同进程可再起一次迁移），也不能假装 schema 已核验：
            # 升级后的版本校验被跳过，本进程的 schema 状态保持"未核验"，
            # 由下一次 init_db 在锁内重新读取 alembic_version 并对齐 head。
            logger.warning(
                "[DatabaseMigrator] Migration cancelled; the Alembic upgrade may still be running in the "
                "IO worker thread. Any migration locks it holds are not released here, and the "
                "post-upgrade revision check was skipped (schema unverified for this process)."
            )
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "db",
                "[DatabaseMigrator] Migration failed (%s): %s",
                exc_info=True,
            )
            raise

        # 升级后验证版本是否到达 head（不在 try/except 内，
        # RuntimeError 表示内部一致性检查失败，不需要经过 classify_error）
        new_rev = await cls._get_current_revision(engine)
        head_rev = await cls._get_head_revision()
        # Fail closed on a missing/empty revision: without a recorded version the
        # post-upgrade state cannot be verified (the upgrade may be partially applied
        # or its transaction may not have been committed). Do not let callers assume
        # initialization succeeded.
        if not new_rev:
            raise RuntimeError(
                "Migration completed but no schema version was recorded in alembic_version "
                f"(expected head={head_rev or '<none>'}). "
                "A partial migration may have occurred or the upgrade transaction may not "
                "have been committed, so the schema state cannot be verified. "
                "Verify the actual schema manually and retry."
            )
        if new_rev != head_rev:
            raise RuntimeError(
                f"Migration completed but schema version mismatch: "
                f"current={new_rev}, expected={head_rev}. "
                f"Partial migration may have occurred."
            )
        logger.info("[DatabaseMigrator] Database schema updated. Current revision: %s", new_rev)

    @classmethod
    @log_async_operation(threshold_ms=PerfThreshold.GLOBAL_INIT)
    async def _run_legacy_chain_upgrade(cls, engine: typing.Any, expected_target: str) -> None:
        """把合一前的旧库沿旧链推进到当前链的基线 revision。

        旧链是 D02-11 合一前的 0001…0055 原始脚本（alembic/legacy_versions），
        其跑完的结果正是当前基线 0055 的净 DDL，故走到基线后即可切回当前链升级。
        Postcondition（fail-closed）：升级后 alembic_version 必须停在 expected_target，
        否则 schema 状态无法核验，抛 RuntimeError 而不得让调用方继续升级。
        """
        sync_database_url = cls._get_sync_database_url(engine)
        logger.info(
            "[DatabaseMigrator] Pre-squash database detected; upgrading along the legacy chain to %s...",
            expected_target,
        )

        def run_upgrade() -> None:
            cfg = cls._get_legacy_alembic_config()
            cfg.attributes["database_url"] = sync_database_url
            cfg.attributes["configure_logger"] = False
            with cls._alembic_lock:
                command.upgrade(cfg, expected_target)

        try:
            await ThreadPoolManager().run_async(TaskType.IO, run_upgrade)
        except asyncio.CancelledError:
            # R2：与主链一致——取消只取消等待，IO 线程里的 upgrade 可能仍在跑，
            # 故不释放 _alembic_lock、不声称 schema 已核验，由下一次 init_db 重新对齐。
            logger.warning(
                "[DatabaseMigrator] Legacy-chain upgrade cancelled; it may still be running in the IO "
                "worker thread. Schema state stays unverified for this process."
            )
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "db",
                "[DatabaseMigrator] Legacy-chain upgrade failed (%s): %s",
                exc_info=True,
            )
            raise

        new_rev = await cls._get_current_revision(engine)
        if new_rev != expected_target:
            raise RuntimeError(
                "旧链升级结束但 alembic_version 未停在基线 revision："
                f"current={new_rev or '<none>'}，expected={expected_target}。"
                "schema 状态无法核验，已拒绝继续按当前链升级。"
            )
        logger.info("[DatabaseMigrator] Legacy-chain upgrade completed (rev=%s).", new_rev)

    @classmethod
    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def check_schema_status(cls, engine: typing.Any) -> tuple[str | None, str, bool]:
        """Check if schema needs migration.

        Returns:
            Tuple of (current_revision, head_revision, needs_migration)
        """
        head_rev = await cls._get_head_revision()
        current_rev = await cls._get_current_revision(engine)
        return current_rev, head_rev, current_rev != head_rev

    @classmethod
    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _get_current_revision(cls, engine: typing.Any) -> str | None:
        """Get current schema version from alembic_version table.

        Returns None if alembic_version table doesn't exist (fresh database).
        Raises connection-level exceptions instead of swallowing them,
        so that callers can distinguish "table not found" from "database unreachable".
        """
        try:
            async with engine.connect() as conn:

                def _sync_get_rev(c: typing.Any):
                    inspector = inspect(c)
                    if "alembic_version" not in inspector.get_table_names():
                        return None
                    result = c.execute(text("SELECT version_num FROM alembic_version"))
                    row = result.fetchone()
                    return row[0] if row else None

                return await conn.run_sync(_sync_get_rev)
        except _CONNECTION_EXCEPTIONS as exc:
            # 连接级错误必须上抛，不能吞没为"全新数据库"
            logger.error("[DBMigrator] Connection error getting revision: %s", safe_error(exc))
            raise
        except ProgrammingError as exc:
            # ProgrammingError 需要区分：仅 "relation does not exist" 类错误
            # 表示全新数据库，返回 None；其他（语法错误、权限等）必须上抛。
            msg = str(exc).lower()
            if any(kw in msg for kw in _RELATION_NOT_FOUND_KEYWORDS):
                logger.debug("[DBMigrator] ProgrammingError (likely fresh DB): %s", exc)
                return None
            logger.error("[DBMigrator] ProgrammingError (not relation-not-found): %s", safe_error(exc))
            raise
        except OperationalError as exc:
            # OperationalError 可能是权限/结构损坏等严重问题，上抛
            logger.error("[DBMigrator] OperationalError getting revision: %s", safe_error(exc))
            raise
        except Exception as exc:
            # 其他未知异常：记录 warning 并上抛，避免误判为全新数据库
            logger.warning("[DBMigrator] Unexpected error getting revision, re-raising: %s", safe_error(exc))
            raise
