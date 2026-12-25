"""ui/components/toast_manager.py 声明式重写契约守护测试 (Phase B.4).

验证维度（DoD）:
1. @ft.component 装饰（ToastCard / ToastManagerView）
2. 无命令式 API 残留（did_mount / .update() / page.overlay.append）
3. R2 CancelledError 传播（except 块必须 raise，cleanup 不吞没）
4. ToastManager 命令式 API 保留（show / stop_all / MAX_TOAST_COUNT）
5. stop_all 优雅停机（gather_for_shutdown_cleanup）

改造期策略（CLAUDE.md §3.3）: 混合态失败是已知技术债，本测试聚焦契约守护，
不验证运行时渲染行为（需 Flet 渲染管线，由集成测试覆盖）。
"""

# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import concurrent.futures
import inspect
import threading
import time
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import flet as ft
import pytest
from flet.components.component import Component
from flet.controls.base_control import BaseControl
from flet.controls.object_patch import ObjectPatch

from tests.unit.ui.component_renderer import (
    FakePage,
    make_component,
    render_once,
    run_mount_effects,
    run_unmount_effects,
)
from ui.components import toast_manager as tm_module
from ui.components.toast_manager import (
    COLLAPSED_MAX_LINES,
    LONG_TEXT_THRESHOLD,
    ToastCard,
    ToastData,
    ToastManager,
    ToastManagerView,
    _resolve_color,
    _resolve_icon,
    get_global_state,
)
from ui.theme import AppColors

pytestmark = pytest.mark.unit


# ============================================================================
# 0. page 上下文测试替身（D09-12: Observable 写入依赖 ft.context.page）
# ============================================================================


def _run_dispatched_inline(handler: Any, *args: Any) -> Any:
    """测试替身 ``page.run_task``：就地执行封送协程（不模拟事件循环与 page 上下文）。

    仅用于断言「最终入队」的同步语义；loop + page ContextVar 的真实封送语义由
    ``TestPageContextDispatch`` 的 ``_ContextPage`` 覆盖。
    """
    coro = handler(*args)
    try:
        coro.send(None)
    except StopIteration:
        return MagicMock()
    coro.close()
    raise AssertionError("封送协程意外挂起：本模块封送体应同步执行完毕")


def _make_page_with_inline_dispatch() -> Any:
    """构造 ``controls`` 非空且 ``run_task`` 就地执行的 page 替身。"""
    page = MagicMock()
    page.controls = [MagicMock()]
    page.run_task = _run_dispatched_inline
    return page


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


# ============================================================================
# 1. @ft.component 装饰契约
# ============================================================================


class TestDeclarativeContract:
    """验证 ToastCard / ToastManagerView 是 @ft.component 函数组件。"""

    def test_toast_card_is_component(self):
        """ToastCard 必须是 @ft.component 装饰的函数（非类）。"""
        assert hasattr(ToastCard, "__component_impl__"), (
            "ToastCard 必须是 @ft.component 函数组件（应有 __component_impl__ 属性）"
        )
        assert not isinstance(ToastCard, type), "ToastCard 不能是类"

    def test_toast_manager_view_is_component(self):
        """ToastManagerView 必须是 @ft.component 装饰的函数。"""
        assert hasattr(ToastManagerView, "__component_impl__"), "ToastManagerView 必须是 @ft.component 函数组件"
        assert not isinstance(ToastManagerView, type), "ToastManagerView 不能是类"

    def test_toast_manager_not_ft_control_subclass(self):
        """ToastManager 不能继承 ft.Control（普通管理类）。"""
        assert not issubclass(ToastManager, ft.Control), "ToastManager 不能继承 ft.Control"

    def test_toast_data_is_dataclass(self):
        """ToastData 必须是 dataclass（不可变数据载体）。"""
        assert hasattr(ToastData, "__dataclass_fields__"), "ToastData 必须是 dataclass"

    def test_toast_manager_state_is_observable(self):
        """ToastManagerState 必须继承 ft.Observable（声明式状态源）。"""
        assert issubclass(tm_module.ToastManagerState, ft.Observable), "ToastManagerState 必须继承 ft.Observable"


# ============================================================================
# 2. 无命令式 API 残留
# ============================================================================


class TestNoImperativeAPI:
    """验证 toast_manager.py 中无命令式 API 残留（DoD grep 验收）。"""

    @pytest.fixture
    def source(self):
        return inspect.getsource(tm_module)

    def test_no_did_mount(self, source):
        """不能有 did_mount（改用 use_effect）。"""
        assert "did_mount" not in source, "did_mount 必须移除（改用 use_effect）"

    def test_no_update_call(self, source):
        """不能有 .update() 调用（声明式自动渲染）。"""
        assert ".update()" not in source, ".update() 必须移除（声明式组件由框架自动渲染）"

    def test_no_page_overlay_append(self, source):
        """不能有 page.overlay.append（消费方负责挂载）。"""
        assert "page.overlay.append" not in source, "page.overlay.append 必须移除（消费方负责挂载 ToastManagerView）"

    def test_no_class_ft_container(self, source):
        """不能有 class XXX(ft.Container)（ToastCard 必须是函数组件）。"""
        # 排除文档字符串中的描述
        code_lines = [line for line in source.splitlines() if not line.strip().startswith(("#", '"', "'"))]
        code = "\n".join(code_lines)
        assert "class ToastCard(ft.Container)" not in code, (
            "ToastCard 不能是 ft.Container 子类（必须是 @ft.component 函数）"
        )
        assert "class ToastManager(ft.Container)" not in code, "ToastManager 不能是 ft.Container 子类"

    def test_no_self_update(self, source):
        """不能有 self.update() 调用。"""
        assert "self.update()" not in source, "self.update() 必须移除"


# ============================================================================
# 3. R2 CancelledError 传播
# ============================================================================


class TestR2CancelledErrorPropagation:
    """验证 R2 CancelledError 传播（CLAUDE.md §3 红线 R2）。"""

    @pytest.fixture
    def source(self):
        return inspect.getsource(tm_module)

    def test_no_swallowed_cancelled_error(self, source):
        """except asyncio.CancelledError 块必须重新 raise。

        R2 红线：吞没 CancelledError 必须重新 raise 以配合优雅停机。
        本测试扫描所有 ``except asyncio.CancelledError`` 块，检查后续 5 行内
        是否有 ``raise``。
        """
        lines = source.splitlines()
        for i, line in enumerate(lines):
            if "except asyncio.CancelledError" in line:
                following = "\n".join(lines[i : i + 6])
                assert "raise" in following, f"except asyncio.CancelledError 必须重新 raise（行 {i + 1}）：{line}"

    def test_run_timer_raises_cancelled_error(self, source):
        """_run_timer 中 except asyncio.CancelledError 必须 raise（R2）。"""
        # 找到 _run_timer 函数体
        assert "except asyncio.CancelledError" in source, "_run_timer 必须捕获 CancelledError 以便日志记录后重新抛出"
        # 验证 except 块后有 raise
        lines = source.splitlines()
        for i, line in enumerate(lines):
            if "except asyncio.CancelledError" in line:
                following = "\n".join(lines[i : i + 6])
                assert "raise" in following, "except asyncio.CancelledError 块必须包含 raise（R2 红线）"

    def test_cleanup_awaits_cancelled_task(self, source):
        """use_effect cleanup 必须等待 task 取消完成（R2 CancelledError 传播）。"""
        # cleanup 中必须 await task（通过 gather_for_shutdown_cleanup）
        assert "gather_for_shutdown_cleanup" in source, (
            "cleanup 必须使用 gather_for_shutdown_cleanup 等待 task 取消完成"
        )

    def test_stop_all_uses_gather_for_shutdown(self, source):
        """stop_all 必须使用 gather_for_shutdown_cleanup（优雅停机）。"""
        assert "gather_for_shutdown_cleanup" in source, "stop_all 必须使用 gather_for_shutdown_cleanup（R2 + 优雅停机）"

    def test_no_bare_except_cancelled_error_pass(self, source):
        """不能有 ``except asyncio.CancelledError: pass`` 吞没模式。"""
        lines = source.splitlines()
        for i, line in enumerate(lines):
            if "except asyncio.CancelledError" in line:
                # 检查后续 3 行内不能有单独的 pass（无 raise）
                following = "\n".join(lines[i : i + 4])
                if "pass" in following and "raise" not in following:
                    pytest.fail(f"except asyncio.CancelledError 不能用 pass 吞没（行 {i + 1}）")


