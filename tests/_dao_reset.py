"""``embedded_real`` 纯 public DAO 测试的独占库轻量重置（P0-1）。

背景：``tests/integration/`` 中 36 个纯 public DAO / 业务状态文件原先每个用例都在
默认库上 ``DROP SCHEMA public CASCADE`` + 全量 ``alembic upgrade head``（约 1.2 s/用例，
是 ``ci-checks-embedded`` 16.64 分钟瓶颈的主因）。本模块把 DDL 成本从 O(N 用例)
降到 O(1)：

- session 级：``ensure_dao_database`` 在同一个真实 sidecar PG 实例上建独占库
  ``test_embedded_dao``，只迁移一次（由 ``tests/integration/conftest.py`` 的
  ``real_embedded_pg`` 启动时预热）；
- function 级：``truncate_dao_tables`` 单条
  ``TRUNCATE TABLE ... RESTART IDENTITY CASCADE``（2~5 ms，与「空表 + 序列归零」等价）。

隔离边界：DBOS 多 schema / DDL 迁移专项（``test_agent_durable_waits``、
``test_agent_dao_cleanup``、``test_migration_*`` 等）与 sidecar 生命周期用例仍在
默认库做 ``DROP SCHEMA public CASCADE``，与独占库**物理隔离**、互不击穿；因此独占库的
public schema 在整个 session 内保持静态，表名可安全缓存。
"""

from __future__ import annotations

import asyncio
import os

import asyncpg
from alembic import command
from sqlalchemy.engine import make_url

from tests._helpers import make_alembic_cfg

DAO_DB_NAME = "test_embedded_dao"


def dao_db_name() -> str:
    """独占库名：基础名 + xdist worker 后缀。

    CI 以 ``-n 1`` 串行跑 ``embedded_real``，此时即 ``test_embedded_dao``；若同一
    sidecar 实例上意外出现多个 worker，各自持有独立库，避免互相 ``DROP DATABASE
    ... WITH (FORCE)`` 踢断对方连接。
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER", "").strip()
    return f"{DAO_DB_NAME}_{worker}" if worker else DAO_DB_NAME


# 只取普通表与分区表（relkind r/p）；alembic_version 属迁移元数据，不参与重置。
_LIST_PUBLIC_TABLES = """
SELECT c.relname
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p')
  AND c.relname <> 'alembic_version'
