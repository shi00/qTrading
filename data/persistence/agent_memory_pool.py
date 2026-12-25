"""Agent 运行库跨会话记忆的连接池适配器（C3 / W7）。

职责：把 ``services.agent_service.runtime`` 的同步 psycopg 运行引擎，适配成
``pydantic_ai_harness.memory.PostgresMemoryStore`` 需要的 asyncpg 风格池面
（``acquire()`` → ``execute/fetchval/fetchrow/fetch/transaction()``）。所有同步驱动
调用经 ``ThreadPoolManager(TaskType.IO)`` 卸载到线程池，不阻塞事件循环（R16）。

边界：
- 只从运行池**短借**连接（每次 ``acquire`` 借一条，退出即还），不新建连接、
  不占额外连接预算；
- 同一连接严格顺序使用（每个语句 await 完成后才发下一条），不做并发复用；
- 不执行任何运行时 ``SET``（会话参数由引擎 connect_args 统一注入）；
- 表名/语句为设计冻结值的静态 ``text()`` 常量，参数经绑定传入（R4）。

不在本模块：记忆语义、命名空间隔离策略（见 ``services.agent_service.memory_wiring``）。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

import sqlalchemy as sa
from psycopg import RawCursor
from pydantic_ai_harness.memory import PostgresConnection, PostgresPool
from sqlalchemy import text

from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)

__all__ = ["PsycopgRawPoolAdapter", "delete_memory_prefix"]

#: 记忆文件表（schema 限定，不依赖调用方 search_path）。
_MEMORY_TABLE = "agent_ds.agent_memory"
#: 按用户前缀删除记忆文件；``:prefix`` 由调用方绑定（LIKE 通配符已转义）。
_DELETE_PREFIX_SQL = text("DELETE FROM agent_ds.agent_memory WHERE path LIKE :prefix")

#: 同步调用卸载器签名（``func(*args)`` 的异步版本；测试可注入替身）。
SyncRunner = Callable[..., Awaitable[Any]]


async def _run_in_io_pool(func: Callable[..., Any], *args: Any) -> Any:
    """把同步驱动调用提交到 IO 线程池（项目统一入口，R16）。"""

    return await ThreadPoolManager().run_async(TaskType.IO, func, *args)


def _consume_result(future: asyncio.Future[Any]) -> None:
    """后台还池任务的收尾：取走异常避免告警，不改变调用方结果。"""

    if not future.cancelled() and future.exception() is not None:
        logger.warning(
            "[AgentMemory] connection close failed during cancellation: %s", type(future.exception()).__name__
        )


async def _close_in_pool(runner: SyncRunner, driver_connection: Any) -> None:
    """归还连接；外层被取消时让还池在后台完成（R2：不吞取消、不丢池槽）。"""

    future = asyncio.ensure_future(runner(driver_connection.close))
    try:
        await asyncio.shield(future)
    except asyncio.CancelledError:
        future.add_done_callback(_consume_result)
        raise
    except Exception as exc:  # 还池失败不得掩盖原始异常/取消
        logger.warning("[AgentMemory] connection close failed: %s", type(exc).__name__)


def _return_abandoned_borrow(runner: SyncRunner, borrow: asyncio.Future[Any]) -> None:
    """借连 Future 的收尾回调：借连期取消后才挂载，借出成功即调度还池（D08-13）。

    ``raw_connection()`` 在 IO 线程执行，事件循环侧的取消只取消等待、不终止线程
    （``ThreadPoolManager.run_async`` 语义），因此取消时可能仍会成功借出一条连接；
    若无人归还，``runtime_engine``（``pool_size=4, max_overflow=0``）的池槽会永久
    泄漏，仅数次取消即打死连接池。本回调把这类「已借出但调用方已放弃」的连接交回池。
    """

    if borrow.cancelled():
        return
    exc = borrow.exception()
    if exc is not None:
        logger.warning("[AgentMemory] connection acquisition failed after cancellation: %s", type(exc).__name__)
        return
    close_task = asyncio.ensure_future(_close_in_pool(runner, borrow.result()))
    close_task.add_done_callback(_consume_result)


async def _drive_serialized(awaitable: Awaitable[Any]) -> Any:
    """执行一次驱动调用，且**绝不在其落定前传播取消**（D08-13 定序要求，R2）。

    psycopg 的 ``BEGIN`` / ``COMMIT`` / ``ROLLBACK`` 经线程池执行，事件循环侧的取消
    只取消等待、线程仍在跑。若此时立刻传播 ``CancelledError``，调用方 ``acquire()``
    的 ``finally`` 会并发 ``close()`` 同一条 psycopg 连接（跨线程同时操作同一连接）。
    故取消先记录，等在途驱动调用结束（成功/失败/超时）后再原样传播取消。
    """

    future = asyncio.ensure_future(awaitable)
    cancelled: asyncio.CancelledError | None = None
    while True:
        try:
            result = await asyncio.shield(future)
        except asyncio.CancelledError as exc:
            if future.done():
                # 内层已落定（自身被取消或与取消同时完成）：取消优先，内层异常只记日志。
                _consume_result(future)
                raise
            cancelled = exc
            continue
        if cancelled is not None:
            raise cancelled
        return result


def _execute_raw(connection: Any, query: str, params: tuple[Any, ...], fetch: str | None) -> Any:
    """在**同一线程内**用 ``RawCursor`` 执行一条 ``$n`` 语句并取结果。

    harness 全部使用服务端占位符（``$1, $2, ...``），psycopg 默认 ``Cursor`` 走
    客户端 ``%s`` 绑定会拒绝这类语句；``RawCursor`` 原样下推、由服务端绑定。
    游标创建、执行、取行、关闭都在一次线程池调用内完成，游标不跨线程。
    """

    with connection.cursor(cursor_factory=RawCursor) as cursor:
        if params:
            cursor.execute(query, params)
        else:
            cursor.execute(query)
        if fetch == "val":
            row = cursor.fetchone()
            return None if row is None else row[0]
        if fetch == "row":
            return cursor.fetchone()
        if fetch == "all":
            return cursor.fetchall()
        return None


class _PsycopgConnectionAdapter:
    """单条 psycopg 连接的 asyncpg 风格视图（``PostgresConnection`` 协议实现）。

    所有方法把同步调用交给注入的 ``runner``；调用方须保证同一连接上的语句
    顺序执行（``PostgresMemoryStore`` 即如此），本类不额外加锁。
    """

    def __init__(self, driver_connection: Any, runner: SyncRunner) -> None:
        self._driver_connection = driver_connection
        self._runner = runner

    async def execute(self, query: str, *args: object) -> object:
        """执行语句（不取结果）。"""

        await self._runner(_execute_raw, self._driver_connection, query, tuple(args), None)
        return None

    async def fetchval(self, query: str, *args: object) -> object:
        """返回首行首列，或 ``None``。"""

        return await self._runner(_execute_raw, self._driver_connection, query, tuple(args), "val")

    async def fetchrow(self, query: str, *args: object) -> Sequence[object] | None:
        """返回首行（元组），或 ``None``。"""

        return await self._runner(_execute_raw, self._driver_connection, query, tuple(args), "row")

    async def fetch(self, query: str, *args: object) -> Sequence[Sequence[object]]:
        """返回全部行（元组序列）。"""

        return await self._runner(_execute_raw, self._driver_connection, query, tuple(args), "all")

    def transaction(self) -> _AsyncDriverTransaction:
        """返回驱动事务的异步上下文管理器。"""

        return _AsyncDriverTransaction(self._driver_connection, self._runner)


class _AsyncDriverTransaction:
    """psycopg 同步事务上下文管理器的异步包装（提交/回滚语义与驱动一致）。"""

    def __init__(self, driver_connection: Any, runner: SyncRunner) -> None:
        self._transaction = driver_connection.transaction()
        self._runner = runner

    async def __aenter__(self) -> _AsyncDriverTransaction:
        # BEGIN 在途被取消时仍需等其落定，避免随后的还池 close() 与之并发（D08-13）。
        await _drive_serialized(self._runner(self._transaction.__enter__))
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        # 异常（含 CancelledError）原样交给驱动：回滚后返回 False 让异常继续传播（R2）。
        # 取消时先等回滚线程退出再传播取消，保证 ``close()`` 严格后于 ``__exit__``（D08-13）。
        await _drive_serialized(self._runner(self._transaction.__exit__, exc_type, exc, traceback))
        return False


class PsycopgRawPoolAdapter(PostgresPool):
    """同步 psycopg 引擎 → ``PostgresPool``（asyncpg 风格）适配器。"""

    def __init__(self, engine: sa.Engine, *, runner: SyncRunner | None = None) -> None:
        self._engine = engine
        self._runner: SyncRunner = runner if runner is not None else _run_in_io_pool

    @asynccontextmanager
    async def acquire(self) -> AsyncGenerator[PostgresConnection]:
        """短借一条运行池连接；退出（含异常/取消）即还池。"""

        # 借连 Future 必须被 shield：raw_connection 在 IO 线程执行，取消只取消等待，
        # 线程仍会成功借出连接——此时由完成回调归还，避免池槽永久泄漏（D08-13）。
        borrow = asyncio.ensure_future(self._runner(self._engine.raw_connection))
        try:
            driver_connection = await asyncio.shield(borrow)
        except asyncio.CancelledError:
            borrow.add_done_callback(partial(_return_abandoned_borrow, self._runner))
            raise
        try:
            adapter = _PsycopgConnectionAdapter(driver_connection, self._runner)
            if not isinstance(adapter, PostgresConnection):  # pragma: no cover - 结构协议恒真
                raise TypeError(f"acquired {type(adapter).__name__}, which is not a PostgresConnection")
            yield adapter
        finally:
            await _close_in_pool(self._runner, driver_connection)


def delete_memory_prefix(engine: sa.Engine, user_scope: str) -> int:
    """删除某用户命名空间下的全部记忆文件（``path`` 以 ``<user_scope>/`` 开头）。

    命名空间路径由 ``PostgresMemoryStore`` 写为 ``{namespace}/{agent_name}``，故
    ``<user_scope>/`` 前缀覆盖该用户所有 agent 段的文件。返回删除行数。

    同步函数：调用方在事件循环上使用时须经 ``ThreadPoolManager`` 提交（R16）。

    Args:
        engine: Agent 运行库同步引擎（运行角色需 ``DELETE`` 权限）。
        user_scope: 用户域（非空文本）。

    Raises:
        ValueError: ``user_scope`` 非空校验失败。
    """

    if not isinstance(user_scope, str) or not user_scope:
        raise ValueError("user_scope must be non-empty text")
    escaped = user_scope.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    with engine.begin() as connection:
        result = connection.execute(_DELETE_PREFIX_SQL, {"prefix": f"{escaped}/%"})
        return int(result.rowcount or 0)
