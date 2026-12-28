"""ui/egress_status_state.py 单测 (SEC-03 状态栏指示器信号源).

覆盖：
1. get_egress_status_state 单例语义（同对象）
2. notify_egress_count 更新 count（含 int 强转）
3. count 变化可被 Observable 订阅（value change 触发通知）
4. D09-12: 无 page 上下文（TaskManager 后台协程）时封送回 page 事件循环，
   不抛 ``RuntimeError: The context is not associated with any page``
5. D09-12/R21: 无 page 上下文且无可投递 page 时不丢计数（待落值补写）
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any, cast
from unittest.mock import MagicMock

import flet as ft
import pytest

from ui.egress_status_state import get_egress_status_state, notify_egress_count

pytestmark = pytest.mark.unit

# 有 page 上下文的哨兵（本模块不依赖 page 身份，只需 ContextVar 非空）
_SENTINEL_PAGE = cast(Any, MagicMock(name="sentinel_page"))


@pytest.fixture(autouse=True)
def _page_context() -> Iterator[None]:
    """默认置于 page 上下文：既有用例断言「就地更新」语义（封送路径由下行专测覆盖）。"""
    from flet.controls.context import _context_page

    token = _context_page.set(_SENTINEL_PAGE)
    yield
    _context_page.reset(token)


class _ContextPage:
    """最小 page 替身：``run_task`` 复刻 flet ``Page.run_task`` 的 context 传播。

    flet 实现（``flet/controls/page.py``）：先 ``_context_page.set(self)``，再
    ``asyncio.run_coroutine_threadsafe``；后者经 ``call_soon_threadsafe`` 复制调用方
    context，故投递出的任务内 ``ft.context.page`` 可用。
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.controls: list[Any] = [object()]
        self.scheduled: list[Any] = []

    def run_task(self, handler: Any, *args: Any) -> Any:
        from flet.controls.context import _context_page

        _context_page.set(cast(Any, self))
        future = asyncio.run_coroutine_threadsafe(handler(*args), self._loop)
        self.scheduled.append(future)
        return future


def _probe_page_context_on_notify(state: Any) -> tuple[list[BaseException], Any]:
    """订阅复刻 ``ObservableSubscription`` 的监听器（回调内取 ``ft.context.page``）。

    锁定版本 ``ObservableSubscription.__on_change`` → ``Component._schedule_update``
    内部读 ``context.page``，无 page 上下文即抛 RuntimeError；本探针让该失效路径可观测。
    """
    errors: list[BaseException] = []

    def _probe(_sender: Any, _field: Any) -> None:
        try:
            _ = ft.context.page
        except RuntimeError as exc:
            errors.append(exc)
            raise

    return errors, state.subscribe(_probe)


async def _drain(page: _ContextPage) -> None:
    """等待 page 替身投递的全部封送任务完成。"""
    await asyncio.gather(*(asyncio.wrap_future(future) for future in page.scheduled))


class TestEgressStatusState:
    def test_singleton_returns_same_instance(self) -> None:
        assert get_egress_status_state() is get_egress_status_state()

    def test_initial_count_zero(self) -> None:
        state = get_egress_status_state()
        state.count = 0
        assert state.count == 0

    def test_notify_updates_count(self) -> None:
        state = get_egress_status_state()
        notify_egress_count(3)
        assert state.count == 3
        notify_egress_count(5)
        assert state.count == 5

    def test_notify_coerces_int(self) -> None:
        state = get_egress_status_state()
        notify_egress_count("4")
        assert state.count == 4

    def test_count_change_notifies_subscriber(self) -> None:
        """值变化触发 Observable 通知（状态栏重渲染依赖）。

        ft.Observable.subscribe 回调签名 (sender, field)；收到任一通知即证明变更被发布。
        """
        state = get_egress_status_state()
        seen: list[object] = []
        dispose = state.subscribe(lambda _sender, _field: seen.append(_field))
        notify_egress_count(2)
        assert seen
        dispose()


class TestPageContextDispatch:
    """D09-12: 无 page 上下文直写 Observable 会抛 RuntimeError → 状态栏计数静默失灵。"""

    @pytest.mark.asyncio
    async def test_detached_task_notify_defers_write_without_runtime_error(self) -> None:
        """独立 task（无 page 上下文，同 TaskManager 后台协程）不抛错且最终落值。"""
        from flet.controls.context import _context_page

        loop = asyncio.get_running_loop()
        page = _ContextPage(loop)
        state = get_egress_status_state()
        errors, dispose = _probe_page_context_on_notify(state)
        token = _context_page.set(None)  # 模拟后台协程：当前 task 无 page 上下文
        try:

            async def _job() -> None:
                notify_egress_count(5, cast(Any, page))

            await asyncio.create_task(_job())  # 修复前：_notify 内抛 RuntimeError
            assert errors == []
            await _drain(page)
        finally:
            _context_page.reset(token)
            dispose()

        assert errors == []
        assert state.count == 5

    @pytest.mark.asyncio
    async def test_deferred_update_does_not_regress_newer_count(self) -> None:
        """乱序投递：封送任务晚于后续就地写入执行时，状态栏计数不得倒退。"""
        from flet.controls.context import _context_page

        loop = asyncio.get_running_loop()
        page = _ContextPage(loop)
        state = get_egress_status_state()
        token = _context_page.set(None)
        try:
            notify_egress_count(2, cast(Any, page))  # 后台协程：封送到 page 任务（排队中）
        finally:
            _context_page.reset(token)
        notify_egress_count(7)  # page 上下文内就地落地
        assert state.count == 7
        await _drain(page)
        assert state.count == 7

    def test_missing_page_defers_count_until_next_page_context(self) -> None:
        """无 page 上下文且无可投递 page 时不得静默丢弃计数（R21）。"""
        from flet.controls.context import _context_page

        state = get_egress_status_state()
        token = _context_page.set(None)
        try:
            notify_egress_count(9)  # 无 page 可投递 → 记录待落值
        finally:
            _context_page.reset(token)

        assert state.count == 0, "无 page 上下文不得写 Observable（会抛 RuntimeError）"
        notify_egress_count(3)  # 之后有 page 上下文时补写较大者
        assert state.count == 9