# ============================================================================
# 4. ToastManager 命令式 API 保留
# ============================================================================


class TestToastManagerAPI:
    """验证 ToastManager 命令式 API 保留（消费方兼容性）。"""

    def test_show_method_exists(self):
        assert hasattr(ToastManager, "show"), "ToastManager.show 必须保留"

    def test_stop_all_method_exists(self):
        assert hasattr(ToastManager, "stop_all"), "ToastManager.stop_all 必须保留"

    def test_max_toast_count_exists(self):
        assert hasattr(ToastManager, "MAX_TOAST_COUNT"), "ToastManager.MAX_TOAST_COUNT 必须保留"
        assert ToastManager.MAX_TOAST_COUNT == 5

    def test_init_accepts_page(self):
        """__init__ 接受 page 参数（main.py 兼容）。"""
        page = MagicMock()
        manager = ToastManager(page)
        assert manager.page is page

    def test_init_accepts_none(self):
        manager = ToastManager(None)
        assert manager.page is None


# ============================================================================
# 4B. ToastManager 无状态化 (review05-E15 / R15)
# ============================================================================


class TestToastManagerStateless:
    """E15: ToastManager 去事实单例化，不再持有实例级可变状态。

    进程级可变状态（_next_id/_is_stopping/队列）驻留模块级并可由
    ``_reset_state_for_test`` 重置，实例仅保留 ``page`` 依赖引用。
    """

    def _make_page(self):
        return _make_page_with_inline_dispatch()

    def test_instance_holds_no_mutable_state(self):
        """实例不应有 _next_id/_is_stopping/_lock 等可变状态属性 (E15 无状态化)。"""
        manager = ToastManager(self._make_page())
        assert not hasattr(manager, "_next_id")
        assert not hasattr(manager, "_is_stopping")
        assert not hasattr(manager, "_lock")
        assert hasattr(manager, "page")  # 唯一保留的是 page 依赖引用

    def test_module_show_accepts_explicit_page(self):
        """模块级 show(page, ...) 显式依赖 page，添加 toast 到全局 state。"""
        page = self._make_page()
        tm_module.show(page, "explicit message", toast_type="info")

        state = get_global_state()
        assert len(state.toasts) == 1
        assert state.toasts[0].message == "explicit message"

    def test_instances_share_module_level_state(self):
        """不同实例与模块级函数共用同一队列/计数器（不残留各自实例状态）。"""
        page = self._make_page()
        ToastManager(page).show("a")
        ToastManager(page).show("b")
        tm_module.show(page, "c")  # 与实例路径共用同一队列/计数器

        state = get_global_state()
        assert len(state.toasts) == 3
        ids = [t.id for t in state.toasts]
        assert len(set(ids)) == 3  # id 全局唯一
        assert ids == [1, 2, 3]

    def test_reset_state_for_test_resets_counters(self):
        """_reset_state_for_test 重置 _next_id/_is_stopping，避免跨测试残留 (R7)。"""
        page = self._make_page()
        tm_module.show(page, "x")
        tm_module._is_stopping = True
        assert tm_module._next_id == 1
        assert tm_module._is_stopping is True

        tm_module._reset_state_for_test()
        assert tm_module._next_id == 0
        assert tm_module._is_stopping is False

    def test_module_show_ignores_stopping(self):
        """模块级 show 在 _is_stopping 时静默忽略。"""
        page = self._make_page()
        tm_module._is_stopping = True
        tm_module.show(page, "should not appear")
        state = get_global_state()
        assert len(state.toasts) == 0


# ============================================================================
# 5.0 并发阶段闸门（仅测试用）：可观察锁包装 + 状态快照钩子
# ============================================================================
# 目的：不修改生产实现，用事件把 show/remove 的交错点钉死为
# remove 读旧快照 → show 尝试写入 → remove 写回旧快照。
# 所有等待均有上界；worker 异常经 future.result() 传回主线程。

_STAGE_TIMEOUT = 5.0


class _StageGate:
    """记录 show/remove 的到达阶段与锁获取决策（仅测试用）。"""

    def __init__(self) -> None:
        self.remove_thread: threading.Thread | None = None
        self.show_thread: threading.Thread | None = None
        self.remove_snapshot_read = threading.Event()
        self.show_lock_decision = threading.Event()
        self.show_acquired_without_remove = False
        self.show_wrote = threading.Event()
        self.violation = False


class _SnapshotProxy:
    """转发真实 ToastManagerState，并在 toasts 读/写上挂阶段钩子（仅测试用）。"""

    def __init__(self, real_state: Any, gate: _StageGate) -> None:
        self._real = real_state
        self._gate = gate

    @property
    def toasts(self) -> list[ToastData]:
        snapshot = self._real.toasts
        if threading.current_thread() is self._gate.remove_thread:
            self._gate.remove_snapshot_read.set()
            if not self._gate.show_lock_decision.wait(_STAGE_TIMEOUT):
                raise AssertionError("show worker 未在超时内尝试获取 _mutation_lock")
            if self._gate.show_acquired_without_remove:
                self._gate.violation = True
                if not self._gate.show_wrote.wait(_STAGE_TIMEOUT):
                    raise AssertionError("show worker 在移除临界区内未于超时前完成写入")
        return snapshot

    @toasts.setter
    def toasts(self, value: list[ToastData]) -> None:
        self._real.toasts = value
        if threading.current_thread() is self._gate.show_thread:
            self._gate.show_wrote.set()


class _ObservableMutationLock:
    """包装真实 _mutation_lock，记录 show 侧是否在 remove 临界区内取得锁（仅测试用）。

    不改变互斥语义：show 先非阻塞探测（仅用于判定 remove 是否持锁），探测失败
    后仍按阻塞方式获取；remove 侧直接阻塞获取。
    """

    def __init__(self, inner: Any, gate: _StageGate) -> None:
        self._inner = inner
        self._gate = gate

    def __enter__(self) -> "_ObservableMutationLock":
        if threading.current_thread() is self._gate.show_thread:
            acquired = self._inner.acquire(blocking=False)
            self._gate.show_acquired_without_remove = acquired
            self._gate.show_lock_decision.set()
            if not acquired:
                self._inner.acquire()
        else:
            self._inner.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self._inner.release()
        return False


def _run_remove_worker(gate: _StageGate, toast_id: int) -> None:
    """remove worker：先登记线程身份，再走生产 `_remove_toast`。"""
    gate.remove_thread = threading.current_thread()
    tm_module._remove_toast(toast_id)


def _run_show_worker(manager: ToastManager, gate: _StageGate) -> None:
    """show worker：等 remove 读取旧快照后才尝试追加，确保交错由 remove 先发起。"""
    gate.show_thread = threading.current_thread()
    if not gate.remove_snapshot_read.wait(_STAGE_TIMEOUT):
        raise AssertionError("remove worker 未在超时内读取快照")
    manager.show("B")


# ============================================================================
# 5. show() 行为契约
# ============================================================================


