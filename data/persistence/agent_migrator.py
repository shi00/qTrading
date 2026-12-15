"""Agent 运行库独立迁移器（设计 §10.6 / HANDOFF §8.1）。

职责边界（C-05）：
- 编排双迁移：先 ``DBOS.migrate``（系统 schema ``dbos``，不传 ``application_role``
  ——其 ALL PRIVILEGES 授权过宽，HANDOFF §8.1 第 3 条），后
  ``SQLAlchemyDatasource.migrate``（事务 schema ``agent_ds`` + 运行角色最小授权）；
- 预建跨会话记忆表/索引/序列（``agent_ds.agent_memory*``，C3），使 harness
  ``PostgresMemoryStore`` 运行期只做 ``to_regclass`` 短路、零 DDL；
- 对运行角色补系统库与记忆表最小权限并撤销 ``dbos.dbos_migrations`` 写权限（第 3 条）；
- 启动前版本守卫（第 6 条）：``dbos.dbos_migrations`` 与
  ``agent_ds.dbos_datasource_migrations`` **精确相等**冻结合同值，缺/旧/未来均拒绝；
  DBOS 自带校验容忍未来版本，应用层必须补此精确校验。

明确不做（部署流程职责，HANDOFF §8.1 第 1/5 条）：
- migrator / agent_runtime 角色的创建与成员资格授予；
- 运行库 PUBLIC 权限与 public schema CREATE 撤销、业务库 PUBLIC CONNECT 收紧。
本模块假设迁移连接已以 migrator 角色建立且其具备两 schema 对象所有权。

SQL 合规（R4）：全部经静态 ``sa.text()`` 常量承载——schema / 角色名 / 库名均为设计
冻结值（无用户输入、零内插、零拼接）；唯一参数化项为角色存在性查询的 ``:role``。
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlalchemy as sa
from dbos import DBOS, SQLAlchemyDatasource
from dbos._datasource_migration import get_datasource_migration_versions
from dbos._migration import get_migration_versions
from sqlalchemy import text

#: 冻结合同（HANDOFF §8.1 第 6 条）：dbos==3.7.0 固定路线下系统迁移版本数。
EXPECTED_DBOS_MIGRATION_VERSION = 136
#: 冻结合同（HANDOFF §8.1 第 6 条）：Datasource 迁移版本数（datasource_outputs 一条）。
EXPECTED_DATASOURCE_MIGRATION_VERSION = 1

DBOS_SCHEMA = "dbos"
AGENT_DS_SCHEMA = "agent_ds"
RUNTIME_ROLE = "agent_runtime"
RUNTIME_DATABASE = "qtrading_agent_runtime"

#: E2E 专用开关：显式要求就地补齐运行库与运行角色（仅 E2E 启动器注入，生产不设置）。
E2E_PROVISION_ENV = "QTRADING_E2E_AGENT_RUNTIME_PROVISION"

# 运行角色最小权限（HANDOFF §8.1 第 3 条）：CONNECT + dbos USAGE + 系统表 CRUD + 序列
# + schema 内函数 EXECUTE（迁移 132 以 CREATE OR REPLACE 定义 dbos.enqueue_workflow；
# 显式授予运行角色，不依赖 PostgreSQL 对 PUBLIC 的默认 EXECUTE），随后撤销
# dbos_migrations 写权。全部为全静态 SQL 字面量（R4：schema/角色/库名为设计冻结值
# 直接内联，零内插零拼接，text() 常量承载）。
_RUNTIME_ROLE_GRANTS: tuple[sa.TextClause, ...] = (
    text("GRANT CONNECT ON DATABASE qtrading_agent_runtime TO agent_runtime"),
    text("GRANT USAGE ON SCHEMA dbos TO agent_runtime"),
    text("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA dbos TO agent_runtime"),
    text("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA dbos TO agent_runtime"),
    text("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA dbos TO agent_runtime"),
)
_RUNTIME_MIGRATIONS_WRITE_REVOKE = text(
    "REVOKE INSERT, UPDATE, DELETE ON TABLE dbos.dbos_migrations FROM agent_runtime"
)

# 跨会话记忆（C3）预建 schema：与 harness ``PostgresMemoryStore._ensure_schema`` 的
# 目标形态逐列一致，使其 ``to_regclass`` 短路命中、运行角色无需 schema CREATE 权限。
# 全部为静态 SQL 字面量（R4：表/列名设计冻结、零内插零拼接，text() 常量承载）。
_MEMORY_DDL: tuple[sa.TextClause, ...] = (
    text(
        "CREATE TABLE IF NOT EXISTS agent_ds.agent_memory ("
        "path TEXT PRIMARY KEY, content TEXT NOT NULL, "
        "version BIGINT NOT NULL DEFAULT 1, last_operation_id TEXT, write_metadata JSONB)"
    ),
    text('CREATE INDEX IF NOT EXISTS agent_memory_path_idx ON agent_ds.agent_memory (path COLLATE "C")'),
    text(
        "CREATE TABLE IF NOT EXISTS agent_ds.agent_memory_operations ("
        "id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, version TEXT, "
        "existed BOOLEAN NOT NULL, completed BOOLEAN NOT NULL)"
    ),
    text("CREATE SEQUENCE IF NOT EXISTS agent_ds.agent_memory_versions MINVALUE 0 START 0"),
    text(
        "CREATE TABLE IF NOT EXISTS agent_ds.agent_memory_metadata ("
        "id BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id), versions_initialized BOOLEAN NOT NULL)"
    ),
)
#: 运行角色对记忆 schema/表/序列的最小权限（幂等；角色存在性由调用方先核）。
_MEMORY_GRANTS: tuple[sa.TextClause, ...] = (
    text("GRANT USAGE ON SCHEMA agent_ds TO agent_runtime"),
    text("GRANT SELECT, INSERT, UPDATE, DELETE ON agent_ds.agent_memory TO agent_runtime"),
    text("GRANT SELECT, INSERT, UPDATE, DELETE ON agent_ds.agent_memory_operations TO agent_runtime"),
    text("GRANT SELECT, INSERT, UPDATE, DELETE ON agent_ds.agent_memory_metadata TO agent_runtime"),
    text("GRANT USAGE, SELECT ON SEQUENCE agent_ds.agent_memory_versions TO agent_runtime"),
)


class AgentRuntimeMigrationError(RuntimeError):
    """Agent 运行库迁移/版本守卫失败（数据层域错误，对齐 EngineDisposedError 惯例）。"""


@dataclass(frozen=True)
class AgentRuntimeMigrationSnapshot:
    """双迁移后的版本快照（recorded = 库内已应用；latest = 已安装 SDK 的最新版本数）。"""

    dbos_recorded: int
    dbos_latest: int
    datasource_recorded: int
    datasource_latest: int


def run_agent_runtime_migrations(migration_url: str) -> AgentRuntimeMigrationSnapshot:
    """执行双迁移、授予运行角色最小权限并校验版本精确相等。

    双迁移中间失败时异常原样传播（迁移各自在 DBOS 事务内，已提交部分保持原状态），
    不创建引擎、不授予运行角色权限、不返回快照——调用方不得在此异常后 launch（§10.6）。

    Args:
        migration_url: 同步 psycopg 迁移连接 URL（``postgresql+psycopg://``，含明文
            密码，仅内存传递，不入日志/manifest）。以 migrator 角色建立。

    Returns:
        校验通过的版本快照（recorded == latest == 冻结合同值）。
    """
    _run_double_migration(migration_url)
    engine = sa.create_engine(migration_url)
    try:
        snapshot = verify_agent_runtime_versions(engine)
        _ensure_memory_schema(engine)
        _apply_runtime_role_grants(engine)
        return snapshot
    finally:
        engine.dispose()


def provision_runtime_database(admin_url: str) -> None:
    """在已运行的 PG 实例上补齐运行库与运行角色（幂等；E2E 环境的部署职责替身）。

    **不是**生产/外置部署路径：库与角色创建属部署流程职责（HANDOFF §8.1 第 1/5 条），
    生产恒不调用；仅 E2E 启动路径在显式开关下调用，使运行时的就绪检查面对真实可用
    的资源（而不是跳过或伪造 ready）。

    Args:
        admin_url: 同一实例上可连的管理连接（本机 embedded sidecar URL，superuser 角色）。
    """
    admin = sa.make_url(admin_url).set(drivername="postgresql+psycopg")
    # CREATE DATABASE / CREATE ROLE 不能在事务内执行（PostgreSQL DDL 限制）。
    engine = sa.create_engine(admin, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            database_exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": RUNTIME_DATABASE},
            ).fetchone()
            if database_exists is None:
                # R4：DDL 不支持参数化；库名为设计冻结值（= RUNTIME_DATABASE），全静态字面量。
                conn.execute(text('CREATE DATABASE "qtrading_agent_runtime"'))
            role_exists = conn.execute(
                text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :role"),
                {"role": RUNTIME_ROLE},
            ).fetchone()
            if role_exists is None:
                # R4：角色名为设计冻结值（= RUNTIME_ROLE），全静态字面量。
                conn.execute(text("CREATE ROLE agent_runtime LOGIN"))
    finally:
        engine.dispose()


def premigrate_runtime_system_schema(runtime_url: str) -> None:
    """E2E 专用：在无并发会话的窗口内把 DBOS 系统库迁到最新版本（真实迁移）。

    为什么需要：DBOS 迁移 ``22``–``32`` 属 ``_ONLINE_MIGRATIONS``（
    ``CREATE INDEX CONCURRENTLY``）。CIC 的第二阶段必须等待**同库内所有事务**结束，
    一旦库内存在 ``idle in transaction`` 会话（LISTEN/长事务连接），CIC 会无限等待，
    表现为 app 启动在 ``Applying DBOS system database schema migration 23`` 后挂死。
    在 ``provision`` 之后、app 进程尚未打开任何连接时先完成迁移，app 内的
    ``should_migrate`` 直接返回 False，不再触发 CIC。

    这不是「跳过迁移」，而是把同一套 DBOS 迁移提前到无并发窗口执行；迁移 SQL 与
    版本判定全部复用 ``dbos._migration`` 官方实现，不硬编码 SQL、不与版本漂移脱钩。

    Args:
        runtime_url: 同一实例上的连接串；库名会被替换为运行库（= ``RUNTIME_DATABASE``）。
    """
    from dbos._migration import ensure_dbos_schema, run_dbos_migrations, should_migrate

    engine = sa.create_engine(sa.make_url(runtime_url).set(drivername="postgresql+psycopg", database=RUNTIME_DATABASE))
    try:
        with engine.begin() as conn:
            # R4：schema 名为设计冻结值（= DBOS_SCHEMA），全静态字面量。
            conn.execute(text('CREATE SCHEMA IF NOT EXISTS "dbos"'))
        ensure_dbos_schema(engine, DBOS_SCHEMA)
        if should_migrate(engine, DBOS_SCHEMA, use_listen_notify=True):
            run_dbos_migrations(engine, DBOS_SCHEMA, use_listen_notify=True)
    finally:
        engine.dispose()


def _ensure_memory_schema(engine: sa.Engine) -> None:
    """预建跨会话记忆表/索引/序列（单事务，``IF NOT EXISTS`` 幂等）。

    以 migrator 角色执行，早于运行角色授权；与 harness 的 ``_ensure_schema``
    目标形态一致，运行期只做 ``to_regclass`` 短路检查、零 DDL。
    """

    with engine.begin() as conn:
        for statement in _MEMORY_DDL:
            conn.execute(statement)


def verify_agent_runtime_versions(engine: sa.Engine) -> AgentRuntimeMigrationSnapshot:
    """启动前版本守卫：recorded 与 latest 均须与冻结合同精确相等。

    缺失（表不存在读作 0）/旧/未来版本、或已安装 SDK 的迁移版本数与冻结合同不符
    （依赖漂移，升级须重新核，HANDOFF §8.1 第 6 条「升级重新核」）均抛出
    :class:`AgentRuntimeMigrationError`。
    """
    dbos_recorded, dbos_latest = get_migration_versions(engine, DBOS_SCHEMA, use_listen_notify=True)
    with engine.connect() as conn:
        ds_recorded, ds_latest = get_datasource_migration_versions(conn, AGENT_DS_SCHEMA)
    snapshot = AgentRuntimeMigrationSnapshot(
        dbos_recorded=dbos_recorded,
        dbos_latest=dbos_latest,
        datasource_recorded=ds_recorded,
        datasource_latest=ds_latest,
    )
    _verify_snapshot(snapshot)
    return snapshot


def _verify_snapshot(snapshot: AgentRuntimeMigrationSnapshot) -> None:
    """版本守卫纯函数：四元组逐一精确相等（消息不含 URL，R9 脱敏边界）。"""
    if snapshot.dbos_latest != EXPECTED_DBOS_MIGRATION_VERSION:
        raise AgentRuntimeMigrationError(
            f"已安装 dbos 的系统迁移版本数 {snapshot.dbos_latest} 与冻结合同 "
            f"{EXPECTED_DBOS_MIGRATION_VERSION} 不一致（依赖漂移），拒绝启动；"
            "升级 dbos 须重新核迁移版本守卫（HANDOFF §8.1 第 6 条）"
        )
    if snapshot.dbos_recorded != EXPECTED_DBOS_MIGRATION_VERSION:
        raise AgentRuntimeMigrationError(
            f"运行库系统迁移版本 {snapshot.dbos_recorded} 与冻结合同 "
            f"{EXPECTED_DBOS_MIGRATION_VERSION} 不一致（缺失/旧/未来版本均拒绝），拒绝启动"
        )
    if snapshot.datasource_latest != EXPECTED_DATASOURCE_MIGRATION_VERSION:
        raise AgentRuntimeMigrationError(
            f"已安装 dbos 的 Datasource 迁移版本数 {snapshot.datasource_latest} 与冻结合同 "
            f"{EXPECTED_DATASOURCE_MIGRATION_VERSION} 不一致（依赖漂移），拒绝启动"
        )
    if snapshot.datasource_recorded != EXPECTED_DATASOURCE_MIGRATION_VERSION:
        raise AgentRuntimeMigrationError(
            f"运行库 Datasource 迁移版本 {snapshot.datasource_recorded} 与冻结合同 "
            f"{EXPECTED_DATASOURCE_MIGRATION_VERSION} 不一致（缺失/旧/未来版本均拒绝），拒绝启动"
        )


def _run_double_migration(migration_url: str) -> None:
    """按 HANDOFF §8.1 第 2 条顺序执行双迁移（DBOS 系统在前，Datasource 在后）。"""
    DBOS.migrate(migration_url, schema=DBOS_SCHEMA, sharding=False)
    SQLAlchemyDatasource.migrate(migration_url, schema=AGENT_DS_SCHEMA, application_role=RUNTIME_ROLE)


def _apply_runtime_role_grants(engine: sa.Engine) -> None:
    """授予运行角色最小权限并撤销 dbos_migrations 写权（HANDOFF §8.1 第 3 条）。"""
    with engine.begin() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :role"),
            {"role": RUNTIME_ROLE},
        ).fetchone()
        if exists is None:
            raise AgentRuntimeMigrationError(
                f"运行角色 {RUNTIME_ROLE} 不存在（角色创建属部署流程职责，HANDOFF §8.1 第 1/5 条），拒绝授权"
            )
        for statement in _RUNTIME_ROLE_GRANTS:
            conn.execute(statement)
        for statement in _MEMORY_GRANTS:
            conn.execute(statement)
        conn.execute(_RUNTIME_MIGRATIONS_WRITE_REVOKE)
