"""会话存储适配器：SQLAlchemy ``AsyncConnection`` → harness ``PostgresConversationStore``。

覆盖：驱动连接提取、冻结表前缀与 media 策略、归档表已存在时不执行 DDL、
非 asyncpg 驱动 / 缺少驱动属性时 fail-closed（``PERSISTENCE_UNAVAILABLE``）。
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from types import TracebackType
from typing import cast

import pytest
from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncConnection

from core.agent_types import AgentErrorCode, AgentServiceError
from data.persistence.conversation_store_adapter import (
    CONVERSATION_STORE_TABLE,
    PUBLIC_ENTRY_LINKS_KEY,
    answer_entry_id,
    asyncpg_connection,
    build_conversation_store,
    entry_links,
    prompt_entry_id,
    write_entry_links,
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
    def __init__(self, raw: object, *, in_transaction: bool = False) -> None:
        self._raw = raw
        self._in_transaction = in_transaction
        self.driver_sql: list[str] = []

    def in_transaction(self) -> bool:
        return self._in_transaction

    async def exec_driver_sql(self, statement: str) -> _FakeResult:
        self.driver_sql.append(statement)
        return _FakeResult()

    async def get_raw_connection(self) -> object:
        return self._raw


class _FakeResult:
    def close(self) -> None:
        return None


def _connection(raw: object, *, in_transaction: bool = False) -> AsyncConnection:
    return cast(AsyncConnection, _FakeAsyncConnection(raw, in_transaction=in_transaction))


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

    async def test_starts_dbapi_transaction_when_caller_in_transaction(self) -> None:
        """SQLAlchemy 惰性 BEGIN：构造 store 前必须先触发数据库端事务。"""

        driver = _FakeAsyncpgConnection()
        connection = _FakeAsyncConnection(_FakeRawConnection(driver), in_transaction=True)

        await build_conversation_store(cast(AsyncConnection, connection))

        assert connection.driver_sql == ["SELECT 1"]

    async def test_leaves_non_transactional_connection_untouched(self) -> None:
        """未在事务中（只读 load）不额外开启事务。"""

        driver = _FakeAsyncpgConnection()
        connection = _FakeAsyncConnection(_FakeRawConnection(driver), in_transaction=False)

        await build_conversation_store(cast(AsyncConnection, connection))

        assert connection.driver_sql == []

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


def _entry(entry_id: str, parent_id: str | None, message: object) -> ConversationEntry:
    return ConversationEntry(id=entry_id, parent_id=parent_id, message=message)  # type: ignore[arg-type]  # 测试仅需结构


class TestEntryLinkSelection:
    def test_prompt_entry_skips_requests_without_user_prompt(self) -> None:
        entries = [
            _entry("e1", None, ModelRequest(parts=[UserPromptPart(content="tool")])),
            _entry("e2", "e1", ModelResponse(parts=[TextPart(content="答案")])),
        ]
        assert prompt_entry_id(entries) == "e1"
        assert prompt_entry_id([entries[1]]) is None

    def test_answer_entry_skips_tool_only_and_empty_text(self) -> None:
        entries = [
            _entry("e1", None, ModelRequest(parts=[UserPromptPart(content="问")])),
            _entry("e2", "e1", ModelResponse(parts=[ToolCallPart(tool_name="search", args={})])),
            _entry("e3", "e2", ModelResponse(parts=[TextPart(content="  ")])),
            _entry("e4", "e3", ModelResponse(parts=[TextPart(content="最终答案")])),
        ]
        assert answer_entry_id(entries) == "e4"
        assert answer_entry_id(entries[:3]) is None

    def test_entry_links_missing_key_returns_empty(self) -> None:
        assert entry_links(ConversationRecord(conversation_id="c", head_id=None), identity="t") == {}
        assert (
            entry_links(
                ConversationRecord(conversation_id="c", head_id=None, metadata={"other": 1}),
                identity="t",
            )
            == {}
        )

    def test_entry_links_invalid_metadata_fails_closed(self) -> None:
        record = ConversationRecord(
            conversation_id="c",
            head_id=None,
            metadata={PUBLIC_ENTRY_LINKS_KEY: {"m1": ""}},
        )
        with pytest.raises(AgentServiceError) as excinfo:
            entry_links(record, identity="t")

        assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN


class _RecordOnlyStore:
    def __init__(self, record: ConversationRecord | None) -> None:
        self.record = record
        self.updated: list[dict[str, object] | None] = []

    async def read_record(self, conversation_id: str) -> ConversationRecord | None:
        return self.record

    async def update(self, conversation_id: str, *, metadata: dict[str, object] | None = None) -> object:
        self.updated.append(metadata)
        return self.record


class TestWriteEntryLinks:
    async def test_merges_with_existing_links(self) -> None:
        record = ConversationRecord(
            conversation_id="c",
            head_id=None,
            metadata={PUBLIC_ENTRY_LINKS_KEY: {"m1": "e1"}, "other": "keep"},
        )
        store = _RecordOnlyStore(record)

        await write_entry_links(store, "c", links={"m2": "e2"}, identity="t")  # type: ignore[arg-type]

        assert store.updated == [{PUBLIC_ENTRY_LINKS_KEY: {"m1": "e1", "m2": "e2"}, "other": "keep"}]

    async def test_missing_record_fails_closed(self) -> None:
        store = _RecordOnlyStore(None)

        with pytest.raises(AgentServiceError) as excinfo:
            await write_entry_links(store, "c", links={"m1": "e1"}, identity="t")  # type: ignore[arg-type]

        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_empty_links_is_noop(self) -> None:
        store = _RecordOnlyStore(None)

        await write_entry_links(store, "c", links={}, identity="t")  # type: ignore[arg-type]

        assert store.updated == []