class TestShowBehavior:
    """验证 show() 行为契约。"""

    def _make_page(self):
        return _make_page_with_inline_dispatch()

    def test_show_adds_toast_to_state(self):
        """show() 应将 toast 添加到全局 state。"""
        page = self._make_page()
        manager = ToastManager(page)
        manager.show("test message", toast_type="info")

        state = get_global_state()
        assert len(state.toasts) == 1
        assert state.toasts[0].message == "test message"
        assert state.toasts[0].duration == 10

    def test_show_respects_max_count(self):
        """show() 应限制最大 toast 数量。"""
        page = self._make_page()
        manager = ToastManager(page)
        for i in range(ToastManager.MAX_TOAST_COUNT + 3):
            manager.show(f"message {i}")

        state = get_global_state()
        assert len(state.toasts) == ToastManager.MAX_TOAST_COUNT

    def test_show_removes_oldest_when_exceeds_max(self):
        """超过最大数量时移除最旧的 toast。"""
        page = self._make_page()
        manager = ToastManager(page)
        manager.show("oldest")
        for i in range(ToastManager.MAX_TOAST_COUNT):
            manager.show(f"toast {i}")

        state = get_global_state()
        assert all(t.message != "oldest" for t in state.toasts)

    def test_show_does_nothing_when_stopping(self):
        """stop_all 后 show() 不应添加 toast。"""
        page = self._make_page()
        manager = ToastManager(page)
        tm_module._is_stopping = True  # E15: 停止标志现为模块级
        manager.show("should not appear")

        state = get_global_state()
        assert len(state.toasts) == 0

    def test_show_does_nothing_without_page(self):
        """无 page 时 show() 不应添加 toast。"""
        manager = ToastManager(None)
        manager.show("should not appear")

        state = get_global_state()
        assert len(state.toasts) == 0

    def test_show_does_nothing_with_empty_controls(self):
        """page.controls 为空时 show() 不应添加 toast（防御 Flet 崩溃）。"""
        page = MagicMock()
        page.controls = []
        manager = ToastManager(page)
        manager.show("should not appear")

        state = get_global_state()
        assert len(state.toasts) == 0

    def test_show_different_types(self):
        """show() 支持不同 toast_type。"""
        page = self._make_page()
        manager = ToastManager(page)
        manager.show("success", toast_type="success")
        manager.show("error", toast_type="error")
        manager.show("warning", toast_type="warning")
        manager.show("info", toast_type="info")

        state = get_global_state()
        assert len(state.toasts) == 4

    def test_show_assigns_unique_ids(self):
        """show() 应分配唯一 id。"""
        page = self._make_page()
        manager = ToastManager(page)
        manager.show("a")
        manager.show("b")
        manager.show("c")

        state = get_global_state()
        ids = [t.id for t in state.toasts]
        assert len(ids) == 3
        assert len(set(ids)) == 3  # 唯一

    def test_concurrent_show_conserves_count_and_serial_remove(self):
        """并发 show 保持数量/ID 守恒；remove 在线程池全部退出后串行执行。

        范围说明：本用例只覆盖多线程 show 的数量/ID 守恒（barrier 同时起跑）
        及线程池退出后的单线程 remove；不覆盖 show 与 remove 并发读改写的交错，
        后者由 ``test_controlled_show_remove_interleaving_keeps_new_toast``
        以受控顺序（非概率交错）覆盖。
        """
        page = self._make_page()
        manager = ToastManager(page)
        threads = 16
        barrier = threading.Barrier(threads)
        with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as pool:
            futures = [pool.submit(lambda i=i: (barrier.wait(), manager.show(f"m{i}"))) for i in range(threads)]
            for fut in futures:
                fut.result(timeout=10)

        state = get_global_state()
        assert len(state.toasts) == min(threads, ToastManager.MAX_TOAST_COUNT)
        # 同锁下 id 自增 1..16，超限裁剪后保留最大的 MAX_TOAST_COUNT 个 id
        retained_ids = sorted(t.id for t in state.toasts)
        assert retained_ids == list(range(threads - ToastManager.MAX_TOAST_COUNT + 1, threads + 1))

        first_id = state.toasts[0].id
        tm_module._remove_toast(first_id)
        state = get_global_state()
        assert len(state.toasts) == min(threads, ToastManager.MAX_TOAST_COUNT) - 1
        assert all(t.id != first_id for t in state.toasts)

    def test_controlled_show_remove_interleaving_keeps_new_toast(self, monkeypatch):
        """受控交错：remove 读旧快照 [A] 与 show 追加 B 之间不得发生读改写覆盖。

        初始队列 [A]（低于 MAX_TOAST_COUNT，避开裁剪），show worker 等 remove
        读取快照后才尝试写入。共享 _mutation_lock 下 show 必须在 remove 的
        读改写临界区外提交，最终队列只剩 [B]：A 被移除、B 不丢；若 remove
        未持锁，show 会在其临界区内取得锁并留下 violation 证据。
        """
        page = self._make_page()
        manager = ToastManager(page)
        manager.show("A")
        real_state = get_global_state()
        assert [t.message for t in real_state.toasts] == ["A"]
        removed_id = real_state.toasts[0].id

        gate = _StageGate()
        proxy = _SnapshotProxy(real_state, gate)
        inner_lock = tm_module._mutation_lock

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(tm_module, "_mutation_lock", _ObservableMutationLock(inner_lock, gate))
            patch_ctx.setattr(tm_module, "get_global_state", lambda: proxy)
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                remove_future = pool.submit(_run_remove_worker, gate, removed_id)
                show_future = pool.submit(_run_show_worker, manager, gate)
                try:
                    remove_future.result(timeout=_STAGE_TIMEOUT * 2)
                    show_future.result(timeout=_STAGE_TIMEOUT * 2)
                finally:
                    # 任何分支失败都释放闸门，保证两个 worker 有界退出
                    gate.remove_snapshot_read.set()
                    gate.show_lock_decision.set()
                    gate.show_wrote.set()
                    pool.shutdown(wait=True)

        state = get_global_state()
        assert gate.show_acquired_without_remove is False, "show 不得在 remove 的读改写临界区内取得锁"
        assert gate.violation is False, "show 不得在 remove 临界区内提交新快照"
        assert [t.message for t in state.toasts] == ["B"]
        assert all(t.id != removed_id for t in state.toasts)


# ============================================================================
# 5B. D09-12: 无 page 上下文时 Observable 写入封送回 page 事件循环
# ============================================================================


class TestPageContextDispatch:
    """D09-12: 工作线程调用 show() 时，队列写入须封送回 page 上下文。

    机理（flet 锁定版本只读源码）：``Observable._notify`` → 订阅者
    ``ObservableSubscription.__on_change`` → ``Component._schedule_update`` 内读
    ``ft.context.page``；工作线程 / 后台协程无该 ContextVar 时抛
    ``RuntimeError: The context is not associated with any page``，异常冒泡到
    ``page.toast.show`` 调用方。
    """

    @pytest.mark.asyncio
    async def test_show_from_worker_thread_does_not_raise_and_enqueues(self) -> None:
        """工作线程 show()：不抛 RuntimeError，且封送任务内完成入队。"""
        loop = asyncio.get_running_loop()
        page = _ContextPage(loop)
        state = get_global_state()
        errors, dispose = _probe_page_context_on_notify(state)
        try:
            await asyncio.to_thread(ToastManager(page).show, "worker toast")
            assert errors == []
            await _drain(page)
        finally:
            dispose()

        assert errors == []
        assert [t.message for t in state.toasts] == ["worker toast"]
        assert len(page.scheduled) == 1, "无 page 上下文时必须经 page.run_task 封送"

    @pytest.mark.asyncio
    async def test_show_from_worker_thread_keeps_max_count(self) -> None:
        """工作线程连续 show()：封送后仍按 MAX_TOAST_COUNT 裁剪最旧 toast。"""
        loop = asyncio.get_running_loop()
        page = _ContextPage(loop)
        manager = ToastManager(page)
        max_count = ToastManager.MAX_TOAST_COUNT
        for index in range(max_count + 2):
            await asyncio.to_thread(manager.show, f"m{index}")
        await _drain(page)

        state = get_global_state()
        assert [t.message for t in state.toasts] == [f"m{i}" for i in range(2, max_count + 2)]

    def test_show_in_page_context_writes_immediately(self) -> None:
        """有 page 上下文（UI 事件 / 组件上下文）时保持既有就地写语义，不走封送。"""
        from flet.controls.context import _context_page

        page = MagicMock()
        page.controls = [object()]
        state = get_global_state()
        errors, dispose = _probe_page_context_on_notify(state)
        token = _context_page.set(cast(Any, page))
        try:
            ToastManager(page).show("immediate")
        finally:
            _context_page.reset(token)
            dispose()

        assert errors == []
        assert [t.message for t in state.toasts] == ["immediate"]
        assert not page.run_task.called, "page 上下文内不得再绕道 page.run_task"


