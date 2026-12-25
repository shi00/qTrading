"""ObservableViewModelMixin 单元测试 (P2-4, Phase 2 Task 2.1)。

验证:
- mixin 默认行为: state property / subscribe / _notify / _set_state / dispose
- 子类覆盖 subscribe 保留自定义逻辑 (捕获 _main_loop)
- 子类覆盖 dispose 保留自定义逻辑 (清理额外资源)
- 子类覆盖 _set_state 保留自定义逻辑 (disposed guard)
- 子类覆盖 _notify 保留自定义逻辑 (try/except 包裹)
- mixin 不继承 ft.Observable (F1)
- subscribe 签名 (callback) -> unsub 单参数 (F12)
- hooks.py:112 (new_state) 协议不变
"""

from __future__ import annotations

import asyncio
import collections
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import flet as ft
import pytest

from ui.viewmodels.observable_mixin import ObservableViewModelMixin

pytestmark = pytest.mark.unit


# ============================================================
# 测试用 frozen state dataclass
# ============================================================


@dataclass(frozen=True)
class _DummyState:
    """测试用 frozen state (模拟真实 VM 的 state dataclass)。"""

    name: str = ""
    count: int = 0
    tags: tuple[str, ...] = ()


# ============================================================
# 默认实现 VM (使用 mixin 默认行为, 不覆盖任何方法)
# ============================================================


class _DefaultVM(ObservableViewModelMixin[_DummyState]):
    """使用 mixin 默认实现的 VM (验证默认行为)。"""

    def __init__(self) -> None:
        self._state = _DummyState()
        # Mixin 跨线程字段（与真实 VM 一致：构造函数末尾初始化）
        self._init_mixin_fields()


# ============================================================
# 自定义 subscribe VM (捕获 _main_loop, 模拟 ScreenerViewModel)
# ============================================================


class _CustomSubscribeVM(ObservableViewModelMixin[_DummyState]):
    """覆盖 subscribe 捕获 _main_loop (模拟 ScreenerViewModel.subscribe)。"""

    def __init__(self) -> None:
        self._state = _DummyState()
        self._init_mixin_fields()
        self._main_loop: Any = None
        self._custom_subscribe_called = False

    def subscribe(self, callback: Callable[[_DummyState], None]) -> Callable[[], None]:
        """覆盖 subscribe: 捕获 main loop + 调默认实现。

        注意：覆盖 subscribe 时应至少刷新 _owner_tid（Mixin 同步模式判定依赖它）。
        真实 VM（如 ScreenerVM）已不再 override subscribe，此处保留用于测试 override 能力。
        """
        import threading

        self._custom_subscribe_called = True
        # 刷新 owner_tid（Mix 同步模式/跨线程判定依赖此字段）
        self._owner_tid = threading.get_ident()
        self._subscribers.append(callback)
        try:
            import asyncio

            captured = asyncio.get_running_loop()
            self._main_loop = captured
            # 首次 loop 捕获后 flush pending（与 Mixin.subscribe 一致）；
            # 缓冲项为 (subs, state, seq) 3 元组（CON-03），seq 用于过期快照丢弃
            if self._pending_notifications:
                with self._subscribers_lock:
                    pending = self._pending_notifications
                    self._pending_notifications = collections.deque(maxlen=64)
                for s, st, _seq in pending:
                    self._notifier._do_notify(list(s), st)
        except RuntimeError:
            pass

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe


# ============================================================
# 自定义 dispose VM (清理额外资源, 模拟 ScreenerViewModel.dispose)
# ============================================================


class _CustomDisposeVM(ObservableViewModelMixin[_DummyState]):
    """覆盖 dispose 清理额外资源 (模拟 ScreenerViewModel.dispose)。"""

    def __init__(self) -> None:
        self._state = _DummyState()
        self._init_mixin_fields()
        self._background_tasks: set = set()
        self._disposed = False
        self._custom_cleanup_called = False

    def dispose(self) -> None:
        """覆盖 dispose: 先标记 disposed + 清理 background tasks, 再调 super().dispose()。"""
        self._disposed = True
        self._custom_cleanup_called = True
        for _t in list(self._background_tasks):
            pass  # 模拟 cancel
        self._background_tasks.clear()
        super().dispose()


# ============================================================
# 自定义 _set_state VM (disposed guard, 模拟 ScreenerViewModel._set_state)
# ============================================================


class _CustomSetStateVM(ObservableViewModelMixin[_DummyState]):
    """覆盖 _set_state 加 disposed guard (模拟 ScreenerViewModel._set_state)。"""

    def __init__(self) -> None:
        self._state = _DummyState()
        self._init_mixin_fields()
        self._disposed = False

    def _set_state(self, **changes: Any) -> None:
        """覆盖 _set_state: disposed 时早返。"""
        if self._disposed:
            return
        super()._set_state(**changes)


# ============================================================
# 自定义 _notify VM (try/except 包裹, 模拟 HomeViewModel._notify)
# ============================================================


class _CustomNotifyVM(ObservableViewModelMixin[_DummyState]):
    """覆盖 _invoke_single_subscriber 做 per-cb 异常隔离（新范式，替代 override _notify）。

    注意：本测试类按 P2 Segment2 新范式实现——不再 override 终态骨架 _notify()，
    改为覆盖 _invoke_single_subscriber()。这验证架构 P0-1 修复（子类不再绕开 Mixin
    跨线程封送逻辑）。
    """

    def __init__(self) -> None:
        self._state = _DummyState()
        self._subscriber_errors: list[str] = []
        # Mixin 跨线程字段
        self._init_mixin_fields()

    def _invoke_single_subscriber(self, cb: Callable[[_DummyState], None], snap: _DummyState) -> None:
        """覆盖 per-cb 调用：异常记录到 _subscriber_errors（不中断其他 subscriber）。"""
        try:
            cb(snap)
        except Exception as e:
            self._subscriber_errors.append(str(e))


# ============================================================
# Test: Mixin 不继承 ft.Observable (F1)
# ============================================================


class TestMixinNotObservable:
    """F1: mixin 不继承 ft.Observable, 不破坏 hooks.py:112 (new_state) 单参数协议。"""

    def test_mixin_does_not_inherit_ft_observable(self):
        """mixin 的 MRO 中不应包含 ft.Observable。"""
        for klass in ObservableViewModelMixin.__mro__:
            assert klass is not ft.Observable, "mixin 不应继承 ft.Observable"

    def test_mixin_is_generic(self):
        """mixin 应继承 Generic[T] 以保留类型安全。"""
        from typing import Generic

        assert Generic in ObservableViewModelMixin.__mro__ or any(
            issubclass(klass, Generic) for klass in ObservableViewModelMixin.__mro__ if klass is not object
        )


# ============================================================
# Test: 默认行为 (state / subscribe / _notify / _set_state / dispose)
# ============================================================


