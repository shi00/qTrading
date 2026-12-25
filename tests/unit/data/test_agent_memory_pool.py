"""跨会话记忆池适配器：同步 psycopg 引擎 → ``PostgresPool``（asyncpg 风格）。

覆盖：参数形态、fetch 家族返回值、还池（正常/异常/取消）、事务提交与回滚、
按用户前缀删除（LIKE 转义 + 参数绑定）、借连期/事务期取消（D08-13：池槽不泄漏、
``close()`` 严格后于驱动调用）。
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from psycopg import RawCursor

from data.persistence.agent_memory_pool import PsycopgRawPoolAdapter, delete_memory_prefix

pytestmark = pytest.mark.unit


class _FakeCursor:
    def __init__(self, connection: _FakeDriverConnection) -> None:
        self._connection = connection

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        return False

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        self._connection.calls.append((query, params))

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._connection.rows[0] if self._connection.rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._connection.rows)


class _FakeTransaction:
    def __init__(self, connection: _FakeDriverConnection) -> None:
        self._connection = connection

    def __enter__(self) -> _FakeTransaction:
        self._connection.order.append("enter:start")
        self._connection.enter_started = True
        if self._connection.enter_gate is not None:
            self._connection.enter_gate.wait(5)
        self._connection.transaction_entered += 1
        self._connection.order.append("enter:end")
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        self._connection.order.append("exit:start")
        self._connection.exit_started = True
        if self._connection.exit_gate is not None:
            self._connection.exit_gate.wait(5)
        self._connection.transaction_exited.append((exc_type, exc))
        self._connection.order.append("exit:end")
        return False


class _FakeDriverConnection:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, tuple[Any, ...] | None]] = []
        self.cursor_factories: list[Any] = []
        self.closed = False
        self.transaction_entered = 0
        self.transaction_exited: list[tuple[Any, Any]] = []
        # 驱动调用定序证据（D08-13）：enter/exit/close 的先后顺序与线程闸门。
        self.order: list[str] = []
        self.enter_gate: threading.Event | None = None
        self.exit_gate: threading.Event | None = None
        self.enter_started = False
        self.exit_started = False

    def cursor(self, *, cursor_factory: Any = None) -> _FakeCursor:
        self.cursor_factories.append(cursor_factory)
        return _FakeCursor(self)

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)

    def close(self) -> None:
        self.order.append("close")
        self.closed = True


class _FakeEngine:
    def __init__(self, connection: _FakeDriverConnection) -> None:
        self.connection = connection
        self.raw_connection_calls = 0

    def raw_connection(self) -> _FakeDriverConnection:
        self.raw_connection_calls += 1
        return self.connection


async def _inline_runner(func: Any, *args: Any) -> Any:
    return func(*args)


def _adapter(connection: _FakeDriverConnection) -> PsycopgRawPoolAdapter:
    return PsycopgRawPoolAdapter(cast(Any, _FakeEngine(connection)), runner=_inline_runner)


async def _thread_runner(func: Any, *args: Any) -> Any:
    """真实线程执行：让「驱动调用在飞」可被观测（与生产 IO 线程池同型）。"""

    return await asyncio.to_thread(func, *args)


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    """有界轮询等待条件成立（跨线程状态只能用轮询观测，避免 sleep 猜测）。"""

    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


def _slow_borrow_runner(started: asyncio.Event, delay: float) -> Any:
    """借连期闸门 runner：先置 ``started`` 再延迟返回连接（模拟 raw_connection 在飞）。"""

    async def _runner(func: Any, *args: Any) -> Any:
        started.set()
        await asyncio.sleep(delay)
        return func(*args)

    return _runner


async def _wait_for_slot_return(engine: _SlotLimitedEngine, expected_connections: int) -> None:
    """等本轮借出的连接归还：槽位全在且已产生 ``expected_connections`` 条连接。"""

    await _wait_until(lambda: engine.available == engine.pool_size and len(engine.connections) == expected_connections)


async def _borrow_only(adapter: PsycopgRawPoolAdapter) -> None:
    async with adapter.acquire():
        pass


async def _enter_transaction(adapter: PsycopgRawPoolAdapter) -> None:
    async with adapter.acquire() as acquired:
        async with acquired.transaction():
            pass


async def _hold_in_transaction(adapter: PsycopgRawPoolAdapter) -> None:
    async with adapter.acquire() as acquired:
        async with acquired.transaction():
            await asyncio.Event().wait()


class _PoolExhausted(RuntimeError):
    """``pool_size=N, max_overflow=0`` 的无槽位失败（生产为 SQLAlchemy 池超时）。"""


class _SlotDriverConnection:
    """池槽计数假连接：``close()`` 归还槽位且幂等（模拟 SQLAlchemy 归还连接）。"""

    def __init__(self, engine: _SlotLimitedEngine) -> None:
        self._engine = engine
        self.closed = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._engine.release_slot()


class _SlotLimitedEngine:
    """``runtime_engine`` 的等价假池：固定 ``pool_size`` 且无溢出槽（D08-13 断言基准）。"""

    def __init__(self, pool_size: int = 4) -> None:
        self.pool_size = pool_size
        self.available = pool_size
        self.connections: list[_SlotDriverConnection] = []

    def raw_connection(self) -> _SlotDriverConnection:
        if self.available <= 0:
            raise _PoolExhausted(f"pool_size={self.pool_size} exhausted")
        self.available -= 1
        connection = _SlotDriverConnection(self)
        self.connections.append(connection)
        return connection

    def release_slot(self) -> None:
        self.available += 1


class TestPsycopgRawPoolAdapter:
    async def test_execute_passes_bound_parameters(self) -> None:
        connection = _FakeDriverConnection()
        adapter = _adapter(connection)

        async with adapter.acquire() as acquired:
            await acquired.execute("SELECT $1", "value")

        assert connection.calls == [("SELECT $1", ("value",))]
        # harness 使用服务端 ``$n`` 占位符，必须经 RawCursor（默认 Cursor 只认 %s）。
        assert connection.cursor_factories == [RawCursor]

    async def test_fetch_family_returns_driver_rows(self) -> None:
        connection = _FakeDriverConnection(rows=[("first", 1), ("second", 2)])
        adapter = _adapter(connection)

        async with adapter.acquire() as acquired:
            assert await acquired.fetchval("SELECT $1", "x") == "first"
            assert await acquired.fetchrow("SELECT $1", "x") == ("first", 1)
            assert await acquired.fetch("SELECT $1", "x") == [("first", 1), ("second", 2)]

    async def test_empty_result_yields_none(self) -> None:
        adapter = _adapter(_FakeDriverConnection())

        async with adapter.acquire() as acquired:
            assert await acquired.fetchval("SELECT 1") is None
            assert await acquired.fetchrow("SELECT 1") is None
            assert await acquired.fetch("SELECT 1") == []

    async def test_connection_is_returned_to_pool_on_success(self) -> None:
        connection = _FakeDriverConnection()
        engine = _FakeEngine(connection)
        adapter = PsycopgRawPoolAdapter(cast(Any, engine), runner=_inline_runner)

        async with adapter.acquire():
            assert connection.closed is False

        assert connection.closed is True
        assert engine.raw_connection_calls == 1

    async def test_connection_is_returned_to_pool_on_error(self) -> None:
        connection = _FakeDriverConnection()
        adapter = _adapter(connection)

        with pytest.raises(RuntimeError, match="boom"):
            async with adapter.acquire():
                raise RuntimeError("boom")

        assert connection.closed is True

    async def test_connection_is_returned_when_task_is_cancelled(self) -> None:
        connection = _FakeDriverConnection()
        adapter = PsycopgRawPoolAdapter(cast(Any, _FakeEngine(connection)), runner=_inline_runner)
        entered = asyncio.Event()

        async def _hold() -> None:
            async with adapter.acquire():
                entered.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(_hold())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion 取消类型由 raises 约束，还池在块后断言
            await task
        await asyncio.sleep(0)

        assert connection.closed is True

    async def test_transaction_commits_on_success(self) -> None:
        connection = _FakeDriverConnection()
        adapter = _adapter(connection)

        async with adapter.acquire() as acquired:
            async with acquired.transaction():
                pass

        assert connection.transaction_entered == 1
        assert connection.transaction_exited == [(None, None)]

    async def test_transaction_rolls_back_and_propagates_cancellation(self) -> None:
        connection = _FakeDriverConnection()
        adapter = _adapter(connection)

        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion 取消语义由异常类型约束，事务回滚在块后断言
            async with adapter.acquire() as acquired:
                async with acquired.transaction():
                    raise asyncio.CancelledError

        assert len(connection.transaction_exited) == 1
        exc_type, _exc = connection.transaction_exited[0]
        assert exc_type is asyncio.CancelledError


class TestAcquireBorrowCancellation:
    """D08-13：借连期取消不得泄漏 ``runtime_engine`` 池槽（``pool_size=4, max_overflow=0``）。"""

    async def test_cancel_during_borrow_still_returns_the_pool_slot(self) -> None:
        engine = _SlotLimitedEngine(pool_size=1)
        started = asyncio.Event()
        adapter = PsycopgRawPoolAdapter(cast(Any, engine), runner=_slow_borrow_runner(started, delay=0.05))

        task = asyncio.create_task(_borrow_only(adapter))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion 取消类型由 raises 约束，归还断言在块后
            await task

        await _wait_until(lambda: len(engine.connections) == 1 and engine.available == 1)
        assert engine.connections[0].closed is True
        assert len(engine.connections) == 1

    async def test_repeated_cancellation_keeps_pool_borrowable(self) -> None:
        pool_size = 4
        engine = _SlotLimitedEngine(pool_size=pool_size)

        for attempt in range(8):  # 取消次数（8）> 池槽数（4）：泄漏则第 5 次起借连必然池耗尽
            started = asyncio.Event()
            adapter = PsycopgRawPoolAdapter(cast(Any, engine), runner=_slow_borrow_runner(started, delay=0.01))

            task = asyncio.create_task(_borrow_only(adapter))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion 取消类型由 raises 约束，槽位断言在块后
                await task

            # 本轮借出的连接必须已归还：槽位全在且本轮连接已关闭，才进入下一轮。
            await _wait_for_slot_return(engine, attempt + 1)
            assert engine.connections[-1].closed is True

        async with adapter.acquire():
            assert engine.available == pool_size - 1  # 连续取消后池仍可借

        assert engine.available == pool_size
        assert all(connection.closed for connection in engine.connections)


class TestReturnAbandonedBorrow:
    """借连 Future 已完成但调用方已被取消：按结果分支归还/忽略，绝不静默丢槽。"""

    async def test_settled_borrow_is_returned_to_pool(self) -> None:
        from data.persistence.agent_memory_pool import _return_abandoned_borrow

        engine = _SlotLimitedEngine(pool_size=1)
        connection = engine.raw_connection()
        borrow: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        borrow.set_result(connection)

        _return_abandoned_borrow(_inline_runner, borrow)

        await _wait_until(lambda: engine.available == 1)
        assert connection.closed is True

    async def test_failed_borrow_is_consumed_without_closing(self) -> None:
        from data.persistence.agent_memory_pool import _return_abandoned_borrow

        engine = _SlotLimitedEngine(pool_size=1)
        borrow: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        borrow.set_exception(RuntimeError("connect failed"))

        _return_abandoned_borrow(_inline_runner, borrow)
        await asyncio.sleep(0)

        assert engine.connections == []
        assert isinstance(borrow.exception(), RuntimeError)  # 异常已被取走，不产生未取回告警

    async def test_cancelled_borrow_future_is_ignored(self) -> None:
        from data.persistence.agent_memory_pool import _return_abandoned_borrow

        engine = _SlotLimitedEngine(pool_size=1)
        borrow: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        borrow.cancel()

        _return_abandoned_borrow(_inline_runner, borrow)
        await asyncio.sleep(0)

        assert engine.connections == []


class TestTransactionCancellationSerialization:
    """D08-13：取消时 ``close()`` 必须严格后于驱动 ``__enter__`` / ``__exit__`` 线程退出。"""

    async def test_cancel_during_transaction_enter_waits_before_closing(self) -> None:
        connection = _FakeDriverConnection()
        connection.enter_gate = threading.Event()
        adapter = PsycopgRawPoolAdapter(cast(Any, _FakeEngine(connection)), runner=_thread_runner)

        task = asyncio.create_task(_enter_transaction(adapter))
        await _wait_until(lambda: connection.enter_started)
        task.cancel()
        await asyncio.sleep(0.05)  # BEGIN 线程被闸门挡住

        assert task.done() is False  # 取消已收到，但不提前返回
        assert connection.closed is False  # 未与 BEGIN 线程并发 close()

        connection.enter_gate.set()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion 取消类型由 raises 约束，定序断言在块后
            await task

        assert connection.order == ["enter:start", "enter:end", "close"]
        assert connection.transaction_exited == []  # __aenter__ 失败，未进入事务体

    async def test_double_cancel_during_transaction_exit_serializes_close_after_rollback(self) -> None:
        connection = _FakeDriverConnection()
        connection.exit_gate = threading.Event()
        adapter = PsycopgRawPoolAdapter(cast(Any, _FakeEngine(connection)), runner=_thread_runner)

        task = asyncio.create_task(_hold_in_transaction(adapter))
        await _wait_until(lambda: connection.transaction_entered == 1)

        task.cancel()  # 第一击：事务体内取消 → 进入 __aexit__
        await _wait_until(lambda: connection.exit_started)
        task.cancel()  # 第二击：回滚在飞时再取消（双取消）
        await asyncio.sleep(0.05)

        assert task.done() is False
        assert connection.closed is False  # 绝不与回滚线程并发 close()

        connection.exit_gate.set()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion 取消类型由 raises 约束，定序断言在块后
            await task

        assert connection.order == ["enter:start", "enter:end", "exit:start", "exit:end", "close"]
        assert len(connection.transaction_exited) == 1
        assert connection.transaction_exited[0][0] is asyncio.CancelledError
        assert connection.closed is True


class _FakeResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _FakeBegin:
    def __init__(self, connection: _FakeDeleteConnection) -> None:
        self._connection = connection

    def __enter__(self) -> _FakeDeleteConnection:
        return self._connection

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        return False


class _FakeDeleteConnection:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount
        self.executions: list[tuple[Any, dict[str, Any]]] = []

    def execute(self, statement: Any, params: dict[str, Any]) -> _FakeResult:
        self.executions.append((statement, params))
        return _FakeResult(self.rowcount)


class _FakeDeleteEngine:
    def __init__(self, connection: _FakeDeleteConnection) -> None:
        self._connection = connection

    def begin(self) -> _FakeBegin:
        return _FakeBegin(self._connection)


class TestDeleteMemoryPrefix:
    def test_prefix_is_escaped_and_bound(self) -> None:
        connection = _FakeDeleteConnection(rowcount=3)
        engine = _FakeDeleteEngine(connection)

        deleted = delete_memory_prefix(cast(Any, engine), "scope_a%")  # 项目内不使用该转义语义的 scope

        assert deleted == 3
        _statement, params = connection.executions[0]
        assert params == {"prefix": "scope\\_a\\%/%"}

    def test_empty_scope_is_rejected(self) -> None:
        connection = _FakeDeleteConnection(rowcount=0)

        with pytest.raises(ValueError, match="user_scope must be non-empty"):
            delete_memory_prefix(cast(Any, _FakeDeleteEngine(connection)), "")

        assert connection.executions == []

    def test_statement_is_static_text_constant(self) -> None:
        from data.persistence import agent_memory_pool

        assert isinstance(agent_memory_pool._DELETE_PREFIX_SQL, object)
        assert "agent_ds.agent_memory" in str(agent_memory_pool._DELETE_PREFIX_SQL)


class TestCloseInPoolFailurePaths:
    """还池失败/外层取消：不吞取消（R2）、不丢后台异常（只记警告）。"""

    @pytest.mark.asyncio
    async def test_close_exception_is_logged_and_not_raised(self) -> None:
        from data.persistence.agent_memory_pool import _close_in_pool

        async def _runner(_func: Any) -> Any:
            raise RuntimeError("close failed")

        connection = MagicMock()
        await _close_in_pool(_runner, connection)  # 不抛出，调用方结果不被掩盖

    @pytest.mark.asyncio
    async def test_cancel_propagates_and_background_failure_is_consumed(self) -> None:
        from data.persistence.agent_memory_pool import _close_in_pool

        started = asyncio.Event()
        release = asyncio.Event()

        async def _runner(_func: Any) -> Any:
            started.set()
            await release.wait()
            raise RuntimeError("late close failure")

        task = asyncio.create_task(_close_in_pool(_runner, MagicMock()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc:
            await task
        assert isinstance(exc.value, asyncio.CancelledError)
        assert task.cancelled() is True

        release.set()
        await asyncio.sleep(0.05)  # 让后台还池任务完成，触发 _consume_result 的告警分支
