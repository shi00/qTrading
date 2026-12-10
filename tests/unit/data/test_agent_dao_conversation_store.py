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
        connection = object()
        store = _FakeStore()
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))
        conversation = _conversation()

        await _dao(connection).save_conversation(conversation, scope=_SCOPE)

        assert store.saved == [(conversation, _SCOPE)]

    async def test_failure_maps_to_persistence_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(save_error=RuntimeError("boom"))
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(object()).save_conversation(_conversation(), scope=_SCOPE)

        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_cancelled_error_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(save_error=asyncio.CancelledError())
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        with pytest.raises(asyncio.CancelledError) as excinfo:
            await _dao(object()).save_conversation(_conversation(), scope=_SCOPE)

        assert excinfo.type is asyncio.CancelledError
        assert store.saved == []


class TestLoadConversation:
    async def test_returns_none_and_passes_scope_and_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(loaded=None)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        loaded = await _dao(object()).load_conversation("s1", scope=_SCOPE, limit=10)

        assert loaded is None
        assert store.load_calls == [("s1", 10, _SCOPE)]

    async def test_returns_loaded_conversation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conversation = _conversation("s2")
        store = _FakeStore(loaded=conversation)
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        assert await _dao(object()).load_conversation("s2", scope=_SCOPE) is conversation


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

        await _dao(object()).save_conversation(_conversation(), scope=_SCOPE, prompt_message_id="m-user")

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

        result = await _dao(object()).fork_conversation(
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

        await _dao(object()).fork_conversation(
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

        result = await _dao(object()).fork_conversation(
            "s1", scope=_SCOPE, new_conversation_id="s-branch", cutoff_message_id="m1"
        )

        assert result is None
        assert store.fork_calls == []

    async def test_returns_none_when_marker_has_no_entry_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(record=_record(metadata={}))
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        result = await _dao(object()).fork_conversation(
            "s1", scope=_SCOPE, new_conversation_id="s-branch", cutoff_message_id="m1"
        )

        assert result is None
        assert store.fork_calls == []

    async def test_rejects_wrong_scope(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(record=_record(metadata={}, scope="other"))
        monkeypatch.setattr(adapter_module, "build_conversation_store", AsyncMock(return_value=store))

        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(object()).fork_conversation(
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
            await _dao(object()).fork_conversation("s1", scope=_SCOPE, new_conversation_id="s-branch")

        assert excinfo.value.code is AgentErrorCode.INPUT_CONFLICT
        assert "concurrent write or delete" in excinfo.value.sanitized_message
