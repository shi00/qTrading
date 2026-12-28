"""ObservableViewModelMixin — 跨线程安全的 VM 可观察协议（review01-A10 组合化）。

架构演进（review01-A10）：
- 原实现将全部跨线程通知状态机（subscribers/locks/loop/disposed/pending）作为
  mixin 字段混入宿主 VM 命名空间，宿主 __init__ 必须记得调用 `_init_mixin_fields()`，
  漏调即产生运行时 AttributeError。
- 现拆为 `ViewModelNotifier`（组合内核）承载全部状态机，mixin 变为薄门面委托
  notifier。通知逻辑状态封闭在 Notifier 内，不再污染 VM 命名空间，
  "忘记初始化 mixin 字段"的失败模式被消除（notifier 在 __init__ 自建）。
- VM 代码零改动：`self._set_state(...)` / `self.subscribe(...)` / `self.dispose()`
  仍可用，由 mixin 委托 notifier。VM 覆盖的扩展点（_invoke_single_subscriber /
  _do_notify / _dispatch_notification / _on_after_dispose / _set_state）通过
  notifier 调回 owner 实现；`_get_loop_or_none` 由 mixin 直接委托
  notifier.get_loop_or_none()（当前无 VM override，调用面不变）。

保留的架构约束（自原 mixin 吸收）：
- subscribe / dispose / _set_state / _notify 为骨架，跨线程修复不可被绕过
- dispose 三步原子关闭协议：shutdown_lock 临界区内翻转 _disposed + 取快照，锁外做 cancel
- loop 用强引用；_owner_tid 每次 subscribe 刷新绑定到最新线程（Skeptic P1 #8）
- _pending_notifications deque maxlen=1000（Skeptic P1 #7）
- _do_notify 默认 per-cb try/except 异常隔离（Skeptic P1 #4）
- fire_and_wrap 以默认参数绑定快照防 late-binding；每 cb 前查 disposed（P0 #3）
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, TypeVar, cast

from utils.metrics import metrics_registry
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

_MAX_PENDING = 1000  # deque 上限，无 loop 场景下 OOM 防护

# F40：在途任务阶段标记。cancellable = 结果无持久化语义，dispose 可安全取消；
# committing = 已进入提交（service 写调用已发出），dispose 必须放行自然完成——
# 直接取消会让 UI 侧「宣称未提交」而线程池写线程可能最终落库（磁盘才是 SSOT）。
_INFLIGHT_CANCELLABLE = "cancellable"
_INFLIGHT_COMMITTING = "committing"

T = TypeVar("T")


class ViewModelNotifier[T]:
    """跨线程安全的 VM 可观察状态机（review01-A10 组合内核）。

    承载原 ObservableViewModelMixin 的全部通知状态（subscribers/锁/loop/disposed/pending），
    通过 ``owner`` 引用回读宿主扩展点（``_invoke_single_subscriber`` / ``_do_notify`` /
    ``_dispatch_notification`` / ``_get_loop_or_none``）与 ``_state``。

    状态封闭在本类内，不污染宿主 VM 命名空间；宿主在 __init__ 中创建 notifier 实例。
    """

    def __init__(self, owner: object) -> None:
        self._owner = owner
        self._subscribers: list[Callable[[T], None]] = []
        self._subscribers_lock = threading.RLock()
        self._shutdown_lock = threading.Lock()
        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._owner_tid: int = -1
        self._disposed = False
        self._pending_notify_handle: object | None = None
        self._pending_notifications: deque = deque(maxlen=_MAX_PENDING)
        # F40：在途任务登记（task → phase）。写入与 done callback 均在任务的 loop
        # 线程串行执行；dispose 快照经 _shutdown_lock 保护。
        self._inflight_tasks: dict[asyncio.Task, str] = {}
        # CON-03: 单调序号（_notify_seq 分配全序 / _delivered_seq 已送达上界 /
        # _last_queued_seq 已排队上界），用于跨线程过期快照丢弃。
        self._notify_seq = 0
        self._delivered_seq = 0
        self._last_queued_seq = 0

    # ------------------------------------------------------------------
    # 外部 API
    # ------------------------------------------------------------------

    def subscribe(self, callback: Callable[[T], None]) -> Callable[[], None]:
        """订阅 state 变化，返回退订函数。

        尝试捕获 loop，并在「尚未绑定 loop（首次捕获或纯同步无 loop 单测）」或
        「订阅线程即已绑定 loop 线程」时刷新 `_owner_tid`（D09-01：不再无条件覆写，
        否则后台线程 subscribe 会把自身 tid 伪装成 owner tid）。
        谁在锁内置换走 pending 队列，谁就负责 flush（D09-09）——即使本次并未
        首次捕获 loop（`_main_loop` 已由并发 subscribe / get_loop_or_none 设置），
        缓冲通知也不会被静默丢弃。
        """
        with self._subscribers_lock:
            self._subscribers.append(callback)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        # 锁顺序 shutdown → subscribers，与 set_state_and_notify / notify / dispose /
        # get_loop_or_none 一致；loop 与 owner_tid 在同一临界区内成对快照，避免与
        # 并发 dispose 清零 _main_loop/_owner_tid 交错出不一致的 flush 参数（D09-09）。
        pending_to_flush: deque | None = None
        flush_loop: asyncio.AbstractEventLoop | None = None
        flush_tid = -1
        with self._shutdown_lock:
            if loop is not None and self._main_loop is None and not self._disposed:
                self._main_loop = loop
            # D09-01：`_owner_tid` 只在「尚未绑定 loop（首次捕获 / 纯同步无 loop 单测）」
            # 或「订阅线程就是已绑定 loop 线程」时刷新。旧实现在锁外无条件覆写，会让
            # 后台线程把自身 tid 伪装成 owner tid，后续通知被误判为同线程 fast-path，
            # 直接在后台线程回调 Flet 订阅者（跨线程 set_state）。
            if not self._disposed and (self._main_loop is None or loop is self._main_loop):
                self._owner_tid = threading.get_ident()
            if self._main_loop is not None and not self._disposed:
                with self._subscribers_lock:
                    if self._pending_notifications:
                        pending_to_flush = self._pending_notifications
                        self._pending_notifications = deque(maxlen=_MAX_PENDING)
                        flush_loop = self._main_loop
                        flush_tid = self._owner_tid

        if pending_to_flush is not None and flush_loop is not None:
            # flush 透传缓冲项原始 seq（CON-03 P1-1），避免重分配更高序号压制新通知；
            # 仅在锁外分发，规避持锁回调引发的重入死锁。
            for subs_snap, state_snap, seq in pending_to_flush:
                self._dispatch_notification_impl(subs_snap, state_snap, flush_loop, flush_tid, seq)

        def _unsubscribe() -> None:
            with self._subscribers_lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return _unsubscribe

    def set_state_and_notify(self, changes: Mapping[str, Any]) -> None:
        """原子：写 state + 捕获快照 + 分配序号（同一临界区，CON-03 R1 P1-1）。

        供 ``ObservableViewModelMixin._set_state`` 委托，保证「序号反映写入完成时刻」——
        任何时序下送达快照恒等于最后一次写入的 state（``delivered == state`` 不变量）。
        """
        owner = cast(Any, self._owner)
        with self._shutdown_lock:
            if self._disposed:
                return
            with self._subscribers_lock:
                owner._state = replace(owner._state, **changes)
                self._notify_seq += 1
                my_seq = self._notify_seq
                subs_snapshot: list[Callable[[T], None]] = list(self._subscribers)
                state_snapshot = owner._state
                loop_captured = self._main_loop
                owner_tid_captured = self._owner_tid
        self._finish_notify(subs_snapshot, state_snapshot, loop_captured, owner_tid_captured, my_seq)

    def update_state(self, transform: Callable[[T], T | None]) -> None:
        """原子：在临界区内基于最新 ``owner._state`` 做读-改-写 + 捕获快照 + 分配序号。

        供「翻页/依赖既有字段的派生更新」等需要先读后写的场景使用：``transform`` 在
        ``_shutdown_lock`` + ``_subscribers_lock`` 临界区内接收**最新** state，返回新
        state；返回 ``None`` 表示无变化（不写 state、不消耗序号、不通知）。这消除了
        「锁外读 state → 锁内写」的 TOCTOU（并发写者插入后旧值覆盖新值）窗口。

        约束：
        - ``transform`` 必须是纯计算，**不得**回调 ``_set_state`` / ``update_state`` /
          ``notify`` 等状态变更方法（``_shutdown_lock`` 非重入，会自锁死）；
        - 通知分发在锁外执行（``_finish_notify``），送达快照==本次写入 state（CON-03）;
        - ``transform`` 抛出异常时不写 state、不消耗序号，异常向调用方传播。
        """
        owner = cast(Any, self._owner)
        with self._shutdown_lock:
            if self._disposed:
                return
            with self._subscribers_lock:
                new_state = transform(cast(T, owner._state))
                if new_state is None:
                    return
                owner._state = new_state
                self._notify_seq += 1
                my_seq = self._notify_seq
                subs_snapshot: list[Callable[[T], None]] = list(self._subscribers)
                state_snapshot = new_state
                loop_captured = self._main_loop
                owner_tid_captured = self._owner_tid
        self._finish_notify(subs_snapshot, state_snapshot, loop_captured, owner_tid_captured, my_seq)

    def notify(self) -> None:
        """state 变化后通知所有订阅者（直接 _notify 路径；锁内读 state + 分配序号原子绑定）。

        锁内读取 ``owner._state`` 作为快照，消除「调用方锁外读 state 与锁内分配序号」
        之间并发写者插入的窗口——送达快照恒等于序号对应的 state（CON-03 P2-1）。
        跨线程直写路径应使用 ``set_state_and_notify``（CON-03 R2 P1）。
        """
        owner = cast(Any, self._owner)
        if self._disposed:
            return

        with self._shutdown_lock:
            if self._disposed:
                return
            with self._subscribers_lock:
                self._notify_seq += 1
                my_seq = self._notify_seq
                subs_snapshot: list[Callable[[T], None]] = list(self._subscribers)
                state_snapshot = cast(T, owner._state)
            loop_captured = self._main_loop
            owner_tid_captured = self._owner_tid

        self._finish_notify(subs_snapshot, state_snapshot, loop_captured, owner_tid_captured, my_seq)

    def _finish_notify(
        self,
        subs_snapshot: list[Callable[[T], None]],
        state_snapshot: T,
        loop_captured: asyncio.AbstractEventLoop | None,
        owner_tid_captured: int,
        my_seq: int,
    ) -> None:
        """通知分发公共出口：无订阅早返 / 无 loop 走 buffer 或同步 / 有 loop 走统一调度。"""
        if not subs_snapshot:
            return

        if loop_captured is None:
            if owner_tid_captured in (None, -1):
                self._buffer_notification(subs_snapshot, state_snapshot, my_seq)
            else:
                self._do_notify(subs_snapshot, state_snapshot)
            return

        self._dispatch_notification_impl(subs_snapshot, state_snapshot, loop_captured, owner_tid_captured, my_seq)

    # ------------------------------------------------------------------
    # 在途任务管理（F40）：dispose 取消 cancellable、放行 committing
    # ------------------------------------------------------------------

    def _ensure_tracked(self, task: asyncio.Task, phase: str) -> None:
        """登记任务（幂等）：已登记仅升级 phase，未登记插入并挂 done 自动清理。"""
        if task not in self._inflight_tasks:
            self._inflight_tasks[task] = phase
            task.add_done_callback(lambda t: self._inflight_tasks.pop(t, None))
        elif self._inflight_tasks[task] != phase and phase == _INFLIGHT_COMMITTING:
            self._inflight_tasks[task] = _INFLIGHT_COMMITTING

    def track_inflight_cancellable(self) -> None:
        """登记当前 task 为 cancellable（无运行中 task / loop 的上下文静默跳过）。

        命令入口调用；页面卸载（dispose）时该任务被取消。幂等：重复登记不重复挂 callback。
        """
        try:
            task = asyncio.current_task()
        except RuntimeError:
            return  # 无 running loop（同步渲染期等）无从登记，也无须取消
        if task is None:
            return
        self._ensure_tracked(task, _INFLIGHT_CANCELLABLE)

    def mark_inflight_committing(self) -> None:
        """把当前 task 升级为 committing（F40 语义分层：dispose 放行不取消）。

        未 track 的任务（如宿主直 await 提交协程）也登记为 committing，保证任何
        已进入提交阶段的任务都不会被 dispose 取消——取消写线程后宣称未提交即
        掩盖「线程池写可能最终落库」的事实（磁盘 SSOT，取消不宣称结果）。
        """
        try:
            task = asyncio.current_task()
        except RuntimeError:
            return
        if task is None:
            return
        self._ensure_tracked(task, _INFLIGHT_COMMITTING)

    def _cancel_inflight_on_dispose(self, captured_loop: asyncio.AbstractEventLoop | None) -> None:
        """dispose 的取消投递（锁外执行）：取消 cancellable，committing 放行。

        直接 cancel 仅当当前线程正运行 VM loop（``running is captured_loop``）；
        ``captured_loop is None``（未绑定 loop 的测试/宿主直驱场景）时任务必在当前
        线程 loop 内被 track，退化为「当前线程有运行中 loop 即直接取消」。否则经
        ``call_soon_threadsafe`` 投递避免 ``Task.cancel`` 的跨线程竞争；loop 缺失
        （disposed 前从未捕获且当前无 running loop）或已关闭时跳过取消——任务自然
        完成或随 loop 终结，不构成泄漏。CancelledError 由任务自身调用链 raise
        （R2），本方法不吞取消。
        """
        if not self._inflight_tasks:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        direct = running is not None and (captured_loop is None or running is captured_loop)
        for task, phase in list(self._inflight_tasks.items()):
            if phase != _INFLIGHT_CANCELLABLE or task.done():
                continue
            if direct:
                task.cancel()
            elif captured_loop is not None and captured_loop.is_running():
                try:
                    captured_loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:
                    logger.debug("[ViewModelNotifier] dispose inflight cancel skipped (loop closed)", exc_info=True)

    def dispose(self) -> None:
        """清理资源（三步原子关闭协议）。

        1. shutdown_lock 临界区：_disposed=True，取 subs/pending 快照，清 subs/deque，断 loop
        2. 锁外：cancel pending notify handle + 取消 cancellable 在途任务（F40）
        3. 调用宿主扩展点 _on_after_dispose(subs_snapshot, captured_loop)

        幂等：即使宿主已置 _disposed 仍需完成清理（基础操作均幂等）。
        """
        with self._shutdown_lock:
            self._disposed = True
            with self._subscribers_lock:
                subs_snapshot: list[Callable[[T], None]] = list(self._subscribers)
                pending_snapshot: deque = self._pending_notifications
                self._subscribers.clear()
                self._pending_notifications = deque(maxlen=_MAX_PENDING)
            captured_handle = self._pending_notify_handle
            self._pending_notify_handle = None
            captured_loop = self._main_loop
            self._main_loop = None
            self._owner_tid = -1

        if captured_handle is not None and hasattr(captured_handle, "cancel") and not isinstance(captured_handle, bool):
            try:
                cast(Any, captured_handle).cancel()
            except Exception:
                logger.debug("[ViewModelNotifier] dispose cancel handle failed", exc_info=True)

        # F40：取消 cancellable 在途任务（committing 放行自然完成）。
        # captured_loop 在锁内先取快照，判定不依赖已清空的 _main_loop/_owner_tid。
        self._cancel_inflight_on_dispose(captured_loop)

        self._on_after_dispose(subs_snapshot, pending_snapshot, captured_loop)

    def get_loop_or_none(self) -> asyncio.AbstractEventLoop | None:
        """Lazy loop capture getter（宿主创建 task 场景统一入口）。

        pending 缓冲通知的 flush 在 ``_shutdown_lock`` 内只置换 deque 并快照
        ``(loop, owner_tid)``，锁外再分发（D09-01）：订阅者回调可重入
        ``_set_state`` / ``update_state`` / ``dispose`` / ``subscribe``，它们都取
        同一非重入 ``_shutdown_lock``，持锁回调会与其同线程自死锁。
        """
        if self._disposed:
            return None
        maybe_loop = self._main_loop
        if isinstance(maybe_loop, asyncio.AbstractEventLoop):
            if maybe_loop.is_running():
                return maybe_loop
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        pending_to_flush: deque | None = None
        flush_tid = -1
        if self._main_loop is None and not self._disposed:
            with self._shutdown_lock:
                if self._main_loop is None and not self._disposed:
                    self._main_loop = loop
                    self._owner_tid = threading.get_ident()
                    if self._pending_notifications:
                        with self._subscribers_lock:
                            pending_to_flush = self._pending_notifications
                            self._pending_notifications = deque(maxlen=_MAX_PENDING)
                        # owner_tid 在锁内快照，避免并发 dispose 清零后取到不一致参数
                        flush_tid = self._owner_tid

        if pending_to_flush is not None:
            # flush 透传缓冲项原始 seq（CON-03 P1-1），避免重分配更高序号压制新通知；
            # 锁外分发，规避持锁回调引发的重入自死锁（D09-01）。
            for s, st, seq in pending_to_flush:
                self._dispatch_notification_impl(s, st, loop, flush_tid, seq)
        return loop

    @property
    def disposed(self) -> bool:
        return self._disposed

    # ------------------------------------------------------------------
    # 扩展点：委托回宿主（mixin 默认实现，VM 可覆盖）
    # ------------------------------------------------------------------

    def _invoke_single_subscriber(self, cb: Callable[[T], None], snap: T) -> None:
        owner = self._owner
        hook = getattr(owner, "_invoke_single_subscriber", None)
        if hook is not None and hook.__func__ is not ViewModelNotifier._invoke_single_subscriber:
            hook(cb, snap)
            return
        try:
            cb(snap)
        except Exception as e:
            logger.error(
                "[ViewModelNotifier] subscriber callback failed: %s",
                DataSanitizer.sanitize_error(e),
                exc_info=True,
            )

    def _do_notify(self, subs_snap: list[Callable[[T], None]], state_snap: T) -> None:
        owner = self._owner
        hook = getattr(owner, "_do_notify", None)
        if hook is not None and hook.__func__ is not ViewModelNotifier._do_notify:
            hook(subs_snap, state_snap)
            return
        for cb in subs_snap:
            if self._disposed:
                return
            self._invoke_single_subscriber(cb, state_snap)

    def _dispatch_notification(self, subs_snap: list[Callable[[T], None]], state_snap: T) -> None:
        owner = self._owner
        hook = getattr(owner, "_dispatch_notification", None)
        if hook is not None and hook.__func__ is not ViewModelNotifier._dispatch_notification:
            hook(subs_snap, state_snap)
            return
        loop = self._main_loop
        owner_tid = self._owner_tid
        if loop is None:
            if owner_tid in (None, -1):
                self._buffer_notification(subs_snap, state_snap)
            else:
                self._do_notify(subs_snap, state_snap)
            return
        self._dispatch_notification_impl(subs_snap, state_snap, loop, owner_tid)

    def _on_after_dispose(
        self,
        subs_snapshot: list[Callable[[T], None]],
        pending_snapshot: deque,
        captured_loop: asyncio.AbstractEventLoop | None,
    ) -> None:
        owner = self._owner
        hook = getattr(owner, "_on_after_dispose", None)
        if hook is not None and hook.__func__ is not ViewModelNotifier._on_after_dispose:
            hook(subs_snapshot, pending_snapshot, captured_loop)

    # ------------------------------------------------------------------
    # 内部实现（非扩展点）
    # ------------------------------------------------------------------

    def _buffer_notification(
        self,
        subs_snap: list[Callable[[T], None]],
        state_snap: T,
        seq: int | None = None,
    ) -> None:
        """缓冲无 loop 场景的通知；存原始 seq 供 flush 透传（CON-03 P1-1）。

        ``seq`` 未传时锁内分配（``_dispatch_notification`` 扩展点路径）。溢出判定与
        append 同临界区，避免并发 flush 换 deque 时检查/写入分离的 TOCTOU（P3-2）。
        """
        with self._subscribers_lock:
            if seq is None:
                self._notify_seq += 1
                seq = self._notify_seq
            dq = self._pending_notifications
            # CON-03 R1 P1-4: 用 deque 自身 maxlen 判定溢出（append 将丢弃最旧时），
            # 与测试注入 maxlen 的判定一致；升级为 error + metrics 便于运维可见。
            if dq.maxlen is not None and len(dq) >= dq.maxlen:
                logger.error(
                    "[ViewModelNotifier] pending notification buffer overflow (maxlen=%d); oldest dropped",
                    dq.maxlen,
                )
                metrics_registry.record_error("viewmodel_notify", "pending_buffer_overflow")
            dq.append((subs_snap, state_snap, seq))

    def _dispatch_notification_impl(
        self,
        subs_snap: list[Callable[[T], None]],
        state_snap: T,
        loop: asyncio.AbstractEventLoop,
        owner_tid: int,
        seq: int | None = None,
    ) -> None:
        """统一跨线程调度：同线程 fast-path / 跨线程 call_soon_threadsafe + 合并节流 + 过期丢弃。

        ``seq`` 为单调序号（由 ``set_state_and_notify`` / ``notify`` 分配；未传时内部分配）：
        - 跨线程排队前：``_last_queued_seq >= seq`` → 已有更新通知排队，本过期快照直接丢弃；
        - 回调执行前：``my_seq < _delivered_seq`` → cancel 未生效的过期回调自我丢弃；
        - 同线程 fast-path：``seq <= _delivered_seq`` → 丢弃过期快照（与 fire_and_wrap 对称，
          CON-03 P3-1）；否则推进 ``_delivered_seq`` 并送达，使后续过期跨线程回调被丢弃（P1-2）。
        """
        if seq is None:  # 非 notify 路径（pending flush / 外部直调）内部分配
            with self._subscribers_lock:
                self._notify_seq += 1
                seq = self._notify_seq

        cross_thread = owner_tid != -1 and threading.get_ident() != owner_tid and loop.is_running()

        if not cross_thread:
            if seq <= self._delivered_seq:
                return  # 过期快照（防御性守卫，正常单写者时序下不可达）
            self._delivered_seq = seq
            self._do_notify(subs_snap, state_snap)
            return

        def fire_and_wrap(
            subs_closure: list[Callable[[T], None]] = subs_snap,
            state_closure: T = state_snap,
            my_seq: int = seq,
        ) -> None:
            if self._disposed:
                return
            if my_seq < self._delivered_seq:
                return  # cancel 未生效的过期回调，丢弃
            self._delivered_seq = my_seq
            self._do_notify(subs_closure, state_closure)

        with self._subscribers_lock:
            if self._last_queued_seq >= seq:
                return  # 已有更新的通知排队，本通知为过期快照，丢弃
            old_handle = self._pending_notify_handle
            try:
                handle = loop.call_soon_threadsafe(fire_and_wrap)
            except RuntimeError:
                return
            self._pending_notify_handle = handle
            self._last_queued_seq = seq

        if old_handle is not None and hasattr(old_handle, "cancel") and not isinstance(old_handle, bool):
            try:
                cast(Any, old_handle).cancel()
            except Exception:
                logger.debug("[ViewModelNotifier] throttle cancel old handle failed", exc_info=True)


class ObservableViewModelMixin[T]:
    """ViewModel 可观察协议薄门面（review01-A10 组合化，UIX-09 契约强化）。

    内部持有 ``ViewModelNotifier`` 实例承载全部通知状态机；本 mixin 仅做委托，
    保持 ``subscribe`` / ``_set_state`` / ``dispose`` / ``state`` / ``_get_loop_or_none``
    的既有调用面不变。子类必须在 __init__ 中初始化 ``self._state``，
    并在末尾调用 ``self._init_mixin_fields()``（创建 notifier 并绑定宿主）。
    """

    _state: T
    _notifier: ViewModelNotifier[T]

    # ------------------------------------------------------------------
    # 兼容代理属性：供测试与视图模型透明访问内部 notifier 状态
    # ------------------------------------------------------------------
    @property
    def _subscribers(self) -> list[Callable[[T], None]]:
        return self._notifier._subscribers

    @property
    def _subscribers_lock(self) -> threading.RLock:
        return self._notifier._subscribers_lock

    @property
    def disposed(self) -> bool:
        return self._notifier.disposed

    @property
    def _disposed(self) -> bool:
        return self._notifier.disposed

    @_disposed.setter
    def _disposed(self, value: bool) -> None:
        self._notifier._disposed = value

    @property
    def _main_loop(self) -> asyncio.AbstractEventLoop | None:
        return self._notifier._main_loop

    @_main_loop.setter
    def _main_loop(self, value: asyncio.AbstractEventLoop | None) -> None:
        self._notifier._main_loop = value

    @property
    def _owner_tid(self) -> int:
        return self._notifier._owner_tid

    @_owner_tid.setter
    def _owner_tid(self, value: int) -> None:
        self._notifier._owner_tid = value

    @property
    def _pending_notifications(self) -> deque:
        return self._notifier._pending_notifications

    @_pending_notifications.setter
    def _pending_notifications(self, value: deque) -> None:
        self._notifier._pending_notifications = value

    @property
    def _pending_notify_handle(self) -> object | None:
        return self._notifier._pending_notify_handle

    @_pending_notify_handle.setter
    def _pending_notify_handle(self, value: object | None) -> None:
        self._notifier._pending_notify_handle = value

    # ------------------------------------------------------------------
    # 初始化辅助：子类 __init__ 末尾必须调用本方法
    # ------------------------------------------------------------------
    def _init_mixin_fields(self) -> None:
        """初始化 Notifier 实例（幂等）。"""
        if not hasattr(self, "_notifier"):
            self._notifier = ViewModelNotifier[T](self)

    # ------------------------------------------------------------------
    # 对外只读属性
    # ------------------------------------------------------------------
    @property
    def state(self) -> T:
        """View 只读 state snapshot, 不可变。"""
        return self._state

    # ==================================================================
    # 骨架方法：委托 notifier（不可被绕过）
    # ==================================================================

    def subscribe(self, callback: Callable[[T], None]) -> Callable[[], None]:
        return self._notifier.subscribe(callback)

    def _notify(self) -> None:
        self._notifier.notify()

    def dispose(self) -> None:
        self._notifier.dispose()

    def _track_inflight_cancellable(self) -> None:
        """登记当前 task 为 cancellable（F40：dispose 时取消；见 ViewModelNotifier）。"""
        self._notifier.track_inflight_cancellable()

    def _mark_inflight_committing(self) -> None:
        """把当前 task 升级为 committing（F40：dispose 放行不取消；见 ViewModelNotifier）。"""
        self._notifier.mark_inflight_committing()

    def _get_loop_or_none(self) -> asyncio.AbstractEventLoop | None:
        return self._notifier.get_loop_or_none()

    def _dispatch_notification_impl(
        self,
        subs_snap: list[Callable[[T], None]],
        state_snap: T,
        loop: asyncio.AbstractEventLoop,
        owner_tid: int,
        seq: int | None = None,
    ) -> None:
        """统一跨线程调度实现（代理 notifier；测试/VM 可直接调用）。"""
        self._notifier._dispatch_notification_impl(subs_snap, state_snap, loop, owner_tid, seq)

    # ==================================================================
    # 内部实现（非扩展点，子类不 override；统一 disposed guard）
    # ==================================================================

    def _set_state(self, **changes: Any) -> None:
        """Update state fields (dataclasses.replace) and notify subscribers.

        统一 disposed guard；子类覆盖时应先调用 super()._set_state。
        委托 ``set_state_and_notify`` 实现「写 state + 捕获快照 + 分配序号」原子绑定
        （CON-03 R1 P1-1），避免直写 + ``_notify()`` 的跨线程过期快照窗口。
        """
        if self._notifier.disposed:
            return
        self._notifier.set_state_and_notify(changes)

    def _update_state(self, transform: Callable[[T], T | None]) -> None:
        """原子读-改-写 state 并通知（委托 ``ViewModelNotifier.update_state``）。

        用于「先读最新 state 再派生写」的场景（如翻页依赖 total_pages、刷新需
        clamp 当前页），避免锁外读 + 锁内写的 TOCTOU。``transform`` 返回 ``None``
        表示无变化不通知；不得在 ``transform`` 内回调状态变更方法（见 notifier 文档）。
        """
        self._notifier.update_state(transform)