class TestDefaultBehavior:
    """验证 mixin 默认实现的行为。"""

    def test_state_property_returns_initial_state(self):
        vm = _DefaultVM()
        assert vm.state is vm._state
        assert isinstance(vm.state, _DummyState)

    def test_state_property_returns_updated_state_after_set_state(self):
        vm = _DefaultVM()
        vm._set_state(name="hello")
        assert vm.state.name == "hello"

    def test_subscribe_returns_unsubscribe_callable(self):
        vm = _DefaultVM()
        unsub = vm.subscribe(lambda s: None)
        assert callable(unsub)

    def test_subscribe_callback_invoked_on_notify(self):
        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm._set_state(name="first")
        assert len(snapshots) == 1
        assert snapshots[0].name == "first"

    def test_unsubscribe_stops_notifications(self):
        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        unsub = vm.subscribe(lambda s: snapshots.append(s))
        vm._set_state(name="first")
        unsub()
        vm._set_state(name="second")
        assert len(snapshots) == 1
        assert snapshots[0].name == "first"

    def test_unsubscribe_idempotent(self):
        """重复调用 unsub 不应抛异常 (callback 已移除时 no-op)。"""
        vm = _DefaultVM()
        unsub = vm.subscribe(lambda s: None)
        unsub()
        unsub()  # 不应抛异常
        assert len(vm._subscribers) == 0

    def test_notify_uses_subscriber_snapshot(self):
        """_notify 用 list 快照, 迭代中订阅者修改列表不影响当前通知循环。"""
        vm = _DefaultVM()

        def _adding_callback(s: _DummyState) -> None:
            # 模拟订阅者在回调中再订阅 (不应影响当前 _notify 循环)
            if len(vm._subscribers) < 3:
                vm.subscribe(lambda s2: None)

        vm.subscribe(_adding_callback)
        vm._set_state(name="trigger")
        # 原始 1 个 + 回调中新增的 1 个 = 2 个
        assert len(vm._subscribers) == 2

    def test_set_state_uses_dataclasses_replace(self):
        """_set_state 用 dataclasses.replace 创建新 frozen 实例, 不修改原实例。"""
        vm = _DefaultVM()
        original_state = vm._state
        vm._set_state(name="changed", count=42, tags=("a", "b"))
        assert vm.state.name == "changed"
        assert vm.state.count == 42
        assert vm.state.tags == ("a", "b")
        # 原实例不变 (frozen dataclass 不可变)
        assert original_state.name == ""
        assert original_state.count == 0

    def test_set_state_notifies_with_new_snapshot(self):
        """_set_state 通知的 snapshot 应是新 state (不是旧 state)。"""
        vm = _DefaultVM()
        received: list[_DummyState] = []
        vm.subscribe(lambda s: received.append(s))
        vm._set_state(name="new")
        assert len(received) == 1
        assert received[0] is vm._state  # 同一实例
        assert received[0].name == "new"

    def test_multiple_subscribers_all_invoked(self):
        vm = _DefaultVM()
        calls_a: list[_DummyState] = []
        calls_b: list[_DummyState] = []
        vm.subscribe(lambda s: calls_a.append(s))
        vm.subscribe(lambda s: calls_b.append(s))
        vm._set_state(name="x")
        assert len(calls_a) == 1
        assert len(calls_b) == 1
        assert calls_a[0] is calls_b[0]

    def test_dispose_clears_subscribers(self):
        vm = _DefaultVM()
        vm.subscribe(lambda s: None)
        vm.subscribe(lambda s: None)
        assert len(vm._subscribers) == 2
        vm.dispose()
        assert len(vm._subscribers) == 0

    def test_dispose_idempotent(self):
        """重复 dispose 不应抛异常。"""
        vm = _DefaultVM()
        vm.subscribe(lambda s: None)
        vm.dispose()
        vm.dispose()  # 不应抛异常


# ============================================================
# Test: hooks.py:112 (new_state) 单参数协议不变
# ============================================================


class TestHooksProtocol:
    """F1/F12: hooks.py:112 ``callback(new_state)`` 单参数协议不变。"""

    def test_subscribe_callback_receives_single_state_arg(self):
        """订阅者回调应接收单个 new_state 参数 (hooks.py:112 协议)。"""
        vm = _DefaultVM()
        received_args: list[tuple] = []

        def _callback(*args) -> None:
            received_args.append(args)

        vm.subscribe(_callback)
        vm._set_state(name="trigger")
        assert len(received_args) == 1
        assert len(received_args[0]) == 1  # 单参数
        assert isinstance(received_args[0][0], _DummyState)

    def test_subscribe_signature_single_param(self):
        """F12: subscribe 签名保持 (callback) -> unsub 单参数。"""
        import inspect

        sig = inspect.signature(ObservableViewModelMixin.subscribe)
        params = list(sig.parameters.keys())
        # self + callback = 2 个参数 (self 不算)
        assert len(params) == 2
        assert "callback" in params
        assert "self" in params


# ============================================================
# Test: 子类覆盖 subscribe (模拟 ScreenerViewModel)
# ============================================================


class TestCustomSubscribe:
    """子类覆盖 subscribe 保留自定义逻辑 (F12)。"""

    def test_custom_subscribe_called(self):
        vm = _CustomSubscribeVM()
        vm.subscribe(lambda s: None)
        assert vm._custom_subscribe_called is True

    def test_custom_subscribe_still_appends_to_subscribers(self):
        """覆盖 subscribe 仍应将 callback 加入 _subscribers (调默认实现或自行 append)。"""
        vm = _CustomSubscribeVM()
        vm.subscribe(lambda s: None)
        assert len(vm._subscribers) == 1

    def test_custom_subscribe_unsub_works(self):
        vm = _CustomSubscribeVM()
        snapshots: list[_DummyState] = []
        unsub = vm.subscribe(lambda s: snapshots.append(s))
        vm._set_state(name="first")
        unsub()
        vm._set_state(name="second")
        assert len(snapshots) == 1

    def test_custom_subscribe_returns_callable(self):
        vm = _CustomSubscribeVM()
        unsub = vm.subscribe(lambda s: None)
        assert callable(unsub)

    @pytest.mark.asyncio
    async def test_custom_subscribe_flushes_pending_3tuple(self):
        """CON-03 回归守卫: _CustomSubscribeVM.subscribe flush 应按 (subs,state,seq) 3 元组解包。

        旧代码按 2 元组 `(s, st)` 解包缓冲项 → 触发 pending flush 时 ValueError → 红。
        需在 async 上下文运行，否则 subscribe 无法捕获 running loop 触发 flush。
        """
        import asyncio

        vm = _CustomSubscribeVM()
        snapshots: list[_DummyState] = []
        # 无 loop / owner_tid 场景下缓冲一条通知（缓冲项为 3 元组）
        with vm._subscribers_lock:
            vm._notifier._subscribers.append(lambda s: snapshots.append(s))
        vm._set_state(name="buffered")
        assert len(vm._notifier._pending_notifications) == 1

        # 订阅（运行中 loop）→ flush 不应因元组解包崩溃
        vm.subscribe(lambda s: snapshots.append(s))
        await asyncio.sleep(0.05)
        assert snapshots, "pending 缓冲应在 subscribe 时被 flush"
        assert snapshots[-1].name == "buffered"


# ============================================================
# Test: 子类覆盖 dispose (模拟 ScreenerViewModel)
# ============================================================


class TestCustomDispose:
    """子类覆盖 dispose 保留自定义逻辑。"""

    def test_custom_dispose_called(self):
        vm = _CustomDisposeVM()
        vm.dispose()
        assert vm._custom_cleanup_called is True

    def test_custom_dispose_clears_subscribers(self):
        """覆盖 dispose 应在末尾调 super().dispose() 清理订阅者。"""
        vm = _CustomDisposeVM()
        vm.subscribe(lambda s: None)
        vm.subscribe(lambda s: None)
        assert len(vm._subscribers) == 2
        vm.dispose()
        assert len(vm._subscribers) == 0

    def test_custom_dispose_clears_background_tasks(self):
        """自定义清理逻辑应执行 (清理 _background_tasks)。"""
        vm = _CustomDisposeVM()
        vm._background_tasks.add("fake_task_1")
        vm._background_tasks.add("fake_task_2")
        vm.dispose()
        assert len(vm._background_tasks) == 0
        assert vm._disposed is True


# ============================================================
# Test: 子类覆盖 _set_state (disposed guard, 模拟 ScreenerViewModel)
# ============================================================


