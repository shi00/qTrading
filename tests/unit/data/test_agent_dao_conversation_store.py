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
from sqlalchemy.ext.asyncio import AsyncEngine

from core.agent_types import AgentErrorCode, AgentServiceError, EventFact
from data.persistence.daos import agent_dao as agent_dao_module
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
    ) -> None:
        self.save_error = save_error
        self.loaded = loaded
        self.saved: list[tuple[Conversation, str]] = []
        self.load_calls: list[tuple[str, int | None, str | None]] = []

    async def save(self, conversation: Conversation, *, scope: str | None = None) -> None:
        if self.save_error is not None:
            raise self.save_error
        self.saved.append((conversation, scope or ""))

    async def load(
        self,
        conversation_id: str,
        *,
        limit: int | None = None,
        scope: str | None = None,
    ) -> Conversation | None:
        self.load_calls.append((conversation_id, limit, scope))
        return self.loaded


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
        monkeypatch.setattr(agent_dao_module, "build_conversation_store", AsyncMock(return_value=store))
        conversation = _conversation()

        await _dao(connection).save_conversation(conversation, scope=_SCOPE)

        assert store.saved == [(conversation, _SCOPE)]

    async def test_failure_maps_to_persistence_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(save_error=RuntimeError("boom"))
        monkeypatch.setattr(agent_dao_module, "build_conversation_store", AsyncMock(return_value=store))

        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(object()).save_conversation(_conversation(), scope=_SCOPE)

        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_cancelled_error_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(save_error=asyncio.CancelledError())
        monkeypatch.setattr(agent_dao_module, "build_conversation_store", AsyncMock(return_value=store))

        with pytest.raises(asyncio.CancelledError) as excinfo:
            await _dao(object()).save_conversation(_conversation(), scope=_SCOPE)

        assert excinfo.type is asyncio.CancelledError
        assert store.saved == []


class TestLoadConversation:
    async def test_returns_none_and_passes_scope_and_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _FakeStore(loaded=None)
        monkeypatch.setattr(agent_dao_module, "build_conversation_store", AsyncMock(return_value=store))

        loaded = await _dao(object()).load_conversation("s1", scope=_SCOPE, limit=10)

        assert loaded is None
        assert store.load_calls == [("s1", 10, _SCOPE)]

    async def test_returns_loaded_conversation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conversation = _conversation("s2")
        store = _FakeStore(loaded=conversation)
        monkeypatch.setattr(agent_dao_module, "build_conversation_store", AsyncMock(return_value=store))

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

        monkeypatch.setattr(agent_dao_module, "build_conversation_store", _build)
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
        monkeypatch.setattr(agent_dao_module, "build_conversation_store", AsyncMock(return_value=store))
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
