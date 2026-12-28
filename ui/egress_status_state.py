"""UI 层 Egress 会话计数瞬时信号源 (Observable, 对齐 cache_cleared_state 模式).

SEC-03 状态栏指示器「本会话外发 N 次」的实时刷新信号源。

架构约定（避免引入新抽象，复用 cache_cleared_state / I18nState 模式）:
- 声明式组件（app_layout）经 ``ft.use_state(get_egress_status_state)`` 订阅 Observable, 自动重渲染
- 发送方（app_layout 挂载时注册的 EgressAudit listener）调 ``notify_egress_count(count, page)``
  就地写 ``count`` 触发通知
- ``count`` 即会话计数（进程内单调, 重启归零）, 值变化触发重渲染; 语义与 `load` 一致
- 纯 ``ui/`` 层: 仅依赖横切叶子 ``utils.sanitizers`` 做日志脱敏（R9）, 不 import 任何
  业务层（utils 是横切叶子, ui→utils 合法; 订阅关系在 app_layout 组合根建立）, R1 / R16 通过
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

import flet as ft

from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)


@ft.observable
@dataclass
class EgressStatusState(ft.Observable):
    """Egress 会话计数 Observable 状态源 (UI 层).

    显式继承 ``ft.Observable`` 使 pyright 识别 ``subscribe`` 等方法;
    ``@ft.observable`` 检测 ``Observable in __mro__`` 后 no-op 返回原类.

    ``count`` 为本次进程启动以来累计外发次数（内存单调, 重启归零）。值变化时
    Flet 自动通知已订阅组件重渲染（app_layout 状态栏文本）。
    """

    count: int = 0


_egress_status_state: EgressStatusState | None = None

# 无 page 上下文且无可投递 page 时的待落值：下一次有 page 上下文时补写（R21：
# 不得把「已发生外发」静默伪装成「无外发」）。
_pending_count: int | None = None
# RLock：`_apply_count` 在锁内写 Observable（比较+赋值须原子，否则并发直写会倒退），
# 订阅者回调（组件重渲染调度）若未来重入本模块不会被自死锁。
_pending_lock = threading.RLock()


def get_egress_status_state() -> EgressStatusState:
    """获取 Egress 会话计数信号源单例（对齐 cache_cleared_state 的 Observable 单例模式）。"""
    global _egress_status_state
    if _egress_status_state is None:
        _egress_status_state = EgressStatusState()
    return _egress_status_state


def _get_page() -> ft.Page | None:
    """安全获取 ``ft.context.page``；无 page 上下文（后台协程 / 工作线程）时返回 None。"""
    try:
        return ft.context.page
    except RuntimeError:
        return None


def _dispatch_to_page(page: ft.Page, mutation: Callable[[], None]) -> bool:
    """把 Observable 写入封送回 page 事件循环执行（无 page 上下文时的兜底，D09-12）。

    ``Page.run_task`` 先 ``_context_page.set(page)`` 再 ``asyncio.run_coroutine_threadsafe``
    （``call_soon_threadsafe`` 复制调用方 context），故投递出的任务内
    ``ft.context.page`` 可用，写入可安全触发通知（见 ``notify_egress_count`` 的 Note）。

    Returns:
        是否成功投递；投递失败（如事件循环已关闭）仅告警，由调用方降级为待落值。
    """

    async def _runner() -> None:
        mutation()

    try:
        page.run_task(_runner)
    except asyncio.CancelledError:
        raise  # R2: CancelledError 必须传播
    except Exception as exc:
        logger.warning("[EgressStatus] Count dispatch to page failed: %s", DataSanitizer.sanitize_error(exc))
        return False
    return True


def _apply_count(value: int) -> None:
    """把会话计数写入 Observable（须在 page 上下文中调用）。

    - 先取走「待落值」并与入参取较大者，保证无 page 期间发生的计数不丢失（R21）；
    - 比较+赋值在 ``_pending_lock`` 内完成并只接受更大值：封送任务晚于后续就地写入
      执行（乱序投递）或并发直写时，状态栏计数不会倒退。
    """
    global _pending_count
    with _pending_lock:
        pending = _pending_count
        _pending_count = None
        target = value if pending is None else max(pending, value)
        state = get_egress_status_state()
        if target > state.count:
            state.count = target


def notify_egress_count(count: int, page: ft.Page | None = None) -> None:
    """更新会话外发计数并触发重渲染（EgressAudit 会话计数 listener 回调）。

    Args:
        count: 会话累计外发次数（EgressAudit 进程内单调计数）。
        page: 状态栏所在 page（``StatusBarShell`` 订阅时捕获）；仅在没有 page 上下文时
            用于把写入封送回事件循环。

    Note:
        ``EgressAudit.record()`` 在 AI 后台协程（TaskManager 任务）中同步回调本函数，
        该上下文不含 ``ft.context.page``（ContextVar 不跨 task 传播），直写 Observable 会在
        ``Component._schedule_update`` 内抛
        ``RuntimeError: The context is not associated with any page``；异常随后被
        ``EgressAudit.record`` 的 listener 隔离吞掉 → 状态栏外发计数静默失灵（D09-12）。
        故无 page 上下文时经 ``page.run_task`` 封送（其任务内 page ContextVar 可用）。
    """
    global _pending_count
    value = int(count)
    if _get_page() is not None:
        _apply_count(value)
        return

    def _deferred_apply() -> None:
        _apply_count(value)

    if page is not None and _dispatch_to_page(page, _deferred_apply):
        return

    # 无 page 上下文且无可投递 page：不能写 Observable，也不得静默丢弃该计数（R21）
    with _pending_lock:
        _pending_count = value if _pending_count is None else max(_pending_count, value)
    logger.warning("[EgressStatus] page unavailable; deferred session egress count %d", value)


def _reset_state_for_test() -> None:
    """测试隔离：丢弃当前单例（连带其 Observable 订阅者）与待落值。

    app_layout 组件经 ``ft.use_state(get_egress_status_state)`` 订阅单例；单元测试
    挂载组件后不卸载, 订阅者（ObservableSubscription）会随单例残留到后续测试,
    在无 page 上下文的测试中触发 ``notify_egress_count`` 时抛
    ``RuntimeError: The context is not associated with any page``。
    重置为 None 后旧实例连同订阅者一起被丢弃, 与 toast_manager._reset_state_for_test
    等模块级可变状态隔离惯例一致（R7）。
    """
    global _egress_status_state, _pending_count
    _egress_status_state = None
    with _pending_lock:
        _pending_count = None