# ============================================================================
# 6. stop_all 优雅停机
# ============================================================================


class TestStopAll:
    """验证 stop_all 优雅停机契约。"""

    def _make_page(self):
        return _make_page_with_inline_dispatch()

    @pytest.mark.asyncio
    async def test_stop_all_clears_toasts(self):
        """stop_all 应清空 toast 队列。"""
        page = self._make_page()
        manager = ToastManager(page)
        manager.show("a")
        manager.show("b")

        await manager.stop_all()

        state = get_global_state()
        assert len(state.toasts) == 0

    @pytest.mark.asyncio
    async def test_stop_all_sets_stopping_flag(self):
        """stop_all 应设置 _is_stopping 标志。"""
        page = self._make_page()
        manager = ToastManager(page)

        await manager.stop_all()

        assert tm_module._is_stopping is True  # E15: 停止标志现为模块级

    @pytest.mark.asyncio
    async def test_stop_all_is_idempotent(self):
        """stop_all 应幂等（可多次调用）。"""
        page = self._make_page()
        manager = ToastManager(page)

        await manager.stop_all()
        await manager.stop_all()

        assert tm_module._is_stopping is True  # E15: 停止标志现为模块级

    @pytest.mark.asyncio
    async def test_stop_all_cancels_active_tasks(self):
        """stop_all 应取消所有活动任务。"""
        page = self._make_page()
        manager = ToastManager(page)

        async def long_running():
            try:
                await asyncio.sleep(100)
            except asyncio.CancelledError:
                raise  # R2

        task = asyncio.create_task(long_running())
        tm_module._register_task(task)

        await manager.stop_all()

        assert task.done()
        assert task.cancelled()

    @pytest.mark.asyncio
    async def test_stop_all_no_tasks_no_error(self):
        """无活动任务时 stop_all 不应报错。"""
        page = self._make_page()
        manager = ToastManager(page)

        await manager.stop_all()  # 不应抛出

        assert tm_module._is_stopping is True  # E15: 停止标志现为模块级

    @pytest.mark.asyncio
    async def test_stop_all_cancels_awaits_concurrent_future(self):
        """stop_all 应取消并等待被追踪的 concurrent.futures.Future（关机不再遗留孤儿）。"""
        page = self._make_page()
        manager = ToastManager(page)

        fut = concurrent.futures.Future()
        tm_module._register_task(fut)
        assert fut in tm_module._active_tasks

        await manager.stop_all()  # 不应抛出

        assert fut.done() and fut.cancelled()


# ============================================================================
# 7. _register_task 任务追踪
# ============================================================================


class TestRegisterTask:
    """验证 _register_task 任务追踪契约。"""

    def test_register_task_ignores_none(self):
        """_register_task(None) 应静默忽略。"""
        tm_module._register_task(None)  # 不应抛出
        assert len(tm_module._active_tasks) == 0

    def test_register_task_ignores_invalid_type(self):
        """_register_task 对非 Task/Future 类型应静默忽略。"""
        tm_module._register_task("not a task")  # type: ignore[arg-type]
        assert len(tm_module._active_tasks) == 0

    @pytest.mark.asyncio
    async def test_register_task_auto_cleans_on_done(self):
        """任务完成后应自动从 _active_tasks 移除。"""
        task = asyncio.create_task(asyncio.sleep(0))
        tm_module._register_task(task)

        assert task in tm_module._active_tasks

        await task
        # done_callback 异步触发，等待事件循环
        await asyncio.sleep(0.01)

        assert task not in tm_module._active_tasks

    def test_register_task_accepts_concurrent_future(self):
        """_register_task 应接受并追踪真实 concurrent.futures.Future，完成后自动移除。

        呼应 P0-1 同根因修复：toast 定时任务（page.run_task 返回的 concurrent future）
        必须被追踪（此前被 isinstance 检查拒绝成孤儿）。
        """
        fut = concurrent.futures.Future()
        tm_module._register_task(fut)

        assert fut in tm_module._active_tasks

        fut.set_result(None)
        # concurrent future 的 done 回调在线程池线程触发，带超时轮询等待移除
        for _ in range(100):
            if fut not in tm_module._active_tasks:
                break
            time.sleep(0.01)
        assert fut not in tm_module._active_tasks


# ============================================================================
# 8. _resolve_color / _resolve_icon 模块级函数
# ============================================================================


class TestResolveIcon:
    """验证 _resolve_icon 4 种 type + 未知 fallback (F04: 图标与颜色名分离)."""

    def test_info_type(self):
        """info type → Icons.INFO。"""
        assert _resolve_icon("info") == ft.Icons.INFO

    def test_success_type(self):
        """success type → Icons.CHECK_CIRCLE。"""
        assert _resolve_icon("success") == ft.Icons.CHECK_CIRCLE

    def test_warning_type(self):
        """warning type → Icons.WARNING。"""
        assert _resolve_icon("warning") == ft.Icons.WARNING

    def test_error_type(self):
        """error type → Icons.ERROR。"""
        assert _resolve_icon("error") == ft.Icons.ERROR

    def test_unknown_type_falls_back_to_info(self):
        """未知 type → fallback 到 info。"""
        assert _resolve_icon("unknown") == ft.Icons.INFO


class TestResolveColor:
    """验证 _resolve_color 4 种 type + 未知 fallback (F04: 渲染时读取当期主题色)."""

    def test_info_type(self):
        """info type → AppColors.INFO。"""
        assert _resolve_color("info") == AppColors.INFO

    def test_success_type(self):
        """success type → AppColors.SUCCESS。"""
        assert _resolve_color("success") == AppColors.SUCCESS

    def test_warning_type(self):
        """warning type → AppColors.WARNING。"""
        assert _resolve_color("warning") == AppColors.WARNING

    def test_error_type(self):
        """error type → AppColors.ERROR。"""
        assert _resolve_color("error") == AppColors.ERROR

    def test_unknown_type_falls_back_to_info(self):
        """未知 type → fallback 到 info。"""
        assert _resolve_color("unknown") == AppColors.INFO


# ============================================================================
# 9. ToastManager._remove_toast 覆盖 (205-207)
# ============================================================================


class TestToastManagerRemoveToast:
    """ToastManager._remove_toast 行为测试。"""

    def _make_page(self):
        return _make_page_with_inline_dispatch()

    def test_remove_toast_removes_specified(self):
        """_remove_toast 从 state 中移除指定 id 的 toast。"""
        page = self._make_page()
        manager = ToastManager(page)
        manager.show("toast 1")
        manager.show("toast 2")

        state = get_global_state()
        toast_id_to_remove = state.toasts[0].id
        manager._remove_toast(toast_id_to_remove)

        state = get_global_state()
        assert len(state.toasts) == 1
        assert all(t.id != toast_id_to_remove for t in state.toasts)

    def test_remove_toast_nonexistent_id_no_error(self):
        """_remove_toast 不存在的 id 不报错 (无副作用)。"""
        page = self._make_page()
        manager = ToastManager(page)
        manager.show("toast 1")

        manager._remove_toast(999)  # 不存在的 id

        state = get_global_state()
        assert len(state.toasts) == 1


# ============================================================================
# 10. ToastCard 组件运行时测试基础设施
# ============================================================================


def _make_fake_page() -> FakePage:
    """创建带 run_task 的 fake page。"""
    page = FakePage()
    page.run_task = MagicMock(return_value=MagicMock())  # type: ignore[method-assign]
    return page


def _make_toast(message: str = "test", duration: int = 10) -> ToastData:
    """构造测试用 ToastData。"""
    return ToastData(id=1, message=message, icon=ft.Icons.INFO, toast_type="info", duration=duration)