class TestCustomSetState:
    """子类覆盖 _set_state 加 disposed guard。"""

    def test_set_state_before_dispose_works(self):
        vm = _CustomSetStateVM()
        vm._set_state(name="before")
        assert vm.state.name == "before"

    def test_set_state_after_dispose_noop(self):
        """disposed 后 _set_state 应早返, 不更新 state, 不通知。"""
        vm = _CustomSetStateVM()
        snapshots: list[_DummyState] = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm._set_state(name="before")
        assert len(snapshots) == 1

        vm._disposed = True
        vm._set_state(name="after_dispose")
        assert vm.state.name == "before"  # 未更新
        assert len(snapshots) == 1  # 未通知


# ============================================================
# Test: 子类覆盖 _notify (try/except, 模拟 HomeViewModel)
# ============================================================


class TestCustomNotify:
    """子类覆盖 _notify 用 try/except 包裹 subscriber 调用。"""

    def test_subscriber_exception_does_not_propagate(self):
        """单个 subscriber 异常不应中断其他 subscriber 通知。"""
        vm = _CustomNotifyVM()
        good_calls: list[_DummyState] = []

        def _bad_callback(s: _DummyState) -> None:
            raise ValueError("subscriber boom")

        vm.subscribe(_bad_callback)
        vm.subscribe(lambda s: good_calls.append(s))
        vm._set_state(name="trigger")

        # 好的 subscriber 仍被调用
        assert len(good_calls) == 1
        # 异常被捕获记录
        assert len(vm._subscriber_errors) == 1
        assert "subscriber boom" in vm._subscriber_errors[0]


# ============================================================
# Test: 与真实 VM 集成 (HomeViewModel 迁移后验证)
# ============================================================


class TestRealVMIntegration:
    """迁移真实 VM 后, 验证 mixin 兼容性 (DoD Task 2.1: 至少迁移 1 个简单 VM)。"""

    def test_home_view_model_uses_mixin(self):
        """HomeViewModel 应继承 ObservableViewModelMixin。"""
        from ui.viewmodels.home_view_model import HomeViewModel

        assert issubclass(HomeViewModel, ObservableViewModelMixin)

    def test_home_view_model_state_property(self):
        """HomeViewModel.state 应返回 HomeState (mixin state property 被 Generic 类型具体化)。"""
        from unittest.mock import patch

        with (
            patch("ui.viewmodels.home_view_model.DataProcessor"),
            patch("ui.viewmodels.home_view_model.NewsSubscriptionService"),
            patch("ui.viewmodels.home_view_model.MarketDataService"),
        ):
            from ui.viewmodels.home_view_model import HomeState, HomeViewModel

            vm = HomeViewModel()
            assert isinstance(vm.state, HomeState)

    def test_home_view_model_subscribe_and_notify(self):
        """HomeViewModel subscribe/_notify 行为不变 (mixin 默认实现 + 子类 _notify 覆盖)。"""
        from unittest.mock import patch

        with (
            patch("ui.viewmodels.home_view_model.DataProcessor"),
            patch("ui.viewmodels.home_view_model.NewsSubscriptionService"),
            patch("ui.viewmodels.home_view_model.MarketDataService"),
        ):
            from ui.viewmodels.home_view_model import HomeViewModel

            vm = HomeViewModel()
            snapshots: list = []
            vm.subscribe(lambda s: snapshots.append(s))
            vm._set_state(news_page=5)
            assert len(snapshots) == 1
            assert vm.state.news_page == 5


# ============================================================
# Test: 跨线程通知 (T1 / T3 / T4 / T6 / T8 / T9)
# ============================================================


