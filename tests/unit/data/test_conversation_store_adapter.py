"""会话存储适配器：SQLAlchemy ``AsyncConnection`` → harness ``PostgresConversationStore``。

覆盖：驱动连接提取、冻结表前缀与 media 策略、归档表已存在时不执行 DDL、
非 asyncpg 驱动 / 缺少驱动属性时 fail-closed（``PERSISTENCE_UNAVAILABLE``）。
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from types import TracebackType
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from core.agent_types import AgentErrorCode, AgentServiceError
from data.persistence.conversation_store_adapter import (
    CONVERSATION_STORE_TABLE,
    asyncpg_connection,
    build_conversation_store,
)

pytestmark = pytest.mark.unit


class _FakeTransaction:
    async def __aenter__(self) -> _FakeTransaction:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        return False


class _FakeAsyncpgConnection:
    """异步方法齐全的 asyncpg 风格连接（满足 ``PostgresConnection`` 结构协议）。"""

    def __init__(self, *, schema_exists: bool = True) -> None:
        self.schema_exists = schema_exists
        self.queries: list[tuple[str, tuple[object, ...]]] = []

    async def execute(self, query: str, *args: object) -> object:
        self.queries.append((query, args))
        return None

    async def fetchval(self, query: str, *args: object) -> object:
        self.queries.append((query, args))
        return self.schema_exists if "to_regclass" in query else None

    async def fetchrow(self, query: str, *args: object) -> tuple[object, ...] | None:
        self.queries.append((query, args))
        return None

    async def fetch(self, query: str, *args: object) -> list[tuple[object, ...]]:
        self.queries.append((query, args))
        return []

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()


class _FakeRawConnection:
    def __init__(self, driver_connection: object) -> None:
        self.driver_connection = driver_connection


class _FakeAsyncConnection:
    def __init__(self, raw: object) -> None:
        self._raw = raw

    async def get_raw_connection(self) -> object:
        return self._raw


def _connection(raw: object) -> AsyncConnection:
    return cast(AsyncConnection, _FakeAsyncConnection(raw))


class TestAsyncpgConnection:
    async def test_returns_driver_connection_from_raw_connection(self) -> None:
        driver = _FakeAsyncpgConnection()

        assert await asyncpg_connection(_connection(_FakeRawConnection(driver))) is driver

    async def test_non_asyncpg_driver_fails_closed(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await asyncpg_connection(_connection(_FakeRawConnection(object())))

        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_missing_driver_attribute_fails_closed(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await asyncpg_connection(_connection(object()))

        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE


class TestBuildConversationStore:
    async def test_uses_frozen_table_and_no_media_store(self) -> None:
        driver = _FakeAsyncpgConnection()

        store = await build_conversation_store(_connection(_FakeRawConnection(driver)))

        assert CONVERSATION_STORE_TABLE == "step_persistence"
        assert store._table == CONVERSATION_STORE_TABLE
        assert store._media_store is None

    async def test_existing_schema_short_circuits_ddl_and_reads_record_table(self) -> None:
        driver = _FakeAsyncpgConnection(schema_exists=True)

        store = await build_conversation_store(_connection(_FakeRawConnection(driver)))
        assert await store.read_record("conv-1") is None

        schema_query, schema_args = next((q, a) for q, a in driver.queries if "to_regclass" in q)
        assert schema_args == (
            "step_persistence_conv_messages",
            "step_persistence_conv_entries",
            "step_persistence_conv_records",
            "step_persistence_conv_branches",
        )
        assert any("FROM step_persistence_conv_records" in query for query, _ in driver.queries)
        assert not any(query.lstrip().upper().startswith("CREATE TABLE") for query, _ in driver.queries)
