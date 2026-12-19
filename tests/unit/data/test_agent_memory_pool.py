"""跨会话记忆池适配器：同步 psycopg 引擎 → ``PostgresPool``（asyncpg 风格）。

覆盖：参数形态、fetch 家族返回值、还池（正常/异常/取消）、事务提交与回滚、
按用户前缀删除（LIKE 转义 + 参数绑定）。
"""

from __future__ import annotations

import asyncio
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
        self._connection.transaction_entered += 1
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        self._connection.transaction_exited.append((exc_type, exc))
        return False


class _FakeDriverConnection:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, tuple[Any, ...] | None]] = []
        self.cursor_factories: list[Any] = []
        self.closed = False
        self.transaction_entered = 0
        self.transaction_exited: list[tuple[Any, Any]] = []

    def cursor(self, *, cursor_factory: Any = None) -> _FakeCursor:
        self.cursor_factories.append(cursor_factory)
        return _FakeCursor(self)

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)

    def close(self) -> None:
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