class TestCrossThreadNotification:
    """P2 Segment2: 跨线程通知的核心行为验证。"""

    @pytest.mark.asyncio
    async def test_t1_dispose_skip_cross_thread_notify(self):
        """T1: disposed 后跨线程触发的 _notify 不更新 state/subscribers。"""
        import threading

        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm._set_state(name="before")
        assert len(snapshots) == 1
        state_before_dispose = vm.state

        # 当前 loop 已在 asyncio pytest fixture 中运行；
        # 模拟：VM disposed，然后工作线程尝试触发 _notify
        vm._disposed = True
        vm.dispose()  # 调正式 dispose 清理订阅者

        # 工作线程调 _set_state：应短路（不抛错，state 不变，subscribers 为空）
        worker_errors: list[Exception] = []

        def worker_update() -> None:
            try:
                vm._set_state(name="from_worker")
            except Exception as e:  # noqa: BLE001
                # 记录异常供主断言
                worker_errors.append(e)

        t = threading.Thread(target=worker_update, daemon=True)
        t.start()
        # join(timeout) 无论线程结束还是超时都返回 None，无法证明线程已结束；
        # 必须以 is_alive() 判定，卡死 worker 才会让本用例失败。
        t.join(timeout=2.0)
        assert not t.is_alive(), "worker 未在 2s 内结束（疑似卡死，可能跨测试残留）"
        assert len(worker_errors) == 0, f"worker _set_state 不应抛异常: {worker_errors[0]!r}"
        # disposed 短路：state 对象与值均未被 worker 修改
        assert vm.state is state_before_dispose
        assert vm.state.name == "before"
        # snapshots 已清空（dispose cleared subscribers），notify 时无可通知对象
        assert len(vm._subscribers) == 0

    @pytest.mark.asyncio
    async def test_t3_task_center_like_callback(self):
        """T3: 模拟 TaskCenterVM._on_tasks_updated 跨线程回调最终 state 被更新。"""
        import asyncio
        import threading

        vm = _DefaultVM()
        snapshots: list[_DummyState] = []

        # 在主 loop 线程 subscribe，捕获 loop/tid
        unsub = vm.subscribe(lambda s: snapshots.append(s))
        assert vm._main_loop is not None, "subscribe 时应捕获 running loop"
        assert vm._owner_tid is not None

        # 工作线程触发 _set_state（模拟 TM 回调）
        worker_done = threading.Event()

        def worker_trigger() -> None:
            try:
                vm._set_state(name="from_tm_thread")
            finally:
                worker_done.set()

        t = threading.Thread(target=worker_trigger, daemon=True)
        t.start()
        assert worker_done.wait(timeout=2.0), "worker 未在 2s 内完成"
        t.join(timeout=1.0)

        # 等待主 loop 执行 call_soon_threadsafe 的回调（scheduler tick）
        await asyncio.sleep(0.05)
        # 给 loop 多一次机会以防止调度延迟
        await asyncio.sleep(0.05)

        # 最终 state.name 应被 set（跨线程调度在 0.1s 内生效）
        assert vm.state.name == "from_tm_thread"
        assert len(snapshots) >= 1
        assert snapshots[-1].name == "from_tm_thread"
        unsub()

    @pytest.mark.asyncio
    async def test_t4_health_scan_like_callback(self):
        """T4: 模拟 HealthScanVM.on_progress 跨线程回调 state 最终更新。"""
        import asyncio
        import threading

        vm = _DefaultVM()
        # 先 subscribe 捕获 loop
        unsub = vm.subscribe(lambda s: None)

        # 工作线程在短时间内触发多次进度更新
        errors: list[Exception] = []

        def worker_progress() -> None:
            try:
                for i in range(10):
                    vm._set_state(count=i, name=f"progress_{i}")
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        t = threading.Thread(target=worker_progress, daemon=True)
        t.start()
        t.join(timeout=2.0)
        assert not t.is_alive()
        assert errors == [], f"worker 中不应有异常: {errors!r}"

        await asyncio.sleep(0.1)
        # 节流后只保留最后一次的最终 state 应合理（至少 progress_9）
        assert vm.state.name == "progress_9"
        assert vm.state.count == 9
        unsub()

    def test_t6_concurrent_subscribe_unsubscribe_no_corruption(self):
        """T6: 并发 subscribe/unsubscribe 不损坏 subscriber list（_subscribers_lock）。"""
        import threading

        vm = _DefaultVM()
        N = 200
        unsubs: list[Callable[[], None]] = []
        errors: list[Exception] = []

        def add_subs() -> None:
            try:
                for _ in range(N):
                    unsubs.append(vm.subscribe(lambda s: None))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        def remove_subs() -> None:
            try:
                for _ in range(N):
                    # 触发 _notify（内部在锁下快照）
                    vm._set_state(name="tick")
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        t1 = threading.Thread(target=add_subs, daemon=True)
        t2 = threading.Thread(target=remove_subs, daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert not t1.is_alive() and not t2.is_alive()
        assert errors == [], f"并发操作不应有异常: {errors!r}"

        # 移除所有订阅者后 _subscribers 最终应为 0（或 add 与 remove 平衡）
        for u in unsubs:
            u()
        assert len(vm._subscribers) == 0

    @pytest.mark.asyncio
    async def test_t8_pending_notifications_drain_after_subscribe_captures_loop(self):
        """T8: 无 loop 时 _notify 入队；subscribe 捕获 loop 后队列被 drain。

        构造方法：手动 append 到 _subscribers，保持 owner_tid=-1 (未 subscribe)，
        此时 loop_captured 为 None → 走 buffer 分支。
        """
        import asyncio

        vm = _DefaultVM()
        snapshots: list[_DummyState] = []

        # 手动 append callback（不走 subscribe，保持 owner_tid=-1、loop=None）
        def _cb(s: _DummyState) -> None:
            snapshots.append(s)

        cb: Callable[[_DummyState], None] = _cb
        with vm._subscribers_lock:
            vm._subscribers.append(cb)

        # 无 loop 场景下触发 3 次 _set_state：应进入 pending 队列
        assert vm._main_loop is None
        assert vm._owner_tid in (None, -1)
        vm._set_state(name="q1")
        vm._set_state(name="q2")
        vm._set_state(name="q3")
        # 未进入正式 subscribe，同步模式不触发 _do_notify
        assert snapshots == []
        assert len(vm._pending_notifications) == 3

        # 订阅（此时在 running loop 中）——触发 flush_pending_notifications
        # 此时 subscribe 会成功捕获 loop；而且 pending deque 会 drain
        unsub = vm.subscribe(lambda s: None)  # 追加一个不影响 snapshots 的 dummy
        await asyncio.sleep(0.05)
        # 至少最后一次通知被 drain；具体次数不强制
        assert len(snapshots) >= 1
        assert snapshots[-1].name == "q3"
        unsub()

    @pytest.mark.asyncio
    async def test_t8b_subscribe_flushes_pending_when_loop_already_captured(self):
        """D09-09 回归守卫: 并发首订交错不得丢弃缓冲通知。

        构造：无 loop 状态缓冲 2 条通知 → 模拟另一路已捕获 `_main_loop`
        （本次 subscribe 的 `captured_first_time=False`）→ subscribe 取走 pending
        必须 flush 全部缓冲项且不重复。旧代码在 `captured_first_time` 门控下置换
        后静默丢弃，订阅者收不到任何缓冲通知 → 红。
        """
        vm = _DefaultVM()
        received: list[_DummyState] = []
        with vm._subscribers_lock:
            vm._subscribers.append(lambda s: received.append(s))

        # 无 loop / owner_tid=-1 场景：两条通知进入 pending
        vm._set_state(name="buffered_1", count=1)
        vm._set_state(name="buffered_2", count=2)
        assert len(vm._notifier._pending_notifications) == 2

        # 交错路径：`_main_loop` 已由另一路设置，本次 subscribe 不构成首次捕获
        vm._notifier._main_loop = asyncio.get_running_loop()
        vm.subscribe(lambda s: None)

        assert [s.name for s in received] == ["buffered_1", "buffered_2"], (
            f"缓冲通知应精确送达且不重复, 实际 {[s.name for s in received]!r}"
        )
        assert len(vm._notifier._pending_notifications) == 0

        # 再次 subscribe 不得重复 flush 已消费的缓冲项
        vm.subscribe(lambda s: None)
        assert len(received) == 2

    @pytest.mark.asyncio
    async def test_t9_throttle_keeps_only_latest_notification(self):
        """T9: loop 忙时跨线程连续 N 次 _set_state 只送达最后 1 次通知。

        控制手段：主线程同步阻塞在 ``fired.wait()`` 上，loop 无法执行
        ``call_soon_threadsafe`` 回调，worker burst 期间通知只能排队；放行后
        旧 handle 已取消、其余按过期丢弃，因此同一批恰好送达 1 次（非"少于 N"），
        且快照内容等于最后一次写入的 state。
        """
        import asyncio
        import threading

        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        delivered = asyncio.Event()

        def _cb(s: _DummyState) -> None:
            snapshots.append(s)
            delivered.set()

        unsub = vm.subscribe(_cb)
        assert vm._main_loop is not None

        N = 50
        fired = threading.Event()
        worker_errors: list[Exception] = []

        def worker_burst() -> None:
            try:
                for i in range(N):
                    vm._set_state(count=i, name=f"burst_{i}")
            except Exception as e:  # noqa: BLE001
                worker_errors.append(e)
            finally:
                fired.set()

        t = threading.Thread(target=worker_burst, daemon=True)
        t.start()
        try:
            assert fired.wait(timeout=5.0), "worker burst 未在 5s 内完成"
            # loop 仍被本协程同步阻塞：队列中的通知尚未送达任何订阅者
            assert snapshots == [], f"loop 未运行却已通知: {snapshots!r}"
        finally:
            t.join(timeout=2.0)
        assert not t.is_alive(), "worker 线程未退出"
        assert worker_errors == [], f"worker 不应抛异常: {worker_errors!r}"

        # 放行 loop：合并后的唯一回调应送达；再让 ready 队列剩余回调跑完
        await asyncio.wait_for(delivered.wait(), timeout=2.0)
        await asyncio.sleep(0)

        assert len(snapshots) == 1, f"节流应只送达 1 次通知, 实际 {len(snapshots)} 次: {snapshots!r}"
        assert snapshots[0] == vm.state, "送达快照应等于最终 state"
        assert snapshots[0].name == f"burst_{N - 1}"
        assert snapshots[0].count == N - 1
        unsub()


# ============================================================
# Test: 跨线程通知顺序（CON-03）
# ============================================================


class TestObservableNotificationOrder:
    """CON-03: 跨线程通知单调序号——过期快照被丢弃, 最终送达恒等于 state。

    修复前：`_dispatch_notification_impl` 的 `_pending_notify_handle`「读—取消—写」
    无锁保护，晚 dispatch 的旧快照可 cancel 新快照的 handle 并送达过期值。
    """

    @pytest.mark.asyncio
    async def test_stale_snapshot_discarded(self):
        """CON-03 核心: 新快照先排队、旧快照后到 → 订阅者最终收到新快照。

        旧代码: 第二次 dispatch 读到 old_handle=handle(新) → cancel 之 → 只送达旧快照 → 红。
        """
        import asyncio
        import threading

        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        unsub = vm.subscribe(lambda s: snapshots.append(s))
        assert vm._main_loop is not None
        loop = vm._main_loop
        tid = vm._owner_tid

        v1 = _DummyState(name="stale", count=1)
        v2 = _DummyState(name="fresh", count=2)
        subs = list(vm._subscribers)

        # 模拟「新快照先排队（seq=2）、旧快照后到（seq=1）」
        fired = threading.Event()

        def worker() -> None:
            try:
                vm._dispatch_notification_impl(subs, v2, loop, tid, seq=2)
                vm._dispatch_notification_impl(subs, v1, loop, tid, seq=1)
            finally:
                fired.set()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        assert fired.wait(timeout=2.0), "worker 未在 2s 内完成"
        t.join(timeout=1.0)

        await asyncio.sleep(0.1)
        assert snapshots, "订阅者应至少收到一次通知"
        assert snapshots[-1] is v2, f"最终应收到新快照 v2, 实际 {snapshots[-1]!r}"
        unsub()

    @pytest.mark.asyncio
    async def test_fast_path_advances_delivered_seq(self):
        """CON-03 R1 P1-2: 同线程 fast-path 送达新快照后, 跨线程旧快照回调被丢弃。

        旧代码: fast-path 不推进 `_delivered_seq` → 跨线程 seq=1 回调仍送达 v1 → 红。
        """
        import asyncio
        import threading

        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        unsub = vm.subscribe(lambda s: snapshots.append(s))
        assert vm._main_loop is not None
        loop = vm._main_loop
        tid = vm._owner_tid
        subs = list(vm._subscribers)

        v1 = _DummyState(name="stale", count=1)
        v2 = _DummyState(name="fresh", count=2)

        # 主线程（同线程）fast-path：seq=2 同步送达 v2 并推进 delivered_seq
        vm._dispatch_notification_impl(subs, v2, loop, tid, seq=2)
        assert snapshots[-1] is v2

        # 工作线程排队 seq=1（旧快照）→ 应被 fire 守卫丢弃
        fired = threading.Event()

        def worker() -> None:
            try:
                vm._dispatch_notification_impl(subs, v1, loop, tid, seq=1)
            finally:
                fired.set()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        assert fired.wait(timeout=2.0), "worker 未在 2s 内完成"
        t.join(timeout=1.0)

        await asyncio.sleep(0.1)
        assert snapshots[-1] is v2, f"跨线程旧回调应被丢弃, 实际 {snapshots[-1]!r}"
        unsub()

    @pytest.mark.asyncio
    async def test_concurrent_set_state_delivered_matches_state(self):
        """CON-03 R1 P1-1 回归守卫: 双线程并发 _set_state 后, 最终送达快照与 vm.state 恒等。

        依赖 GIL：仅用于守卫「原子绑定」不变量不被回归破坏；不依赖精确的线程交错时序。
        """
        import asyncio
        import threading

        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        unsub = vm.subscribe(lambda s: snapshots.append(s))
        assert vm._main_loop is not None

        N = 200
        barrier = threading.Barrier(2)
        fired = threading.Event()

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=2.0)
                for i in range(N):
                    vm._set_state(name=f"w{idx}_i{i}", count=i)
            finally:
                fired.set()

        ts = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=5.0)
        assert not any(t.is_alive() for t in ts)

        await asyncio.sleep(0.1)
        assert snapshots, "应有通知送达"
        # 原子绑定后：最高序号的送达快照即最后一次写入的 state 实例（last-write-wins）
        assert snapshots[-1] is vm.state
        unsub()

    def test_pending_buffer_overflow_metrics(self, caplog):
        """CON-03 R1 P1-4: pending buffer 溢出应记录 error 日志 + metrics 指标。"""
        import collections

        from utils.metrics import metrics_registry

        vm = _DefaultVM()
        metrics_registry.reset()
        # _buffer_notification 属于 ViewModelNotifier，经 vm._notifier 调用；
        # 注入小容量 deque 以触发溢出分支
        vm._notifier._pending_notifications = collections.deque(maxlen=3)
        with caplog.at_level("ERROR", logger="ui.viewmodels.observable_mixin"):
            for _ in range(4):
                vm._notifier._buffer_notification([lambda s: None], _DummyState())
        assert any("buffer overflow" in r.getMessage() for r in caplog.records)
        snap = metrics_registry.snapshot()
        op = snap.get("viewmodel_notify")
        assert op is not None, "metrics 应记录 viewmodel_notify 操作"
        assert op.error_codes.get("pending_buffer_overflow", 0) >= 1
        metrics_registry.reset()

    def test_mixin_impl_passes_seq(self):
        """CON-03 R1 P1-3: mixin 代理 `_dispatch_notification_impl` 应透传 seq 到 notifier。"""
        import threading
        from unittest.mock import MagicMock

        vm = _DefaultVM()
        vm.subscribe(lambda s: None)
        seen: list[int | None] = []
        original = vm._notifier._dispatch_notification_impl

        def spy(subs_snap, state_snap, loop, owner_tid, seq=None):
            seen.append(seq)
            return original(subs_snap, state_snap, loop, owner_tid, seq)

        vm._notifier._dispatch_notification_impl = spy  # type: ignore[method-assign] # noqa: PGH003
        fake_loop = MagicMock()
        fake_loop.is_running.return_value = True
        fake_loop.call_soon_threadsafe.return_value = MagicMock()

        vm._dispatch_notification_impl(
            subs_snap=list(vm._subscribers),
            state_snap=vm._state,
            loop=fake_loop,
            owner_tid=threading.get_ident() + 1,  # 不同 tid → cross_thread
            seq=9,
        )
        assert seen[-1] == 9, f"mixin 应透传 seq=9, 实际 {seen[-1]!r}"

    @pytest.mark.asyncio
    async def test_buffered_flush_does_not_override_newer(self):
        """CON-03 P1-1: buffer flush 透传原始 seq——过期缓冲快照不得以更高序号压制新通知。

        旧代码: flush 以 seq=None 重新分配更高序号 → 陈旧 S1 以 seq=N+1 送达并压制
        已排队的新 S2(seq=N) → 最终 delivered=S1, state=S2 → 红。
        """
        import asyncio
        import threading

        vm = _DefaultVM()
        # 模拟 pre-subscribe 状态：无 loop、无 owner_tid
        vm._notifier._main_loop = None
        vm._notifier._owner_tid = -1
        snapshots: list[_DummyState] = []
        vm._notifier._subscribers.append(lambda s: snapshots.append(s))

        # Worker A：无 loop → 缓冲 S1（内部分配 seq=1 并存档）
        vm._set_state(name="S1", count=1)
        assert len(vm._notifier._pending_notifications) == 1
        assert vm._notifier._notify_seq == 1

        # 主线程捕获 loop + owner_tid（模拟 subscribe）
        loop = asyncio.get_running_loop()
        vm._notifier._main_loop = loop
        vm._notifier._owner_tid = threading.get_ident()

        # Worker B：loop 已捕获 → _set_state(S2) 跨线程排队（内部分配 seq=2）
        fired = threading.Event()

        def worker() -> None:
            try:
                vm._set_state(name="S2", count=2)
            finally:
                fired.set()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        assert fired.wait(timeout=2.0), "worker 未在 2s 内完成"
        t.join(timeout=1.0)
        assert vm._notifier._last_queued_seq == 2

        # flush buffer（模拟 subscribe 首次捕获 loop 后 flush pending）：
        # 新代码透传原始 seq=1；旧代码重分配 seq=3 会压制 seq=2 的 S2 → 红
        with vm._notifier._subscribers_lock:
            pending = vm._notifier._pending_notifications
            vm._notifier._pending_notifications = collections.deque(maxlen=64)
        for subs, st, seq in pending:
            vm._notifier._dispatch_notification_impl(subs, st, loop, threading.get_ident(), seq)

        await asyncio.sleep(0.1)
        assert snapshots, "应有通知送达"
        # 最终送达恒等于最新 state（S2）；旧代码最终 delivered=S1 → 红
        assert snapshots[-1].name == "S2", f"最终应送达 S2, 实际 {snapshots[-1]!r}"
        vm._notifier._subscribers.clear()

    @pytest.mark.asyncio
    async def test_fast_path_discards_stale(self):
        """CON-03 P3-1: fast-path 应丢弃过期序号快照（与 fire_and_wrap 守卫对称）。

        旧代码: fast-path 仅推进不丢弃 → 订阅者收到 ['fresh','stale'] → 红。
        需在 async 上下文运行，否则 subscribe 无法捕获运行中的 loop（_main_loop 为 None）。
        """
        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        vm.subscribe(lambda s: snapshots.append(s))
        assert vm._main_loop is asyncio.get_running_loop()
        loop = vm._main_loop
        tid = vm._owner_tid
        subs = list(vm._subscribers)

        v2 = _DummyState(name="fresh", count=2)
        v1 = _DummyState(name="stale", count=1)
        vm._dispatch_notification_impl(subs, v2, loop, tid, seq=2)
        vm._dispatch_notification_impl(subs, v1, loop, tid, seq=1)  # fast-path 过期 → 丢弃
        assert snapshots == [v2], f"fast-path 应丢弃过期快照, 实际 {snapshots!r}"
        vm._notifier._subscribers.clear()


