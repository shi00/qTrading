"""ui/app_layout.py F-08 实时同步编排辅助的单元测试。

覆盖观察层持久事件订阅的启动/取消、决定中心刷新判定、窗口 FOCUS 分发
（含 async 旧处理器 await、非 FOCUS 不追平、旧处理器抛错传播）与 handler 恢复。
"""

# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
# 本文件使用轻量测试替身模拟 Flet Page/Window/Task，pyright 无法验证替身与生产类型兼容性。

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, cast

import flet as ft
import pytest

from ui.app_layout import (
    _cancel_live_watch,
    _dispatch_previous_window_event,
    _install_window_focus_handler,
    _is_window_focus_event,
    _live_watch_session_id,
    _restore_window_event_handler,
    _should_catch_up_on_focus,
    _should_refresh_decision_center,
    _should_start_live_watch,
    _start_live_watch,
)

pytestmark = pytest.mark.unit


class _FakeTask:
    def __init__(self) -> None:
        self.cancel_calls = 0

    def cancel(self) -> None:
        self.cancel_calls += 1


class _FakePage:
    def __init__(self) -> None:
        self.handlers: list[Any] = []
        self.tasks: list[_FakeTask] = []

    def run_task(self, handler: Any, *args: Any, **kwargs: Any) -> _FakeTask:
        self.handlers.append(handler)
        task = _FakeTask()
        self.tasks.append(task)
        return task


class _FakeWindow:
    def __init__(self, on_event: Any = None) -> None:
        self.on_event = on_event


class _FakePageWithWindow(_FakePage):
    def __init__(self, window: _FakeWindow) -> None:
        super().__init__()
        self.window = window


class _FakeState:
    def __init__(self, has_active_executions: bool) -> None:
        self.has_active_executions = has_active_executions


class _FakeResearchVM:
    def __init__(self, *, has_active_executions: bool = True) -> None:
        self.state = _FakeState(has_active_executions)
        self.watch_calls: list[Any] = []

    async def watch_live_events(self, *, on_activity: Any = None) -> None:
        self.watch_calls.append(on_activity)


class _FakeEvent:
    def __init__(self, window_event_type: Any) -> None:
        self.type = window_event_type


def _installed_handler(page: _FakePageWithWindow) -> Callable[[Any], Awaitable[None]]:
    """取出已安装的 window.on_event，并断言其可调用（适配测试替身类型）。"""

    handler = page.window.on_event
    assert callable(handler)
    return cast("Callable[[Any], Awaitable[None]]", handler)


class TestLiveWatchDecision:
    """订阅目标与启动条件（无会话/VM 不可用零副作用）。"""

    def test_session_id_requires_visible_drawer_and_session(self) -> None:
        assert _live_watch_session_id(drawer_visible=False, session_id="s-1") is None
        assert _live_watch_session_id(drawer_visible=True, session_id=None) is None
        assert _live_watch_session_id(drawer_visible=True, session_id="s-1") == "s-1"

    def test_start_requires_session_and_available_vm(self) -> None:
        assert _should_start_live_watch(session_id=None, vm_available=True) is False
        assert _should_start_live_watch(session_id="s-1", vm_available=False) is False
        assert _should_start_live_watch(session_id="s-1", vm_available=True) is True

    def test_decision_refresh_requires_active_execution_and_available_center(self) -> None:
        assert _should_refresh_decision_center(has_active_executions=False, decision_available=True) is False
        assert _should_refresh_decision_center(has_active_executions=True, decision_available=False) is False
        assert _should_refresh_decision_center(has_active_executions=True, decision_available=True) is True


class TestStartLiveWatch:
    """持久事件订阅任务编排。"""

    @pytest.mark.asyncio
    async def test_no_session_creates_no_background_task(self) -> None:
        page = _FakePage()
        vm = _FakeResearchVM()

        task = _start_live_watch(
            session_id=None,
            vm_available=True,
            page=page,
            research_vm=vm,
            decision_available=True,
            decision_refresh=lambda: None,
        )

        assert task is None
        assert page.handlers == []
        assert vm.watch_calls == []

    @pytest.mark.asyncio
    async def test_missing_page_creates_no_background_task(self) -> None:
        vm = _FakeResearchVM()

        task = _start_live_watch(
            session_id="s-1",
            vm_available=True,
            page=None,
            research_vm=vm,
            decision_available=True,
            decision_refresh=lambda: None,
        )

        assert task is None
        assert vm.watch_calls == []

    @pytest.mark.asyncio
    async def test_starts_watch_and_refreshes_decision_center_with_active_execution(self) -> None:
        page = _FakePage()
        vm = _FakeResearchVM(has_active_executions=True)
        decision_calls: list[int] = []

        task = _start_live_watch(
            session_id="s-1",
            vm_available=True,
            page=page,
            research_vm=vm,
            decision_available=True,
            decision_refresh=lambda: decision_calls.append(1),
        )

        assert task is page.tasks[0]
        assert len(page.handlers) == 1
        await page.handlers[0]()
        assert len(vm.watch_calls) == 1
        activity = vm.watch_calls[0]
        assert activity is not None
        activity()
        assert decision_calls == [1]

    @pytest.mark.asyncio
    async def test_activity_skips_decision_refresh_without_active_execution(self) -> None:
        page = _FakePage()
        vm = _FakeResearchVM(has_active_executions=False)
        decision_calls: list[int] = []

        _start_live_watch(
            session_id="s-1",
            vm_available=True,
            page=page,
            research_vm=vm,
            decision_available=True,
            decision_refresh=lambda: decision_calls.append(1),
        )
        await page.handlers[0]()
        vm.watch_calls[0]()

        assert decision_calls == []

    def test_cancel_live_watch_handles_task_none_and_missing_cancel(self) -> None:
        task = _FakeTask()

        assert _cancel_live_watch(task) is True
        assert task.cancel_calls == 1
        assert _cancel_live_watch(None) is False
        assert _cancel_live_watch(object()) is False


