"""toast_manager — 声明式组件 (Phase B.4).

从命令式 class 子类重写为 ``@ft.component`` 函数组件范式
(CLAUDE.md §3.2 MVVM, §3.3 声明式 UI).

变更要点:
- ``ToastCard`` 从 ft.Container 子类改为 ``@ft.component def ToastCard(data, on_dismiss)``
  + ``use_state`` (hover/expanded/dismissing) + ``use_effect`` (timer 生命周期)
- ``ToastManager`` 已去单例化（review05-E15）：不再持有实例级可变状态，
  核心逻辑为无状态模块级函数 ``show(page, ...)`` / ``stop_all()``（显式依赖 page）；
  保留仅为 ``page.toast`` 动态挂载的薄壳（避免 utils→ui 反向依赖），不残留跨测试状态
- toast 队列通过 ``ToastManagerState`` (Observable) 驱动 ``ToastManagerView`` 重渲染
- asyncio 任务生命周期用 ``use_effect(setup, [], cleanup=cleanup)`` 管理
- R2: ``_run_timer`` 中 ``except asyncio.CancelledError: raise``；
  cleanup 中 ``gather_for_shutdown_cleanup`` 不重新抛出（关机清理语义）
- D09-12: ``show()`` 可从任意线程调用；无 ``ft.context.page`` 上下文（工作线程 /
  后台协程）时队列写入经 ``page.run_task`` 封送回事件循环，避免
  ``ft.Observable`` 通知抛 ``RuntimeError: The context is not associated with any page``
- ``gather_for_shutdown_cleanup`` 保留（``stop_all`` 优雅停机）

消费方适配:
    ``app/application.py`` 启动时 ``page.toast = ToastManager(page)`` 完成挂载
    （供 UI 层 ``page.toast.show(...)`` 调用），并将 ``ToastManagerView()`` 渲染进
    RootView 的 ``ft.Stack``（二者共享同一 renderer）以真正显示 toast。
"""

import asyncio
import concurrent.futures
import logging
import os
import platform
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

import flet as ft

from ui.components.flet_type_helpers import (
    safe_controls,
    safe_icon,
    safe_icon_str,
    safe_on_click,
    safe_on_hover,
)
from ui.i18n import I18n
from ui.theme import AppColors, AppStyles
from utils.async_utils import gather_for_shutdown_cleanup
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)


# ============================================================================
# 常量
# ============================================================================

LONG_TEXT_THRESHOLD = 80
COLLAPSED_MAX_LINES = 3
MAX_TOAST_COUNT = 5


# ============================================================================
# 数据模型
# ============================================================================


@dataclass
class ToastData:
    """单个 toast 的不可变数据（传递给 ToastCard 组件）。

    P2-10: 新增 action_text/on_action 支持操作按钮（如"打开文件夹"）。
    """

    id: int
    message: str
    icon: str
    toast_type: str
    duration: int
    action_text: str | None = None
    on_action: Callable[[], None] | None = None

    def __eq__(self, other: object) -> bool:
        """仅按 id 比较 — Callable 字段不参与相等性判断（P2-10）。

        ft.observable 的 list 赋值会触发元素比较；on_action 是 Callable，
        逐字段比较有歧义，id 已足够标识唯一 toast。
        """
        if not isinstance(other, ToastData):
            return NotImplemented
        return self.id == other.id


@ft.observable
@dataclass
class ToastManagerState(ft.Observable):
    """Toast 队列 Observable 状态源。

    ``ToastManagerView`` 通过 ``ft.use_state(get_global_state)`` 订阅，
    ``show()`` 更新 ``toasts`` 触发 Observable 通知，框架自动重渲染。
    """

    toasts: list[ToastData] = field(default_factory=list)


# ============================================================================
# 全局状态（module-level singleton）
# ============================================================================

_state: ToastManagerState | None = None
_state_lock = threading.Lock()

# 进程级可变状态（review05-E15）:
# 原状态置于 ToastManager 实例（_next_id/_is_stopping/_lock），跨测试残留成 R15 缺口。
# 现全部提升为模块级，由 _reset_state_for_test 重置，实例不再持有可变状态。
_next_id: int = 0
_is_stopping: bool = False
_mutation_lock = threading.Lock()


def get_global_state() -> ToastManagerState:
    """获取全局 ToastManagerState 单例。"""
    global _state
    with _state_lock:
        if _state is None:
            _state = ToastManagerState()
        return _state