# ============================================================
# Test: 异常隔离 + disposed 语义（T2 / T5 / T7 / T11）
# ============================================================


class TestExceptionIsolationAndDispose:
    """P2 Segment2: 异常隔离、disposed 语义、loop 关闭防御。"""

    def test_t2_invoke_single_subscriber_isolates_per_cb(self):
        """T2: _invoke_single_subscriber 异常隔离（per-cb try/except）。"""
        vm = _CustomNotifyVM()
        calls: list[_DummyState] = []

        def bad_cb(s: _DummyState) -> None:
            raise RuntimeError("bad!")

        def good_cb(s: _DummyState) -> None:
            calls.append(s)

        vm.subscribe(bad_cb)
        vm.subscribe(good_cb)
        vm._set_state(name="x")
        assert len(calls) == 1
        assert calls[0].name == "x"
        assert len(vm._subscriber_errors) == 1
        assert "bad!" in vm._subscriber_errors[0]

    @pytest.mark.asyncio
    async def test_t5_loop_closed_disposed_early_return(self):
        """T5: loop 关闭 + _disposed=True 时 _notify 早返不抛 RuntimeError。"""

        vm = _DefaultVM()
        unsub = vm.subscribe(lambda s: None)
        assert vm._main_loop is asyncio.get_running_loop()

        # 标记 disposed 并调 dispose（Mixin dispose 将 _main_loop 置 None）
        vm.dispose()

        # _main_loop 已置 None → 同步路径；但 _disposed=True，_notify 会短路
        vm._set_state(name="after")  # 不抛异常
        assert len(vm._subscribers) == 0
        unsub()  # 已 dispose，unsub 应该也安全（幂等）

    def test_t7_default_do_notify_isolates_subscriber_exception(self):
        """T7: _do_notify 默认实现中单个 subscriber 异常不中断其余（带 logging）。"""
        import logging

        vm = _DefaultVM()
        good: list[_DummyState] = []

        def bad_cb(s: _DummyState) -> None:
            raise KeyError("boom")

        vm.subscribe(bad_cb)
        vm.subscribe(lambda s: good.append(s))

        # _do_notify 应吞掉 bad_cb 的 KeyError 并记录 warning
        with self.assertLogs(logging.getLogger("ui.viewmodels.observable_mixin"), level="WARNING") as cm:
            vm._set_state(name="t7")

        assert len(good) == 1
        assert good[0].name == "t7"
        # 日志中应包含 subscriber 异常的痕迹
        joined = "\n".join(cm.output)
        assert "subscriber" in joined.lower() or "boom" in joined

    @staticmethod
    def assertLogs(logger, level=None):
        """为 TestExceptionIsolationAndDispose.test_t7 提供 with-statement assertLogs。"""
        import contextlib
        import logging

        @contextlib.contextmanager
        def _cm():
            _logger = logging.getLogger(logger) if isinstance(logger, str) else logger
            old_level = _logger.level
            records: list[logging.LogRecord] = []

            class _H(logging.Handler):
                def emit(self, record):
                    records.append(record)

            handler = _H(level=logging.DEBUG if level is None else getattr(logging, level))
            _logger.addHandler(handler)
            _logger.setLevel(logging.DEBUG)
            try:

                class _NS:
                    output: list[str] = []

                ns = _NS()
                yield ns
            finally:
                _logger.removeHandler(handler)
                _logger.setLevel(old_level)
                ns.output = [handler.formatter.format(r) if handler.formatter else r.getMessage() for r in records]

        return _cm()

    def test_t11_get_loop_or_none_returns_none_after_dispose(self):
        """T11: _get_loop_or_none() 在 disposed=True 时返回 None。"""
        vm = _DefaultVM()
        vm._main_loop = "fake_loop"  # type: ignore[assignment]
        vm._disposed = True
        assert vm._get_loop_or_none() is None