ORDER BY c.relname
"""

_FETCH_TIMEOUT_SECONDS = 10.0

# 独占库 schema 在 session 内静态（无任何用例对其做 DDL），按连接 URL 缓存反射结果。
_TABLE_CACHE: dict[str, tuple[str, ...]] = {}

# 默认库 URL → 独占库 URL（首次 ``ensure_dao_database`` 建立并迁移后写入）。
_DAO_URL_BY_DEFAULT: dict[str, str] = {}


async def ensure_dao_database(default_url: str) -> str:
    """确保独占库存在并已迁移到 head，返回其 URL（幂等，全 session 只做一次真实 DDL）。

    ``default_url`` 为 ``real_embedded_pg`` 提供的默认库 URL（同一 sidecar 实例）。
    首次调用：在同一实例上 ``DROP DATABASE IF EXISTS ... WITH (FORCE)`` +
    ``CREATE DATABASE`` + 一次 ``alembic upgrade head``；后续调用直接返回缓存 URL。
    """
    cached = _DAO_URL_BY_DEFAULT.get(default_url)
    if cached is not None:
        return cached

    # 延迟导入：把 DDL 常量与 asyncpg DDL 执行器留在真正建库时才引入，避免本模块
    # 在 36 个测试模块的 import 链上无条件加载 tests.integration._db_config。
    from tests.integration._db_config import DDL_CREATE_DB, DDL_DROP_DB, execute_quoted_ddl

    db_name = dao_db_name()
    base_url = make_url(default_url)
    # CREATE/DROP DATABASE 不能在被操作库的连接上执行，改连实例自带的 postgres 库。
    admin_dsn = base_url.set(drivername="postgresql", database="postgres").render_as_string(hide_password=False)
    conn = await asyncpg.connect(admin_dsn, timeout=_FETCH_TIMEOUT_SECONDS)
    try:
        # clean slate：FORCE 断开上次 run 的残留连接（本地重复 run / 异常退出场景）。
        await execute_quoted_ddl(conn, DDL_DROP_DB, db_name)
        await execute_quoted_ddl(conn, DDL_CREATE_DB, db_name)
    finally:
        await conn.close()

    dao_url = base_url.set(database=db_name).render_as_string(hide_password=False)
    await asyncio.to_thread(command.upgrade, make_alembic_cfg(dao_url), "head")

    if not await public_table_names(dao_url):
        raise RuntimeError(
            f"独占库 {db_name} 迁移后 public schema 无业务表；TRUNCATE 重置将退化为无操作并造成跨用例数据残留，已 fail-fast"
        )
    _DAO_URL_BY_DEFAULT[default_url] = dao_url
    return dao_url


def dao_embedded_url(default_url: str) -> str:
    """返回独占库 URL，供测试内 ``create_test_engine`` / 直连读表等既有写法复用。

    刻意做成纯函数而非 fixture：只需要一次查表，不引入额外的 session 级 async
    fixture 依赖层（本仓 pytest-asyncio 配置下 session fixture 生命周期较敏感）。
    值由 ``real_embedded_pg`` 启动时的 ``ensure_dao_database`` 预热。
    """
    cached = _DAO_URL_BY_DEFAULT.get(default_url)
    if cached is None:
        raise RuntimeError(f"独占库尚未初始化（default_url={default_url!r}）；应由 real_embedded_pg 预热")
    return cached


def to_asyncpg_dsn(sqlalchemy_url: str) -> str:
    """把 ``postgresql+asyncpg://`` 转换为 asyncpg 可直接使用的 DSN。"""
    return make_url(sqlalchemy_url).set(drivername="postgresql").render_as_string(hide_password=False)


def _quote_identifier(name: str) -> str:
    """按 PostgreSQL 标识符规则加双引号（表名来自 pg_class 反射，非外部输入）。"""
    return '"' + name.replace('"', '""') + '"'


async def public_table_names(url: str) -> tuple[str, ...]:
    """反射独占库 public schema 下的业务表名（排除 ``alembic_version``），结果按 URL 缓存。"""
    cached = _TABLE_CACHE.get(url)
    if cached is not None:
        return cached
    conn = await asyncpg.connect(to_asyncpg_dsn(url), timeout=_FETCH_TIMEOUT_SECONDS)
    try:
        rows = await conn.fetch(_LIST_PUBLIC_TABLES)
    finally:
        await conn.close()
    names = tuple(row["relname"] for row in rows)
    _TABLE_CACHE[url] = names
    return names


async def truncate_dao_tables(url: str) -> None:
    """单条 ``TRUNCATE ... RESTART IDENTITY CASCADE`` 清空独占库业务表（function 级重置）。

    与 ``DROP SCHEMA public CASCADE`` + ``alembic upgrade head`` 的可观测结果等价：
    所有业务表 0 行且自增序列归零；表结构（含索引/约束/触发器）保持不变。

    反射结果为空即 fail-fast（不允许静默空操作）：唯一可能原因是调用方传了未迁移的
    默认库 URL 而非独占库 URL，静默放行会让用例读到上一个用例残留数据、或在不存在的
    表上失败（CI 曾因某文件沿用默认库 URL 由此暴露）。
    """
    names = await public_table_names(url)
    if not names:
        # R9：URL 含口令，异常消息只输出脱敏形态。
        safe_url = make_url(url).render_as_string(hide_password=True)
        raise RuntimeError(
            f"TRUNCATE 目标库无 public 业务表（url={safe_url}）；"
            "请确认传入的是 dao_embedded_url(real_embedded_pg.url) 独占库 URL"
        )
    quoted_targets = ", ".join(_quote_identifier(name) for name in names)
    statement = "TRUNCATE TABLE " + quoted_targets + " RESTART IDENTITY CASCADE"
    conn = await asyncpg.connect(to_asyncpg_dsn(url), timeout=_FETCH_TIMEOUT_SECONDS)
    try:
        await conn.execute(statement)
    finally:
        await conn.close()
