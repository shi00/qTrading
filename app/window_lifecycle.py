"""窗口生命周期管理：从 main.py 抽取的窗口几何、对话框管理、shutdown/upgrade/disconnect 流程。

抽取目的：将 main.py 中依赖 Flet Page 和 ShutdownCoordinator 的闭包改为可测的纯函数与类，
为 main.py 重构（Task 6.3）做准备。

依赖关系：app 层 → utils 层（ShutdownCoordinator 类型注解、UILogger、log_exception_with_severity）
+ core 层（I18n 关闭进度对话框文案），不导入 ui/services/strategies/data，符合 R1 分层架构。
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

import flet as ft

from app.error_logging import log_exception_with_severity
from core.i18n import I18n
from utils.log_decorators import UILogger
from utils.shutdown import ShutdownCoordinator, flush_log_handlers

logger = logging.getLogger(__name__)

#: 关闭门（Agent 关闭前置）：返回 True 表示已取得可释放依赖的就绪证据。
BeforeCleanup = Callable[[], Awaitable[bool]]

#: D01-04：升级退出路径销毁窗口的硬上限（秒）。Flet session 已断开时 ``destroy()``
#: 可能永不返回；无界等待会让随后的 force_exit 永远执行不到，进程僵尸驻留并占锁内嵌 PG。
_WINDOW_DESTROY_TIMEOUT_S = 2.0


def _shutdown_blocked_dialog(page: ft.Page) -> ft.AlertDialog:
    """关闭门未就绪时的提示对话框（保留进程与依赖，不执行清理）。"""
    return ft.AlertDialog(
        modal=True,
        title=ft.Text(I18n.get("shutdown_blocked_title")),
        content=ft.Text(I18n.get("shutdown_blocked_content")),
        actions=[ft.TextButton(I18n.get("common_confirm"), on_click=lambda _e: page.pop_dialog())],
    )


def build_locale_configuration(locale_str: str) -> ft.LocaleConfiguration:
    """从 locale 字符串构建 LocaleConfiguration.

    解析 "lang_COUNTRY" 格式字符串为 ft.Locale，异常时回退到 zh_CN。
    supported_locales 固定为 [zh_CN, en_US]，与 main.py 原逻辑一致。

    Args:
        locale_str: locale 字符串，如 "zh_CN" 或 "en_US"

    Returns:
        ft.LocaleConfiguration，包含 supported_locales 和 current_locale
    """
    try:
        lang, country = locale_str.split("_")
        current_locale = ft.Locale(lang, country)
    except (ValueError, AttributeError, IndexError):
        current_locale = ft.Locale("zh", "CN")
    return ft.LocaleConfiguration(
        supported_locales=[
            ft.Locale("zh", "CN"),
            ft.Locale("en", "US"),
        ],
        current_locale=current_locale,
    )


async def setup_window_geometry(page: ft.Page, *, is_web_mode: bool) -> None:
    """设置窗口几何属性：启动即最大化以适配当前设备屏幕.

    非 web_mode 时设置 min_width/min_height 作为下限，并将窗口最大化铺满当前屏幕工作区，
    保证任何分辨率/设备下内容自适应。web_mode 时跳过所有窗口几何设置（浏览器模式由 Flet 自动管理）。

    最小尺寸取 1024×640（MAJOR-07）：1920×1080 系统缩放 150% 的常见笔记本逻辑分辨率仅
    1280×720、扣除任务栏后可用高度约 672，旧下限 1280×720 会超出可用区域导致窗口底部被
    任务栏遮挡。E2E 视口基线同步取 1280×672（见 tests/e2e/conftest.py ``MIN_VIEWPORT``）。

    Args:
        page: Flet Page 实例
        is_web_mode: 是否为 web 模式
    """
    if is_web_mode:
        return
    page.window.min_width = 1024
    page.window.min_height = 640
    page.window.maximized = True


class WindowDialogManager:
    """窗口对话框管理器，封装 close confirm dialog 的状态与显示/隐藏逻辑.

    从 main.py 抽取，便于单元测试。main.py 调用方负责：
    1. 创建 CloseConfirmDialog 组件并传入 _show_close_confirm_dialog
    2. 注入 on_shutdown_request callback（通常为 lambda: page.run_task(perform_window_shutdown)）
    3. 在 shutdown 完成后重置 shutdown_requested = False（在 perform_window_shutdown 的 finally 中）
    """

    def __init__(
        self,
        page: ft.Page,
        *,
        on_shutdown_request: Callable[[], None] | None = None,
    ) -> None:
        self.page = page
        self.close_confirm_visible: bool = False
        self.shutdown_requested: bool = False
        self.active_dialog: ft.Control | None = None
        self.current_close_confirm_dialog: ft.Control | None = None
        self._on_shutdown_request = on_shutdown_request

    def _page_dialog_matches_close_confirm(self) -> bool:
        """检查当前 page 上的 dialog 是否为 close confirm dialog."""
        return self.active_dialog is self.current_close_confirm_dialog

    def _show_dialog(self, dialog: ft.Control) -> None:
        """显示对话框并记录为 active_dialog."""
        self.page.show_dialog(dialog)  # type: ignore[arg-type]  # [reason: ft.Control 基类涵盖 DialogControl 子类，运行时接受]
        self.active_dialog = dialog

    def _hide_dialog(self, dialog: ft.Control) -> None:
        """隐藏对话框，如果当前 active_dialog 是该 dialog 则清空."""
        self.page.pop_dialog()
        if self.active_dialog is dialog:
            self.active_dialog = None

    def _show_close_confirm_dialog(self, dialog: ft.Control) -> None:
        """显示关闭确认对话框（如果尚未显示且未在 shutdown 流程中）."""
        logger.debug(
            "[Main] Request to show close confirm dialog. visible=%s, shutdown_requested=%s, "
            "dialog_exists=%s, page_dialog_is_close_confirm=%s",
            self.close_confirm_visible,
            self.shutdown_requested,
            self.current_close_confirm_dialog is not None,
            self._page_dialog_matches_close_confirm(),
        )
        if self.close_confirm_visible or self.shutdown_requested:
            logger.debug(
                "[Main] Skip showing close confirm dialog. visible=%s, shutdown_requested=%s",
                self.close_confirm_visible,
                self.shutdown_requested,
            )
            return
        self.current_close_confirm_dialog = dialog
        self._show_dialog(dialog)
        self.close_confirm_visible = True

    def _hide_close_confirm_dialog(self) -> None:
        """隐藏关闭确认对话框（如果存在）."""
        logger.debug(
            "[Main] Hiding close confirm dialog. visible=%s, dialog_exists=%s, page_dialog_is_close_confirm=%s",
            self.close_confirm_visible,
            self.current_close_confirm_dialog is not None,
            self._page_dialog_matches_close_confirm(),
        )
        if self.current_close_confirm_dialog is None:
            return
        self._hide_dialog(self.current_close_confirm_dialog)
        self.current_close_confirm_dialog = None
        self.close_confirm_visible = False

    def _on_close_cancel(self, e: ft.ControlEvent) -> None:
        """关闭确认对话框的取消按钮回调."""
        UILogger.log_action("MainWindow", action="close_cancel")
        self._hide_close_confirm_dialog()

    def _on_close_confirm(self, e: ft.ControlEvent) -> None:
        """关闭确认对话框的确认按钮回调，触发 shutdown 流程."""
        self._hide_close_confirm_dialog()
        if self.shutdown_requested:
            return
        self.shutdown_requested = True
        UILogger.log_action("MainWindow", action="close_confirm")
        if self._on_shutdown_request is not None:
            self._on_shutdown_request()


async def perform_window_shutdown(
    coordinator: ShutdownCoordinator,
    page: ft.Page,
    *,
    is_web_mode_fn: Callable[[], bool],
    before_cleanup: BeforeCleanup | None = None,
) -> bool:
    """执行窗口关闭 shutdown 流程.

    流程：
    0. 显示进度对话框后先消费关闭门（``before_cleanup``）；未就绪即取消本次关闭
       并保留进程与依赖（不 cleanup / 不 destroy / 不强退），返回 False
    1. 入口立即显示非阻塞进度对话框（无 actions，不可手动取消）
    2. 启动 watchdog
    3. 执行 cleanup（timeout=60s, step_timeout=35s）
    4. 非 web_mode 时销毁窗口，``destroy()`` 受 ``_WINDOW_DESTROY_TIMEOUT_S`` 限时：
       超时（``TimeoutError``）→ 同步 ``flush_log_handlers()`` 后 ``force_exit(1)``，返回 False；
       取消（``CancelledError``）→ 同步 flush + ``force_exit(1)`` 后上抛（R2）；
       其他异常 → 仅记录日志，不阻塞流程
    5. cleanup 成功：cancel_watchdog，关闭对话框，返回 True
    6. cleanup 失败：log error，`flush_log_handlers()` 后立即 `force_exit(1)`，对话框不关闭
       （进程即将退出），返回 False

    D01-04：失败路径不得含 ``await``——原先的 ``await asyncio.sleep(0.2)`` 是二次取消点，
    任务被取消即跳过 ``force_exit``；而 ``_execute_cleanup`` 在失败路径已保留看门狗，
    两步共同保证「清理失败必有强杀路径」。

    X-10：成功分支的 ``destroy()`` 原先是无界 ``await``，而看门狗在 ``_execute_cleanup``
    成功时已被撤销，该 ``await`` 一旦挂起即无任何兜底（进程僵尸驻留并占用内嵌 PG 锁）。
    此处复用 D01-04 引入的 ``_WINDOW_DESTROY_TIMEOUT_S`` 统一限时，超时与取消都转化为
    受控强退，不得静默继续（不新增第二套超时语义）。

    Returns:
        True 表示 cleanup 成功；False 表示关闭被阻断或 cleanup 不完整（后者已 force_exit）
    """
    logger.info("[Main] Window close confirmed by user.")
    # 立即显示关闭进度对话框，告知用户正在关闭数据库（避免窗口卡死无反馈）。
    # modal=True 阻止点击对话框外部关闭；无 actions 时用户无确认/取消按钮（仅靠进程退出自然消除）。
    shutdown_dialog = ft.AlertDialog(
        modal=True,
        title=ft.Text(I18n.get("shutdown_in_progress_title")),
        content=ft.Text(I18n.get("shutdown_in_progress_content")),
    )
    page.show_dialog(shutdown_dialog)  # type: ignore[arg-type]  # [reason: ft.AlertDialog 为 DialogControl 子类，page.show_dialog 运行时接受]
    if before_cleanup is not None and not await before_cleanup():
        # 关闭门未就绪：不得先关账本/引擎/数据库（R2-I35），保留进程供重试。
        logger.error("[Main] Agent close gate not ready; window shutdown cancelled, resources kept alive.")
        page.pop_dialog()
        page.show_dialog(_shutdown_blocked_dialog(page))  # type: ignore[arg-type]  # [reason: ft.AlertDialog 为 DialogControl 子类，运行时接受]
        return False
    # Phase 2 Step 8 (_step8_stop_embedded_postgres, 35s) 加入后，步骤超时和 = 55s。
    # watchdog 70s + do_cleanup 60s 容纳 55s 步骤之和 + 5s margin，保证 Step 8 graceful stop 完整执行。
    coordinator.start_watchdog(70.0)
    try:
        cleanup_ok = await coordinator.do_cleanup(timeout_s=60.0, step_timeout_s=35.0)
    except asyncio.CancelledError:
        # do_cleanup 被取消（如 session 断开/外部取消）：走失败路径强制退出，
        # 避免对话框残留 + 进程悬挂 + shutdown_requested 被重置后重入。
        # D01-10：此处不得含 await——task 若被二次取消，await 会跳过 force_exit 导致进程残留。
        logger.warning("[Main] do_cleanup was cancelled, forcing process exit.")
        flush_log_handlers()
        coordinator.force_exit(1)
        raise  # R2: 不吞没 CancelledError（force_exit 被替换为非强退实现时兜底）
    except Exception as e:
        log_exception_with_severity(
            e,
            context="general",
            operation_label="Main do_cleanup raised unexpectedly",
        )
        # D01-04：不得含 await（二次取消会跳过强退）；先同步 flush 死因日志再强退。
        flush_log_handlers()
        coordinator.force_exit(1)
        return False
    if cleanup_ok:
        coordinator.cancel_watchdog()
        # cleanup 成功，先关闭进度对话框再销毁窗口（destroy 后 page 连接断开，pop_dialog 可能无效）
        page.pop_dialog()
        logger.info("[Main] Graceful window shutdown completed without force-exit.")
        try:
            if not is_web_mode_fn():
                page.window.prevent_close = False
                await asyncio.wait_for(page.window.destroy(), timeout=_WINDOW_DESTROY_TIMEOUT_S)
        except TimeoutError:
            # X-10：cleanup 成功后看门狗已撤销，destroy 挂起即无兜底。超时不得静默返回 True，
            # 必须转化为受控强退（同步段，无 await，避免二次取消跳过强退）。
            logger.error(
                "[Main] Window destroy exceeded %.1fs after successful cleanup, forcing process exit.",
                _WINDOW_DESTROY_TIMEOUT_S,
            )
            flush_log_handlers()
            coordinator.force_exit(1)
            return False
        except asyncio.CancelledError:
            # R2：CancelledError 必须上抛；看门狗已撤销，须先同步强退避免进程残留。
            logger.warning("[Main] Window shutdown was cancelled during window destroy, forcing process exit.")
            flush_log_handlers()
            coordinator.force_exit(1)
            raise
        except Exception as e:
            log_exception_with_severity(
                e,
                context="general",
                operation_label="Main window destroy failed",
            )
        return True
    # cleanup 失败：对话框不关闭，进程即将被 force_exit 强制退出（watchdog 兜底）
    logger.error(
        "[Main] Graceful shutdown incomplete, forcing process exit. Step results: %s",
        [
            f"{r.name}(ok={r.ok}, timed_out={r.timed_out}, elapsed={r.elapsed_ms:.0f}ms"
            f"{', error=' + r.error if r.error else ''})"
            for r in coordinator.step_results
        ],
    )
    # D01-04：不得含 await（二次取消会跳过强退）；先同步 flush 死因日志再强退。
    flush_log_handlers()
    coordinator.force_exit(1)
    return False


async def perform_upgrade_exit(
    coordinator: ShutdownCoordinator,
    page: ft.Page,
    *,
    is_web_mode_fn: Callable[[], bool],
    before_cleanup: BeforeCleanup | None = None,
) -> None:
    """Upgrade 失败后的清理并强制退出.

    流程：
    0. 先消费关闭门（``before_cleanup``）；未就绪即保留进程与依赖（不 cleanup /
       不 destroy / 不强退），不把「未收敛」当「已关闭」
    1. 执行 cleanup（timeout_s=5.0, step_timeout_s=10.0）
    2. cleanup 失败仅记录日志（不提前返回）
    3. 非 web_mode 时销毁窗口，``destroy()`` 受 ``_WINDOW_DESTROY_TIMEOUT_S`` 限时保护
       （失败/超时仅记录日志）
    4. 强制退出由 ``try ... finally`` 保证：无论正常结束、异常还是取消，finally 都执行
       ``flush_log_handlers()`` + ``force_exit(1)``；CancelledError 记录后继续上抛（R2）

    D01-04：升级退出是终态动作。原实现在 ``await page.window.destroy()`` 被取消/挂起时
    会跳过 ``force_exit``（CancelledError 不是 ``Exception``），进程僵尸驻留。
    """
    if before_cleanup is not None and not await before_cleanup():
        logger.error("[Main] Agent close gate not ready; upgrade exit cancelled, resources kept alive.")
        return
    # upgrade exit 路径：属于异常终止的快速退出模式，timeout_s=5.0 是整个 cleanup 链的硬上限（asyncio.wait_for 总超时）。
    # step_timeout_s=10.0 通过 min(default_timeout, step_timeout_s) 作用于各步骤（Step 0 为 6.0s，Step 8 为 10.0s，
    # 其余步骤保持其默认值）。各步骤与 Step 8 实际能执行的时长均受 5.0s 总时长硬性钳制，以确保升级失败后能够迅速退出。
    # D01-03：cleanup 前启用进程级看门狗兜底，避免内部步骤异常拖慢时 5.0s 硬上限被击穿后进程悬挂。
    coordinator.start_watchdog(10.0)
    try:
        cleanup_ok = await coordinator.do_cleanup(timeout_s=5.0, step_timeout_s=10.0)
        if not cleanup_ok:
            logger.error("[Main] Cleanup incomplete after upgrade failure exit.")
        try:
            if not is_web_mode_fn():
                page.window.prevent_close = False
                await asyncio.wait_for(page.window.destroy(), timeout=_WINDOW_DESTROY_TIMEOUT_S)
        except Exception as e:
            log_exception_with_severity(
                e,
                context="general",
                operation_label="Main window destroy failed during upgrade exit",
            )
    except asyncio.CancelledError:
        # R2：CancelledError 必须上抛；强退由 finally 保证（二次取消也绕不过同步段）。
        logger.warning("[Main] Upgrade exit was cancelled, forcing process exit.")
        raise
    finally:
        # D01-04：final 段不得含 await——任务若被二次取消，await 会跳过强退导致进程残留。
        flush_log_handlers()
        coordinator.force_exit(1)


async def handle_disconnect(
    coordinator: ShutdownCoordinator,
    *,
    before_cleanup: BeforeCleanup | None = None,
) -> None:
    """处理外部 disconnect 事件.

    流程：
    0. 先消费关闭门（``before_cleanup``）；未就绪即保留进程与依赖（不 cleanup /
       不强退），等待后续可重试的收敛，不把「未收敛」当「已关闭」
    1. 启动 watchdog（70s）
    2. 执行 cleanup（timeout=60s, step_timeout=35s）
    3. cleanup 被 cancel：force_exit(1) 并 raise CancelledError（R2 红线，与 perform_window_shutdown 对齐）
    4. cleanup_ok=True：cancel_watchdog，log info，返回（等待 runtime 自然终止）
    5. cleanup_ok=False（含关键步骤失败 / 总超时）：log error，`flush_log_handlers()`
       后立即 `force_exit(1)`

    D01-04：失败路径不得含 ``await``（原 ``await asyncio.sleep(0.2)`` 是二次取消点，
    取消即跳过强退）；配合 ``_execute_cleanup`` 失败路径保留看门狗，构成双重兜底。

    D02-001：退出与否只由 ``cleanup_ok`` 决定。``cleanup_done`` 仅表示「清理尝试已结束」，
    失败/超时路径同样会置 True，
    若据此短路会既不 force_exit 也失去 watchdog 兜底，导致进程悬挂。
    多入口重复 force_exit 由 ``ShutdownCoordinator.force_exit`` 的首次请求生效保护消解。
    """
    if before_cleanup is not None and not await before_cleanup():
        logger.error("[Main] Agent close gate not ready; disconnect cleanup cancelled, resources kept alive.")
        return
    # Phase 2 Step 8 加入后，disconnect 路径同步调整：watchdog 70s + do_cleanup 60s
    coordinator.start_watchdog(70)
    try:
        cleanup_ok = await coordinator.do_cleanup(timeout_s=60.0, step_timeout_s=35.0)
    except asyncio.CancelledError:
        # R2 红线：CancelledError 必须 raise；但在此之前调用 force_exit 避免进程悬挂
        # （do_cleanup 透传 CancelledError 时 force_exit 未被调用，进程会卡死）。
        # D01-10：此处不得含 await——task 若被二次取消，await 会跳过 force_exit 导致进程残留。
        logger.warning("[Main] Disconnect cleanup was cancelled, forcing process exit.")
        flush_log_handlers()
        coordinator.force_exit(1)
        raise
    if cleanup_ok:
        coordinator.cancel_watchdog()
        logger.info("[Main] External disconnect cleanup completed; waiting for runtime to terminate naturally.")
        return
    logger.error("[Main] External disconnect cleanup incomplete, forcing process exit.")
    # D01-04：不得含 await（二次取消会跳过强退）；先同步 flush 死因日志再强退。
    flush_log_handlers()
    coordinator.force_exit(1)