# ============================================================
# Test: TaskCenterVM / HealthScanVM / 同步模式 集成（T10 / T12）
# ============================================================


class TestVMIntegrationContracts:
    """T10 / T12: 同步模式下 TaskCenterVM 行为、HealthScanVM 契约。"""

    def test_t10_cancel_pending_futures_empty_set_no_error(self):
        """T10: HealthScanVM.cancel_pending_futures 空 set 不报错。"""
        from unittest.mock import patch

        with patch("ui.viewmodels.health_scan_view_model.DataProcessor"):
            from ui.viewmodels.health_scan_view_model import HealthScanViewModel

            vm = HealthScanViewModel()
            # 初始化后 _futures 为空
            assert len(vm._futures) == 0
            # 不抛异常
            vm.cancel_pending_futures()
            assert len(vm._futures) == 0
            vm.dispose()

    def test_t12_task_center_sync_mode_updates_state(self):
        """T12: TaskCenterVM 无 loop（同步测试模式）中 _on_tasks_updated 同步更新。"""
        from unittest.mock import patch

        with (
            patch("ui.viewmodels.task_center_view_model.TaskManager") as MockTM,
        ):
            from services.task_manager import AppTask, PersistPendingStatus, TaskStatus
            from ui.viewmodels.task_center_view_model import TaskCenterViewModel

            mock_tm = MockTM.return_value
            mock_tm.get_all_tasks.return_value = []
            mock_tm.get_persistence_pending_snapshot.return_value = PersistPendingStatus(0, 0)
            vm = TaskCenterViewModel()
            # assert 初始 loop 为 None（同步模式）
            assert vm._main_loop is None
            snapshots = []
            vm.subscribe(lambda s: snapshots.append(s))

            fake_task = AppTask(
                id="t1",
                name="sync_task",
                task_type="data_sync",
                status=TaskStatus.RUNNING,
                progress=0.5,
            )
            # 模拟 TM 回调同步调用（非跨线程）
            vm._on_tasks_updated([fake_task])
            assert len(snapshots) >= 1
            assert vm.state.total_count == 1
            vm.dispose()


# ============================================================
# Test: P3-M12-008 静默 except 补充 debug 日志
# ============================================================


class TestSilentExceptDebugLog:
    """P3-M12-008: 两处 except pass 补充 debug 日志以便诊断。"""

    def test_dispose_cancel_failure_logs_debug(self, caplog):
        """dispose 时 cancel handle 失败应记录 debug 日志。"""
        from unittest.mock import MagicMock

        vm = _DefaultVM()
        vm.subscribe(lambda s: None)

        # 设置一个 cancel 会抛异常的 handle
        bad_handle = MagicMock()
        bad_handle.cancel.side_effect = RuntimeError("cancel failed")
        vm._pending_notify_handle = bad_handle

        with caplog.at_level("DEBUG", logger="ui.viewmodels.observable_mixin"):
            vm.dispose()

        # 断言 debug 日志被发出
        assert any("dispose cancel handle failed" in r.getMessage() for r in caplog.records)

    def test_dispatch_cancel_old_handle_failure_logs_debug(self, caplog):
        """跨线程 dispatch 时 cancel old handle 失败应记录 debug 日志。"""
        import threading
        from unittest.mock import MagicMock

        vm = _DefaultVM()
        vm.subscribe(lambda s: None)

        # 设置一个 cancel 会抛异常的 old_handle
        bad_handle = MagicMock()
        bad_handle.cancel.side_effect = RuntimeError("cancel failed")
        vm._pending_notify_handle = bad_handle

        # 构造跨线程场景：fake loop + 不同 tid
        fake_loop = MagicMock()
        fake_loop.is_running.return_value = True
        fake_loop.call_soon_threadsafe.return_value = MagicMock()

        with caplog.at_level("DEBUG", logger="ui.viewmodels.observable_mixin"):
            vm._dispatch_notification_impl(
                subs_snap=list(vm._subscribers),
                state_snap=vm._state,
                loop=fake_loop,
                owner_tid=threading.get_ident() + 1,  # 不同 tid → cross_thread
            )

        assert any("throttle cancel old handle failed" in r.getMessage() for r in caplog.records)


