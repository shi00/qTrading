"""资料许可持久等待与确定性令牌（ADR-0022 3-2）。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from datetime import timedelta
from typing import Any, cast

import pytest

from services.agent_service import data_consent
from services.agent_service.data_consent import (
    data_consent_wait_key,
    data_consent_wait_token,
    resume_data_consent_wait,
    wait_for_data_consent_approval,
)
from services.agent_service.workflows import leaf_workflow_id


def _clear_in_process_waits() -> None:
    """清空进程内等待注册表（模块级全局状态，R7：不得跨测试残留）。"""

    for waiters in list(data_consent._in_process_waits.values()):
        for future in list(waiters):
            if not isinstance(future, asyncio.Future) or future.done():
                continue
            try:
                future.cancel()
            except RuntimeError:  # 所属循环已关闭：该 future 不会再被等待，无需取消
                continue
    data_consent._in_process_waits.clear()


@pytest.fixture(autouse=True)
def _reset_in_process_waits() -> Iterator[None]:
    """前后均清空等待注册表，避免等待者/桶残留污染后续用例。"""

    _clear_in_process_waits()
    yield
    _clear_in_process_waits()


def _waiters_of(consent_id: str) -> set[asyncio.Future[bool]]:
    return data_consent._in_process_waits.get(data_consent_wait_key(consent_id), set())


async def _await_registered(consent_id: str, expected: int) -> None:
    """等待注册表出现 ``expected`` 个等待者（跨线程登记需要等待，固定 sleep 会引入抖动）。"""

    for _ in range(500):
        if len(_waiters_of(consent_id)) >= expected:
            return
        await asyncio.sleep(0.002)
    raise AssertionError(f"waiters not registered: {_waiters_of(consent_id)}")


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


async def test_two_waiters_on_same_consent_are_both_woken() -> None:
    """同一 consent 的并发等待者各自登记，单次答复唤醒全部（不得互相覆盖）。"""

    first = asyncio.create_task(wait_for_data_consent_approval("dec-shared", timeout=timedelta(seconds=5)))
    second = asyncio.create_task(wait_for_data_consent_approval("dec-shared", timeout=timedelta(seconds=5)))
    await _await_registered("dec-shared", 2)
    assert len(_waiters_of("dec-shared")) == 2

    assert await resume_data_consent_wait("dec-shared", approved=True) is True
    assert await asyncio.wait_for(first, timeout=5) is True
    assert await asyncio.wait_for(second, timeout=5) is True
    assert data_consent_wait_key("dec-shared") not in data_consent._in_process_waits


async def test_cancelled_waiter_does_not_drop_other_waiters() -> None:
    """首个等待者被取消只摘除自身（R2 取消原样传播），第二个仍可被唤醒。"""

    first = asyncio.create_task(wait_for_data_consent_approval("dec-keep", timeout=timedelta(seconds=5)))
    second = asyncio.create_task(wait_for_data_consent_approval("dec-keep", timeout=timedelta(seconds=5)))
    await _await_registered("dec-keep", 2)

    first.cancel()
    with pytest.raises(asyncio.CancelledError) as excinfo:
        await first
    assert isinstance(excinfo.value, asyncio.CancelledError)
    assert first.cancelled() is True
    assert len(_waiters_of("dec-keep")) == 1

    assert await resume_data_consent_wait("dec-keep", approved=True) is True
    assert await asyncio.wait_for(second, timeout=5) is True


async def test_bucket_is_reclaimed_after_last_waiter_settles() -> None:
    """最后一个等待者结束后回收空桶，注册表不留残余键（防 future/桶泄漏）。"""

    waiter = asyncio.create_task(wait_for_data_consent_approval("dec-gc", timeout=timedelta(seconds=5)))
    await _await_registered("dec-gc", 1)

    assert await resume_data_consent_wait("dec-gc", approved=True) is True
    assert await asyncio.wait_for(waiter, timeout=5) is True
    assert data_consent_wait_key("dec-gc") not in data_consent._in_process_waits


async def test_already_settled_future_does_not_absorb_wake() -> None:
    """已被取消/完成的 future 不吞掉本次唤醒（超时后 finally 尚未清理的窗口）。"""

    stale: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    stale.set_result(False)
    live = asyncio.create_task(wait_for_data_consent_approval("dec-mixed", timeout=timedelta(seconds=5)))
    await _await_registered("dec-mixed", 1)
    _waiters_of("dec-mixed").add(stale)

    assert await resume_data_consent_wait("dec-mixed", approved=True) is True
    assert await asyncio.wait_for(live, timeout=5) is True
    assert stale.result() is False


async def test_wait_from_other_loop_is_woken_through_own_loop() -> None:
    """等待者在独立线程的事件循环内时，答复经其所属循环投递（R11：不跨循环直接 set_result）。"""

    other_loop = asyncio.new_event_loop()
    ready = threading.Event()
    outcomes: list[bool] = []
    tasks: list[asyncio.Task[bool]] = []

    def _run_waiter() -> None:
        asyncio.set_event_loop(other_loop)
        try:
            task = other_loop.create_task(wait_for_data_consent_approval("dec-thread", timeout=timedelta(seconds=30)))
            tasks.append(task)
            ready.set()
            outcomes.append(other_loop.run_until_complete(task))
        finally:
            other_loop.close()

    thread = threading.Thread(target=_run_waiter, name="d08-14-consent-waiter")
    thread.start()
    try:
        assert ready.wait(5)
        await _await_registered("dec-thread", 1)
        assert await resume_data_consent_wait("dec-thread", approved=True) is True
        thread.join(10)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            try:
                other_loop.call_soon_threadsafe(lambda: [task.cancel() for task in tasks if not task.done()])
            except RuntimeError:  # 循环已关闭：等待者随之终止
                pass
            thread.join(5)

    assert outcomes == [True]


async def test_wake_skips_waiters_whose_loop_is_closed() -> None:
    """所属循环已关闭的等待者安全跳过（不抛），无 token 时按未投递返回 ``False``。"""

    dead_loop = asyncio.new_event_loop()
    dead_future: asyncio.Future[bool] = dead_loop.create_future()
    dead_loop.close()
    data_consent._in_process_waits[data_consent_wait_key("dec-closed")] = {dead_future}

    assert await resume_data_consent_wait("dec-closed", approved=True) is False
    assert dead_future.done() is False


async def test_settled_cross_loop_waiter_falls_back_to_durable(monkeypatch: pytest.MonkeyPatch) -> None:
    """跨循环已落定（已唤醒 / 超时取消待摘除）的残留等待者不得吞掉答复：回落持久令牌通道。"""

    calls: list[tuple[str, dict[str, Any]]] = []

    async def _resolve(token: str, payload: dict[str, Any]) -> bool:
        calls.append((token, payload))
        return True

    monkeypatch.setattr(data_consent, "resolve_native_answer_event", _resolve)

    other_loop = asyncio.new_event_loop()
    thread = threading.Thread(target=other_loop.run_forever, name="d08-14b-live-loop", daemon=True)
    thread.start()
    try:
        settled: asyncio.Future[bool] = other_loop.create_future()
        other_loop.call_soon_threadsafe(settled.set_result, False)
        for _ in range(500):
            if settled.done():
                break
            await asyncio.sleep(0.002)
        assert settled.done() is True, "other-loop future 未落定"
        data_consent._in_process_waits[data_consent_wait_key("dec-settled")] = {settled}

        token = f"agent_leaf:e1:r1:n1:{data_consent_wait_key('dec-settled')}"
        assert await resume_data_consent_wait("dec-settled", approved=True, token=token) is True
        assert calls == [(token, {"approve": True})]
        assert settled.result() is False, "已落定的等待者不得被改写"
        assert await resume_data_consent_wait("dec-settled", approved=True) is False
    finally:
        other_loop.call_soon_threadsafe(other_loop.stop)
        thread.join(5)
        other_loop.close()


class _RacingLoop:
    """模拟「``is_closed()`` 判定之后、投递之前」循环被关闭的竞态窗口。"""

    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, callback: object, *args: object) -> None:
        raise RuntimeError("Event loop is closed")


class _FakeFuture:
    """仅有 ``get_loop`` / ``done`` 的等待者替身（用于构造循环关闭竞态）。"""

    def get_loop(self) -> _RacingLoop:
        return _RacingLoop()

    def done(self) -> bool:
        return False


async def test_wake_survives_loop_closed_between_check_and_dispatch() -> None:
    """判定后循环被关闭时 ``call_soon_threadsafe`` 抛 ``RuntimeError``，须安全跳过不冒泡。"""

    fake = cast("asyncio.Future[bool]", _FakeFuture())
    data_consent._in_process_waits[data_consent_wait_key("dec-race")] = {fake}

    assert await resume_data_consent_wait("dec-race", approved=True) is False


async def test_late_answer_after_timeout_routes_to_durable_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """超时后等待者已摘除：迟到答复走持久令牌通道，无令牌时按未投递返回 ``False``。"""

    calls: list[tuple[str, dict[str, Any]]] = []

    async def _resolve(token: str, payload: dict[str, Any]) -> bool:
        calls.append((token, payload))
        return True

    monkeypatch.setattr(data_consent, "resolve_native_answer_event", _resolve)

    assert await wait_for_data_consent_approval("dec-late", timeout=timedelta(milliseconds=10)) is False
    assert data_consent_wait_key("dec-late") not in data_consent._in_process_waits

    token = f"agent_leaf:e1:r1:n1:{data_consent_wait_key('dec-late')}"
    assert await resume_data_consent_wait("dec-late", approved=False, token=token) is True
    assert calls == [(token, {"approve": False})]
    assert await resume_data_consent_wait("dec-late", approved=True) is False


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