def _walk_all_controls(root: Any) -> list[Any]:
    """递归返回所有 ft.Control (含 Component 子组件内的控件)。"""
    found: list[Any] = []
    visited: set[int] = set()

    def _walk(c: Any) -> None:
        if id(c) in visited:
            return
        visited.add(id(c))
        if isinstance(c, ft.Control):
            found.append(c)
            for attr in ("controls", "content"):
                children = getattr(c, attr, None)
                if isinstance(children, list):
                    for x in children:
                        if x is not None:
                            _walk(x)
                elif children is not None:
                    _walk(children)
        if isinstance(c, Component):
            for v in list(c.args) + list(c.kwargs.values()):
                if v is not None:
                    _walk(v)

    _walk(root)
    return found


def _get_close_button(container: ft.Container) -> ft.IconButton:
    """获取 CLOSE 按钮 (_on_dismiss_click 绑定)。"""
    for ctrl in _walk_all_controls(container):
        if isinstance(ctrl, ft.IconButton) and ctrl.icon == ft.Icons.CLOSE:
            return ctrl
    raise AssertionError("CLOSE IconButton not found")


def _get_expand_button(container: ft.Container) -> ft.IconButton | None:
    """获取展开按钮 (长文本时存在)。"""
    for ctrl in _walk_all_controls(container):
        if isinstance(ctrl, ft.IconButton) and ctrl.icon in (
            ft.Icons.KEYBOARD_ARROW_DOWN,
            ft.Icons.KEYBOARD_ARROW_UP,
        ):
            return ctrl
    return None


def _get_text_control(container: ft.Container) -> ft.Text:
    """获取 ToastCard 中的 Text 控件。"""
    for ctrl in _walk_all_controls(container):
        if isinstance(ctrl, ft.Text):
            return ctrl
    raise AssertionError("Text control not found")


def _invoke(handler: Any, *args: Any) -> None:
    """调用 Flet event handler (pyright safe, 绕过 Optional/CallIssue)。"""
    handler(*args)


# ============================================================================
# 11. ToastCard.setup 生命周期测试
# ============================================================================


class TestToastCardSetup:
    """ToastCard.setup: page None 早返回 / run_task 启动 / _register_task 调用。"""

    def test_setup_page_none_returns_early_source_guard(self):
        """page=None (ft.context.page 抛 RuntimeError) 时 setup 早返回 (源码守护)。

        运行时限制: flet 内部 ``_schedule_effect`` 也依赖 ``context.page.session``,
        无法用 FakeSession 在 page=None 上下文下触发 setup。
        用源码守护验证 try/except RuntimeError + if page is None: return。
        """
        source = inspect.getsource(tm_module)
        # 验证 setup 有 try/except RuntimeError + if page is None: return
        assert "try:" in source
        assert "except RuntimeError:" in source
        assert "if page is None:" in source

    def test_setup_starts_timer_via_run_task(self):
        """page 可用时 setup 调用 page.run_task(_run_timer) 启动 timer。"""
        page = _make_fake_page()
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)

        assert page.run_task.called
        handler = page.run_task.call_args.args[0]
        assert inspect.iscoroutinefunction(handler)

    def test_setup_registers_task(self):
        """setup 调用 _register_task 注册 run_task 返回的 task。"""
        page = _make_fake_page()
        mock_task = MagicMock()  # run_task 返回的 task 对象
        page.run_task = MagicMock(return_value=mock_task)  # type: ignore[method-assign]
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())

        with patch("ui.components.toast_manager._register_task") as mock_register:
            run_mount_effects(component, page=page)
            mock_register.assert_called_once_with(mock_task)


# ============================================================================
# 12. ToastCard._run_timer 倒计时逻辑测试 (含 R2 守卫)
# ============================================================================


class TestToastCardRunTimer:
    """ToastCard._run_timer: 倒计时完成 / hover 暂停 / expand 暂停 / R2 CancelledError raise / 异常 logger.debug。"""

    def _get_handler(self, page: FakePage) -> Any:
        """从 page.run_task 调用中提取 _run_timer 协程函数。"""
        assert page.run_task.called, "page.run_task 未被调用"
        return page.run_task.call_args.args[0]

    @pytest.mark.asyncio
    async def test_run_timer_completes_and_calls_on_dismiss(self):
        """倒计时完成 → set_is_dismissing(True) → on_dismiss(data.id)。"""
        page = _make_fake_page()
        on_dismiss = MagicMock()
        toast = _make_toast(duration=1)
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)
        handler = self._get_handler(page)

        async def fake_sleep(_t: float) -> None:
            pass

        with patch("asyncio.sleep", fake_sleep):
            await handler()

        on_dismiss.assert_called_once_with(toast.id)

    @pytest.mark.asyncio
    async def test_run_timer_pauses_on_hover(self):
        """hover 时倒计时暂停 (remaining 不减少, on_dismiss 未调用)。"""
        page = _make_fake_page()
        on_dismiss = MagicMock()
        toast = _make_toast(duration=1)
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)
        handler = self._get_handler(page)

        # 在 _run_timer 执行前触发 hover → hovered_ref.current=True
        container = render_once(component)
        e = MagicMock()
        e.data = "true"
        _invoke(container.on_hover, e)
        render_once(component)  # 同步 hovered_ref

        # hover 后 remaining 不减少, while 循环无限执行, 用 CancelledError 终止
        call_count = [0]

        async def fake_sleep(_t: float) -> None:
            call_count[0] += 1
            if call_count[0] > 30:
                raise asyncio.CancelledError()

        with patch("asyncio.sleep", fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await handler()

        # 倒计时未完成 → on_dismiss 未被调用
        on_dismiss.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_timer_pauses_on_expand(self):
        """expand 时倒计时暂停。"""
        page = _make_fake_page()
        on_dismiss = MagicMock()
        toast = _make_toast(message="x" * (LONG_TEXT_THRESHOLD + 1), duration=1)
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)
        handler = self._get_handler(page)

        # 触发 expand → expanded_ref.current=True
        container = render_once(component)
        expand_btn = _get_expand_button(container)
        assert expand_btn is not None
        _invoke(expand_btn.on_click, MagicMock())
        render_once(component)

        call_count = [0]

        async def fake_sleep(_t: float) -> None:
            call_count[0] += 1
            if call_count[0] > 30:
                raise asyncio.CancelledError()

        with patch("asyncio.sleep", fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await handler()

        on_dismiss.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_timer_raises_cancelled_error(self):
        """R2: _run_timer 中 CancelledError 必须重新 raise (不被 except Exception 吞没)。"""
        page = _make_fake_page()
        on_dismiss = MagicMock()
        toast = _make_toast(duration=10)
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)
        handler = self._get_handler(page)

        async def fake_sleep(_t: float) -> None:
            raise asyncio.CancelledError()

        with patch("asyncio.sleep", fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await handler()

        on_dismiss.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_timer_logs_other_exceptions(self):
        """其他异常被 except 捕获, logger.debug 记录, 不抛出。"""
        page = _make_fake_page()
        on_dismiss = MagicMock()
        toast = _make_toast(duration=10)
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)
        handler = self._get_handler(page)

        async def fake_sleep(_t: float) -> None:
            raise RuntimeError("unexpected")

        with (
            patch("asyncio.sleep", fake_sleep),
            patch.object(tm_module, "logger") as mock_logger,
        ):
            # 不应抛出 (except Exception 捕获)
            await handler()
            mock_logger.debug.assert_called_once()

        on_dismiss.assert_not_called()


# ============================================================================
# 13. ToastCard.cleanup 卸载时任务清理测试
# ============================================================================