class TestWindowFocusDispatch:
    """窗口事件链式分发与返焦追平判定。"""

    def test_only_focus_event_type_is_recognized(self) -> None:
        assert _is_window_focus_event(_FakeEvent(ft.WindowEventType.FOCUS)) is True
        assert _is_window_focus_event(_FakeEvent(ft.WindowEventType.CLOSE)) is False
        assert _is_window_focus_event(object()) is False

    def test_catch_up_requires_focus_visible_drawer_and_available_vm(self) -> None:
        focus = _FakeEvent(ft.WindowEventType.FOCUS)
        assert _should_catch_up_on_focus(event=focus, drawer_visible=False, vm_available=True) is False
        assert _should_catch_up_on_focus(event=focus, drawer_visible=True, vm_available=False) is False
        assert _should_catch_up_on_focus(event=focus, drawer_visible=True, vm_available=True) is True
        assert (
            _should_catch_up_on_focus(event=_FakeEvent(ft.WindowEventType.BLUR), drawer_visible=True, vm_available=True)
            is False
        )

    @pytest.mark.asyncio
    async def test_previous_handler_none_and_async_are_supported(self) -> None:
        event = _FakeEvent(ft.WindowEventType.FOCUS)
        await _dispatch_previous_window_event(None, event)

        seen: list[Any] = []
        await _dispatch_previous_window_event(lambda received: seen.append(received), event)
        assert seen == [event]

        async_seen: list[Any] = []

        async def _previous(received: Any) -> None:
            await asyncio.sleep(0)
            async_seen.append(received)

        await _dispatch_previous_window_event(_previous, event)
        assert async_seen == [event]

    @pytest.mark.asyncio
    async def test_previous_handler_error_propagates(self) -> None:
        def _boom(_event: Any) -> None:
            raise RuntimeError("close-confirm-failed")

        with pytest.raises(RuntimeError) as exc_info:
            await _dispatch_previous_window_event(_boom, _FakeEvent(ft.WindowEventType.FOCUS))
        assert str(exc_info.value) == "close-confirm-failed"

    @pytest.mark.asyncio
    async def test_install_chains_previous_async_handler_and_catches_up_on_focus(self) -> None:
        seen: list[Any] = []

        async def _previous(received: Any) -> None:
            await asyncio.sleep(0)
            seen.append(received)

        window = _FakeWindow(on_event=_previous)
        page = _FakePageWithWindow(window)
        catch_up_calls: list[int] = []

        previous = _install_window_focus_handler(
            page=page,
            drawer_visible=lambda: True,
            vm_available=lambda: True,
            request_catch_up=lambda: catch_up_calls.append(1),
        )

        assert previous is _previous
        handler = _installed_handler(page)
        event = _FakeEvent(ft.WindowEventType.FOCUS)
        await handler(event)
        assert seen == [event]
        assert catch_up_calls == [1]

    @pytest.mark.asyncio
    async def test_install_does_not_catch_up_on_non_focus_or_hidden_drawer(self) -> None:
        seen: list[Any] = []

        async def _previous(received: Any) -> None:
            seen.append(received)

        page = _FakePageWithWindow(_FakeWindow(on_event=_previous))
        visibility = {"value": True}
        catch_up_calls: list[int] = []
        _install_window_focus_handler(
            page=page,
            drawer_visible=lambda: visibility["value"],
            vm_available=lambda: True,
            request_catch_up=lambda: catch_up_calls.append(1),
        )
        handler = _installed_handler(page)

        resized = _FakeEvent(ft.WindowEventType.RESIZED)
        await handler(resized)
        assert catch_up_calls == []
        assert seen == [resized]

        visibility["value"] = False
        await handler(_FakeEvent(ft.WindowEventType.FOCUS))
        assert catch_up_calls == []

    @pytest.mark.asyncio
    async def test_previous_handler_error_blocks_installed_catch_up(self) -> None:
        def _boom(_event: Any) -> None:
            raise RuntimeError("close-confirm-failed")

        page = _FakePageWithWindow(_FakeWindow(on_event=_boom))
        catch_up_calls: list[int] = []
        _install_window_focus_handler(
            page=page,
            drawer_visible=lambda: True,
            vm_available=lambda: True,
            request_catch_up=lambda: catch_up_calls.append(1),
        )
        handler = _installed_handler(page)

        with pytest.raises(RuntimeError) as exc_info:
            await handler(_FakeEvent(ft.WindowEventType.FOCUS))
        assert str(exc_info.value) == "close-confirm-failed"
        assert catch_up_calls == []

    def test_install_without_window_returns_none(self) -> None:
        assert (
            _install_window_focus_handler(
                page=_FakePage(),
                drawer_visible=lambda: True,
                vm_available=lambda: True,
                request_catch_up=lambda: None,
            )
            is None
        )
        assert (
            _install_window_focus_handler(
                page=None,
                drawer_visible=lambda: True,
                vm_available=lambda: True,
                request_catch_up=lambda: None,
            )
            is None
        )

    def test_restore_window_event_handler(self) -> None:
        previous = object()
        window = _FakeWindow(on_event=object())
        page = _FakePageWithWindow(window)

        assert _restore_window_event_handler(page=page, previous=previous) is True
        assert window.on_event is previous
        assert _restore_window_event_handler(page=None, previous=previous) is False
        assert _restore_window_event_handler(page=_FakePage(), previous=previous) is False