# 全局任务追踪（供 stop_all 取消所有活动任务）
# page.run_task 返回的是 concurrent.futures.Future，因此类型需覆盖三类任务句柄，
# 否则会把 toast 定时任务误当"非法类型"拒绝，使其成为关机孤儿（P0-1 同根因）。
_active_tasks: set[asyncio.Task | asyncio.Future | concurrent.futures.Future] = set()
_active_tasks_lock = threading.Lock()


def _register_task(
    task: asyncio.Task | asyncio.Future | concurrent.futures.Future | None,
) -> None:
    """注册任务到全局追踪集合（线程安全，自动清理）。"""
    if not isinstance(task, (asyncio.Task, asyncio.Future, concurrent.futures.Future)):
        return
    with _active_tasks_lock:
        _active_tasks.add(task)

    def on_done(t: asyncio.Task | asyncio.Future | concurrent.futures.Future) -> None:
        with _active_tasks_lock:
            _active_tasks.discard(t)

    task.add_done_callback(on_done)


def _reset_state_for_test() -> None:
    """测试隔离：重置全局 state、任务集合与进程级可变状态（E15）。

    单元测试 autouse fixture 调用，避免跨测试泄漏。
    """
    global _state, _next_id, _is_stopping
    with _state_lock:
        _state = None
    with _active_tasks_lock:
        _active_tasks.clear()
    with _mutation_lock:
        _next_id = 0
        _is_stopping = False


# ============================================================================
# 导出引导 (P2-10)
# ============================================================================


async def open_export_folder(filepath: str) -> None:
    """打开导出文件所在文件夹 (桌面端 action toast 回调).

    跨平台守卫 (§0.5.12.2 #52): os.startfile 仅 Windows 可用, 其他平台静默跳过.
    R16: os.startfile 经 asyncio.to_thread 提交 (Python stdlib, 不阻塞事件循环).
    """
    if platform.system() != "Windows":
        return
    folder = os.path.dirname(os.path.abspath(filepath))  # noqa: ASYNC240  # 低危纯路径字符串计算
    if not folder or not os.path.isdir(folder):  # noqa: ASYNC240  # 一次性目录存在性检查（µs 级）
        return
    await asyncio.to_thread(os.startfile, folder)  # type: ignore[attr-defined]  # [reason: os.startfile 仅 Windows 存在, 已有 platform 守卫, 类型存根跨平台缺失]


# ============================================================================
# 颜色/图标映射
# ============================================================================
#
# F04: 颜色不固化导入期 Hex 快照 —— 保存 AppColors 语义名，渲染时经
# ``_resolve_color`` 读取当期主题色，主题热切换后新/旧 toast 均取新色。
_TOAST_COLOR_NAMES = {
    "success": "SUCCESS",
    "error": "ERROR",
    "warning": "WARNING",
    "info": "INFO",
}
_TOAST_ICON_MAP = {
    "success": ft.Icons.CHECK_CIRCLE,
    "error": ft.Icons.ERROR,
    "warning": ft.Icons.WARNING,
    "info": ft.Icons.INFO,
}


def _resolve_color(toast_type: str) -> str:
    """解析 toast 类型到当期主题色 (F04: 渲染时读取 AppColors, 不固化快照)."""
    name = _TOAST_COLOR_NAMES.get(toast_type, _TOAST_COLOR_NAMES["info"])
    return getattr(AppColors, name)


def _resolve_icon(toast_type: str) -> str:
    """解析 toast 类型到图标. 未知类型 fallback 到 info.

    ``ToastData.icon`` 为 str 契约; ``safe_icon_str`` 仅做类型断言 (运行时保持 IconData),
    避免 pyright 报 ``IconData`` 不可分配给 ``str``.
    """
    return safe_icon_str(_TOAST_ICON_MAP.get(toast_type, _TOAST_ICON_MAP["info"]))


# ============================================================================
# 无状态 API（显式依赖 page）
# ============================================================================

# 进程级可变状态（_next_id/_is_stopping/_mutation_lock）定义于上方"全局状态"节。
# 以下均为无状态模块级函数：唯一动态依赖经 ``page`` 显式传入，不隐式持有跨调用状态。


def _get_page() -> ft.Page | None:
    """安全获取 ``ft.context.page``；无 page 上下文（工作线程 / 后台协程）时返回 None。"""
    try:
        return ft.context.page
    except RuntimeError:
        return None