# ============================================================
# F40：在途任务登记与 dispose 取消语义
# ============================================================


class TestInflightTaskLifecycle:
    """F40：dispose 取消 cancellable 在途任务、放行 committing 任务。"""

    @pytest.mark.asyncio
    async def test_dispose_cancels_cancellable_task(self):
        """页面卸载（dispose）取消 cancellable 在途任务（单次测试 / 加载语义）。"""
        import asyncio

        vm = _DefaultVM()
        release = asyncio.Event()

        async def blocking_command():
            vm._track_inflight_cancellable()
            await release.wait()  # 模拟测试/加载挂起中
            return "done"

        task = asyncio.create_task(blocking_command())
        await asyncio.sleep(0)  # 让任务执行到挂起点并完成登记
        assert task in vm._notifier._inflight_tasks

        vm.dispose()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()
        await asyncio.sleep(0)  # done callback 执行后登记表清空
        assert task not in vm._notifier._inflight_tasks

    @pytest.mark.asyncio
    async def test_dispose_leaves_committing_task_running(self):
        """已进入提交（committing）的任务 dispose 放行：不被取消、自然完成落库。"""
        import asyncio

        vm = _DefaultVM()
        gate = asyncio.Event()
        release = asyncio.Event()

        async def committing_command():
            vm._track_inflight_cancellable()
            await asyncio.sleep(0)
            vm._mark_inflight_committing()  # 已发出 service 写调用
            gate.set()
            await release.wait()
            return "committed"

        task = asyncio.create_task(committing_command())
        await gate.wait()  # 确保 task 已真正进入 committing 阶段
        vm.dispose()

        release.set()
        assert await task == "committed"  # 未被取消，写流程跑完
        assert not task.cancelled()

    @pytest.mark.asyncio
    async def test_dispose_cancels_unmarked_only_when_cancellable(self):
        """混合在途：cancellable 取消、committing 放行（同一 VM 多任务）。"""
        import asyncio

        vm = _DefaultVM()
        gate = asyncio.Event()
        release = asyncio.Event()

        async def cancellable_cmd():
            vm._track_inflight_cancellable()
            await release.wait()

        async def committing_cmd():
            vm._track_inflight_cancellable()
            await asyncio.sleep(0)
            vm._mark_inflight_committing()  # 未经独立 track 直接升级
            gate.set()
            await release.wait()
            return "ok"

        task_c = asyncio.create_task(cancellable_cmd())
        task_w = asyncio.create_task(committing_cmd())
        await gate.wait()  # task_w 已进入 committing
        vm.dispose()

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task_c
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task_c.cancelled()
        release.set()
        assert await task_w == "ok"

    @pytest.mark.asyncio
    async def test_track_idempotent_no_duplicate_callback(self):
        """重复 track 同一任务不重复登记（done 清理仅一次语义）。"""
        import asyncio

        vm = _DefaultVM()

        async def cmd():
            vm._track_inflight_cancellable()
            vm._track_inflight_cancellable()

        await asyncio.create_task(cmd())
        await asyncio.sleep(0)  # 让 done callback 调度执行
        assert vm._notifier._inflight_tasks == {}  # done 后自动清理，无泄漏

    @pytest.mark.asyncio
    async def test_completed_task_auto_evicted(self):
        """任务完成后自动从登记表移除（done callback），无内存泄漏。"""
        import asyncio

        vm = _DefaultVM()

        async def cmd():
            vm._track_inflight_cancellable()
            await asyncio.sleep(0)

        task = asyncio.create_task(cmd())
        await task
        await asyncio.sleep(0)  # 让 done callback 调度执行
        assert vm._notifier._inflight_tasks == {}

    def test_track_outside_task_context_is_noop(self):
        """无运行中 task 的同步上下文（如渲染期误调）静默跳过，不抛异常。"""
        vm = _DefaultVM()
        vm._track_inflight_cancellable()  # 无 asyncio task 上下文
        assert vm._notifier._inflight_tasks == {}

    @pytest.mark.asyncio
    async def test_dispose_from_other_thread_cancels_via_threadsafe(self):
        """非 loop 线程 dispose → cancel 经 call_soon_threadsafe 投递回 VM loop（F40 跨线程路径）。"""
        import asyncio
        import threading

        vm = _DefaultVM()
        started = asyncio.Event()

        async def cmd():
            # 绑定 _main_loop（模拟 subscribe 捕获；门面委托为 _get_loop_or_none）
            assert vm._get_loop_or_none() is not None
            vm._track_inflight_cancellable()
            started.set()
            await asyncio.sleep(3600)

        task = asyncio.create_task(cmd())
        await started.wait()

        disposed = threading.Event()

        def other_thread_dispose():
            vm.dispose()  # 非 loop 线程调用
            disposed.set()

        t = threading.Thread(target=other_thread_dispose)
        t.start()

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task  # 取消经 threadsafe 投递后在本 loop 生效
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()
        t.join(timeout=5)
        assert disposed.is_set()
        assert task.cancelled()

    @pytest.mark.asyncio
    async def test_dispose_with_bound_loop_cancels_directly(self):
        """loop 线程内 dispose 且 _main_loop 已绑定 → running is captured_loop 直接取消。"""
        import asyncio

        vm = _DefaultVM()
        assert vm._get_loop_or_none() is not None  # 绑定 _main_loop

        started = asyncio.Event()

        async def cmd():
            vm._track_inflight_cancellable()
            started.set()
            await asyncio.sleep(3600)

        task = asyncio.create_task(cmd())
        await started.wait()
        vm.dispose()  # 同线程、在 loop 上下文内

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()


# ============================================================
# D08-12：update_state 原子读-改-写
# ============================================================


