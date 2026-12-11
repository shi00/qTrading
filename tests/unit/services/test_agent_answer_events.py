"""答复事件解析端口：持久令牌 / 进程内令牌分流（ADR-0022 3-2）。"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic_ai.exceptions import UserError

from services.agent_service.answer_events import is_durable_event_token, resolve_native_answer_event

_DURABLE_TOKEN = f"agent_leaf:exec-1:round-1:n1:{'ab' * 16}"


def test_is_durable_event_token_recognizes_engine_token_shape() -> None:
    assert is_durable_event_token(_DURABLE_TOKEN) is True
    assert is_durable_event_token("token-1") is False
    assert is_durable_event_token(f"agent_leaf:x:{'AB' * 16}") is False  # 事件键须小写十六进制
    assert is_durable_event_token("") is False


async def test_durable_token_resolves_through_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Any]] = []

    async def _resolve(token: str, payload: Any) -> None:
        calls.append((token, payload))

    monkeypatch.setattr("pydantic_ai.durable_exec.dbos.resolve_external_event", _resolve)

    assert await resolve_native_answer_event(_DURABLE_TOKEN, {"approve": True}) is True
    assert calls == [(_DURABLE_TOKEN, {"approve": True})]


async def test_durable_token_without_workflow_is_not_woken(monkeypatch: pytest.MonkeyPatch) -> None:
    from dbos import error as dbos_error

    async def _resolve(_token: str, _payload: Any) -> None:
        raise dbos_error.DBOSException("workflow not found")

    monkeypatch.setattr("pydantic_ai.durable_exec.dbos.resolve_external_event", _resolve)

    assert await resolve_native_answer_event(_DURABLE_TOKEN, {"approve": False}) is False


async def test_in_process_token_uses_process_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Any]] = []

    def _resolve(token: str, payload: Any) -> None:
        calls.append((token, payload))

    monkeypatch.setattr("pydantic_ai.external_events.resolve_external_event", _resolve)

    assert await resolve_native_answer_event("token-1", {"approve": True}) is True
    assert calls == [("token-1", {"approve": True})]


async def test_in_process_token_without_waiter_is_not_woken(monkeypatch: pytest.MonkeyPatch) -> None:
    def _resolve(_token: str, _payload: Any) -> None:
        raise UserError("no wait in this process has this token")

    monkeypatch.setattr("pydantic_ai.external_events.resolve_external_event", _resolve)

    assert await resolve_native_answer_event("token-1", {"approve": True}) is False
