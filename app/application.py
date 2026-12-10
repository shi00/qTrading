"""应用会话入口（review01-A7 自 main.py 迁移）。

main.py 收敛为"日志初始化 + ft.run"入口；本模块承载启动编排全部逻辑：
i18n/窗口/主题/Toast 初始化 → embedded PG 场景检测 → 数据库就绪（含重试环）→
CacheManager/ShutdownCoordinator/WindowDialogManager → StartupController →
RootView 渲染 → controller.start()。

遵循宪法 §4.1：app 层编排所有层，仅被 main.py 调用。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import flet as ft

from app.bootstrap import EmbeddedPgStartupScenario, mask_sensitive
from core.startup_types import StartupContext, StartupState

if TYPE_CHECKING:
    from utils.shutdown import ShutdownCoordinator


def _trace_log(msg: str) -> None:
    """E2E 诊断专用：直接写文件，绕过 logging/stdout，避免 Flet IPC 或缓冲吞没日志。

    E2E 启动器通过 ``E2E_MAIN_TRACE_PATH`` 为每个 app 实例分配独立 trace，
    并通过 ``E2E_INSTANCE_ID`` 标识归属；同时镜像到 run 级 ``logs/main_trace.log``
    （带实例前缀）供 CI 工件使用。未设置时保持原有单文件行为。
    """
    line = f"[{time.strftime('%H:%M:%S')}.{int(time.time() * 1000) % 1000:03d}] {msg}\n"
    legacy_path = Path("logs") / "main_trace.log"
    instance_trace = os.environ.get("E2E_MAIN_TRACE_PATH")
    instance_id = os.environ.get("E2E_INSTANCE_ID")
    targets: list[tuple[Path, str]] = [(legacy_path, f"[{instance_id}] {line}" if instance_id else line)]
    if instance_trace:
        instance_path = Path(instance_trace)
        if instance_path != legacy_path:
            targets.append((instance_path, line))
    for trace_path, content in targets:
        try:
            trace_path.parent.mkdir(parents=True, exist_ok=True)
            with open(trace_path, "a", encoding="utf-8") as f:
                f.write(content)
                f.flush()
        except Exception:
            pass


from app.error_logging import log_exception_with_severity
from app.startup_controller import StartupController, resolve_embedded_pg_log_dir_hint
from app.window_lifecycle import (
    WindowDialogManager,
    build_locale_configuration,
    handle_disconnect,
    perform_upgrade_exit,
    perform_window_shutdown,
    setup_window_geometry,
)
from data.cache.cache_manager import CacheManager
from ui.components.flet_type_helpers import safe_controls, safe_on_click
from ui.components.toast_manager import ToastManager, ToastManagerView, show as toast_show
from ui.i18n import I18n
from ui.startup_views import StartupView, _StartupBridge
from ui.theme import apply_page_theme
from utils.app_env import is_e2e_mode
from utils.config.secrets import (
    is_keyring_available as _is_keyring_available,
    purge_legacy_key_if_safe as _purge_legacy_key_if_safe,
)
from utils.config_handler import ConfigHandler
from utils.error_classifier import log_classified
from utils.exception_hooks import install_asyncio_handler_for_loop
from utils.log_decorators import UILogger
from utils.proxy_manager import ProxyManager

logger = logging.getLogger(__name__)


class ApplicationSession:
    """启动会话资源上下文管理器（review01-A8）。

    封装启动期创建的会话资源（CacheManager 引擎、ShutdownCoordinator），
    在启动流程抛异常时统一回滚，避免留下"数据库已迁移、引擎已就绪、
    后台服务未启动"的部分初始化状态。

    - 正常退出（__aexit__ 无异常）：不自动清理，交由 run() 注册到
      ShutdownCoordinator 的正常关闭路径（window close / disconnect）处理。
    - 异常退出（__aexit__ 有异常）：逆序释放——先 cancel 已注册任务并
      coordinator 尽力清理，再 cache_manager.close() dispose 引擎。
      已注册单例由各单例 _reset_singleton 在进程退出/测试重置时兜底，
      此处聚焦引擎与后台任务这两个会泄漏跨会话资源的对象。
    """

    def __init__(self, page: ft.Page) -> None:
        self._page = page
        self.cache_manager: CacheManager | None = None
        self.coordinator: ShutdownCoordinator | None = None
        # P01（DD §7.4/§10.6）：本会话 Agent 接线；关闭前置必须先于共享引擎释放。
        self.agent_wiring: Any | None = None
        #: 当前接线取用器：首次向导/失败重试会在 ``start()`` 之后新建接线，退出门
        #: 必须读当前实例而非启动时复制的快照（否则新宿主的在途 IO/锁无人收口）。
        self.agent_wiring_provider: Callable[[], Any | None] | None = None

    async def __aenter__(self) -> ApplicationSession:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        if exc_type is not None:
            await self._rollback()
        return False

    async def prepare_agent_close(self) -> bool:
        """消费 Agent 关闭门，返回是否可继续释放共享依赖。

        未接线（``agent_wiring is None``）时为 no-op 且可继续；已接线时先关闭研究
        派发入口并核定本地/外部在途收敛。未就绪（在途 IO、残留未核定、超时、
        异常、缺失证据）返回 False——调用方必须阻断 cleanup 与引擎/数据库释放，
        保留进程与依赖（R2-I35）。``CancelledError`` 原样传播（R2）。

        接线取用优先走 ``agent_wiring_provider``（当前实例），仅在无取用器时回退
        到静态字段，避免首次向导/重试后仍读启动时复制的旧接线。
        """

        provider = self.agent_wiring_provider
        wiring = provider() if provider is not None else self.agent_wiring
        if wiring is None:
            return True
        try:
            await wiring.prepare_close()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[App] Agent close prelude failed: %s", type(e).__name__, exc_info=True)
            return False
        close_ready = getattr(wiring, "close_ready", None)
        if close_ready is None:
            # 无就绪证据访问器即无法证明可释放依赖：按未就绪阻断（不得默认放行）。
            logger.error("[App] Agent wiring exposes no close readiness evidence; blocking resource release.")
            return False
        return bool(close_ready())

    async def _rollback(self) -> None:
        """启动失败回滚：逆序释放已创建资源，回滚失败不掩盖原始异常。

        关闭门未就绪时保留会话资源（不 cleanup、不 dispose 引擎），不把「未收敛」
        当「已关闭」（R2-I35）。
        """
        if not await self.prepare_agent_close():
            logger.error("[App] Startup rollback blocked: agent close gate not ready; session resources kept alive.")
            return
        if self.coordinator is not None:
            try:
                # 生产停机统一预算：watchdog 70s / cleanup 60s / 单步 35s，容纳 Step 8 PG 停止（CON-11）
                await self.coordinator.do_cleanup(timeout_s=60.0, step_timeout_s=35.0)
            except Exception:
                logger.exception("[App] Startup rollback: ShutdownCoordinator cleanup failed")
        if self.cache_manager is not None:
            try:
                await self.cache_manager.close()
            except Exception:
                logger.exception("[App] Startup rollback: CacheManager close failed")


def _register_task_once(
    coordinator: ShutdownCoordinator,
    task: asyncio.Task | None,
    registered_task: asyncio.Task | None,
) -> asyncio.Task | None:
    """把 controller 持有的后台任务幂等登记到 ShutdownCoordinator（F-06）。

    ``StartupController`` 在 onboarding / retry 路径会新建 ``auto_probe_task`` /
    ``preheat_task``，应用入口无法在 ``start()`` 之后一次性补登记，故每次状态
    回调都同步当期任务。返回应记录为「已登记」的任务：任务为空、已是同一实例
    或已结束时保持原值，避免重复登记同一实例，也避免登记已结束任务。
    """
    if task is None or task is registered_task or task.done():
        return registered_task
    coordinator.register_task(task)
    return task


async def _run_session(
    session: ApplicationSession,
    page: ft.Page,
    scenario: EmbeddedPgStartupScenario | None,
) -> None:
    """执行启动编排主体（review01-A8 自 run() 提取）。

    由 run() 的 ``async with ApplicationSession(page) as session`` 调用；
    任何异常由 ApplicationSession.__aexit__ 统一回滚。
    """
    cache_manager = CacheManager()
    session.cache_manager = cache_manager

    from utils.shutdown import ShutdownCoordinator

    coordinator = ShutdownCoordinator(page)
    session.coordinator = coordinator

    def _is_web_mode() -> bool:
        return os.environ.get("FLET_FORCE_WEB_SERVER", "").lower() in ("true", "1", "yes")

    async def _perform_window_shutdown():
        try:
            # P01/R2-I35：所有退出路径统一先消费 Agent 关闭门（内部先关派发入口、
            # 再核定在途收敛）；未就绪即阻断清理并保活依赖。
            await perform_window_shutdown(
                coordinator,
                page,
                is_web_mode_fn=_is_web_mode,
                before_cleanup=session.prepare_agent_close,
            )
        finally:
            dialog_manager.shutdown_requested = False

    def _trigger_shutdown() -> None:
        page.run_task(_perform_window_shutdown)

    dialog_manager = WindowDialogManager(
        page,
        on_shutdown_request=_trigger_shutdown,
    )

    def _show_close_confirm_dialog():
        dialog = CloseConfirmDialog(dialog_manager._on_close_cancel, dialog_manager._on_close_confirm)
        dialog_manager._show_close_confirm_dialog(dialog)

    if not _is_web_mode():
        page.window.prevent_close = True

    async def _on_window_event(e):
        logger.debug(
            "[Main] Window event received. type=%s, close_confirm_visible=%s, shutdown_requested=%s",
            getattr(e, "type", None),
            dialog_manager.close_confirm_visible,
            dialog_manager.shutdown_requested,
        )
        if e.type == ft.WindowEventType.CLOSE:
            UILogger.log_action("MainWindow", action="close_request")
            _show_close_confirm_dialog()

    if not _is_web_mode():
        page.window.on_event = _on_window_event

    async def _on_disconnect(e):
        # P01/R2-I35：断连同样先消费 Agent 关闭门；未就绪即保留依赖等待收敛。
        await handle_disconnect(coordinator, before_cleanup=session.prepare_agent_close)

    # E2E web 模式下多个浏览器 session 共享一个 Flet server 进程。
    # session 断开不应触发 shutdown cleanup（会销毁不可恢复的共享资源如 ThreadPool）。
    # 进程最终通过 proc.terminate() 清理。
    if not is_e2e_mode():
        page.on_disconnect = _on_disconnect

    def on_error(e):
        logger.error("[App] Unhandled UI Exception: %s", e, exc_info=True)

    page.on_error = on_error

    # --- Startup flow: delegate to StartupController + StartupViewRenderer ---

    async def _perform_upgrade_exit():
        """Cleanup and force exit after upgrade failure."""
        # P01/R2-I35：升级退出同样先消费 Agent 关闭门；未就绪即保留进程与依赖。
        await perform_upgrade_exit(
            coordinator,
            page,
            is_web_mode_fn=_is_web_mode,
            before_cleanup=session.prepare_agent_close,
        )

    def _on_show_toast(message_key, toast_type="info"):
        """启动期 toast 回调：解析 i18n key 后经无状态 ``toast_show`` 呈现（显式传入 page）。"""
        toast_show(page, I18n.get(message_key), toast_type)

    bridge = _StartupBridge()
    # F-06：初次 start() 之外的 onboarding / retry 路径会在 initialize_services 内
    # 新建 auto_probe_task 与 preheat_task，main 无法在 start() 后一次性补登记；
    # 状态回调负责同步当期任务，同一实例只登记一次（幂等见 _register_task_once）。
    registered_auto_probe_task: asyncio.Task | None = None
    registered_preheat_task: asyncio.Task | None = None

    def _sync_controller_tasks() -> None:
        nonlocal registered_auto_probe_task, registered_preheat_task
        registered_auto_probe_task = _register_task_once(
            coordinator, controller.auto_probe_task, registered_auto_probe_task
        )
        registered_preheat_task = _register_task_once(coordinator, controller.preheat_task, registered_preheat_task)

    def _on_state_change(state: StartupState, context: StartupContext) -> None:
        # 先补登记后台任务再通知 UI：即使 UI 回调抛异常，新任务也已进入停机管控。
        _sync_controller_tasks()
        bridge.notify(state, context)

    controller = StartupController(
        cache_manager=cache_manager,
        on_state_change=_on_state_change,
        on_show_toast=_on_show_toast,
        on_exit=lambda: page.run_task(_perform_upgrade_exit),  # type: ignore[arg-type]  # [reason: page.run_task 返回 Task，on_exit 回调期望 None，返回值被忽略]
        embedded_pg_scenario=scenario,
        # D02-F04：调度组合结果与停机绑定由本会话显式持有；组装时原子挂
        # Recorder 最终落账（F02：worker 收敛后、异步 engine dispose 前）。
        scheduling_coordinator=coordinator,
    )
    # P01/T-02：退出门按当前接线取用（向导完成/失败重试会在 start() 之后替换实例）。
    session.agent_wiring_provider = lambda: controller.agent_wiring

    logger.info("[Main] Before page.render(RootView)")
    _trace_log("[Main] Before page.render(RootView)")
    try:
        page.render(
            RootView,
            controller=controller,
            bridge=bridge,
            run_task_fn=page.run_task,
        )
    except Exception as render_exc:
        _trace_log(f"[Main] page.render raised: {type(render_exc).__name__}: {render_exc}")
        logger.exception("[Main] page.render(RootView) raised exception")
        raise
    _trace_log("[Main] After page.render(RootView)")
    logger.info("[Main] After page.render(RootView)")

    logger.info("[Main] Before ConfigHandler calls")
    db_url = ConfigHandler.get_db_url()
    token = ConfigHandler.get_token()
    llm_api_key = ConfigHandler.get_llm_config().get("api_key")
    onboarding_complete = ConfigHandler.is_onboarding_complete()
    logger.info("[Main] After ConfigHandler calls")

    # D02-F01：配置加载完毕后，仅在「新鲜磁盘完整性读取 + 凭据写锁串行」证明
    # 已无任何仍需 legacy 明文密钥解密的字段（凭证已迁移到 keyring / 环境变量）时，
    # 才删除 .secret.key 家族文件。读取/校验失败、锁忙或仍有密文字段一律保留文件，
    # 避免一次可修复的配置损坏导致不可恢复的密钥与凭证丢失。
    try:
        _purge_legacy_key_if_safe()
    except Exception as e:
        log_classified(logger, e, "general", "[Main] Legacy key file cleanup skipped (%s): %s", exc_info=True)

    # F4（检视 06）：启动期预检 keyring 可用性。不可用时凭证会自动降级到
    # AES 加密配置文件（较低安全级别），需显式告知用户，并推荐改用环境变量。
    # 只读探测一次，结果缓存，后续 SystemTab 直接读取缓存以渲染安全告警条。
    try:
        if not _is_keyring_available():
            logger.error(
                "[Main] System keyring unavailable: credentials will fall back to AES-encrypted "
                "config (lower security). Recommend setting TS_TOKEN / DB_PASSWORD / AI_API_KEY "
                "environment variables instead."
            )
    except Exception as e:
        log_classified(logger, e, "general", "[Main] Keyring availability precheck failed (%s): %s", exc_info=True)

    masked_token = mask_sensitive(token)
    masked_llm_key = mask_sensitive(llm_api_key)
    logger.info(
        "DB_URL configured: %s, Token='%s', API_Key='%s', Onboarding='%s'",
        bool(db_url),
        masked_token,
        masked_llm_key,
        onboarding_complete,
    )

    logger.info("[Main] Before controller.start()")
    _trace_log("[Main] Before controller.start()")
    await controller.start(db_url, token, llm_api_key, onboarding_complete)
    _trace_log("[Main] After controller.start()")
    logger.info("[Main] After controller.start()")

    # Phase 2A.1 Task 2A.1.9 / P0-6：注册启动期后台任务（auto probe + litellm 预热）
    # 到 ShutdownCoordinator（仅在 initialize_services 成功执行后非 None；onboarding /
    # retry 路径新建的任务已由 _on_state_change 登记，此处复用同一去重变量避免重复登记）。
    _sync_controller_tasks()

    # P01：接线结果由 ``session.agent_wiring_provider`` 实时取用（不复制快照），
    # 保证首次向导完成/失败重试后新建的接线同样在释放共享引擎前被收口。


async def _wait_for_user_action(retry_event: threading.Event, exit_event: threading.Event) -> str:
    """等待用户点击 Retry 或 Exit，返回 ``"retry"`` 或 ``"exit"``。

    用 threading.Event + asyncio.to_thread 实现跨线程安全等待
    （Flet on_click 回调可能在 Flet 内部线程，不在事件循环线程）。

    finally 中先 set 两个 event 再 cancel task：asyncio.to_thread 的取消语义是
    协程取消时底层线程不取消，threading.Event.wait() 无超时会永久阻塞，
    必须通过 set event 唤醒线程避免线程泄漏（P1-1 修复）。

    注意：result 必须在 finally set event 之前记录，否则 exit_event.is_set()
    总是 True 导致永远返回 "exit"。
    """
    retry_task = asyncio.create_task(asyncio.to_thread(retry_event.wait))
    exit_task = asyncio.create_task(asyncio.to_thread(exit_event.wait))
    result = "retry"
    try:
        await asyncio.wait(
            [retry_task, exit_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        result = "exit" if exit_event.is_set() else "retry"
    finally:
        # 先 set 两个 event 唤醒可能仍在阻塞的线程（避免线程泄漏），再 cancel task
        retry_event.set()
        exit_event.set()
        for t in (retry_task, exit_task):
            if not t.done():
                t.cancel()
    return result


async def _wait_for_event_or_timeout(event: threading.Event, timeout: float) -> str:
    """等待 event 被 set 或超时，返回 ``"event"`` 或 ``"timeout"``（P2-4）。

    用 threading.Event + asyncio.to_thread + asyncio.sleep 实现可中断的退避等待：
    - event 被 set → 立即返回 ``"event"``（用户点 Exit 中断退避）
    - sleep 完成 → 返回 ``"timeout"``（退避结束，继续重试）

    finally 中 set event 唤醒可能仍在阻塞的 ``event.wait()`` 线程，避免线程泄漏
    （与 ``_wait_for_user_action`` 同样的线程安全策略）。

    CancelledError 正确传播（R2 红线），finally 仍会 set event 避免线程泄漏。
    """
    event_task = asyncio.create_task(asyncio.to_thread(event.wait))
    sleep_task = asyncio.create_task(asyncio.sleep(timeout))
    result = "timeout"
    try:
        await asyncio.wait(
            [event_task, sleep_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        result = "event" if event.is_set() else "timeout"
    finally:
        # 先 set event 唤醒可能仍在阻塞的 event.wait() 线程，再 cancel task
        event.set()
        for t in (event_task, sleep_task):
            if not t.done():
                t.cancel()
    return result


async def _prepare_db_with_retry(
    page: ft.Page,
    scenario: EmbeddedPgStartupScenario | None,
) -> str | None:
    """封装 prepare_database_runtime 的重试逻辑（P0-1 + P2-1）。

    失败时渲染 PreInitErrorView，用户可选择 Retry 或 Exit。
    - Retry: 指数退避等待后重试 prepare_database_runtime（P2-1）
    - Exit: ``sys.exit(0)``（sidecar 已被 ``_reset_singleton`` 清理，无资源泄漏）

    P2-1: 指数退避（1s, 2s, 4s, 8s, 16s, 30s 上限）给瞬时故障恢复时间；
    连续失败 ≥3 次时 PreInitErrorView 追加诊断提示 + 日志路径，引导用户查看日志。

    E2E / Web 模式保持原 ``sys.exit(1)`` 行为，避免无头浏览器等待 UI 交互超时
    或 Web 多 session 状态冲突。

    Raises:
        CancelledError: 用户在错误页关窗口或退避等待期间，run(page) 协程被取消，
            CancelledError 正确传播（R2 红线），sidecar 由 ``--parent-pid`` 兜底自杀。
    """
    failure_count = 0
    while True:
        try:
            from app.bootstrap import prepare_database_runtime

            return await prepare_database_runtime()
        except Exception as e:
            failure_count += 1
            logger.critical(
                "[Main] prepare_database_runtime failed (attempt %d): %s",
                failure_count,
                e,
                exc_info=True,
            )
            log_exception_with_severity(
                e,
                context="general",
                operation_label="prepare_database_runtime failed",
            )

            # E2E / Web 模式：失败立即退出，避免无头浏览器/UI 多 session 场景复杂化
            if is_e2e_mode() or os.environ.get("FLET_FORCE_WEB_SERVER", "").lower() in (
                "true",
                "1",
                "yes",
            ):
                sys.exit(1)

            from ui.startup_views import PreInitErrorView
            from utils.error_classifier import classify_error, get_error_message
            from utils.sanitizers import DataSanitizer

            error_info = classify_error(e, context="db")
            localized_error = get_error_message(error_info)
            error_message = DataSanitizer.sanitize_error(localized_error)
            log_dir_hint = resolve_embedded_pg_log_dir_hint()
            retry_event = threading.Event()
            exit_event = threading.Event()

            def on_retry(_e: ft.ControlEvent, _ev: threading.Event = retry_event) -> None:
                _ev.set()

            def on_exit(_e: ft.ControlEvent, _ev: threading.Event = exit_event) -> None:
                _ev.set()

            page.render(
                PreInitErrorView,
                error_message=error_message,
                on_retry=on_retry,
                on_exit=on_exit,
                failure_count=failure_count,
                log_dir_hint=log_dir_hint,
            )

            action = await _wait_for_user_action(retry_event, exit_event)

            if action == "exit":
                logger.info("[Main] User chose to exit from PreInitErrorView")
                sys.exit(0)

            # Retry 路径：先渲染 LoadingView 让用户立即看到"正在重试"反馈，
            # 再进入退避等待（避免退避期间仍显示错误页让用户误以为卡死）
            from ui.startup_views import LoadingView

            # P2-1: 指数退避（2^(n-1)，上限 30s），给瞬时故障恢复时间
            # P2-4: 退避期间显示倒计时 + Exit 按钮，用户可中断等待
            backoff = min(2 ** (failure_count - 1), 30)
            logger.info("[Main] Retrying prepare_database_runtime after %ss backoff", backoff)

            backoff_exit_event = threading.Event()

            def on_backoff_exit(_e: ft.ControlEvent, _ev: threading.Event = backoff_exit_event) -> None:
                _ev.set()

            page.render(
                LoadingView,
                scenario=scenario,
                retry_backoff_seconds=backoff,
                failure_count=failure_count,
                on_exit=on_backoff_exit,
            )
            await asyncio.sleep(0.05)  # 让 Flet 刷新一帧

            # P2-4: 可中断的退避等待
            # - exit_event 被 set → 用户点 Exit → sys.exit(0)
            # - 超时 → 继续重试
            # - CancelledError → 正确传播（R2 红线）
            action = await _wait_for_event_or_timeout(backoff_exit_event, backoff)
            if action == "event":
                logger.info("[Main] User chose to exit during backoff wait")
                sys.exit(0)


def CloseConfirmDialog(
    on_cancel: Callable[[ft.ControlEvent], None],
    on_confirm: Callable[[ft.ControlEvent], None],
) -> ft.AlertDialog:
    """窗口关闭确认对话框 (普通工厂, 返回 ft.AlertDialog).

    注意: 本函数是普通工厂而非 ``@ft.component``。窗口关闭事件
    (``window.on_event``) 运行于 Flet session 事件分发, 不在任何
    ``Renderer`` 上下文内, 无法实例化 hook 组件 (``ft.use_state`` 会抛
    ``No current renderer is set``)。该对话框为临时 (transient) 对话框,
    每次关闭时点按才重建, 通过 ``I18n.get(...)`` 在构建时解析的文案即为
    当前语言, 无需 ``ft.use_state`` 的 locale 实时重渲染订阅。
    """
    return ft.AlertDialog(
        modal=True,
        title=ft.Text(I18n.get("exit_confirm_title")),
        content=ft.Text(I18n.get("exit_confirm_content")),
        actions=safe_controls(
            [
                ft.TextButton(I18n.get("common_cancel"), on_click=safe_on_click(on_cancel)),
                ft.TextButton(I18n.get("common_confirm"), on_click=safe_on_click(on_confirm)),
            ]
        ),
        actions_alignment=ft.MainAxisAlignment.END,
    )


@ft.component
def RootView(
    controller: StartupController,
    bridge: _StartupBridge,
    run_task_fn: Callable[..., Any],
) -> ft.Stack:
    """应用根组件: StartupView + ToastManagerView 共享同一 renderer context.

    CLAUDE.md §3.2 MVVM + 声明式 UI: ``ToastManagerView`` 为 ``@ft.component``,
    调用时需 ``current_renderer()`` contextvar (Flet V1 ``@ft.component`` 装饰器
    在 ``component_decorator.py`` 内强制检查)。``page.overlay.append(ToastManagerView())``
    在 ``page.render()`` 之外执行会触发 ``RuntimeError: No current renderer is set``。

    本根组件通过 ``ft.Stack`` 将 ``ToastManagerView`` 与 ``StartupView`` 一起在
    ``page.render(RootView, ...)`` 内渲染, 共享同一 renderer。``ToastManagerView``
    返回的 ``ft.Container`` 继承 ``LayoutControl``, 其 ``right=20, bottom=20``
    属性作为 Stack 子项绝对定位, 视觉等价于原 ``page.overlay`` 挂载。
    """
    stack = ft.Stack(
        [
            StartupView(
                controller=controller,
                bridge=bridge,
                run_task_fn=run_task_fn,
            ),
            ToastManagerView(),
        ],
        expand=True,
    )
    return stack


async def run(page: ft.Page):
    """应用会话入口（review01-A7 自 main.py::main(page) 迁移，逻辑不变）。

    由 main.py 的 ``ft.run(main=app.application.run)`` 调用；``setup_logging()`` 与
    全局异常钩子由 main.py 入口负责。
    """
    _trace_log("[Main] run(page) entered")

    from utils.correlation import ensure_correlation_id

    ensure_correlation_id()

    try:
        loop = asyncio.get_running_loop()
        install_asyncio_handler_for_loop(loop)
    except RuntimeError:
        pass

    ConfigHandler.ensure_defaults()

    # UX 改进 spec §启动侧方案 A：embedded 模式下提前渲染 LoadingView
    # 必须先初始化 i18n / 窗口几何 / 主题 / toast，否则 page.render(LoadingView) 无文案可显示。
    # external 模式下 prepare_database_runtime() 立即返回 None，提前这几步对用户无感知。
    I18n.initialize(ConfigHandler.get_locale())
    page.locale_configuration = build_locale_configuration(I18n.current_locale())
    page.title = I18n.get("app_title")
    import config as _app_config

    icon_ico_path = os.path.abspath(os.path.join(_app_config.RESOURCE_ROOT, "assets", "hope.ico"))  # noqa: ASYNC240  # 低危纯路径字符串计算，无文件 IO 阻塞
    icon_png_path = os.path.abspath(os.path.join(_app_config.RESOURCE_ROOT, "assets", "icon.png"))  # noqa: ASYNC240  # 低危纯路径字符串计算
    page.window.icon = icon_ico_path if os.path.exists(icon_ico_path) else icon_png_path  # noqa: ASYNC240  # 启动期一次性 exists 探测（~µs 级），不阻塞交互

    is_web_mode = os.environ.get("FLET_FORCE_WEB_SERVER", "").lower() in ("true", "1", "yes")
    await setup_window_geometry(page, is_web_mode=is_web_mode)
    page.padding = 0
    apply_page_theme(page)
    page.toast = ToastManager(page)  # type: ignore[attr-defined]  # [reason: 动态挂载 ToastManager 到 Page 实例，ft.Page 类型存根无 toast 属性]

    # 启动场景检测（external 模式或未启用 embedded PG 时返回 None，跳过 LoadingView 提前渲染）
    from app.bootstrap import detect_embedded_pg_startup_scenario
    from utils.config_models import AppConfig

    config_for_detect = AppConfig.model_validate(ConfigHandler.load_config())
    try:
        # R16: detect 内部 from_config 会触发 resolve_pg_major_version 阻塞子进程，
        #      在事件循环内调用会阻塞 UI；经 to_thread 卸载到线程池（与 prepare_database_runtime 一致）。
        scenario = await asyncio.to_thread(detect_embedded_pg_startup_scenario, config_for_detect)
    except Exception as e:
        # detect 为 UX 增强函数，失败不应阻塞启动；降级为 UNKNOWN 让 LoadingView 仍渲染
        # （detect 抛异常仅在 embedded 模式下，external 模式第一行即返回 None 不抛异常）
        logger.warning("[Main] detect_embedded_pg_startup_scenario failed, fallback to UNKNOWN: %s", e, exc_info=True)
        scenario = EmbeddedPgStartupScenario.UNKNOWN

    # embedded 模式：先渲染 LoadingView 一帧让用户看到反馈，再进入 prepare_database_runtime 阻塞等待
    if scenario is not None:
        from ui.startup_views import LoadingView

        page.render(LoadingView, scenario=scenario)
        await asyncio.sleep(0.05)  # 让 Flet 刷新一帧（spec SubTask 3.3）

    # Phase 2 §3.4：embedded 模式下启动 sidecar 并返回 URL（D15：不持久化到 config）
    # P0-1: prepare_database_runtime 失败不直接 sys.exit，显示 PreInitErrorView 供用户 Retry/Exit
    embedded_db_url = await _prepare_db_with_retry(page, scenario)

    ProxyManager.apply_smart_proxy_policy()

    # D15（pg-plan §22）：embedded 模式下永久设置 config.DB_URL（运行时变量，不持久化到
    # config 文件，不设 DATABASE_URL 环境变量避免污染子进程）。
    # ConfigHandler.get_db_url() Priority 3 兜底返回 embedded URL。
    #
    # P2-5: embedded 成功时通过 ContextVar(Priority 0) 强制 URL，覆盖
    # DATABASE_URL env var(Priority 1) 与 onboard 后 db_host(Priority 2)。
    # 典型 bug 场景：用户 shell profile 残留旧 DATABASE_URL 指向废弃主机，
    # 导致 CacheManager 连错库、初始化 DB 报错。用 ContextVar(Priority 0)
    # 保证即使 env var 存在，embedded URL 也胜出。不做 try/finally reset：
    # ContextVar 是 per-asyncio-task 的，run(page) task 销毁时上下文即 GC；
    # Flet Web 多 session 间各有独立 task context，不会互相污染。
    if embedded_db_url:
        import config

        config.DB_URL = embedded_db_url

        ConfigHandler._db_url_override.set(embedded_db_url)
        # P1.5 embedded 模块级 override：ContextVar(P0) 只在传播了 context 的线程/任务可见，
        # DataExplorer 同步引擎在线程池线程建连时读不到 P0；模块级覆盖确保其命中 embedded URL
        # 而非残留 db_host/db_port，根治 embedded 模式连接错误端口(5432)。
        ConfigHandler.set_embedded_db_url(embedded_db_url)
        # ConfigHandler.get_db_url() 中 P1.5(embedded 模块级) 位于 P1(DATABASE_URL) 之前，
        # 故 embedded URL 恒胜过残留 env var，已由优先级顺序保证。以下 pop 为防御性冗余，
        # 消除子进程/第三方代码绕过 get_db_url() 直接读 os.environ["DATABASE_URL"] 时误用
        # 废弃主机 URL 的隐患；即使将来去掉 pop，embedded URL 优先级契约不依赖它。
        removed = os.environ.pop("DATABASE_URL", None)
        if removed:
            logger.info(
                "[Main] Embedded DB URL ContextVar override active; "
                "removed stale DATABASE_URL env var to prevent cross-boundary leakage"
            )
        else:
            logger.info("[Main] Embedded DB URL ContextVar override active; no DATABASE_URL env var present")
    async with ApplicationSession(page) as session:
        # review01-A8: 启动编排（CacheManager 创建 → controller.start）全部包进
        # ApplicationSession 上下文——任何异常（引擎构造 / page.render / controller.start）
        # 都由 __aexit__ 统一回滚（释放引擎 + 后台任务），避免部分初始化状态残留。
        await _run_session(session, page, scenario)