class TestToastCardCleanup:
    """ToastCard.cleanup: task None 早返回 / task.done 跳过 cancel / gather 调用。

    注意: cleanup 是 async 函数, FakeSession.schedule_effect 会用新事件循环运行它。
    因此测试本身不需要 @pytest.mark.asyncio (避免与 FakeSession 事件循环冲突)。
    """

    def test_cleanup_task_none_returns_early(self):
        """task=None 时 cleanup 早返回, 不调用 gather_for_shutdown_cleanup。

        通过 page.run_task 返回 None 让 setup 中 task_ref.current=None。
        """
        page = _make_fake_page()
        page.run_task = MagicMock(return_value=None)  # type: ignore[method-assign]
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)

        with patch("ui.components.toast_manager.gather_for_shutdown_cleanup", new_callable=AsyncMock) as mock_gather:
            run_unmount_effects(component)
            mock_gather.assert_not_called()

    def test_cleanup_task_done_skips_cancel(self):
        """task.done()=True 时跳过 cancel 调用。"""
        page = _make_fake_page()
        mock_task = MagicMock()
        mock_task.done.return_value = True
        mock_task.cancel = MagicMock()
        page.run_task = MagicMock(return_value=mock_task)  # type: ignore[method-assign]
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)

        async def _fake_gather(*_args: Any) -> list[Any]:
            return []

        with patch("ui.components.toast_manager.gather_for_shutdown_cleanup", _fake_gather):
            run_unmount_effects(component)
            mock_task.cancel.assert_not_called()

    def test_cleanup_cancels_active_task(self):
        """task 未 done 时调用 cancel。"""
        page = _make_fake_page()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        mock_task.cancel = MagicMock()
        page.run_task = MagicMock(return_value=mock_task)  # type: ignore[method-assign]
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)

        async def _fake_gather(*_args: Any) -> list[Any]:
            return []

        with patch("ui.components.toast_manager.gather_for_shutdown_cleanup", _fake_gather):
            run_unmount_effects(component)
            mock_task.cancel.assert_called_once()

    def test_cleanup_calls_gather_for_shutdown_cleanup(self):
        """cleanup 调用 gather_for_shutdown_cleanup 等待 task 清理完成。"""
        page = _make_fake_page()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        page.run_task = MagicMock(return_value=mock_task)  # type: ignore[method-assign]
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)

        with patch("ui.components.toast_manager.gather_for_shutdown_cleanup", new_callable=AsyncMock) as mock_gather:
            run_unmount_effects(component)
            mock_gather.assert_called_once_with(mock_task)

    def test_cleanup_with_real_concurrent_future_no_crash(self):
        """P0-1 回归：cleanup 收到真实 concurrent.futures.Future 时不得崩溃。

        旧实现把 ``page.run_task`` 返回的 ``concurrent.futures.Future`` 直接传给
        ``asyncio.gather``（经 ``gather_for_shutdown_cleanup``），抛 TypeError：
        "An asyncio.Future, a coroutine or an awaitable is required"。
        修复后通过 ``asyncio.wrap_future`` 桥接为 asyncio Future，卸载不再崩溃。
        """
        page = _make_fake_page()
        done_future = concurrent.futures.Future()
        done_future.set_result(None)
        page.run_task = MagicMock(return_value=done_future)  # type: ignore[method-assign]
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)

        # 不 mock gather_for_shutdown_cleanup：必须走真实 asyncio.gather 路径
        run_unmount_effects(component)  # 不应抛出 TypeError

    def test_cleanup_cancels_pending_concurrent_future(self):
        """cleanup 需取消并桥接未启动的 concurrent future，不崩溃且真正取消。"""
        page = _make_fake_page()
        pending = concurrent.futures.Future()
        page.run_task = MagicMock(return_value=pending)  # type: ignore[method-assign]
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)

        run_unmount_effects(component)  # 不应抛出

        assert pending.done() and pending.cancelled()


# ============================================================================
# 14. ToastCard._on_hover hover 状态切换测试
# ============================================================================


class TestToastCardOnHover:
    """ToastCard._on_hover: e.data=="true" 切换 is_hovered。"""

    @pytest.mark.asyncio
    async def test_on_hover_true_pauses_countdown(self):
        """e.data=="true" → is_hovered=True → 倒计时暂停 (on_dismiss 未调用)。"""
        page = _make_fake_page()
        on_dismiss = MagicMock()
        toast = _make_toast(duration=1)
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)
        handler = page.run_task.call_args.args[0]

        # 触发 hover
        container = render_once(component)
        e = MagicMock()
        e.data = "true"
        _invoke(container.on_hover, e)
        render_once(component)

        call_count = [0]

        async def fake_sleep(_t: float) -> None:
            call_count[0] += 1
            if call_count[0] > 30:
                raise asyncio.CancelledError()

        with patch("asyncio.sleep", fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await handler()

        on_dismiss.assert_not_called()

    @pytest.mark.asyncio
    async def test_on_hover_false_resumes_countdown(self):
        """e.data!="true" → is_hovered=False → 倒计时继续完成。"""
        page = _make_fake_page()
        on_dismiss = MagicMock()
        toast = _make_toast(duration=1)
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)
        handler = page.run_task.call_args.args[0]

        # 先 hover 再 unhover
        container = render_once(component)
        e_true = MagicMock()
        e_true.data = "true"
        _invoke(container.on_hover, e_true)
        render_once(component)

        e_false = MagicMock()
        e_false.data = "false"
        container = render_once(component)
        _invoke(container.on_hover, e_false)
        render_once(component)

        async def fake_sleep(_t: float) -> None:
            pass

        with patch("asyncio.sleep", fake_sleep):
            await handler()

        on_dismiss.assert_called_once_with(toast.id)


# ============================================================================
# 15. ToastCard._on_dismiss_click 手动 dismiss 测试
# ============================================================================


class TestToastCardOnDismissClick:
    """ToastCard._on_dismiss_click: is_dismissing 早返回 / 否则 set_is_dismissing + on_dismiss。"""

    def test_on_dismiss_click_calls_on_dismiss(self):
        """点击 CLOSE → set_is_dismissing(True) + on_dismiss(data.id)。"""
        page = _make_fake_page()
        on_dismiss = MagicMock()
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)
        container = render_once(component)

        close_btn = _get_close_button(container)
        _invoke(close_btn.on_click, MagicMock())

        on_dismiss.assert_called_once_with(toast.id)

    def test_on_dismiss_click_is_dismissing_true_returns_early(self):
        """is_dismissing=True 时再次点击 CLOSE 早返回 (on_dismiss 只调一次)。"""
        page = _make_fake_page()
        on_dismiss = MagicMock()
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)

        # 第一次点击
        container = render_once(component)
        close_btn = _get_close_button(container)
        _invoke(close_btn.on_click, MagicMock())
        assert on_dismiss.call_count == 1

        # 重新渲染 (is_dismissing=True) → 再次点击应早返回
        container = render_once(component)
        close_btn = _get_close_button(container)
        _invoke(close_btn.on_click, MagicMock())
        assert on_dismiss.call_count == 1  # 未再次调用


# ============================================================================
# 16. ToastCard.is_long_text 长文本展开按钮显示测试
# ============================================================================


class TestToastCardLongText:
    """ToastCard.is_long_text: >80 字符显示展开按钮 / ≤80 不显示。"""

    def test_long_text_shows_expand_button(self):
        """message > 80 字符 → 显示展开按钮。"""
        page = _make_fake_page()
        long_message = "x" * (LONG_TEXT_THRESHOLD + 1)
        toast = _make_toast(message=long_message)
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)
        container = render_once(component)

        expand_btn = _get_expand_button(container)
        assert isinstance(expand_btn, ft.IconButton)

    def test_short_text_hides_expand_button(self):
        """message ≤ 80 字符 → 不显示展开按钮。"""
        page = _make_fake_page()
        short_message = "x" * LONG_TEXT_THRESHOLD
        toast = _make_toast(message=short_message)
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)
        container = render_once(component)

        expand_btn = _get_expand_button(container)
        assert expand_btn is None


# ============================================================================
# 17. ToastCard.is_expanded 展开/折叠状态测试
# ============================================================================