class TestUpdateState:
    """``_update_state``：锁内基于最新 state 的读-改-写（TOCTOU 修复）。"""

    def test_update_state_applies_transform_and_notifies(self):
        """transform 收到最新 state；订阅者收到新快照。"""
        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        vm.subscribe(lambda s: snapshots.append(s))

        vm._update_state(lambda s: replace(s, count=s.count + 1))

        assert vm.state.count == 1
        assert len(snapshots) == 1
        assert snapshots[0] is vm.state

    def test_update_state_none_means_no_change_and_no_notify(self):
        """transform 返回 None：state 不变、不通知、不消耗序号。"""
        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        vm.subscribe(lambda s: snapshots.append(s))
        original = vm.state
        seq_before = vm._notifier._notify_seq

        vm._update_state(lambda s: None)

        assert vm.state is original
        assert snapshots == []
        assert vm._notifier._notify_seq == seq_before

    def test_update_state_after_dispose_does_not_call_transform(self):
        """disposed 后不执行 transform（避免副作用），不抛异常。"""
        vm = _DefaultVM()
        vm.dispose()
        calls: list[int] = []

        def _transform(s: _DummyState) -> _DummyState:
            calls.append(1)
            return replace(s, count=99)

        vm._update_state(_transform)

        assert calls == []
        assert vm.state.count == 0

    def test_update_state_transform_exception_leaves_state_and_releases_lock(self):
        """transform 抛异常：state/序号不变，锁已释放（后续写入不死锁）。"""
        vm = _DefaultVM()
        snapshots: list[_DummyState] = []
        vm.subscribe(lambda s: snapshots.append(s))
        seq_before = vm._notifier._notify_seq

        def _boom(s: _DummyState) -> _DummyState:
            raise ValueError("transform boom")

        with pytest.raises(ValueError, match="transform boom"):
            vm._update_state(_boom)

        assert vm.state.count == 0
        assert snapshots == []
        assert vm._notifier._notify_seq == seq_before

        # 锁未被异常泄漏：后续更新可正常完成
        vm._update_state(lambda s: replace(s, count=7))
        assert vm.state.count == 7

    def test_update_state_serializes_concurrent_read_modify_write(self):
        """并发读-改-写被同一临界区串行化，两次递增不丢失（无 lost update）。"""
        import threading
        import time

        vm = _DefaultVM()
        entered = threading.Event()
        release = threading.Event()

        def _slow_increment(s: _DummyState) -> _DummyState:
            entered.set()
            assert release.wait(timeout=2.0), "release 未被置位（测试卡死）"
            return replace(s, count=s.count + 1)

        t1 = threading.Thread(target=lambda: vm._update_state(_slow_increment), daemon=True)
        t1.start()
        assert entered.wait(timeout=2.0), "第一个 transform 未进入"

        t2_started = threading.Event()

        def _second_increment() -> None:
            t2_started.set()
            vm._update_state(lambda s: replace(s, count=s.count + 10))

        t2 = threading.Thread(target=_second_increment, daemon=True)
        t2.start()
        assert t2_started.wait(timeout=2.0)
        time.sleep(0.05)
        # 第二个 update 必须阻塞在锁上——证明读-改-写不可交错
        assert t2.is_alive(), "第二个 update_state 未被串行化（锁失效）"

        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert not t1.is_alive() and not t2.is_alive()
        assert vm.state.count == 11


# ============================================================
# D09-01：_shutdown_lock 重入死锁 + 跨线程 subscribe 覆写 _owner_tid
# ============================================================


def _flush_pending_in_thread(vm: _DefaultVM, timeout: float = 5.0) -> tuple[threading.Thread, threading.Event]:
    """在独立线程的独立事件循环内调用 ``_get_loop_or_none()`` 触发 pending flush。

    用线程 + ``join(timeout)`` 而非直接在测试线程调用：一旦 flush 在锁内同步回调
    订阅者（D09-01 缺陷），重入同一非重入锁会让工作线程永久卡死；此处以
    ``is_alive()`` / ``finished`` 断言失败收场，不会让整个 pytest 进程挂死
    （daemon 线程不阻塞解释器退出）。
    """
    finished = threading.Event()

    async def _capture() -> None:
        vm._get_loop_or_none()

    def _worker() -> None:
        asyncio.run(_capture())
        finished.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=timeout)
    return t, finished


class TestShutdownLockReentrancy:
    """D09-01：pending flush 期间订阅者重入状态变更方法不得自死锁。"""

    def test_pending_flush_reentrant_set_state_no_deadlock(self):
        """flush 回调内 ``_set_state`` 不死锁，且重入产生的新快照最终生效。"""
        vm = _DefaultVM()
        received: list[str] = []

        def _cb(s: _DummyState) -> None:
            received.append(s.name)
            if s.name == "buffered":
                vm._set_state(name="reentrant")

        with vm._subscribers_lock:
            vm._subscribers.append(_cb)

        # 无 loop 场景：通知进入 pending 缓冲
        vm._set_state(name="buffered")
        assert len(vm._notifier._pending_notifications) == 1

        t, finished = _flush_pending_in_thread(vm)
        assert not t.is_alive(), "get_loop_or_none 的 pending flush 在 5s 内未返回（同线程自死锁）"
        assert finished.is_set(), "flush 未正常返回（工作线程抛异常）"
        assert received == ["buffered", "reentrant"], f"缓冲通知与重入通知应各送达一次, 实际 {received!r}"
        assert vm.state.name == "reentrant"

    def test_pending_flush_reentrant_subscribe_no_deadlock(self):
        """flush 回调内 ``subscribe`` 不死锁（订阅同样需要 _shutdown_lock）。"""
        vm = _DefaultVM()
        resubscribed: list[bool] = []

        def _cb(s: _DummyState) -> None:
            if not resubscribed:
                resubscribed.append(True)
                vm.subscribe(lambda s2: None)

        with vm._subscribers_lock:
            vm._subscribers.append(_cb)

        vm._set_state(name="buffered")
        assert len(vm._notifier._pending_notifications) == 1

        t, finished = _flush_pending_in_thread(vm)
        assert not t.is_alive(), "get_loop_or_none 的 pending flush 在 5s 内未返回（重入 subscribe 自死锁）"
        assert finished.is_set(), "flush 未正常返回（工作线程抛异常）"
        assert resubscribed == [True]
        assert len(vm._notifier._subscribers) == 2

    def test_pending_flush_reentrant_dispose_no_deadlock(self):
        """flush 回调内 ``dispose`` 不死锁，且 dispose 语义（disposed/清空订阅）成立。"""
        vm = _DefaultVM()

        def _cb(s: _DummyState) -> None:
            vm.dispose()

        with vm._subscribers_lock:
            vm._subscribers.append(_cb)

        vm._set_state(name="buffered")
        assert len(vm._notifier._pending_notifications) == 1

        t, finished = _flush_pending_in_thread(vm)
        assert not t.is_alive(), "get_loop_or_none 的 pending flush 在 5s 内未返回（重入 dispose 自死锁）"
        assert finished.is_set(), "flush 未正常返回（工作线程抛异常）"
        assert vm.disposed is True
        assert vm._notifier._subscribers == []


class TestCrossThreadSubscribeOwnership:
    """D09-01：`_main_loop` 已绑定后，后台线程 subscribe 不得覆写 `_owner_tid`。"""

    @pytest.mark.asyncio
    async def test_background_thread_subscribe_does_not_override_owner_tid(self):
        """后台线程（无运行中 loop）subscribe 后 `_owner_tid` 仍为主循环线程。"""
        vm = _DefaultVM()
        main_tid = threading.get_ident()
        loop = asyncio.get_running_loop()
        vm.subscribe(lambda s: None)
        assert vm._notifier._owner_tid == main_tid
        assert vm._notifier._main_loop is loop

        done = threading.Event()

        def _worker() -> None:
            vm.subscribe(lambda s: None)
            done.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        assert done.wait(timeout=5.0), "后台线程 subscribe 未在 5s 内返回（疑似死锁）"
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert len(vm._notifier._subscribers) == 2
        assert vm._notifier._owner_tid == main_tid, "后台线程 subscribe 覆写了 _owner_tid（跨线程误判为同线程）"
        assert vm._notifier._main_loop is loop

    @pytest.mark.asyncio
    async def test_background_thread_subscribe_then_set_state_dispatches_on_loop_thread(self):
        """后台线程 subscribe 后再写 state，通知必须回到 loop 线程送达（不得后台直调）。"""
        vm = _DefaultVM()
        main_tid = threading.get_ident()
        delivered: list[tuple[int, str]] = []
        vm.subscribe(lambda s: delivered.append((threading.get_ident(), s.name)))
        assert vm._notifier._main_loop is asyncio.get_running_loop()

        done = threading.Event()

        def _worker() -> None:
            vm.subscribe(lambda s: None)
            vm._set_state(name="from_bg")
            done.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        assert done.wait(timeout=5.0), "后台线程未在 5s 内完成"
        t.join(timeout=5.0)
        assert not t.is_alive()

        await asyncio.sleep(0.1)
        assert delivered, "后台线程写入应经主 loop 送达订阅者"
        assert delivered[-1][1] == "from_bg"
        assert delivered[-1][0] == main_tid, "订阅者应在 loop 线程被调用（后台线程直调即跨线程 fast-path 误判）"
