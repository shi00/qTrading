"""AgentDao 会话持久化方法契约（ADR-0020 S2）。

覆盖：独立保存/加载的事务与 fail-closed 映射、事件 + 会话同一事务扩展点、
``CancelledError`` 原样传播（R2）。真实事务/回滚语义由真实 PG 集成测试覆盖。
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic_ai import Conversation
from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncEngine

from core.agent_types import AgentErrorCode, AgentServiceError, ConversationBranchOrigin, EventFact
from data.persistence import conversation_store_adapter as adapter_module
from data.persistence.daos.agent_dao import AgentDao

pytestmark = pytest.mark.unit

_SCOPE = "scope-1"


def _conversation(conversation_id: str = "s1") -> Conversation:
    return Conversation(conversation_id=conversation_id)


class _FakeStore:
    def __init__(
        self,
        *,
        save_error: BaseException | None = None,
        loaded: Conversation | None = None,
        entries: list[Any] | None = None,
        record: Any | None = None,
        history: list[Any] | None = None,
        forked: Conversation | None = None,
        fork_error: BaseException | None = None,
    ) -> None:
        self.save_error = save_error
        self.loaded = loaded
        self.entries = entries or []
        self.record = record
        self.history = history or []
        self.forked = forked
        self.fork_error = fork_error
        self.saved: list[tuple[Conversation, str]] = []
        self.load_calls: list[tuple[str, int | None, str | None]] = []
        self.updated: list[dict[str, Any]] = []
        self.fork_calls: list[dict[str, Any]] = []

    async def save(self, conversation: Conversation, *, scope: str | None = None) -> list[Any]:
        if self.save_error is not None:
            raise self.save_error
        self.saved.append((conversation, scope or ""))
        return self.entries

    async def load(
        self,
        conversation_id: str,
        *,
        limit: int | None = None,
        scope: str | None = None,
    ) -> Conversation | None:
        self.load_calls.append((conversation_id, limit, scope))
        return self.loaded

    async def read_record(self, conversation_id: str) -> Any | None:
        if self.record is None:
            return None
        if conversation_id == self.record.conversation_id:
            return self.record
        # fork 目标会话是新建记录：metadata 为空，不继承源记录内容。
        return ConversationRecord(
            conversation_id=conversation_id,
            head_id=self.record.head_id,
            scope=self.record.scope,
            metadata={},
        )

    async def update(self, conversation_id: str, *, metadata: dict[str, Any] | None = None) -> Any | None:
        self.updated.append({"conversation_id": conversation_id, "metadata": metadata})
        return self.record

    async def load_entries(
        self,
        conversation_id: str,
        *,
        limit: int | None = None,
        scope: str | None = None,
    ) -> list[Any]:
        return self.history

    async def fork(
        self,
        conversation_id: str,
        *,
        at: int | None = None,
        from_entry: str | None = None,
        new_conversation_id: str | None = None,
        scope: str | None = None,
        source_scope: str | None = None,
    ) -> Conversation:
        self.fork_calls.append(
            {
                "conversation_id": conversation_id,
                "at": at,
                "from_entry": from_entry,
                "new_conversation_id": new_conversation_id,
                "scope": scope,
                "source_scope": source_scope,
            }
        )
        if self.fork_error is not None:
            raise self.fork_error
        assert self.forked is not None
        return self.forked


def _dao(connection: Any) -> AgentDao:
    engine = MagicMock(spec=AsyncEngine)
    cm_begin = MagicMock()
    cm_begin.__aenter__ = AsyncMock(return_value=connection)
    cm_begin.__aexit__ = AsyncMock(return_value=False)
    cm_connect = MagicMock()
    cm_connect.__aenter__ = AsyncMock(return_value=connection)
    cm_connect.__aexit__ = AsyncMock(return_value=False)
    engine.begin = MagicMock(return_value=cm_begin)
    engine.connect = MagicMock(return_value=cm_connect)
    return AgentDao(engine)


def _event_fact() -> EventFact:
    return EventFact(
        message_id="m1",
        event_id="e1",
        session_seq=1,
        execution_seq=None,
        session_event_seq=1,
        execution_event_seq=None,
        committed_at="2026-12-09T00:00:00.000000Z",
        replayed=False,
    )


class TestValidation:
    async def test_save_rejects_non_conversation(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(object()).save_conversation(object(), scope=_SCOPE)  # type: ignore[arg-type]

        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID

    async def test_save_rejects_empty_scope(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(object()).save_conversation(_conversation(), scope="")

        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID

    async def test_combined_rejects_non_conversation(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(object()).record_event_with_conversation(
                MagicMock(),  # type: ignore[arg-type]
                conversation=object(),  # type: ignore[arg-type]
                scope=_SCOPE,
            )

        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID

    async def test_load_rejects_empty_id(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(object()).load_conversation("", scope=_SCOPE)

        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID


class TestSaveConversation:
    async def test_saves_in_its_own_transaction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        connection = _SessionLockConn(None)
        store = _FakeStore()
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))
        conversation = _conversation()

        await _dao(connection).save_conversation(conversation, scope=_SCOPE)

        assert store.saved == [(conversation, _SCOPE)]

    async def test_failure_maps_to_persistence_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(save_error=RuntimeError("boom"))
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(_SessionLockConn(None)).save_conversation(_conversation(), scope=_SCOPE)

        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_cancelled_error_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(save_error=asyncio.CancelledError())
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        with pytest.raises(asyncio.CancelledError) as excinfo:
            await _dao(_SessionLockConn(None)).save_conversation(_conversation(), scope=_SCOPE)

        assert excinfo.type is asyncio.CancelledError
        assert store.saved == []


def _session_conn(cleaned_at: Any = None) -> Any:
    """假连接：会话 ``cleaned_at`` 前置查询（单个标量）由该值决定。"""

    connection = MagicMock()
    connection.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=cleaned_at)))
    return connection


class _SessionLockConn:
    """假连接：会话行锁查询返回固定会话身份（``None`` = 旧盘无会话行），并记录语句。"""

    def __init__(self, session_id: str | None = None) -> None:
        self.session_id = session_id
        self.statements: list[str] = []

    async def execute(self, statement: Any, params: Any = None) -> Any:
        self.statements.append(str(statement))
        return MagicMock(scalar_one_or_none=MagicMock(return_value=self.session_id))


class TestLoadConversation:
    async def test_returns_none_and_passes_scope_and_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(loaded=None)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        loaded = await _dao(_session_conn()).load_conversation("s1", scope=_SCOPE, limit=10)

        assert loaded is None
        assert store.load_calls == [("s1", 10, _SCOPE)]

    async def test_returns_loaded_conversation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conversation = _conversation("s2")
        store = _FakeStore(loaded=conversation)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        assert await _dao(_session_conn()).load_conversation("s2", scope=_SCOPE) is conversation


class TestLoadConversationCleanedGate:
    """R21：已清理会话（``cleaned_at`` 非空）不得把原生对话读回界面。"""

    async def test_returns_none_when_session_cleaned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(loaded=_conversation("s1"))
        build = AsyncMock(return_value=store)
        monkeypatch.setattr(adapter_module, "build_conversation_store", build)

        loaded = await _dao(_session_conn("2026-12-09T00:00:00Z")).load_conversation("s1", scope=_SCOPE)

        assert loaded is None
        assert store.load_calls == []
        assert build.await_count == 0

    async def test_loads_when_session_not_cleaned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conversation = _conversation("s1")
        store = _FakeStore(loaded=conversation)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        assert await _dao(_session_conn(None)).load_conversation("s1", scope=_SCOPE) is conversation

    async def test_loads_when_session_row_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """旧会话（无 ``agent_session`` 行）不得因前置检查被误判为已清理。"""

        conversation = _conversation("s-legacy")
        store = _FakeStore(loaded=conversation)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        assert await _dao(_session_conn(None)).load_conversation("s-legacy", scope=_SCOPE) is conversation


class TestRecordEventWithConversation:
    async def test_saves_conversation_on_the_event_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        event_connection = object()
        built_with: list[Any] = []
        store = _FakeStore()
        conversation = _conversation()

        async def _build(current: Any) -> _FakeStore:
            built_with.append(current)
            return store

        monkeypatch.setattr(adapter_module, "build_conversation_store", _build)
        dao = _dao(object())

        async def _record(request: Any, *, _after_event: Any = None) -> EventFact:
            assert _after_event is not None
            await _after_event(event_connection)
            return _event_fact()

        monkeypatch.setattr(dao, "record_event", _record)

        fact = await dao.record_event_with_conversation(
            MagicMock(),  # type: ignore[arg-type]  # 替身只校验扩展点接线
            conversation=conversation,
            scope=_SCOPE,
        )

        assert fact.message_id == "m1"
        assert built_with == [event_connection]
        assert store.saved == [(conversation, _SCOPE)]

    async def test_save_failure_maps_to_persistence_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(save_error=RuntimeError("boom"))
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))
        dao = _dao(object())

        async def _record(request: Any, *, _after_event: Any = None) -> EventFact:
            await _after_event(object())
            return _event_fact()

        monkeypatch.setattr(dao, "record_event", _record)

        with pytest.raises(AgentServiceError) as excinfo:
            await dao.record_event_with_conversation(
                MagicMock(),  # type: ignore[arg-type]
                conversation=_conversation(),
                scope=_SCOPE,
            )

        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE


def _entry(entry_id: str, parent_id: str | None, message: Any) -> ConversationEntry:
    return ConversationEntry(id=entry_id, parent_id=parent_id, message=message)


def _record(*, metadata: Any = None, scope: str | None = _SCOPE) -> ConversationRecord:
    return ConversationRecord(conversation_id="s1", head_id="e2", scope=scope, metadata=metadata)


def _prompt(text: str = "问") -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(content=text)])


def _answer(text: str = "答") -> ModelResponse:
    return ModelResponse(parts=[TextPart(content=text)])


def _build(store: _FakeStore) -> Any:
    async def _builder(_connection: Any) -> _FakeStore:
        return store

    return _builder


class TestReadBranchOrigin:
    @staticmethod
    def _connection(row: Any) -> Any:
        connection = MagicMock()
        connection.execute = AsyncMock(return_value=MagicMock(first=MagicMock(return_value=row)))
        return connection

    async def test_returns_origin_for_branch_session(self) -> None:
        row = MagicMock(
            parent_session_id="p1",
            cleaned_at=None,
            branch_metadata={
                "source_session_id": "p1",
                "source_message_id": "m9",
                "causal_cutoff_message_id": "m8",
            },
        )

        origin = await _dao(self._connection(row)).read_branch_origin(user_scope=_SCOPE, session_id="s-branch")

        assert origin == ConversationBranchOrigin(
            parent_session_id="p1",
            source_message_id="m9",
            causal_cutoff_message_id="m8",
        )

    async def test_returns_none_for_non_branch_or_cleaned_session(self) -> None:
        non_branch = MagicMock(parent_session_id=None, cleaned_at=None, branch_metadata=None)
        cleaned = MagicMock(parent_session_id="p1", cleaned_at="2026-12-09T00:00:00Z", branch_metadata={})

        assert await _dao(self._connection(non_branch)).read_branch_origin(user_scope=_SCOPE, session_id="s1") is None
        assert await _dao(self._connection(cleaned)).read_branch_origin(user_scope=_SCOPE, session_id="s2") is None

    async def test_invalid_branch_metadata_fails_closed(self) -> None:
        row = MagicMock(parent_session_id="p1", cleaned_at=None, branch_metadata={"source_message_id": "m9"})

        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(self._connection(row)).read_branch_origin(user_scope=_SCOPE, session_id="s-branch")

        assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN


class TestEntryLinks:
    async def test_save_registers_prompt_entry_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(
            entries=[_entry("e1", None, _prompt()), _entry("e2", "e1", _answer())],
            record=_record(metadata={}),
        )
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        await _dao(_SessionLockConn(None)).save_conversation(_conversation(), scope=_SCOPE, prompt_message_id="m-user")

        assert store.updated == [
            {
                "conversation_id": "s1",
                "metadata": {adapter_module.PUBLIC_ENTRY_LINKS_KEY: {"m-user": "e1"}},
            }
        ]

    async def test_event_save_registers_prompt_and_answer_links(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(
            entries=[_entry("e1", None, _prompt()), _entry("e2", "e1", _answer())],
            record=_record(metadata={}),
        )
        monkeypatch.setattr(adapter_module, "build_conversation_store", _build(store))
        dao = _dao(object())

        async def _fake_record_event(request: Any, *, _after_event: Any = None) -> EventFact:
            await _after_event(object())
            return _event_fact()

        monkeypatch.setattr(dao, "record_event", _fake_record_event)

        await dao.record_event_with_conversation(
            MagicMock(message_id="m-answer"),  # type: ignore[arg-type]
            conversation=_conversation(),
            scope=_SCOPE,
            prompt_message_id="m-user",
        )

        metadata = store.updated[0]["metadata"]
        assert metadata[adapter_module.PUBLIC_ENTRY_LINKS_KEY] == {"m-user": "e1", "m-answer": "e2"}


class TestForkConversation:
    async def test_forks_from_cutoff_entry_and_inherits_links(self, monkeypatch: pytest.MonkeyPatch) -> None:
        forked = Conversation(conversation_id="s-branch")
        kept = [_entry("e1", None, _prompt())]
        record = _record(metadata={adapter_module.PUBLIC_ENTRY_LINKS_KEY: {"m-user": "e1", "m-answer": "e2"}})
        store = _FakeStore(record=record, forked=forked, history=kept)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        result = await _dao(_SessionLockConn(None)).fork_conversation(
            "s1",
            scope=_SCOPE,
            new_conversation_id="s-branch",
            cutoff_message_id="m-user",
        )

        assert result is forked
        assert store.fork_calls == [
            {
                "conversation_id": "s1",
                "at": None,
                "from_entry": "e1",
                "new_conversation_id": "s-branch",
                "scope": _SCOPE,
                "source_scope": _SCOPE,
            }
        ]
        assert store.updated == [
            {
                "conversation_id": "s-branch",
                "metadata": {adapter_module.PUBLIC_ENTRY_LINKS_KEY: {"m-user": "e1"}},
            }
        ]

    async def test_forks_before_source_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
        kept = [_entry("e1", None, _prompt()), _entry("e2", "e1", _answer())]
        record = _record(metadata={adapter_module.PUBLIC_ENTRY_LINKS_KEY: {"m-answer": "e2"}})
        store = _FakeStore(record=record, forked=Conversation(conversation_id="s-branch"), history=kept)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        await _dao(_SessionLockConn(None)).fork_conversation(
            "s1",
            scope=_SCOPE,
            new_conversation_id="s-branch",
            source_message_id="m-answer",
        )

        assert store.fork_calls[0]["at"] == 1
        assert store.fork_calls[0]["from_entry"] is None

    async def test_returns_none_when_source_conversation_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(record=None)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        result = await _dao(_SessionLockConn(None)).fork_conversation(
            "s1", scope=_SCOPE, new_conversation_id="s-branch", cutoff_message_id="m1"
        )

        assert result is None
        assert store.fork_calls == []

    async def test_returns_none_when_marker_has_no_entry_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(record=_record(metadata={}))
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        result = await _dao(_SessionLockConn(None)).fork_conversation(
            "s1", scope=_SCOPE, new_conversation_id="s-branch", cutoff_message_id="m1"
        )

        assert result is None
        assert store.fork_calls == []

    async def test_rejects_wrong_scope(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(record=_record(metadata={}, scope="other"))
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(_SessionLockConn(None)).fork_conversation(
                "s1", scope=_SCOPE, new_conversation_id="s-branch", cutoff_message_id="m1"
            )

        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID

    async def test_fork_conflict_reports_concurrent_change(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # ERR-11b：2.80.0 的 ConversationConflict 不再仅表示「目标已存在」，也覆盖
        # 并发写入/删除导致的分叉点失效，文案须同时成立。
        from pydantic_ai.conversation_store import ConversationConflict

        store = _FakeStore(record=_record(metadata={}), fork_error=ConversationConflict("s-branch"))
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(_SessionLockConn(None)).fork_conversation("s1", scope=_SCOPE, new_conversation_id="s-branch")

        assert excinfo.value.code is AgentErrorCode.INPUT_CONFLICT
        assert "concurrent write or delete" in excinfo.value.sanitized_message


# ---------------------------------------------------------------------------
# D08-01：应用域清理与残留核验必须覆盖 step_persistence_conv_* 原生会话表
# ---------------------------------------------------------------------------

_TOUCHED_DOMAINS = frozenset(
    {
        "agent_session",
        "agent_asset_version",
        "agent_message",
        "agent_artifact",
        "agent_round",
        "agent_operation",
        "agent_body_payload",
        "agent_execution",
        "agent_decision",
        "agent_command",
        "agent_source_link",
    }
)


class _Scalars:
    def all(self) -> list[Any]:
        return []


class _CleanupResult:
    """tombstone 侧的通用假结果：行数固定、无来源引用行。"""

    rowcount = 1

    def scalars(self) -> _Scalars:
        return _Scalars()


class _CleanupConn:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, statement: Any, params: Any = None) -> _CleanupResult:
        self.statements.append(str(statement))
        return _CleanupResult()


class _ScopeStore:
    """假会话存储：按 conversation_id 暴露记录，记录删除调用。"""

    def __init__(
        self,
        records: dict[str, ConversationRecord] | None = None,
        *,
        delete_error: BaseException | None = None,
    ) -> None:
        self.records = records or {}
        self.delete_error = delete_error
        self.delete_calls: list[tuple[str, str | None]] = []

    async def read_record(self, conversation_id: str) -> ConversationRecord | None:
        return self.records.get(conversation_id)

    async def delete(self, conversation_id: str, *, scope: str | None = None) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        self.delete_calls.append((conversation_id, scope))


def _scope_record(conversation_id: str, scope: str | None = _SCOPE) -> ConversationRecord:
    return ConversationRecord(conversation_id=conversation_id, head_id=None, scope=scope)


class TestTombstoneCleansNativeConversation:
    """tombstone_cleanup_text 必须同事务删除会话原生正文（记录 + 无引用者孤儿条目）。"""

    async def test_deletes_conversation_records_of_cleaned_sessions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _ScopeStore({"s1": _scope_record("s1"), "s2": _scope_record("s2")})
        build = AsyncMock(return_value=store)
        monkeypatch.setattr(adapter_module, "build_conversation_store", build)

        touched = await _dao(_CleanupConn()).tombstone_cleanup_text(_SCOPE, session_ids=["s1", "s2"])

        assert store.delete_calls == [("s1", _SCOPE), ("s2", _SCOPE)]
        assert build.await_count == 1
        # 域键集合保持不变（应用域回执口径不受原生会话域影响）。
        assert frozenset(touched) == _TOUCHED_DOMAINS

    async def test_skips_conversation_owned_by_another_scope(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """归属不符的记录不裸删：留给残留核验阻断 verified（R21，不跨用户误删）。"""

        store = _ScopeStore({"s1": _scope_record("s1", scope="other")})
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        await _dao(_CleanupConn()).tombstone_cleanup_text(_SCOPE, session_ids=["s1"])

        assert store.delete_calls == []

    async def test_deletes_unscoped_conversation_record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """旧记录 ``scope`` 为空时以会话身份为准（``conversation_id`` 即会话 ID）。"""

        store = _ScopeStore({"s1": _scope_record("s1", scope=None)})
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        await _dao(_CleanupConn()).tombstone_cleanup_text(_SCOPE, session_ids=["s1"])

        assert store.delete_calls == [("s1", None)]

    async def test_missing_conversation_record_is_no_op(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _ScopeStore({})
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        await _dao(_CleanupConn()).tombstone_cleanup_text(_SCOPE, session_ids=["s-legacy"])

        assert store.delete_calls == []

    async def test_asset_only_cleanup_does_not_touch_conversation_store(self, monkeypatch: pytest.MonkeyPatch) -> None:
        build = AsyncMock(return_value=_ScopeStore({}))
        monkeypatch.setattr(adapter_module, "build_conversation_store", build)

        await _dao(_CleanupConn()).tombstone_cleanup_text(_SCOPE, asset_keys=[("asset-1", "1")])

        assert build.await_count == 0

    async def test_cancelled_error_from_conversation_delete_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """R2：会话删除期间取消必须原样传播，不吞成清理失败。"""

        store = _ScopeStore({"s1": _scope_record("s1")}, delete_error=asyncio.CancelledError())
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        with pytest.raises(asyncio.CancelledError) as excinfo:
            await _dao(_CleanupConn()).tombstone_cleanup_text(_SCOPE, session_ids=["s1"])

        assert excinfo.type is asyncio.CancelledError


class _ResidualResult:
    def __init__(self, value: int) -> None:
        self._value = value

    def scalar_one(self) -> int:
        return self._value


class _ResidualConn:
    """假连接：按表名返回残留行数，并记录语句与绑定参数。"""

    def __init__(self, overrides: dict[str, int] | None = None) -> None:
        self.overrides = overrides or {}
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement: Any, params: Any = None) -> _ResidualResult:
        sql = str(statement)
        self.queries.append((sql, dict(statement.compile().params)))
        for table, value in self.overrides.items():
            if table in sql:
                return _ResidualResult(value)
        return _ResidualResult(0)


class TestResidualCountsNativeConversation:
    """count_cleanup_residual_text 必须核验会话四表，非零即阻断 verified（R21）。"""

    async def test_counts_conversation_records(self) -> None:
        conn = _ResidualConn({adapter_module.CONVERSATION_RECORDS_TABLE: 2})

        residual = await _dao(conn).count_cleanup_residual_text(_SCOPE, session_ids=["s1"])

        assert residual == 2
        assert any(adapter_module.CONVERSATION_RECORDS_TABLE in sql for sql, _params in conn.queries)

    async def test_counts_conversation_branches(self) -> None:
        conn = _ResidualConn({adapter_module.CONVERSATION_BRANCHES_TABLE: 3})

        residual = await _dao(conn).count_cleanup_residual_text(_SCOPE, session_ids=["s1"])

        assert residual == 3

    async def test_zero_when_conversation_tables_empty(self) -> None:
        conn = _ResidualConn()

        assert await _dao(conn).count_cleanup_residual_text(_SCOPE, session_ids=["s1"]) == 0
        assert any(adapter_module.CONVERSATION_RECORDS_TABLE in sql for sql, _params in conn.queries)

    async def test_conversation_query_is_parameterized_by_session_ids(self) -> None:
        """集合经 ``:ids`` 数组参数绑定（R4）：SQL 不含字面 ID，ID 只出现在绑定值。"""

        conn = _ResidualConn()

        await _dao(conn).count_cleanup_residual_text(_SCOPE, session_ids=["s1", "s2"])

        conversation_queries = [
            (sql, params) for sql, params in conn.queries if adapter_module.CONVERSATION_RECORDS_TABLE in sql
        ]
        assert conversation_queries
        sql, params = conversation_queries[0]
        assert "s1" not in sql
        assert "s2" not in sql
        bound = [
            str(item) for value in params.values() for item in (value if isinstance(value, (list, tuple)) else (value,))
        ]
        assert sorted(bound) == ["s1", "s2"]

    async def test_asset_only_residual_ignores_conversation_tables(self) -> None:
        conn = _ResidualConn({adapter_module.CONVERSATION_RECORDS_TABLE: 5})

        residual = await _dao(conn).count_cleanup_residual_text(_SCOPE, asset_keys=[("asset-1", "1")])

        assert residual == 0
        assert not any(adapter_module.CONVERSATION_RECORDS_TABLE in sql for sql, _params in conn.queries)


class TestConversationWriteCleanupFence:
    """D08-01 复核：清理 fence 提交后，原生会话写入不得再为已清会话产生新明文正文。

    残留核验（``count_cleanup_residual_text``）是清理当时的快照，写入侧若不设门，
    清理 VERIFIED 之后仍可写入新正文（R21：把「已清理」伪装成「无正文」）。
    写入侧与读侧（``load_conversation`` 的 ``cleaned_at`` 前置判定）必须一致：
    会话行存在即取行锁并核 fence，行不存在（旧盘）才放行。
    """

    @staticmethod
    def _fence(monkeypatch: pytest.MonkeyPatch, *, fenced: set[str]) -> AsyncMock:
        fence = AsyncMock(return_value=(frozenset(fenced), frozenset()))
        monkeypatch.setattr(AgentDao, "_cleanup_fenced_identities", fence)
        return fence

    async def test_save_rejects_fenced_session_without_writing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore()
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))
        self._fence(monkeypatch, fenced={"s1"})

        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(_SessionLockConn("s1")).save_conversation(_conversation("s1"), scope=_SCOPE)

        assert excinfo.value.code is AgentErrorCode.POLICY_DENIED
        assert store.saved == []

    async def test_save_locks_session_row_then_writes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore()
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))
        self._fence(monkeypatch, fenced=set())
        conn = _SessionLockConn("s1")
        conversation = _conversation("s1")

        await _dao(conn).save_conversation(conversation, scope=_SCOPE)

        assert len(conn.statements) == 1
        assert "agent_session" in conn.statements[0]
        assert "FOR UPDATE" in conn.statements[0]
        assert store.saved == [(conversation, _SCOPE)]

    async def test_save_writes_when_session_row_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """旧盘会话（无 ``agent_session`` 行）不当作已清理，与读侧判定一致。"""

        store = _FakeStore()
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))
        fence = self._fence(monkeypatch, fenced={"s1"})
        conn = _SessionLockConn(None)
        conversation = _conversation("s1")

        await _dao(conn).save_conversation(conversation, scope=_SCOPE)

        assert len(conn.statements) == 1
        assert store.saved == [(conversation, _SCOPE)]
        assert fence.await_count == 0

    async def test_save_propagates_cancelled_error_from_fence(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """R2：fence 读取被取消时原样传播，不转译成持久化失败。"""

        store = _FakeStore()
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))
        monkeypatch.setattr(AgentDao, "_cleanup_fenced_identities", AsyncMock(side_effect=asyncio.CancelledError()))

        with pytest.raises(asyncio.CancelledError) as excinfo:
            await _dao(_SessionLockConn("s1")).save_conversation(_conversation("s1"), scope=_SCOPE)

        assert excinfo.type is asyncio.CancelledError
        assert store.saved == []

    async def test_fork_rejects_fenced_target_session_without_writing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        forked = Conversation(conversation_id="s-branch")
        store = _FakeStore(record=_record(metadata={}), forked=forked)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))
        self._fence(monkeypatch, fenced={"s-branch"})

        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(_SessionLockConn("s-branch")).fork_conversation(
                "s1", scope=_SCOPE, new_conversation_id="s-branch"
            )

        assert excinfo.value.code is AgentErrorCode.POLICY_DENIED
        assert store.fork_calls == []

    async def test_fork_locks_target_session_row_then_forks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        forked = Conversation(conversation_id="s-branch")
        store = _FakeStore(record=_record(metadata={}), forked=forked)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))
        self._fence(monkeypatch, fenced=set())
        conn = _SessionLockConn("s-branch")

        result = await _dao(conn).fork_conversation("s1", scope=_SCOPE, new_conversation_id="s-branch")

        assert result is forked
        assert len(conn.statements) == 1
        assert "agent_session" in conn.statements[0]
        assert "FOR UPDATE" in conn.statements[0]
        assert [call["new_conversation_id"] for call in store.fork_calls] == ["s-branch"]