class TestToastCardExpanded:
    """ToastCard.is_expanded: 切换 max_lines / expand_icon / expand_tooltip。"""

    def test_expand_toggles_max_lines_and_icon(self):
        """点击展开按钮 → max_lines=None / icon=UP / tooltip=collapse; 再点击恢复。"""
        page = _make_fake_page()
        long_message = "x" * (LONG_TEXT_THRESHOLD + 1)
        toast = _make_toast(message=long_message)
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)

        # 初始状态: 折叠
        container = render_once(component)
        text_ctrl = _get_text_control(container)
        assert text_ctrl.max_lines == COLLAPSED_MAX_LINES
        expand_btn = _get_expand_button(container)
        assert expand_btn is not None
        assert expand_btn.icon == ft.Icons.KEYBOARD_ARROW_DOWN

        # 点击展开
        _invoke(expand_btn.on_click, MagicMock())
        container = render_once(component)
        text_ctrl = _get_text_control(container)
        assert text_ctrl.max_lines is None  # 展开后无限制
        expand_btn = _get_expand_button(container)
        assert expand_btn is not None
        assert expand_btn.icon == ft.Icons.KEYBOARD_ARROW_UP

        # 再点击折叠
        _invoke(expand_btn.on_click, MagicMock())
        container = render_once(component)
        text_ctrl = _get_text_control(container)
        assert text_ctrl.max_lines == COLLAPSED_MAX_LINES
        expand_btn = _get_expand_button(container)
        assert expand_btn is not None
        assert expand_btn.icon == ft.Icons.KEYBOARD_ARROW_DOWN


# ============================================================================
# 18. ToastManagerView 声明式渲染测试
# ============================================================================


class TestToastManagerView:
    """ToastManagerView: 空 state / 多 toast / _on_dismiss 移除。"""

    def test_render_empty_state(self):
        """空 state 时渲染空 Column。"""
        component = make_component(ToastManagerView)
        run_mount_effects(component, page=FakePage())
        result = render_once(component)

        assert isinstance(result, ft.Container)
        assert isinstance(result.content, ft.Column)
        assert len(result.content.controls) == 0

    def test_render_multiple_toasts(self):
        """多个 toast 时渲染对应数量的 ToastCard Component。"""
        page = _make_page_with_inline_dispatch()
        manager = ToastManager(page)
        manager.show("toast 1")
        manager.show("toast 2")
        manager.show("toast 3")

        component = make_component(ToastManagerView)
        run_mount_effects(component, page=FakePage())
        result = render_once(component)

        assert len(result.content.controls) == 3
        # 验证每个控件是 ToastCard Component
        for card in result.content.controls:
            assert isinstance(card, Component)

    def test_on_dismiss_removes_toast(self):
        """_on_dismiss 回调移除指定 toast (state.toasts 减少)。"""
        page = _make_page_with_inline_dispatch()
        manager = ToastManager(page)
        manager.show("toast 1")
        manager.show("toast 2")

        component = make_component(ToastManagerView)
        run_mount_effects(component, page=FakePage())
        result = render_once(component)

        # 获取第一个 ToastCard 的 on_dismiss 回调与 toast id
        first_card = result.content.controls[0]
        on_dismiss = first_card.kwargs["on_dismiss"]
        toast_id = first_card.kwargs["data"].id

        # 触发 dismiss
        on_dismiss(toast_id)

        # 重新渲染
        render_once(component)

        # 验证 state 中只剩 1 个 toast
        state = get_global_state()
        assert len(state.toasts) == 1
        assert all(t.id != toast_id for t in state.toasts)


# ============================================================================
# 18B. D18-001: ToastCard 以 toast ID 为稳定 control key
# ============================================================================


class TestToastCardStableIdentity:
    """D18-001 回归：frozen 列表重建时按 toast ID 配对，而非按位置配对。

    框架依据（flet 1.1.0 只读源码）：``ObjectPatch._compare_lists`` 对 frozen
    列表中的 dataclass 使用复合 key —— 显式 key 为 ``("k", key)``，无 key 为
    ``("pos", n)``；``_compare_dataclasses`` 在 frozen 下经
    ``Component._migrate_state`` 迁移 hooks。因此无 key 时删除前项会让后项继承
    前项的 hook state/timer（位置配对），显式 key 后配对跟随 toast ID。
    """

    def _show(self, *messages: str) -> ToastManager:
        page = _make_page_with_inline_dispatch()
        manager = ToastManager(page)
        for message in messages:
            manager.show(message)
        return manager

    def _render_view(self) -> tuple[Component, ft.Container]:
        component = make_component(ToastManagerView)
        run_mount_effects(component, page=FakePage())
        return component, render_once(component)

    @staticmethod
    def _cards(result: ft.Container) -> list[Component]:
        content = result.content
        assert isinstance(content, ft.Column)
        return [cast(Component, control) for control in content.controls]

    def test_cards_are_keyed_by_toast_id(self):
        """每张卡的 control key 为 ``toast_<id>``（显式 key 是配对身份的前提）。"""
        self._show("A", "B")
        _, result = self._render_view()

        state = get_global_state()
        assert [card.key for card in self._cards(result)] == [f"toast_{td.id}" for td in state.toasts]

    def test_removing_first_toast_keeps_second_card_state(self):
        """[A, B] 关闭 A 后，B 保留自己的 hook state（不继承 A 的 dismissing/hover/timer）。"""
        self._show("A", "B")
        view, old_tree = self._render_view()
        card_a, card_b = self._cards(old_tree)
        assert card_a._state is not card_b._state

        state = get_global_state()
        tm_module._remove_toast(state.toasts[0].id)
        new_tree = render_once(view)

        new_cards = self._cards(new_tree)
        assert len(new_cards) == 1

        _, _added, removed = ObjectPatch.from_diff(old_tree, new_tree, control_cls=BaseControl, frozen=True)

        assert new_cards[0].key == f"toast_{state.toasts[0].id}"
        # 位置配对会把 A 的 _state 迁移给位置 0 的组件（即 B），断言 B 仍持有自己的 state
        assert new_cards[0]._state is card_b._state
        # A 的卡片按独立身份卸载（其 cleanup 取消 A 的 timer），不迁移给 B
        assert any(control is card_a for control in removed)

    def test_trimming_oldest_keeps_remaining_card_identity(self):
        """6 项超限裁掉最旧项后，剩余 5 张卡各自保留原 state。"""
        manager = self._show("t1", "t2", "t3", "t4", "t5")
        view, old_tree = self._render_view()
        old_cards = self._cards(old_tree)
        state_by_key = {card.key: card._state for card in old_cards}

        manager.show("t6")  # 超过 MAX_TOAST_COUNT，裁剪最旧的 t1

        state = get_global_state()
        assert [td.message for td in state.toasts] == ["t2", "t3", "t4", "t5", "t6"]

        new_tree = render_once(view)
        new_cards = self._cards(new_tree)
        assert [card.key for card in new_cards] == [f"toast_{td.id}" for td in state.toasts]

        _, _added, removed = ObjectPatch.from_diff(old_tree, new_tree, control_cls=BaseControl, frozen=True)
        for card in new_cards:
            if card.key in state_by_key:  # 保留的卡片沿用原 state；新增的 toast_6 无历史 state
                assert card._state is state_by_key[card.key]
        # 被裁剪的最旧卡按独立身份卸载，其余卡片不被卸载
        assert any(control is old_cards[0] for control in removed)

    def test_unmounting_removed_card_cancels_only_its_timer(self):
        """被移除的卡片卸载时取消自身 timer；保留卡片（B）的 timer 不被取消。"""
        self._show("A", "B")
        view, old_tree = self._render_view()
        card_a, card_b = self._cards(old_tree)

        task_a = MagicMock()
        task_a.done.return_value = False
        task_b = MagicMock()
        task_b.done.return_value = False
        page = _make_fake_page()
        page.run_task = MagicMock(side_effect=[task_a, task_b])  # type: ignore[method-assign]
        run_mount_effects(card_a, page=page)
        run_mount_effects(card_b, page=page)

        state = get_global_state()
        tm_module._remove_toast(state.toasts[0].id)
        new_tree = render_once(view)
        _, _added, removed = ObjectPatch.from_diff(old_tree, new_tree, control_cls=BaseControl, frozen=True)
        assert any(control is card_a for control in removed)

        async def _fake_gather(*_args: Any) -> list[Any]:
            return []

        with patch("ui.components.toast_manager.gather_for_shutdown_cleanup", _fake_gather):
            run_unmount_effects(card_a)  # 模拟 session 对 removed control 的 will_unmount

        task_a.cancel.assert_called_once_with()
        task_b.cancel.assert_not_called()