def _dispatch_to_page(page: ft.Page, mutation: Callable[[], None]) -> bool:
    """把 Observable 写入封送回 page 事件循环执行（无 page 上下文时的兜底，D09-12）。

    机理（锁定版本 flet 只读源码）：队列写入 ``state.toasts = ...`` 触发
    ``Observable._notify`` → 订阅者 ``ObservableSubscription.__on_change`` →
    ``Component._schedule_update``，后者内部读 ``ft.context.page``；工作线程 /
    后台协程无该 ContextVar 时抛 ``RuntimeError: The context is not associated with
    any page``，异常直接冒泡到 ``page.toast.show`` 调用方。

    ``Page.run_task`` 先 ``_context_page.set(page)`` 再 ``asyncio.run_coroutine_threadsafe``
    （``call_soon_threadsafe`` 复制调用方 context），故投递出的任务内
    ``ft.context.page`` 可用，写入可安全触发通知。

    Returns:
        是否成功投递；投递失败（如事件循环已关闭）仅告警并丢弃该 toast，不阻断调用方。
    """

    async def _runner() -> None:
        mutation()

    try:
        page.run_task(_runner)
    except asyncio.CancelledError:
        raise  # R2: CancelledError 必须传播
    except Exception as exc:
        logger.warning("[ToastManager] Toast dispatch to page failed: %s", DataSanitizer.sanitize_error(exc))
        return False
    return True


def show(
    page: ft.Page | None,
    message: str,
    toast_type: str = "info",
    duration: int = 10,
    action_text: str | None = None,
    on_action: Callable[[], None] | None = None,
) -> None:
    """显示 toast 通知（无状态，显式依赖 page）。

    Note:
        同步、可从任意线程调用（``page.toast.show`` 是跨线程公开入口）。无 page
        上下文（工作线程 / 后台协程）时队列写入经 ``page.run_task`` 封送，避免
        ``ft.Observable`` 通知在 ``ft.context.page`` 缺失时抛 RuntimeError（D09-12）。

    Args:
        page: 目标页面（调用方显式传入，不在实例/闭包中持有）
        message: 显示文本
        toast_type: 'info' / 'success' / 'error' / 'warning'
        duration: 自动消失秒数, 普通 toast 下限 10s (低于 10 会被 clamp 到 10, 见 §2.3)
        action_text: 操作按钮文本 (P2-10); None 时不显示按钮
        on_action: 操作按钮回调 (P2-10); action_text 非空时必填
    """
    if page is None or _is_stopping:
        return

    # 防御：空 page.controls 时挂载动画 overlay 会崩溃 Flet Dart 渲染器
    if not page.controls:
        logger.warning(
            "[ToastManager] Suppressed toast notification because page has no controls: %s",
            message,
        )
        return

    icon = _resolve_icon(toast_type)

    # P2-10: action toast 用更长 duration (30s), 给用户足够时间点击操作
    if action_text is not None:
        duration = 30
    else:
        # 无障碍最低标准 (docs/flet/accessibility-baseline.md §2.3): 普通 toast
        # duration 不得低于 10s (对齐本函数默认值), 防止瞬态通知对读屏用户不可达
        duration = max(10, duration)

    def _enqueue() -> None:
        """入队：id 自增 + 队列读改写 + 提交快照（须在 page 上下文中执行）。"""
        global _next_id
        # _mutation_lock 保护 id 自增 + 队列读改写原子性（get_global_state 用 _state_lock，异锁嵌套安全）。
        # 锁面只覆盖读改写与写回：读改写与 state.toasts 赋值必须同临界区，拆开会让并发 show/
        # _remove_toast 的读快照交错覆盖（丢更新 / 复活已移除项）。
        with _mutation_lock:
            _next_id += 1
            new_toast = ToastData(
                id=_next_id,
                message=message,
                icon=icon,
                toast_type=toast_type,
                duration=duration,
                action_text=action_text,
                on_action=on_action,
            )
            state = get_global_state()
            new_list = [*state.toasts, new_toast]
            # 限制最大数量，移除最旧
            while len(new_list) > MAX_TOAST_COUNT:
                new_list.pop(0)
            # dataclass __setattr__ 触发 _notify → ToastManagerView 重渲染
            state.toasts = new_list

    if _get_page() is None:
        # 无 page 上下文（工作线程 / 后台协程）：直写 Observable 会在 _notify 内抛 RuntimeError
        _dispatch_to_page(page, _enqueue)
        return
    _enqueue()


