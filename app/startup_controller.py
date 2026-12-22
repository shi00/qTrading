"""Startup flow state machine. Zero Flet dependency, fully unit-testable."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from app.bootstrap import check_onboarding_needed, initialize_services
from core.startup_types import EmbeddedPgStartupScenario, StartupContext, StartupState
from utils.error_classifier import log_classified
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)


def _should_preheat_litellm() -> bool:
    """P0-6：是否预热 litellm——非本地模式且存在已启用云端连接。

    本地模式或全部为 gguf 连接时不预热（避免无谓加载重库）；配置读取失败按
    「不预热」降级，不阻断启动。
    """
    from utils.config_handler import ConfigHandler

    try:
        if ConfigHandler.is_ai_local_only_mode():
            return False
        config = ConfigHandler.read_model_management_fresh()
    except Exception as e:
        logger.debug("[Startup] litellm preheat decision skipped, exception_type=%s", type(e).__name__)
        return False
    connections = config.get("connections") if isinstance(config, dict) else None
    if not isinstance(connections, list):
        return False
    for connection in connections:
        if not isinstance(connection, dict) or not connection.get("enabled", True):
            continue
        adapter_kind = str(connection.get("adapter_kind", ""))
        if adapter_kind and not adapter_kind.startswith("gguf"):
            return True
    return False


class StartupController:
    """
    Startup flow state machine.

    Holds the startup state and business logic (DB init, cache close,
    onboarding reset). Notifies a renderer via ``on_state_change`` callback.
    Zero Flet dependency — can be unit-tested without any UI mocks.
    """

    def __init__(
        self,
        cache_manager,
        on_state_change: Callable[[StartupState, StartupContext], None],
        on_show_toast: Callable[[str, str], None] | None = None,
        on_exit: Callable[[], None] | None = None,
        embedded_pg_scenario: EmbeddedPgStartupScenario | None = None,
        scheduling_coordinator: object | None = None,
    ):
        self._cache_manager = cache_manager
        self._on_state_change = on_state_change
        self._on_show_toast = on_show_toast
        self._on_exit = on_exit
        # D02-F04：调度组合结果由本启动会话持有；coordinator 显式传入，
        # 组装时原子绑定 Recorder 最终落账，失败重试复用同一代。
        self._scheduling_coordinator = scheduling_coordinator
        self._scheduling_services: dict[str, Any] | None = None
        self._state = StartupState.LOADING
        # UX 改进 spec §启动侧方案 A：保留 embedded_pg_scenario 到初始 context，
        # 供 StartupView 的 LOADING 状态显示差异化文案。_transition 会跨状态保留此字段。
        self._context = StartupContext(embedded_pg_scenario=embedded_pg_scenario)
        # Phase 2A.1 Task 2A.1.9：保存 initialize_services 返回的 fire-and-forget
        # auto probe 任务，供 main.py 注册到 ShutdownCoordinator。
        self._auto_probe_task: asyncio.Task | None = None
        # P0-6：READY 后的 litellm 后台预热任务（线程池导入，可取消）。
        self._preheat_task: asyncio.Task | None = None
        # review01-A9: per-session 服务初始化状态（替代 bootstrap 模块级 flag）。
        # StartupController 每次 run(page) 新建实例，此状态天然 per-session 隔离，
        # 避免 Flet Web 多 session 共享进程时模块级 flag 导致"引擎就绪、服务未启动"。
        self._services_initialized = False
        # P01：本会话的 Agent 接线（facade + 共享桥 + 宿主/关闭前置）；未接线/失败为 None。
        self._agent_wiring: Any | None = None

    @property
    def state(self) -> StartupState:
        return self._state

    @property
    def agent_wiring(self) -> Any | None:
        """暴露给应用入口，以便在释放共享引擎前完成 Agent 关闭前置。"""
        return self._agent_wiring

    @property
    def context(self) -> StartupContext:
        return self._context

    @property
    def auto_probe_task(self) -> asyncio.Task | None:
        """Phase 2A.1 Task 2A.1.9：暴露给 main.py 以便注册到 ShutdownCoordinator。"""
        return self._auto_probe_task

    @property
    def preheat_task(self) -> asyncio.Task | None:
        """P0-6：暴露给 main.py 以便注册到 ShutdownCoordinator。"""
        return self._preheat_task

    def _start_litellm_preheat(self) -> None:
        """READY 后启动后台预热（幂等：已有未完成任务则复用）。"""
        if self._preheat_task is not None and not self._preheat_task.done():
            return
        self._preheat_task = asyncio.create_task(self._preheat_litellm())

    async def _preheat_litellm(self) -> None:
        """P0-6：线程池导入 litellm，避免首次云端调用时冻结 UI；失败静默降级。"""
        try:
            from utils.thread_pool import TaskType, ThreadPoolManager

            should_preheat = await ThreadPoolManager().run_async(TaskType.IO, _should_preheat_litellm)
            if not should_preheat:
                return
            from services.ai_service import _ensure_litellm_loaded_async

            if await _ensure_litellm_loaded_async():
                logger.info("[Startup] litellm preheated for enabled cloud connections")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "[Startup] litellm preheat failed (non-fatal): %s",
                DataSanitizer.sanitize_error(e),
            )

    def _transition(self, new_state: StartupState, **context_kwargs):
        self._state = new_state
        # UX 改进 spec §启动侧方案 A：embedded_pg_scenario 跨状态转换保留
        # （由 __init__ 注入，controller 内部状态转换不重置此字段）
        if "embedded_pg_scenario" not in context_kwargs:
            context_kwargs["embedded_pg_scenario"] = self._context.embedded_pg_scenario
        self._context = StartupContext(**context_kwargs)
        self._on_state_change(new_state, self._context)

    # --- Entry point ---

    async def start(self, db_url, token, llm_api_key, onboarding_complete):
        """Determine if onboarding is needed, then init services."""
        logger.info("[Startup] start() called, checking onboarding...")
        if check_onboarding_needed(db_url, token, llm_api_key, onboarding_complete):
            logger.info("[Startup] Onboarding needed, transitioning to NEED_ONBOARDING.")
            self._transition(StartupState.NEED_ONBOARDING)
            return
        logger.info("[Startup] Onboarding not needed, calling _init_services().")
        await self._init_services()

    # --- Core: call initialize_services and branch on result ---

    async def _init_services(self):
        self._transition(StartupState.LOADING)
        try:
            logger.info("[Startup] Calling initialize_services()...")
            result = await initialize_services(
                self._cache_manager,
                show_toast_fn=self._on_show_toast,
                services_initialized=self._services_initialized,
                scheduling_coordinator=self._scheduling_coordinator,
                scheduling_services=self._scheduling_services,
            )
            logger.info(
                "[Startup] initialize_services() returned: success=%s, error=%s",
                result.get("success"),
                result.get("error"),
            )
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Startup] initialize_services raised exception (%s): %s",
                exc_info=True,
            )
            self._transition(StartupState.INIT_FAILED, error="init_exception", detail=DataSanitizer.sanitize_error(e))
            return

        # Phase 2A.1 Task 2A.1.9：保存 auto_probe_task 以便 main.py 注册到 ShutdownCoordinator
        self._auto_probe_task = result.get("auto_probe_task")
        # D02-F04：持有本会话的调度组合结果；失败重试时原样回传复用（组装前失败为 None）
        if "scheduling_services" in result:
            self._scheduling_services = result["scheduling_services"]
        # P01：接线结果由 initialize_services 返回；重试路径未重建时保留既有接线。
        agent_wiring = result.get("agent_wiring")
        if agent_wiring is not None:
            self._agent_wiring = agent_wiring

        if result["success"]:
            # review01-A9: per-session 置位初始化状态（替代 bootstrap 模块级 flag）
            self._services_initialized = True
            from utils.thread_pool import TaskType, ThreadPoolManager
            from utils.config_handler import ConfigHandler

            # app-004 举一反三：set_onboarding_complete(True) 失败不阻塞启动
            # （服务已初始化成功，仅 onboarding_complete 标志未持久化），
            # 记录 warning 后仍 transition 到 READY，用户可正常使用。
            # 下次启动时可能重新走 onboarding 流程，但不影响当前会话。
            try:
                await ThreadPoolManager().run_async(TaskType.IO, ConfigHandler.set_onboarding_complete, True)
            except Exception as e:
                logger.warning(
                    "[Startup] set_onboarding_complete(True) failed after successful init, continuing to READY: %s",
                    DataSanitizer.sanitize_error(e),
                    exc_info=True,
                )
            # F-06：预热任务先于 READY 状态回调创建，状态回调才能将其登记到
            # ShutdownCoordinator（与 _auto_probe_task 在 transition 前赋值一致）。
            self._start_litellm_preheat()
            self._transition(StartupState.READY)
            return

        error = result.get("error")
        detail = result.get("detail")
        current_rev = result.get("current_rev")
        head_rev = result.get("head_rev")

        if error == "db_upgrade_needed":
            self._transition(
                StartupState.NEED_UPGRADE,
                error=error,
                detail=detail,
                current_rev=current_rev,
                head_rev=head_rev,
            )
        elif error in ("db_init_failed", "db_engine_missing", "task_manager_init_failed"):
            self._transition(StartupState.INIT_FAILED, error=error, detail=detail)
        else:
            self._transition(StartupState.INIT_FAILED, error=error, detail=detail)

    # --- User actions (called by renderer button callbacks) ---

    def _should_ignore_action(self, action: str, *allowed_states: StartupState) -> bool:
        """D01-11：用户动作入口的状态前置守卫（同步段，返回 True 表示忽略本次调用）。

        与 ``retry`` / ``reconfigure`` / ``onboarding_complete`` 的既有守卫同根因：
        ``_transition`` 触发重渲染存在异步间隙，双击窗口内的第二次调用必须被忽略。
        由各动作按自身可用的状态集声明允许状态：状态不符时仅告警返回，不迁移状态、
        不触发 DB 迁移、不重复调用 ``initialize_services``。事件循环单线程串行保证
        守卫读取与 ``_transition`` 写入无竞态。
        """
        if self._state in allowed_states:
            return False
        logger.warning(
            "[Startup] %s ignored in state %s (re-entry guard)",
            action,
            self._state,
        )
        return True

    async def retry(self):
        """User clicked Retry on the error page.

        M-UI-04 (M-APP-01 复核裁定扩展): INIT_FAILED 页 Retry 防重入守卫，与
        ``onboarding_complete`` 同根因——``_transition(LOADING)`` 的 set_state
        重渲染存在异步间隙，双击窗口内第二次调用被本守卫忽略，避免
        ``initialize_services`` 并发重入击穿 ``services_initialized`` 幂等保护
        （TaskManager.init_db 不幂等、auto_probe_task 重复创建，见
        app/bootstrap.py 幂等说明）。事件循环单线程串行保证守卫读取与
        ``_transition`` 写入无竞态。
        """
        if self._state != StartupState.INIT_FAILED:
            logger.warning(
                "[Startup] retry ignored in state %s (re-entry guard)",
                self._state,
            )
            return
        await self._init_services()

    async def reconfigure(self):
        """User clicked Reconfigure: close DB, reset onboarding, show wizard.

        M-UI-04 (M-APP-01 复核裁定扩展): INIT_FAILED 页 Reconfigure 防重入守卫，
        与 ``retry``/``onboarding_complete`` 同根因——首次调用同步段已
        transition 到 LOADING，双击窗口内第二次调用被本守卫忽略，避免重复
        close DB / 重置 onboarding 标志。事件循环单线程串行保证守卫读取与
        ``_transition`` 写入无竞态。
        """
        if self._state != StartupState.INIT_FAILED:
            logger.warning(
                "[Startup] reconfigure ignored in state %s (re-entry guard)",
                self._state,
            )
            return
        self._transition(StartupState.LOADING)
        # P01/R2-I35：旧配置替换/引擎关闭前必须先消费 Agent 关闭门（先关派发入口、
        # 再核定在途收敛）。未就绪即阻断切库并保留引擎/账本，不把「未收敛」当「已关闭」。
        if self._agent_wiring is not None:
            try:
                await self._agent_wiring.prepare_close()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # 关闭前置失败：按未就绪阻断，保留依赖供重试
                logger.warning(
                    "[Startup] Agent close prelude failed during reconfigure: %s",
                    type(e).__name__,
                    exc_info=True,
                )
                self._transition(
                    StartupState.INIT_FAILED,
                    error="agent_close_not_ready",
                    detail="Agent close prelude failed; database switch aborted to keep resources alive.",
                )
                return
            close_ready = getattr(self._agent_wiring, "close_ready", None)
            if close_ready is None or not close_ready():
                logger.error(
                    "[Startup] Agent close gate not ready during reconfigure; database switch aborted, resources kept alive."
                )
                self._transition(
                    StartupState.INIT_FAILED,
                    error="agent_close_not_ready",
                    detail="Agent runtime close gate is not ready; database switch aborted to keep resources alive.",
                )
                return
            self._agent_wiring = None
        # D02-R03: close 抛异常时不得让状态机停在 LOADING，转入 INIT_FAILED 供用户重试。
        try:
            await self._cache_manager.close()
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Startup] CacheManager.close failed during reconfigure (%s): %s",
                exc_info=True,
            )
            self._transition(
                StartupState.INIT_FAILED,
                error="reconfigure_failed",
                detail=DataSanitizer.sanitize_error(e),
            )
            return
        # review01-A9: per-session 重置初始化状态（替代 bootstrap 模块级 flag），
        # 允许用户完成 onboarding 后重新执行 initialize_services。
        self._services_initialized = False
        from utils.thread_pool import TaskType, ThreadPoolManager
        from utils.config_handler import ConfigHandler

        # app-004: set_onboarding_complete(False) 失败时 transition 到 INIT_FAILED，
        # 避免 state machine 停留 LOADING 导致用户看到无限 loading。
        try:
            saved = await ThreadPoolManager().run_async(TaskType.IO, ConfigHandler.set_onboarding_complete, False)
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Startup] set_onboarding_complete(False) failed during reconfigure (%s): %s",
                exc_info=True,
            )
            self._transition(
                StartupState.INIT_FAILED,
                error="reconfigure_failed",
                detail=DataSanitizer.sanitize_error(e),
            )
            return
        # D02-Q01: save_config 在「配置不可读 / 校验失败 / 原子写失败 / 锁超时」时
        # 返回 False 而不抛异常；仅捕获异常会把持久化失败当成功，静默进入向导。
        # 重置失败时保持 INIT_FAILED（旧配置与旧标志未被改动，仍可 Retry/Reconfigure/Skip），
        # 不得进入 NEED_ONBOARDING 丢弃旧配置。
        if saved is not True:
            logger.warning(
                "[Startup] set_onboarding_complete(False) returned %r; reconfigure aborted, keeping INIT_FAILED",
                saved,
            )
            self._transition(
                StartupState.INIT_FAILED,
                error="reconfigure_failed",
                detail="Failed to persist onboarding reset; configuration left unchanged.",
            )
            return
        self._transition(StartupState.NEED_ONBOARDING)

    def skip(self):
        """User clicked Skip: enter main app without DB.

        D01-11: Skip 仅由 INIT_FAILED 页渲染；非该状态的调用（含双击窗口内第二次
        点击，此时已 transition 到 READY）被状态前置守卫忽略，避免重复弹出
        「跳过数据库」提示与重复迁移。
        """
        if self._should_ignore_action("skip", StartupState.INIT_FAILED):
            return
        if self._on_show_toast:
            self._on_show_toast("warning_skip_db", "warning")
        self._transition(StartupState.READY)

    async def upgrade(self):
        """User clicked Upgrade: run DB migration.

        D01-11: 仅 NEED_UPGRADE（首次升级）/ UPGRADE_FAILED（``upgrade_retry`` 复用
        本入口）可发起迁移；其他状态（尤其双击窗口内第二次点击到达时的
        UPGRADE_IN_PROGRESS）一律忽略，避免并发 Alembic DDL 迁移争锁。
        """
        if self._should_ignore_action("upgrade", StartupState.NEED_UPGRADE, StartupState.UPGRADE_FAILED):
            return
        self._transition(StartupState.UPGRADE_IN_PROGRESS)
        try:
            await self._cache_manager.init_db(force=True, auto_migrate=True)
            self._transition(StartupState.UPGRADE_SUCCESS)
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Startup] DB upgrade failed (%s): %s",
                exc_info=True,
            )
            self._transition(
                StartupState.UPGRADE_FAILED,
                error="db_upgrade_failed",
                detail=DataSanitizer.sanitize_error(e),
                log_dir_hint=resolve_embedded_pg_log_dir_hint(),
            )

    async def proceed_after_upgrade_success(self):
        """User acknowledged upgrade success dialog: re-init services.

        D01-11: 仅 UPGRADE_SUCCESS 可继续；首次调用经 ``_init_services`` 同步段
        transition 到 LOADING，双击窗口内第二次调用被守卫忽略，避免
        ``initialize_services`` 并发重入。
        """
        if self._should_ignore_action("proceed_after_upgrade_success", StartupState.UPGRADE_SUCCESS):
            return
        await self._init_services()

    async def upgrade_retry(self):
        """User clicked Retry on upgrade failure dialog.

        D01-11: 仅 UPGRADE_FAILED 可重试；其他状态忽略（不触发 DB 迁移）。
        """
        if self._should_ignore_action("upgrade_retry", StartupState.UPGRADE_FAILED):
            return
        await self.upgrade()

    def upgrade_exit(self):
        """User clicked Exit on upgrade failure dialog."""
        if self._on_exit:
            self._on_exit()

    async def onboarding_complete(self):
        """Onboarding wizard finished: init services.

        M-UI-04 (UI-15 移交深验): complete 步重复点击防重入守卫。首次调用经
        ``_init_services`` 同步段 transition 到 LOADING；重渲染 patch 下发前的
        双击窗口内第二次调用被本守卫忽略，避免 ``initialize_services`` 并发
        重入击穿 ``services_initialized`` 幂等保护（TaskManager.init_db 不幂等、
        auto_probe_task 重复创建，见 app/bootstrap.py 幂等说明）。
        事件循环单线程串行保证守卫读取与 ``_transition`` 写入无竞态。
        """
        if self._state != StartupState.NEED_ONBOARDING:
            logger.warning(
                "[Startup] onboarding_complete ignored in state %s (re-entry guard)",
                self._state,
            )
            return
        await self._init_services()


def resolve_embedded_pg_log_dir_hint() -> str | None:
    """解析 embedded PG 日志目录路径，供启动错误 UI 显示日志位置。

    优先级（与 ``DatabaseStatusViewModel._resolve_log_dir`` 一致）：
    1. ``AppConfig.embedded_pg_log_dir``（用户显式配置）
    2. ``<platformdirs.user_data_dir>/postgres-logs``（embedded PG 默认日志目录）

    解析失败时返回 ``None``（调用方不显示日志路径 / 降级为禁用「打开日志目录」）。
    """
    try:
        from pathlib import Path

        from utils.config_handler import ConfigHandler
        from utils.config_models import AppConfig

        config = AppConfig.model_validate(ConfigHandler.load_config())
        if config.embedded_pg_log_dir:
            return config.embedded_pg_log_dir
        import platformdirs

        return str(Path(platformdirs.user_data_dir("qTrading")) / "postgres-logs")
    except Exception as e:
        logger.warning("[Startup] failed to resolve embedded PG log dir hint: %s", e, exc_info=True)
        return None