# ============================================================================
# 19. R7 守卫: _reset_state_for_test 测试隔离验证
# ============================================================================


class TestR7ResetStateForTest:
    """R7: _reset_state_for_test 行为 + autouse fixture 调用验证。"""

    def test_reset_state_for_test_clears_state(self):
        """_reset_state_for_test 清空全局 _state、_next_id、_is_stopping。"""
        # 先创建 state 并设置模块级可变状态
        page = _make_page_with_inline_dispatch()
        manager = ToastManager(page)
        manager.show("test")
        assert tm_module._state is not None
        tm_module._is_stopping = True
        assert tm_module._next_id == 1
        assert tm_module._is_stopping is True

        # 重置
        tm_module._reset_state_for_test()
        assert tm_module._state is None
        assert tm_module._next_id == 0
        assert tm_module._is_stopping is False

    def test_reset_state_for_test_clears_active_tasks(self):
        """_reset_state_for_test 清空 _active_tasks 集合。"""
        # 直接填充 _active_tasks (绕过 _register_task 的 isinstance 检查)
        fake_item = object()
        with tm_module._active_tasks_lock:
            tm_module._active_tasks.add(fake_item)
        assert len(tm_module._active_tasks) > 0

        # 重置
        tm_module._reset_state_for_test()
        assert len(tm_module._active_tasks) == 0

    def test_autouse_fixture_calls_reset_state_for_test(self):
        """R7: conftest autouse fixture 必须调用 _reset_state_for_test (源码守护, C1 迁移)。

        reset 已从本模块 fixture（_reset_toast_state）上移到 tests/unit/conftest.py 的
        _reset_toast_manager_state，供全量单元测试共享（详见 C1 fix/b3-01-state-ownership）。
        """
        import importlib.util
        from pathlib import Path

        conftest_path = Path(__file__).resolve().parents[1] / "conftest.py"
        spec = importlib.util.spec_from_file_location("unit_conftest", conftest_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fixture = getattr(mod, "_reset_toast_manager_state", None)
        assert callable(fixture), "_reset_toast_manager_state conftest autouse fixture 必须存在 (C1)"
        source = inspect.getsource(fixture)
        assert "_reset_state_for_test" in source, "fixture 必须调用 _reset_state_for_test (R7 测试隔离)"

    def test_state_is_clean_at_test_start(self):
        """R7: 每个测试开始时 _state 应为 None 或空 (autouse fixture 已清理)。"""
        # 此测试开始时, autouse fixture 已调用 _reset_state_for_test
        # _state 应为 None (除非本测试前的代码创建了 state, 但 fixture 已清理)
        assert tm_module._state is None or len(tm_module._state.toasts) == 0


# ============================================================================
# 20. P2-10: Toast action 扩展 (action_text / on_action)
# ============================================================================


class TestToastAction:
    """P2-10: show() action_text/on_action 参数与 ToastCard action 按钮行为。"""

    def _make_page(self):
        return _make_page_with_inline_dispatch()

    def test_show_with_action_text_extends_duration(self):
        """action toast duration 强制 30s (用户需时间点击操作)。"""
        page = self._make_page()
        manager = ToastManager(page)
        manager.show("exported", toast_type="success", duration=5, action_text="打开文件夹", on_action=MagicMock())

        state = get_global_state()
        assert len(state.toasts) == 1
        assert state.toasts[0].duration == 30

    def test_show_with_action_stores_action_fields(self):
        """ToastData 保存 action_text / on_action。"""
        page = self._make_page()
        manager = ToastManager(page)
        cb = MagicMock()
        manager.show("exported", action_text="打开文件夹", on_action=cb)

        state = get_global_state()
        toast = state.toasts[0]
        assert toast.action_text == "打开文件夹"
        assert toast.on_action is cb

    @pytest.mark.parametrize(
        ("given", "expected"),
        [(0, 10), (-5, 10), (7, 10), (10, 10), (30, 30)],
    )
    def test_show_without_action_clamps_duration_to_minimum(self, given, expected):
        """无 action_text 时 duration 不得低于 10s 无障碍下限 (accessibility-baseline §2.3)。

        低于 10s 的 duration 会被 clamp 到 10s，防止瞬态通知对读屏用户不可达；
        不低于 10s 的 duration 不被误伤。
        """
        page = self._make_page()
        manager = ToastManager(page)
        manager.show("plain", duration=given)

        state = get_global_state()
        assert state.toasts[0].duration == expected
        assert state.toasts[0].action_text is None
        assert state.toasts[0].on_action is None

    def _make_action_toast(self, on_action: Any = None) -> ToastData:
        return ToastData(
            id=1,
            message="exported",
            icon=ft.Icons.CHECK_CIRCLE,
            toast_type="success",
            duration=30,
            action_text="打开文件夹",
            on_action=on_action or MagicMock(),
        )

    def _get_action_button(self, container: ft.Container) -> ft.TextButton:
        for ctrl in _walk_all_controls(container):
            if isinstance(ctrl, ft.TextButton):
                return ctrl
        raise AssertionError("action TextButton not found")

    def test_action_button_rendered_when_action_text(self):
        """action_text 非空 → 渲染 action TextButton。"""
        page = _make_fake_page()
        toast = self._make_action_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)
        container = render_once(component)

        btn = self._get_action_button(container)
        assert btn.content == "打开文件夹"

    def test_action_button_absent_without_action_text(self):
        """action_text=None → 不渲染 action TextButton。"""
        page = _make_fake_page()
        toast = _make_toast()
        component = make_component(ToastCard, data=toast, on_dismiss=MagicMock())
        run_mount_effects(component, page=page)
        container = render_once(component)

        buttons = [c for c in _walk_all_controls(container) if isinstance(c, ft.TextButton)]
        assert buttons == []

    def test_action_click_invokes_callback_and_dismiss(self):
        """点击 action → 调 on_action + dismiss toast。"""
        page = _make_fake_page()
        on_action = MagicMock()
        on_dismiss = MagicMock()
        toast = self._make_action_toast(on_action=on_action)
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)
        container = render_once(component)

        btn = self._get_action_button(container)
        _invoke(btn.on_click, MagicMock())

        on_action.assert_called_once_with()
        on_dismiss.assert_called_once_with(toast.id)

    def test_action_click_callback_exception_still_dismisses(self):
        """on_action 抛异常 → logger.warning 记录, toast 仍 dismiss (不阻断)。"""
        page = _make_fake_page()
        on_action = MagicMock(side_effect=RuntimeError("explorer failed"))
        on_dismiss = MagicMock()
        toast = self._make_action_toast(on_action=on_action)
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)
        container = render_once(component)

        btn = self._get_action_button(container)
        _invoke(btn.on_click, MagicMock())  # 不应抛出

        on_dismiss.assert_called_once_with(toast.id)

    def test_action_click_when_dismissing_returns_early(self):
        """is_dismissing=True 时再次点击 action → on_action 只调一次。"""
        page = _make_fake_page()
        on_action = MagicMock()
        on_dismiss = MagicMock()
        toast = self._make_action_toast(on_action=on_action)
        component = make_component(ToastCard, data=toast, on_dismiss=on_dismiss)
        run_mount_effects(component, page=page)

        container = render_once(component)
        btn = self._get_action_button(container)
        _invoke(btn.on_click, MagicMock())
        assert on_action.call_count == 1

        # 重渲染 (is_dismissing=True) → 再次点击早返回
        container = render_once(component)
        btn = self._get_action_button(container)
        _invoke(btn.on_click, MagicMock())
        assert on_action.call_count == 1
        assert on_dismiss.call_count == 1