def _remove_toast(toast_id: int) -> None:
    """从队列移除指定 toast（供 ToastCard dismiss 回调）。

    与 ``show()`` 同以 ``_mutation_lock`` 保护读改写原子性：show 可从任意线程
    调用（page.toast.show 是跨线程公开入口），无锁过滤列表会与并发 show 的
    读改写交错丢更新（如移除期间新增的 toast 被旧快照覆盖）。
    """
    with _mutation_lock:
        state = get_global_state()
        state.toasts = [t for t in state.toasts if t.id != toast_id]


async def stop_all() -> None:
    """优雅停机：取消所有活动任务并清空队列。

    幂等，可多次调用。使用 ``gather_for_shutdown_cleanup`` 等待所有任务
    清理完成（CancelledError 视为预期结果，不重新抛出）。
    """
    global _is_stopping
    _is_stopping = True

    with _active_tasks_lock:
        tasks_snapshot = list(_active_tasks)

    valid_tasks = [
        t for t in tasks_snapshot if isinstance(t, (asyncio.Task, asyncio.Future, concurrent.futures.Future))
    ]
    for task in valid_tasks:
        if not task.done():
            task.cancel()

    if valid_tasks:
        # concurrent.futures.Future 需桥接为 asyncio.Future 才可被 gather 收集
        watchers = [asyncio.wrap_future(t) if isinstance(t, concurrent.futures.Future) else t for t in valid_tasks]
        await gather_for_shutdown_cleanup(*watchers)

    state = get_global_state()
    state.toasts = []


class ToastManager:
    """无状态 ``page.toast`` 挂载壳（review05-E15 去单例化）。

    进程内唯一可变状态（``_next_id`` / ``_is_stopping`` / toast 队列）全部驻留本模块，
    由 ``_reset_state_for_test`` 重置，实例只保留 ``page`` 一个依赖引用，不持有
    跨调用/跨测试残留的类级或实例级可变状态（即不再作为"事实单例"承载状态）。

    本壳仅作 ``page.toast = ToastManager(page)`` 动态挂载的薄委托：``shutdown.py``
    （utils 层）经 ``page.toast.stop_all()`` 访问到进程级停机能力，
    避免 utils→ui 反向依赖（import-linter "R1: utils must not import business layers" 契约）。首选用模块级无状态函数
    ``show(page, ...)`` / ``stop_all()``（显式传 page）。
    """

    MAX_TOAST_COUNT = MAX_TOAST_COUNT

    def __init__(self, page: ft.Page | None = None):
        self.page = page

    def show(
        self,
        message: str,
        toast_type: str = "info",
        duration: int = 10,
        action_text: str | None = None,
        on_action: Callable[[], None] | None = None,
    ) -> None:
        """委托模块级 ``show(self.page, ...)``。"""
        show(self.page, message, toast_type, duration, action_text, on_action)

    def _remove_toast(self, toast_id: int) -> None:
        """委托模块级 ``_remove_toast``。"""
        _remove_toast(toast_id)

    async def stop_all(self) -> None:
        """委托模块级 ``stop_all``。"""
        await stop_all()


# ============================================================================
# 声明式渲染组件
# ============================================================================


@ft.component
def ToastManagerView() -> ft.Container:
    """声明式 Toast 渲染组件，订阅全局 ``ToastManagerState``。

    消费方将本组件实例加入 page 的 overlay 列表即可显示 toast
    （具体挂载方式由消费方负责，见 ``app/application.py`` 的 RootView）。

    自动重渲染：``ToastManager.show()`` 更新 state.toasts 触发 Observable 通知，
    本组件通过 ``ft.use_state(get_global_state)`` 订阅，框架自动重渲染。
    """
    ft.use_state(get_global_state)  # 订阅状态变化
    state = get_global_state()

    def _on_dismiss(toast_id: int) -> None:
        """ToastCard dismiss 回调：从队列移除（委托模块级 _remove_toast，与 show 同锁）。"""
        _remove_toast(toast_id)

    return ft.Container(
        content=ft.Column(
            # D18-001: 每张卡显式绑定 toast ID 作为 control key。frozen 列表重建时
            # 无 key 的 dataclass 按位置配对（ObjectPatch 的 ("pos", n)），删除前项会
            # 把前项的 hook state（hover/展开/dismissing）与 timer 迁移给后项；
            # 显式 key 使配对按 ("k", key)，state/timer 与 toast ID 同寿。
            controls=[ToastCard(data=td, on_dismiss=_on_dismiss, key=f"toast_{td.id}") for td in state.toasts],
            spacing=10,
            alignment=ft.MainAxisAlignment.END,
            horizontal_alignment=ft.CrossAxisAlignment.END,
        ),
        right=20,
        bottom=20,
        width=360,
        bgcolor=AppColors.TRANSPARENT,
    )


