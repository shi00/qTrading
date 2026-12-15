"""Agent 运行库迁移器单元测试：版本守卫纯函数矩阵 + 双迁移编排契约。

- 守卫矩阵（缺/旧/未来/SDK 漂移 → 拒绝）针对纯函数 ``_verify_snapshot``，无 DB 依赖。
- 编排契约（DBOS.migrate 先于 SQLAlchemyDatasource.migrate；中间失败异常传播且
  不创建引擎/不授予权限/不校验版本）通过模块级 seam 注入，无 DB 依赖。
- 真实 PG 行为（迁移产物/权限/篡改守卫）见 ``tests/integration/test_agent_runtime_migrator.py``。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from data.persistence import agent_migrator
from data.persistence.agent_migrator import (
    EXPECTED_DATASOURCE_MIGRATION_VERSION,
    EXPECTED_DBOS_MIGRATION_VERSION,
    AgentRuntimeMigrationError,
    AgentRuntimeMigrationSnapshot,
    _verify_snapshot,
    run_agent_runtime_migrations,
)

pytestmark = pytest.mark.unit


def _snapshot(
    dbos_recorded: int = EXPECTED_DBOS_MIGRATION_VERSION,
    dbos_latest: int = EXPECTED_DBOS_MIGRATION_VERSION,
    datasource_recorded: int = EXPECTED_DATASOURCE_MIGRATION_VERSION,
    datasource_latest: int = EXPECTED_DATASOURCE_MIGRATION_VERSION,
) -> AgentRuntimeMigrationSnapshot:
    return AgentRuntimeMigrationSnapshot(
        dbos_recorded=dbos_recorded,
        dbos_latest=dbos_latest,
        datasource_recorded=datasource_recorded,
        datasource_latest=datasource_latest,
    )


class TestVerifySnapshotGuardMatrix:
    """版本守卫精确相等矩阵（HANDOFF §8.1 第 6 条）。"""

    @pytest.mark.parametrize(
        ("field", "value", "expected_fragment"),
        [
            ("dbos_recorded", 0, "136"),  # 缺失表读作 0
            ("dbos_recorded", 135, "136"),  # 旧
            ("dbos_recorded", 137, "136"),  # 未来（DBOS 自身 verify 容忍，应用层须拒绝）
            ("dbos_latest", 135, "136"),  # SDK 漂移（旧版 SDK）
            ("dbos_latest", 137, "136"),  # SDK 漂移（升级未重新核）
            ("datasource_recorded", 0, "1"),
            ("datasource_recorded", 2, "1"),
            ("datasource_latest", 2, "1"),
        ],
    )
    def test_mismatch_refused(self, field: str, value: int, expected_fragment: str) -> None:
        snapshot = _snapshot(**{field: value})
        with pytest.raises(AgentRuntimeMigrationError) as exc_info:
            _verify_snapshot(snapshot)
        # 强断言：拒绝消息必须同时点名冻结合同值与实际值（R9 边界：不含 URL）
        message = str(exc_info.value)
        assert expected_fragment in message
        assert str(value) in message
        assert "postgresql" not in message.lower()

    def test_exact_match_accepted(self) -> None:
        _verify_snapshot(_snapshot())

    def test_error_message_names_expected_versions(self) -> None:
        """错误消息包含期望版本与实际值，不含连接 URL（R9 脱敏边界）。"""
        snapshot = _snapshot(dbos_recorded=135)
        with pytest.raises(AgentRuntimeMigrationError) as exc_info:
            _verify_snapshot(snapshot)
        message = str(exc_info.value)
        assert "136" in message
        assert "135" in message
        assert "postgresql" not in message.lower()


class TestDoubleMigrationOrchestration:
    """双迁移编排契约（seam 注入，无 DB）。"""

    def test_failure_propagates_without_engine_or_grants(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """第二迁移失败：异常传播，不创建引擎、不授权限、不校验版本。"""
        calls: list[str] = []

        def _failing_double_migration(url: str) -> None:
            calls.append("double_migration")
            raise AgentRuntimeMigrationError("datasource migrate failed")

        def _forbidden(name: str):
            def _record(*args: object, **kwargs: object) -> object:
                calls.append(name)
                raise AssertionError(f"{name} 不应在迁移失败后被调用")

            return _record

        monkeypatch.setattr(agent_migrator, "_run_double_migration", _failing_double_migration)
        monkeypatch.setattr(agent_migrator.sa, "create_engine", _forbidden("create_engine"))
        monkeypatch.setattr(agent_migrator, "verify_agent_runtime_versions", _forbidden("verify"))
        monkeypatch.setattr(agent_migrator, "_apply_runtime_role_grants", _forbidden("grants"))

        with pytest.raises(AgentRuntimeMigrationError, match="datasource migrate failed"):
            run_agent_runtime_migrations("postgresql+psycopg://migrator@host/db")
        assert calls == ["double_migration"]

    def test_success_path_order_and_engine_dispose(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """成功路径：迁移 → 引擎 → 版本校验 → 记忆 schema → 权限授予，且引擎必被 dispose。"""
        calls: list[str] = []
        monkeypatch.setattr(
            agent_migrator,
            "_run_double_migration",
            lambda url: calls.append("double_migration"),
        )

        class _FakeEngine:
            def __init__(self) -> None:
                self.disposed = False

            def dispose(self) -> None:
                self.disposed = True
                calls.append("dispose")

        engine_holder: list[_FakeEngine] = []

        def _fake_create_engine(url: str) -> _FakeEngine:
            calls.append("create_engine")
            engine = _FakeEngine()
            engine_holder.append(engine)
            return engine

        def _fake_verify(engine: object) -> AgentRuntimeMigrationSnapshot:
            assert engine is engine_holder[0]
            calls.append("verify")
            return _snapshot()

        monkeypatch.setattr(agent_migrator.sa, "create_engine", _fake_create_engine)
        monkeypatch.setattr(agent_migrator, "verify_agent_runtime_versions", _fake_verify)
        monkeypatch.setattr(
            agent_migrator,
            "_ensure_memory_schema",
            lambda engine: calls.append("memory_schema"),
        )
        monkeypatch.setattr(
            agent_migrator,
            "_apply_runtime_role_grants",
            lambda engine: calls.append("grants"),
        )

        snapshot = run_agent_runtime_migrations("postgresql+psycopg://migrator@host/db")
        assert snapshot == _snapshot()
        assert calls == [
            "double_migration",
            "create_engine",
            "verify",
            "memory_schema",
            "grants",
            "dispose",
        ]


class TestMemorySchemaContract:
    """跨会话记忆预建 DDL/授权（静态常量；真实执行由 CI integration 验证）。"""

    def test_memory_ddl_matches_harness_shape(self) -> None:
        statements = " ".join(str(statement) for statement in agent_migrator._MEMORY_DDL)
        assert "agent_ds.agent_memory (" in statements
        assert "write_metadata JSONB" in statements
        assert 'path COLLATE "C"' in statements
        assert "agent_ds.agent_memory_operations" in statements
        assert "agent_ds.agent_memory_metadata" in statements
        assert "MINVALUE 0 START 0" in statements

    def test_memory_grants_are_scoped_to_runtime_role(self) -> None:
        statements = " ".join(str(statement) for statement in agent_migrator._MEMORY_GRANTS)
        assert "GRANT USAGE ON SCHEMA agent_ds TO agent_runtime" in statements
        assert "ON agent_ds.agent_memory TO agent_runtime" in statements
        assert "ON SEQUENCE agent_ds.agent_memory_versions TO agent_runtime" in statements
        # R4：常量无插值（无 f-string 残留的占位符）。
        assert "{" not in statements

    def test_memory_schema_runs_all_ddl_in_one_transaction(self) -> None:
        executed: list[object] = []

        class _Conn:
            def execute(self, statement: object) -> None:
                executed.append(statement)

        class _Begin:
            def __enter__(self) -> _Conn:
                return _Conn()

            def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
                return False

        class _Engine:
            def begin(self) -> _Begin:
                return _Begin()

        agent_migrator._ensure_memory_schema(_Engine())  # type: ignore[arg-type]  # 仅验证编排，不触 DB
        assert executed == list(agent_migrator._MEMORY_DDL)


class TestPremigrateRuntimeSystemSchema:
    """E2E 预迁移：只在版本落后时执行 DBOS 官方迁移，行为幂等（不硬编码 SQL）。"""

    class _Engine:
        def __init__(self) -> None:
            self.disposed = False
            self.executed: list[str] = []

        def begin(self) -> TestPremigrateRuntimeSystemSchema._Engine:
            return self

        def __enter__(self) -> TestPremigrateRuntimeSystemSchema._Engine:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
            return False

        def execute(self, statement: object) -> None:
            self.executed.append(str(statement))

        def dispose(self) -> None:
            self.disposed = True

    def _install(self, monkeypatch: pytest.MonkeyPatch, *, up_to_date: bool) -> dict[str, list[object]]:
        import dbos._migration as dbos_migration

        calls: dict[str, list[object]] = {"ensure": [], "run": []}
        engine = self._Engine()

        def _create_engine(_url: object = None, **_kwargs: object) -> TestPremigrateRuntimeSystemSchema._Engine:
            return engine

        monkeypatch.setattr(agent_migrator.sa, "create_engine", _create_engine)
        monkeypatch.setattr(dbos_migration, "ensure_dbos_schema", lambda eng, schema: calls["ensure"].append(schema))
        monkeypatch.setattr(
            dbos_migration,
            "should_migrate",
            lambda eng, schema, use_listen_notify: not up_to_date,
        )
        monkeypatch.setattr(
            dbos_migration,
            "run_dbos_migrations",
            lambda eng, schema, use_listen_notify: calls["run"].append(schema),
        )
        calls["engine"] = [engine]
        return calls

    def test_runs_migrations_when_behind(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._install(monkeypatch, up_to_date=False)

        agent_migrator.premigrate_runtime_system_schema("postgresql+asyncpg://u:p@127.0.0.1:1/qtrading")

        assert calls["ensure"] == [agent_migrator.DBOS_SCHEMA]
        assert calls["run"] == [agent_migrator.DBOS_SCHEMA]
        assert calls["engine"][0].disposed is True

    def test_skips_migrations_when_up_to_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._install(monkeypatch, up_to_date=True)

        agent_migrator.premigrate_runtime_system_schema("postgresql+asyncpg://u:p@127.0.0.1:1/qtrading")

        # 已是最新版本时不再触发 online 迁移（CIC 会等待同库事务，故必须跳过）
        assert calls["ensure"] == [agent_migrator.DBOS_SCHEMA]
        assert calls["run"] == []
        assert calls["engine"][0].disposed is True


class TestProvisionRuntimeDatabase:
    """E2E 部署职责替身：幂等补齐运行库与运行角色（静态 DDL，不触 DB）。"""

    @staticmethod
    def _engine_factory(existing: set[str]) -> tuple[list[str], Callable[..., Any]]:
        """构造假引擎：``existing`` 中的对象已存在；返回（执行记录, create_engine 替身）。"""
        statements: list[str] = []

        class _Result:
            def __init__(self, found: bool) -> None:
                self._found = found

            def fetchone(self) -> tuple[int, ...] | None:
                return (1,) if self._found else None

        class _Conn:
            def execute(self, statement: object, params: dict[str, str] | None = None) -> _Result:
                sql = str(statement)
                statements.append(sql)
                if "pg_database" in sql:
                    return _Result(agent_migrator.RUNTIME_DATABASE in existing)
                if "pg_roles" in sql:
                    return _Result(agent_migrator.RUNTIME_ROLE in existing)
                return _Result(True)

            def __enter__(self) -> _Conn:
                return self

            def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
                return False

        class _Engine:
            def __init__(self) -> None:
                self.disposed = False

            def connect(self) -> _Conn:
                return _Conn()

            def dispose(self) -> None:
                self.disposed = True

        engines: list[_Engine] = []

        def _create_engine(url: object, **_kwargs: object) -> _Engine:
            engine = _Engine()
            engines.append(engine)
            return engine

        return statements, _create_engine

    def test_creates_missing_database_and_role(self, monkeypatch: pytest.MonkeyPatch) -> None:
        statements, factory = self._engine_factory(existing=set())
        monkeypatch.setattr(agent_migrator.sa, "create_engine", factory)

        agent_migrator.provision_runtime_database("postgresql+asyncpg://postgres:pw@127.0.0.1:55432/qtrading")

        assert 'CREATE DATABASE "qtrading_agent_runtime"' in statements
        assert "CREATE ROLE agent_runtime LOGIN" in statements

    def test_is_idempotent_when_objects_exist(self, monkeypatch: pytest.MonkeyPatch) -> None:
        statements, factory = self._engine_factory(
            existing={agent_migrator.RUNTIME_DATABASE, agent_migrator.RUNTIME_ROLE}
        )
        monkeypatch.setattr(agent_migrator.sa, "create_engine", factory)

        agent_migrator.provision_runtime_database("postgresql+asyncpg://postgres:pw@127.0.0.1:55432/qtrading")

        assert not [sql for sql in statements if sql.startswith("CREATE")]

    def test_ddl_is_static_and_autocommit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """R4：DDL 全静态字面量；CREATE DATABASE/ROLE 需要 AUTOCOMMIT 连接。"""
        captured: dict[str, object] = {}
        statements, factory = self._engine_factory(existing=set())

        def _create_engine(url: object, **kwargs: object) -> object:
            captured["url"] = str(url)
            captured.update(kwargs)
            return factory(url, **kwargs)

        monkeypatch.setattr(agent_migrator.sa, "create_engine", _create_engine)

        agent_migrator.provision_runtime_database("postgresql+asyncpg://postgres:pw@127.0.0.1:55432/qtrading")

        assert captured["isolation_level"] == "AUTOCOMMIT"
        assert "postgresql+psycopg://" in str(captured["url"])
        assert "{" not in " ".join(statements)
