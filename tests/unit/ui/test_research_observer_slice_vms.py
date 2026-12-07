"""F-12b：四个独立切片 VM 的状态/命令/生命周期与组合根路由。"""

from __future__ import annotations

import asyncio

import pytest

from ui.viewmodels.research_observer_view_model import ResearchObserverViewModel

pytestmark = pytest.mark.unit


class _Counter:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, _state: object) -> None:
        self.calls += 1


class _Subscription:
    def __init__(self) -> None:
        self.closed = False
        self._stopped = asyncio.Event()

    async def get(self) -> object | None:
        await self._stopped.wait()
        return None

    def close(self) -> None:
        self.closed = True
        self._stopped.set()


class _Hub:
    def __init__(self) -> None:
        self.subscriptions: list[tuple[str | None, _Subscription]] = []

    def subscribe(self, session_id: str | None) -> _Subscription:
        subscription = _Subscription()
        self.subscriptions.append((session_id, subscription))
        return subscription


def _vm(stream_hub: _Hub | None = None) -> ResearchObserverViewModel:
    return ResearchObserverViewModel(None, stream_hub=stream_hub)


def test_slices_are_independent_vm_instances() -> None:
    vm = _vm()

    assert type(vm.slices.stream) is not type(vm.slices.composer)
    assert vm.slices.stream is vm.stream_slice
    assert vm.slices.composer is vm.composer_slice
    assert vm.slices.execution is vm.execution_slice
    assert vm.slices.artifact is vm.artifact_slice
    # 每个 VM 持有自己的投影快照，不与聚合 state 共享同一对象。
    assert vm.slices.composer.state is not vm.state


def test_slice_vm_commands_write_single_aggregate_state() -> None:
    vm = _vm()

    vm.slices.composer.set_composer_text("hello")
    vm.slices.artifact.set_history_query("茅台")
    vm.slices.execution.update_control_reason("原因")

    assert vm.state.composer_text == "hello"
    assert vm.slices.composer.state.composer_text == "hello"
    assert vm.state.history_query == "茅台"
    assert vm.slices.artifact.state.history_query == "茅台"
    assert vm.state.control_reason_text == "原因"


def test_high_frequency_slice_update_does_not_notify_other_vms() -> None:
    vm = _vm()
    counters = {name: _Counter() for name in ("stream", "composer", "execution", "artifact")}
    for name, slice_vm in (
        ("stream", vm.slices.stream),
        ("composer", vm.slices.composer),
        ("execution", vm.slices.execution),
        ("artifact", vm.slices.artifact),
    ):
        slice_vm.subscribe(counters[name])

    vm.slices.composer.set_composer_text("a")

    assert counters["composer"].calls == 1
    for name in ("stream", "execution", "artifact"):
        assert counters[name].calls == 0, f"{name} 不应因输入草稿重渲染"

    for counter in counters.values():
        counter.calls = 0

    vm.slices.stream.apply_stream_text("delta")

    assert counters["stream"].calls == 1
    for name in ("composer", "execution", "artifact"):
        assert counters[name].calls == 0, f"{name} 不应因流式片段重渲染"


def test_stream_vm_merges_and_resets_fragments() -> None:
    vm = _vm()

    vm.slices.stream.apply_stream_text("a", sequence=1)
    vm.slices.stream.apply_stream_text("b", sequence=2)
    assert vm.state.stream_text == "ab"

    vm.slices.stream.apply_stream_event(object.__new__(_ResetEvent))
    assert vm.state.stream_text == ""


class _ResetEvent:
    kind = "reset"


async def test_execution_vm_control_reason_requires_text() -> None:
    vm = _vm()

    vm.slices.execution.prompt_control_reason("exec-1", "terminate")
    assert vm.state.control_reason_execution_id == "exec-1"
    assert vm.state.control_reason_kind == "terminate"

    await vm.slices.execution.submit_control_reason()

    assert vm.state.control_reason_execution_id == "exec-1", "空原因不得提交"
    assert vm.state.control_reason_error_key == "agent_research_control_reason_required"


def test_artifact_vm_rejects_unknown_format_and_filter() -> None:
    vm = _vm()

    vm.slices.artifact.set_artifact_export_format("not-a-format")
    vm.slices.artifact.set_history_scope_filter("not-a-scope")
    vm.slices.artifact.toggle_artifact_selection("missing:1")

    assert vm.state.artifact_export_format == "md"
    assert vm.state.history_scope_filter == "all"
    assert vm.state.artifact_selected_keys == ()


async def test_facade_routes_session_and_composer_commands() -> None:
    vm = _vm()
    calls: list[tuple[str, object]] = []

    async def _open_session(session_id: str) -> None:
        calls.append(("open_session", session_id))

    async def _send_first_question() -> None:
        calls.append(("send_first_question", None))

    vm.slices.stream.open_session = _open_session  # type: ignore[method-assign]  # 路由断言用替身
    vm.slices.composer.send_first_question = _send_first_question  # type: ignore[method-assign]  # 路由断言用替身

    await vm.open_session("session-1")
    await vm.send_first_question()

    assert calls == [("open_session", "session-1"), ("send_first_question", None)]


async def test_facade_dispose_cascades_stream_subscription() -> None:
    hub = _Hub()
    vm = _vm(hub)
    vm.start_stream_watch("session-1")
    task = vm.slices.stream._stream_task
    assert task is not None and not task.done()

    vm.dispose()
    await asyncio.sleep(0)

    assert hub.subscriptions[0][0] == "session-1"
    assert hub.subscriptions[0][1].closed
    assert task.done()


async def test_facade_dispose_cancels_composer_budget_debounce(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ui.viewmodels.research_observer_composer_vm.BUDGET_DEBOUNCE_SECONDS", 5.0)
    vm = _vm()
    task = asyncio.create_task(vm.refresh_budget_hint())
    await asyncio.sleep(0)

    vm.dispose()

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await task
    assert isinstance(exc_info.value, asyncio.CancelledError)
    assert task.cancelled()


async def test_composer_budget_debounce_cancels_previous_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ui.viewmodels.research_observer_composer_vm.BUDGET_DEBOUNCE_SECONDS", 5.0)
    vm = _vm()
    first = asyncio.create_task(vm.refresh_budget_hint())
    await asyncio.sleep(0)

    second = asyncio.create_task(vm.refresh_budget_hint())

    with pytest.raises(asyncio.CancelledError) as first_error:
        await first
    assert isinstance(first_error.value, asyncio.CancelledError)
    assert first.cancelled()
    second.cancel()
    with pytest.raises(asyncio.CancelledError) as second_error:
        await second
    assert isinstance(second_error.value, asyncio.CancelledError)
    assert second.cancelled()