@ft.component
def ToastCard(data: ToastData, on_dismiss: Callable[[int], None], *, key: str | None = None) -> ft.Container:
    """声明式单个 Toast 卡片。

    ``key`` 仅用于声明式列表的稳定身份：由 ``@ft.component`` 装饰器消费并写入
    ``Component.key``，不会传入函数体；frozen 列表据此按 toast ID 而非位置配对
    （见 ``ToastManagerView`` 的调用点）。

    状态驱动:
    - ``is_hovered``: hover 暂停倒计时
    - ``is_expanded``: 长文本展开/折叠
    - ``is_dismissing``: dismiss 动画进行中

    任务生命周期:
    - ``use_effect(setup, [], cleanup=cleanup)`` 启动计时器
    - cleanup 中 ``gather_for_shutdown_cleanup`` 等待 task 取消完成
        （R2: CancelledError 视为预期结果，不重新抛出）
    - ``_run_timer`` 中 ``except asyncio.CancelledError: raise`` 确保
        CancelledError 传播（R2 红线）
    """
    is_hovered, set_is_hovered = ft.use_state(False)
    is_expanded, set_is_expanded = ft.use_state(False)
    is_dismissing, set_is_dismissing = ft.use_state(False)

    # F04: 订阅主题状态，主题热切换时重渲染并重算 toast 颜色（已显示 toast 也取新色）。
    ft.use_state(AppColors.get_observable_state)
    toast_color = _resolve_color(data.toast_type)

    is_long_text = len(data.message) > LONG_TEXT_THRESHOLD

    # use_ref 持久化最新 hover/expand 状态（供 timer 闭包读取最新值）
    # 注意：这不是 cache 命令式实例，是 cache 状态快照（符合声明式范式）
    hovered_ref = ft.use_ref(lambda: False)
    expanded_ref = ft.use_ref(lambda: False)
    hovered_ref.current = is_hovered
    expanded_ref.current = is_expanded

    task_ref = ft.use_ref(lambda: None)

    def setup() -> None:
        """挂载时启动计时器任务。"""
        try:
            page = ft.context.page
        except RuntimeError:
            page = None
        if page is None:
            return

        async def _run_timer() -> None:
            try:
                await asyncio.sleep(0.3)
                remaining = data.duration
                while remaining > 0:
                    if not hovered_ref.current and not expanded_ref.current:
                        remaining -= 0.1
                    await asyncio.sleep(0.1)
                set_is_dismissing(True)
                await asyncio.sleep(0.3)  # 等待 dismiss 动画
                on_dismiss(data.id)
            except asyncio.CancelledError:
                raise  # R2: CancelledError 必须传播以配合优雅停机
            except Exception as exc:
                logger.debug("[ToastManager] Auto-dismiss failed: %s", DataSanitizer.sanitize_error(exc), exc_info=True)

        task = page.run_task(_run_timer)
        task_ref.current = task  # type: ignore[reportAttributeAccessIssue]  # use_ref(None) 推断 MutableRef[None]，实际承载 asyncio.Task（沿用既有 hovered/expanded ref 模式）
        _register_task(task)

    async def cleanup() -> None:
        """卸载时取消任务并等待清理完成（R2 兼容）。

        使用 ``gather_for_shutdown_cleanup`` 等待 task 取消完成，
        CancelledError 视为预期结果（关机清理语义），不重新抛出。
        """
        task = task_ref.current
        if task is None:
            return
        if not task.done():
            task.cancel()
        # page.run_task 返回 concurrent.futures.Future，asyncio.gather 仅接受
        # asyncio awaitable，须桥接为 asyncio.Future（P0-1 根因）。
        watcher = asyncio.wrap_future(task) if isinstance(task, concurrent.futures.Future) else task
        # gather_for_shutdown_cleanup 内部 return_exceptions=True，
        # CancelledError 不重新抛出（关机清理场景专用）
        await gather_for_shutdown_cleanup(watcher)

    ft.use_effect(setup, dependencies=[], cleanup=cleanup)

    # --- 渲染参数 ---
    opacity = 0 if is_dismissing else 1
    offset_x = 1.1 if is_dismissing else 0

    max_lines = None if is_expanded else COLLAPSED_MAX_LINES
    expand_icon = ft.Icons.KEYBOARD_ARROW_UP if is_expanded else ft.Icons.KEYBOARD_ARROW_DOWN
    expand_tooltip = I18n.get("common_collapse") if is_expanded else I18n.get("common_expand")

    text_control = ft.Text(
        data.message,
        size=AppStyles.FONT_SIZE_LG,
        color=AppColors.TEXT_PRIMARY,
        width=270,
        max_lines=max_lines,
        overflow=ft.TextOverflow.ELLIPSIS,
        tooltip=I18n.get("toast_expand_hint") if is_long_text else None,
    )

    content_col_controls: list[ft.Control] = [text_control]
    if is_long_text:
        content_col_controls.append(
            ft.Row(
                [
                    ft.Container(expand=True),
                    ft.IconButton(
                        icon=expand_icon,
                        icon_size=AppStyles.FONT_SIZE_TITLE,
                        icon_color=AppColors.PRIMARY,
                        tooltip=expand_tooltip,
                        on_click=lambda e: set_is_expanded(not is_expanded),
                        style=ft.ButtonStyle(padding=0),
                    ),
                ],
                alignment=ft.MainAxisAlignment.END,
                height=20,
            ),
        )

    def _on_hover(e: ft.ControlEvent) -> None:
        set_is_hovered(e.data == "true")

    def _on_dismiss_click(e: ft.ControlEvent) -> None:
        if is_dismissing:
            return
        set_is_dismissing(True)
        on_dismiss(data.id)

    def _on_action_click(e: ft.ControlEvent) -> None:
        """P2-10: 执行 action 回调并 dismiss toast。"""
        if is_dismissing:
            return
        if data.on_action is not None:
            try:
                data.on_action()
            except Exception as exc:
                logger.warning(
                    "[ToastManager] Action callback failed: %s", DataSanitizer.sanitize_error(exc), exc_info=True
                )
        set_is_dismissing(True)
        on_dismiss(data.id)

    # P2-10: action 按钮 (Material Snackbar 范式, 文本下方右侧)
    if data.action_text is not None:
        content_col_controls.append(
            ft.Row(
                [
                    ft.Container(expand=True),
                    ft.TextButton(
                        data.action_text,
                        on_click=safe_on_click(_on_action_click),
                        style=ft.ButtonStyle(
                            color=toast_color,
                            padding=0,
                        ),
                    ),
                ],
                alignment=ft.MainAxisAlignment.END,
                height=28,
            ),
        )

    return ft.Container(
        content=ft.Row(
            safe_controls(
                [
                    ft.Icon(safe_icon(data.icon), color=toast_color, size=AppStyles.FONT_SIZE_XL),
                    ft.Column(
                        content_col_controls,
                        spacing=2,
                        alignment=ft.MainAxisAlignment.CENTER,
                    ),
                    ft.IconButton(
                        ft.Icons.CLOSE,
                        icon_size=AppStyles.FONT_SIZE_TITLE,
                        icon_color=AppColors.TEXT_SECONDARY,
                        on_click=safe_on_click(_on_dismiss_click),
                        tooltip=I18n.get("common_close"),
                    ),
                ],
            ),
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            vertical_alignment=ft.CrossAxisAlignment.START,
        ),
        padding=AppStyles.SPACING_MD,
        bgcolor=AppColors.SURFACE,
        border=ft.Border.only(left=ft.BorderSide(4, toast_color)),  # type: ignore[untyped]  # [reason: ft.Border.only/ft.BorderSide 类型存根缺失, 返回 Any, flet 类型标注滞后]
        border_radius=8,
        shadow=ft.BoxShadow(
            spread_radius=1,
            blur_radius=10,
            color=ft.Colors.with_opacity(0.1, AppColors.SHADOW),
            offset=ft.Offset(0, 4),
        ),
        offset=ft.Offset(offset_x, 0),
        animate_offset=ft.Animation(300, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(300, ft.AnimationCurve.EASE_IN),
        opacity=opacity,
        on_hover=safe_on_hover(_on_hover),
    )
