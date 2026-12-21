"""资料许可持久等待与确定性令牌（ADR-0022 3-2）。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from services.agent_service import data_consent
from services.agent_service.data_consent import (
    data_consent_wait_key,
    data_consent_wait_token,
    resume_data_consent_wait,
    wait_for_data_consent_approval,
)
from services.agent_service.workflows import leaf_workflow_id


def test_wait_key_is_stable_hex_and_consent_scoped() -> None:
    key = data_consent_wait_key("dec-1")
    assert len(key) == 32
    assert all(char in "0123456789abcdef" for char in key)
    assert data_consent_wait_key("dec-1") == key
    assert data_consent_wait_key("dec-2") != key


def test_wait_token_binds_leaf_workflow_identity() -> None:
    token = data_consent_wait_token(execution_id="e1", round_id="r1", node_id="n1", consent_id="dec-1")
    workflow_id = leaf_workflow_id(execution_id="e1", round_id="r1", node_id="n1")
    assert token == f"{workflow_id}:{data_consent_wait_key('dec-1')}"


def test_wait_key_rejects_empty_consent_id() -> None:
    with pytest.raises(ValueError, match="consent_id must be non-empty text"):
        data_consent_wait_key("")


async def test_in_process_wait_resumes_by_consent_id() -> None:
    waiter = asyncio.create_task(wait_for_data_consent_approval("dec-1", timeout=timedelta(seconds=5)))
    await asyncio.sleep(0)
    assert await resume_data_consent_wait("dec-1", approved=True) is True
    assert await asyncio.wait_for(waiter, timeout=5) is True


async def test_in_process_wait_times_out_as_not_approved() -> None:
    assert await wait_for_data_consent_approval("dec-never", timeout=timedelta(milliseconds=10)) is False


class _FakeDBOS:
    """DBOS 替身：仅实现 workflow 代码判定所需的 ``workflow_id`` / ``step_id`` 与 ``recv_async``。"""

    def __init__(self, *, workflow_id: str | None, message: object) -> None:
        self.workflow_id = workflow_id
        self.step_id: str | None = None
        self._message = message
        self.topics: list[tuple[str, float]] = []

    async def recv_async(self, topic: str, timeout_seconds: float) -> object:
        self.topics.append((topic, timeout_seconds))
        return self._message


async def test_durable_wait_receives_approval_from_engine_message(monkeypatch: pytest.MonkeyPatch) -> None:
    workflow_id = leaf_workflow_id(execution_id="e1", round_id="r1", node_id="n1")
    token = f"{workflow_id}:{data_consent_wait_key('dec-1')}"
    fake = _FakeDBOS(workflow_id=workflow_id, message={"payload": {"approve": True}})
    monkeypatch.setattr(data_consent, "DBOS", fake)

    approved = await wait_for_data_consent_approval("dec-1", token=token, timeout=timedelta(seconds=7))

    assert approved is True
    assert fake.topics == [(f"pydantic_ai__external_event:{data_consent_wait_key('dec-1')}", 7.0)]


async def test_durable_wait_ignores_token_for_other_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeDBOS(workflow_id="agent_leaf:other", message={"payload": {"approve": True}})
    monkeypatch.setattr(data_consent, "DBOS", fake)

    approved = await wait_for_data_consent_approval(
        "dec-1",
        token=f"agent_leaf:mine:{data_consent_wait_key('dec-1')}",
        timeout=timedelta(seconds=7),
    )

    assert approved is False
    assert fake.topics == []


async def test_durable_wait_with_non_positive_timeout_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """预算已耗尽（≤0s）时不进入 recv，直接按未获准返回。"""

    workflow_id = "agent_leaf:e1:r1:n1"
    fake = _FakeDBOS(workflow_id=workflow_id, message={"payload": {"approve": True}})
    monkeypatch.setattr(data_consent, "DBOS", fake)
    token = f"{workflow_id}:{data_consent_wait_key('dec-1')}"

    assert await wait_for_data_consent_approval("dec-1", token=token, timeout=timedelta(seconds=0)) is False
    assert fake.topics == []


@pytest.mark.parametrize(
    "message",
    [None, {"payload": {"approve": False}}, {"payload": "yes"}, "raw", {"error": "runtime_closing"}],
)
async def test_durable_wait_only_accepts_approve_payload(monkeypatch: pytest.MonkeyPatch, message: object) -> None:
    workflow_id = "agent_leaf:e1:r1:n1"
    fake = _FakeDBOS(workflow_id=workflow_id, message=message)
    monkeypatch.setattr(data_consent, "DBOS", fake)
    token = f"{workflow_id}:{data_consent_wait_key('dec-1')}"

    assert await wait_for_data_consent_approval("dec-1", token=token, timeout=timedelta(seconds=7)) is False


async def test_resume_with_token_routes_through_answer_events(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _resolve(token: str, payload: dict[str, Any]) -> bool:
        calls.append((token, payload))
        return True

    monkeypatch.setattr(data_consent, "resolve_native_answer_event", _resolve)
    token = f"agent_leaf:e1:r1:n1:{data_consent_wait_key('dec-9')}"

    assert await resume_data_consent_wait("dec-9", approved=True, token=token) is True
    assert calls == [(token, {"approve": True})]


async def test_resume_without_waiter_or_token_is_not_woken() -> None:
    assert await resume_data_consent_wait("dec-10", approved=True) is False
