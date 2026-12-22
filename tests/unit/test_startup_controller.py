"""Unit tests for StartupController — zero Flet mocks, pure business logic."""

import asyncio
from contextlib import suppress

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.startup_controller import StartupController, StartupState, _should_preheat_litellm

pytestmark = pytest.mark.unit


@pytest.fixture
def state_recorder():
    """Records all state transitions."""
    transitions = []

    def recorder(state, context):
        transitions.append((state, context))

    return transitions, recorder


@pytest.fixture
def controller(state_recorder):
    """Creates a controller with mocked dependencies."""
    transitions, recorder = state_recorder
    cache_manager = AsyncMock()
    return StartupController(
        cache_manager=cache_manager,
        on_state_change=recorder,
        on_show_toast=MagicMock(),
        on_exit=MagicMock(),
    ), transitions


@pytest.fixture(autouse=True)
def _mock_thread_pool():
    """Mock ThreadPoolManager.run_async to avoid real thread pool operations."""
    with (
        patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
        patch("app.startup_controller._should_preheat_litellm", return_value=False),
        patch.object(StartupController, "_start_litellm_preheat"),
    ):
        mock_tpm.return_value.run_async = AsyncMock(return_value=True)
        yield mock_tpm


class TestStartupStart:
    @pytest.mark.asyncio
    async def test_start_needs_onboarding(self, controller):
        ctrl, transitions = controller
        with patch("app.startup_controller.check_onboarding_needed", return_value=True):
            await ctrl.start("db", "token", "key", False)

        assert ctrl.state == StartupState.NEED_ONBOARDING
        assert transitions[-1][0] == StartupState.NEED_ONBOARDING

    @pytest.mark.asyncio
    async def test_start_skips_onboarding_and_inits(self, controller):
        ctrl, transitions = controller
        with (
            patch("app.startup_controller.check_onboarding_needed", return_value=False),
            patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init,
        ):
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await ctrl.start("db", "token", "key", True)

        mock_init.assert_awaited_once()
        assert ctrl.state == StartupState.READY

    @pytest.mark.asyncio
    async def test_start_with_empty_db_url_triggers_onboarding(self, controller):
        ctrl, _ = controller
        await ctrl.start("", "token", "key", True)
        assert ctrl.state == StartupState.NEED_ONBOARDING

    @pytest.mark.asyncio
    async def test_start_with_empty_token_triggers_onboarding(self, controller):
        ctrl, _ = controller
        await ctrl.start("db_url", "", "key", True)
        assert ctrl.state == StartupState.NEED_ONBOARDING

    @pytest.mark.asyncio
    async def test_start_with_onboarding_not_complete_triggers_onboarding(self, controller):
        ctrl, _ = controller
        await ctrl.start("db_url", "token", "key", False)
        assert ctrl.state == StartupState.NEED_ONBOARDING


class TestStartupInitServices:
    @pytest.mark.asyncio
    async def test_init_services_success(self, controller):
        ctrl, transitions = controller
        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await ctrl._init_services()

        assert ctrl.state == StartupState.READY
        assert transitions[-1][0] == StartupState.READY

    @pytest.mark.asyncio
    async def test_init_services_db_upgrade_needed(self, controller):
        ctrl, transitions = controller
        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {
                "success": False,
                "error": "db_upgrade_needed",
                "detail": "rev mismatch",
                "current_rev": "abc",
                "head_rev": "def",
            }
            await ctrl._init_services()

        assert ctrl.state == StartupState.NEED_UPGRADE
        assert ctrl.context.detail == "rev mismatch"
        assert ctrl.context.current_rev == "abc"

    @pytest.mark.asyncio
    async def test_init_services_db_init_failed(self, controller):
        ctrl, transitions = controller
        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {
                "success": False,
                "error": "db_init_failed",
                "detail": "connection refused",
            }
            await ctrl._init_services()

        assert ctrl.state == StartupState.INIT_FAILED
        assert ctrl.context.error == "db_init_failed"
        assert ctrl.context.detail == "connection refused"

    @pytest.mark.asyncio
    async def test_init_services_db_engine_missing(self, controller):
        ctrl, _ = controller
        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {
                "success": False,
                "error": "db_engine_missing",
                "detail": None,
            }
            await ctrl._init_services()

        assert ctrl.state == StartupState.INIT_FAILED
        assert ctrl.context.error == "db_engine_missing"

    @pytest.mark.asyncio
    async def test_init_services_task_manager_init_failed(self, controller):
        ctrl, _ = controller
        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {
                "success": False,
                "error": "task_manager_init_failed",
                "detail": "lock error",
            }
            await ctrl._init_services()

        assert ctrl.state == StartupState.INIT_FAILED
        assert ctrl.context.error == "task_manager_init_failed"

    @pytest.mark.asyncio
    async def test_init_services_exception(self, controller):
        ctrl, transitions = controller
        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.side_effect = RuntimeError("unexpected error")
            await ctrl._init_services()

        assert ctrl.state == StartupState.INIT_FAILED
        assert ctrl.context.error == "init_exception"

    @pytest.mark.asyncio
    async def test_init_services_set_onboarding_complete_failure_continues_to_ready(self, controller):
        """app-004 举一反三: set_onboarding_complete(True) 失败时仍 transition 到 READY.

        服务已初始化成功，仅 onboarding_complete 标志未持久化，不阻塞启动。
        """
        ctrl, transitions = controller
        with (
            patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init,
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            mock_tpm.return_value.run_async = AsyncMock(side_effect=RuntimeError("disk full"))
            await ctrl._init_services()

        assert ctrl.state == StartupState.READY
        assert transitions[-1][0] == StartupState.READY

    @pytest.mark.asyncio
    async def test_init_services_set_onboarding_complete_false_return_still_ready(self, controller):
        """D02-Q01 不回归: set_onboarding_complete(True) 返回 False（未抛异常）时仍进入 READY.

        成功启动路径的非阻断语义是已声明设计（服务已初始化，仅标志未持久化），
        reconfigure 的失败中止修复不得改变该行为。
        """
        ctrl, transitions = controller
        with (
            patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init,
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            mock_tpm.return_value.run_async = AsyncMock(return_value=False)
            await ctrl._init_services()

        assert ctrl.state == StartupState.READY
        assert transitions[-1][0] == StartupState.READY

    @pytest.mark.asyncio
    async def test_init_services_passes_services_initialized_and_sets_after_success(self, controller):
        """review01-A9: 首次初始化传 services_initialized=False，成功后再调用传 True。"""
        ctrl, _ = controller
        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}

            await ctrl._init_services()  # 首次
            first_kwargs = mock_init.call_args.kwargs
            assert first_kwargs["services_initialized"] is False
            assert ctrl._services_initialized is True

            mock_init.reset_mock()
            await ctrl._init_services()  # 同 session 二次调用
            second_kwargs = mock_init.call_args.kwargs
            assert second_kwargs["services_initialized"] is True

    @pytest.mark.asyncio
    async def test_init_services_failure_does_not_set_services_initialized(self, controller):
        """review01-A9: 初始化失败不置位 per-session 状态，允许重试。"""
        ctrl, _ = controller
        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {
                "success": False,
                "error": "db_init_failed",
                "detail": "connection refused",
            }
            await ctrl._init_services()

        assert ctrl.state == StartupState.INIT_FAILED
        assert ctrl._services_initialized is False

    @pytest.mark.asyncio
    async def test_init_services_two_controllers_are_isolated(self, controller, state_recorder):
        """review01-A9: 两个 controller 实例（per-session）状态相互隔离。"""
        transitions, recorder = state_recorder
        ctrl1, _ = controller
        ctrl2 = StartupController(
            cache_manager=AsyncMock(),
            on_state_change=recorder,
            on_show_toast=MagicMock(),
            on_exit=MagicMock(),
        )

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await ctrl1._init_services()  # ctrl1 初始化成功
            mock_init.reset_mock()

            # ctrl2 首次初始化仍应传 False（per-session 隔离，不受 ctrl1 影响）
            await ctrl2._init_services()
            assert mock_init.call_args.kwargs["services_initialized"] is False
            assert ctrl1._services_initialized is True
            assert ctrl2._services_initialized is True


class TestStartupSchedulingBinding:
    """D02-F04：启动会话持有调度组合结果，coordinator/组合结果显式传递。"""

    @pytest.mark.asyncio
    async def test_init_services_passes_coordinator_and_reuses_services_on_retry(self, state_recorder):
        _, recorder = state_recorder
        coordinator = MagicMock()
        ctrl = StartupController(
            cache_manager=AsyncMock(),
            on_state_change=recorder,
            scheduling_coordinator=coordinator,
        )
        services_a = {"recorder": MagicMock()}

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {
                "success": False,
                "error": "task_manager_init_failed",
                "detail": "task manager init failed",
                "scheduling_services": services_a,
            }
            await ctrl._init_services()

            first_kwargs = mock_init.call_args.kwargs
            assert first_kwargs["scheduling_coordinator"] is coordinator
            assert first_kwargs["scheduling_services"] is None
            assert ctrl._scheduling_services is services_a
            assert ctrl.state == StartupState.INIT_FAILED

            mock_init.reset_mock()
            mock_init.return_value = {
                "success": True,
                "error": None,
                "detail": None,
                "scheduling_services": services_a,
            }
            await ctrl.retry()

            second_kwargs = mock_init.call_args.kwargs
            assert second_kwargs["scheduling_coordinator"] is coordinator
            assert second_kwargs["scheduling_services"] is services_a
            assert ctrl._scheduling_services is services_a
            assert ctrl.state == StartupState.READY

    @pytest.mark.asyncio
    async def test_init_services_failure_before_assembly_keeps_services_none_then_binds_after_retry(
        self, state_recorder
    ):
        """组装前失败（db_init_failed）不产生 Recorder；Retry 成功后才拿到组合结果。"""
        _, recorder = state_recorder
        coordinator = MagicMock()
        ctrl = StartupController(
            cache_manager=AsyncMock(),
            on_state_change=recorder,
            scheduling_coordinator=coordinator,
        )
        services_b = {"recorder": MagicMock()}

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {
                "success": False,
                "error": "db_init_failed",
                "detail": "db down",
                "scheduling_services": None,
            }
            await ctrl._init_services()
            assert ctrl._scheduling_services is None
            assert mock_init.call_args.kwargs["scheduling_services"] is None

            mock_init.reset_mock()
            mock_init.return_value = {
                "success": True,
                "error": None,
                "detail": None,
                "scheduling_services": services_b,
            }
            await ctrl.retry()
            assert mock_init.call_args.kwargs["scheduling_services"] is None
            assert ctrl._scheduling_services is services_b
            assert ctrl.state == StartupState.READY


class TestStartupRetry:
    @pytest.mark.asyncio
    async def test_retry_re_calls_init_services(self, controller):
        ctrl, _ = controller
        ctrl._state = StartupState.INIT_FAILED

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await ctrl.retry()

        mock_init.assert_awaited_once()
        assert ctrl.state == StartupState.READY

    @pytest.mark.asyncio
    async def test_retry_reentry_guard_ignores_duplicate(self, controller):
        """M-UI-04 (M-APP-01 复核裁定扩展): Retry 防重入.

        首次调用成功后 state 已 transition 到 READY；重渲染 patch 下发前的
        双击窗口内第二次调用应被忽略，不再触发 initialize_services
        （避免并发重入击穿 services_initialized 幂等保护）。
        """
        ctrl, transitions = controller
        ctrl._state = StartupState.INIT_FAILED

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await ctrl.retry()
            # 模拟双击窗口内的第二次点击（state 已非 INIT_FAILED）
            await ctrl.retry()

        mock_init.assert_awaited_once()
        assert ctrl.state == StartupState.READY
        assert [s for s, _ in transitions].count(StartupState.LOADING) == 1

    @pytest.mark.asyncio
    async def test_retry_concurrent_double_click_inits_once(self, controller):
        """并发双击（gather 模拟）：第二次调用到达时 state 已 LOADING，被守卫忽略.

        精确复现竞态窗口：首个 retry 经 _init_services 同步段 transition 到
        LOADING 后在 initialize_services 处挂起，第二个 retry 启动时守卫拦截。
        """
        ctrl, _ = controller
        ctrl._state = StartupState.INIT_FAILED

        async def slow_init(*args, **kwargs):
            await asyncio.sleep(0)  # 模拟 initialize_services 挂起，制造重入窗口
            return {"success": True, "error": None, "detail": None}

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.side_effect = slow_init
            await asyncio.gather(ctrl.retry(), ctrl.retry())

        mock_init.assert_awaited_once()
        assert ctrl.state == StartupState.READY

    @pytest.mark.asyncio
    async def test_retry_ignored_when_not_in_init_failed_state(self, controller):
        """非 INIT_FAILED 状态（如 READY/LOADING）下调用直接忽略."""
        ctrl, _ = controller
        ctrl._state = StartupState.READY

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            await ctrl.retry()

        mock_init.assert_not_awaited()
        assert ctrl.state == StartupState.READY


class TestStartupReconfigure:
    @pytest.mark.asyncio
    async def test_reconfigure_closes_db_and_resets_onboarding(self, controller):
        ctrl, transitions = controller
        ctrl._state = StartupState.INIT_FAILED

        with (
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=True)
            await ctrl.reconfigure()

        ctrl._cache_manager.close.assert_awaited_once()
        mock_tpm.return_value.run_async.assert_awaited_once()
        assert ctrl.state == StartupState.NEED_ONBOARDING
        assert transitions[-1][0] == StartupState.NEED_ONBOARDING

    @pytest.mark.asyncio
    async def test_reconfigure_resets_services_initialized(self, controller):
        """review01-A9: reconfigure 重置 per-session 初始化状态，允许重新初始化。"""
        ctrl, _ = controller
        ctrl._state = StartupState.INIT_FAILED  # Reconfigure 按钮仅在 INIT_FAILED 渲染
        ctrl._services_initialized = True  # 模拟已初始化

        with (
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=True)
            await ctrl.reconfigure()

        assert ctrl._services_initialized is False

    @pytest.mark.asyncio
    async def test_reconfigure_blocked_by_agent_close_gate_keeps_engine(self, controller):
        """关闭门未就绪：切库被阻断，引擎/接线保持（R2-I35）。"""
        ctrl, transitions = controller
        ctrl._state = StartupState.INIT_FAILED

        class _BlockedWiring:
            def __init__(self) -> None:
                self.prepared = 0

            async def prepare_close(self) -> None:
                self.prepared += 1

            def close_ready(self) -> bool:
                return False

        blocked = _BlockedWiring()
        ctrl._agent_wiring = blocked

        await ctrl.reconfigure()

        assert blocked.prepared == 1
        ctrl._cache_manager.close.assert_not_awaited()
        assert ctrl._agent_wiring is blocked  # 保留接线与依赖供重试
        assert ctrl.state == StartupState.INIT_FAILED
        assert transitions[-1][1].error == "agent_close_not_ready"

    @pytest.mark.asyncio
    async def test_reconfigure_full_flow(self):
        """Verify reconfigure: close DB -> reset onboarding -> NEED_ONBOARDING."""
        transitions = []
        cache_manager = AsyncMock()
        controller = StartupController(
            cache_manager=cache_manager,
            on_state_change=lambda s, ctx: transitions.append(s),
        )
        controller._state = StartupState.INIT_FAILED

        with (
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=True)
            await controller.reconfigure()

        assert StartupState.LOADING in transitions
        assert transitions[-1] == StartupState.NEED_ONBOARDING
        cache_manager.close.assert_awaited_once()
        mock_tpm.return_value.run_async.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reconfigure_set_onboarding_complete_failure_transitions_to_init_failed(self):
        """app-004: set_onboarding_complete(False) 失败时 transition 到 INIT_FAILED，避免停留 LOADING."""
        transitions = []
        cache_manager = AsyncMock()
        controller = StartupController(
            cache_manager=cache_manager,
            on_state_change=lambda s, ctx: transitions.append((s, ctx)),
        )
        controller._state = StartupState.INIT_FAILED

        with (
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_tpm.return_value.run_async = AsyncMock(side_effect=OSError("disk full"))
            await controller.reconfigure()

        # 状态机应 transition 到 INIT_FAILED，而非停留 LOADING
        assert controller.state == StartupState.INIT_FAILED
        assert transitions[-1][0] == StartupState.INIT_FAILED
        assert transitions[-1][1].error == "reconfigure_failed"
        assert transitions[-1][1].detail is not None
        # cache_manager.close 仍应被调用
        cache_manager.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reconfigure_close_failure_transitions_to_init_failed(self):
        """D02-R03: CacheManager.close 抛异常时不得把状态机留在 LOADING（须 transition 到 INIT_FAILED）。"""
        transitions = []
        cache_manager = AsyncMock()
        cache_manager.close = AsyncMock(side_effect=RuntimeError("engine dispose failed"))
        controller = StartupController(
            cache_manager=cache_manager,
            on_state_change=lambda s, ctx: transitions.append((s, ctx)),
        )
        controller._state = StartupState.INIT_FAILED

        with (
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_tpm.return_value.run_async = AsyncMock()
            await controller.reconfigure()

        assert controller.state == StartupState.INIT_FAILED
        assert transitions[-1][0] == StartupState.INIT_FAILED
        assert transitions[-1][1].error == "reconfigure_failed"
        assert transitions[-1][1].detail is not None
        cache_manager.close.assert_awaited_once()
        # 失败后不得重置 onboarding 标志/继续进入 NEED_ONBOARDING
        assert StartupState.NEED_ONBOARDING not in [s for s, _ in transitions]
        mock_tpm.return_value.run_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reconfigure_reentry_guard_ignores_duplicate(self, controller):
        """M-UI-04 (M-APP-01 复核裁定扩展): Reconfigure 防重入.

        首次调用同步段已 transition 到 LOADING；双击窗口内第二次调用应被
        忽略，避免重复 close DB / 重置 onboarding 标志。
        """
        ctrl, transitions = controller
        ctrl._state = StartupState.INIT_FAILED

        with (
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=True)
            await ctrl.reconfigure()
            # 模拟双击窗口内的第二次点击（state 已非 INIT_FAILED）
            await ctrl.reconfigure()

        ctrl._cache_manager.close.assert_awaited_once()
        mock_tpm.return_value.run_async.assert_awaited_once()
        assert ctrl.state == StartupState.NEED_ONBOARDING
        assert [s for s, _ in transitions].count(StartupState.LOADING) == 1

    @pytest.mark.asyncio
    async def test_reconfigure_concurrent_double_click_closes_once(self, controller):
        """并发双击（gather 模拟）：第二次调用到达时 state 已 LOADING，被守卫忽略.

        精确复现竞态窗口：首个 reconfigure 同步段 transition 到 LOADING 后在
        close 处挂起，第二个 reconfigure 启动时守卫拦截。
        """
        ctrl, _ = controller
        ctrl._state = StartupState.INIT_FAILED

        async def slow_close():
            await asyncio.sleep(0)  # 模拟 close 挂起，制造重入窗口
            return None

        with (
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=True)
            ctrl._cache_manager.close.side_effect = slow_close
            await asyncio.gather(ctrl.reconfigure(), ctrl.reconfigure())

        ctrl._cache_manager.close.assert_awaited_once()
        mock_tpm.return_value.run_async.assert_awaited_once()
        assert ctrl.state == StartupState.NEED_ONBOARDING

    @pytest.mark.asyncio
    async def test_reconfigure_ignored_when_not_in_init_failed_state(self, controller):
        """非 INIT_FAILED 状态（如 READY/NEED_ONBOARDING）下调用直接忽略."""
        ctrl, _ = controller
        ctrl._state = StartupState.READY

        with (
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=True)
            await ctrl.reconfigure()

        ctrl._cache_manager.close.assert_not_awaited()
        assert ctrl.state == StartupState.READY

    @pytest.mark.asyncio
    async def test_reconfigure_set_onboarding_complete_false_return_aborts(self):
        """D02-Q01: set_onboarding_complete(False) 返回 False（未抛异常）也必须中止.

        真实 save_config 在「配置不可读 / 校验失败 / 原子写失败 / 锁超时」时返回
        False 而非抛异常；仅捕获异常会让持久化失败被静默忽略并进入向导。
        契约：reconfigure 重置 onboarding 标志失败时保持 INIT_FAILED 可重试状态，
        不得进入 NEED_ONBOARDING。
        """
        transitions = []
        cache_manager = AsyncMock()
        controller = StartupController(
            cache_manager=cache_manager,
            on_state_change=lambda s, ctx: transitions.append((s, ctx)),
        )
        controller._state = StartupState.INIT_FAILED

        with (
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm,
            patch("utils.config_handler.ConfigHandler"),
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=False)
            await controller.reconfigure()

        assert controller.state == StartupState.INIT_FAILED
        assert StartupState.NEED_ONBOARDING not in [s for s, _ in transitions]
        assert transitions[-1][0] == StartupState.INIT_FAILED
        assert transitions[-1][1].error == "reconfigure_failed"
        assert transitions[-1][1].detail is not None
        # 失败后旧配置未被改动，且 INIT_FAILED 页仍可 Retry / Reconfigure / Skip
        cache_manager.close.assert_awaited_once()

        # 保持可用状态：INIT_FAILED 下 Retry 仍可重新初始化服务
        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await controller.retry()
        assert controller.state == StartupState.READY


class TestStartupSkip:
    def test_skip_shows_warning_and_enters_ready(self, controller, _mock_thread_pool):
        ctrl, transitions = controller
        ctrl._state = StartupState.INIT_FAILED

        ctrl.skip()

        assert ctrl.state == StartupState.READY
        ctrl._on_show_toast.assert_called_once_with("warning_skip_db", "warning")
        _mock_thread_pool.return_value.run_async.assert_not_called()

    def test_skip_ignored_when_not_in_init_failed_state(self, controller):
        """D01-11：Skip 仅由 INIT_FAILED 页渲染，非该状态调用直接忽略.

        契约：不弹「跳过 DB」提示、不迁移状态（既有状态机迁移图不变）。
        """
        ctrl, transitions = controller
        ctrl._state = StartupState.NEED_ONBOARDING

        ctrl.skip()

        assert ctrl.state == StartupState.NEED_ONBOARDING
        ctrl._on_show_toast.assert_not_called()
        assert transitions == []

    def test_skip_double_click_enters_ready_once(self, controller):
        """D01-11：双击 Skip 幂等——第二次调用被守卫忽略，不重复提示/迁移."""
        ctrl, transitions = controller
        ctrl._state = StartupState.INIT_FAILED

        ctrl.skip()
        ctrl.skip()  # 模拟重渲染 patch 下发前的第二次点击

        ctrl._on_show_toast.assert_called_once_with("warning_skip_db", "warning")
        assert [s for s, _ in transitions] == [StartupState.READY]


class TestStartupUpgrade:
    @pytest.mark.asyncio
    async def test_upgrade_success(self, controller):
        ctrl, transitions = controller
        ctrl._state = StartupState.NEED_UPGRADE

        await ctrl.upgrade()

        ctrl._cache_manager.init_db.assert_awaited_once_with(force=True, auto_migrate=True)
        assert ctrl.state == StartupState.UPGRADE_SUCCESS

    @pytest.mark.asyncio
    async def test_upgrade_failure(self, controller):
        ctrl, transitions = controller
        ctrl._state = StartupState.NEED_UPGRADE
        ctrl._cache_manager.init_db.side_effect = RuntimeError("migration error")

        await ctrl.upgrade()

        assert ctrl.state == StartupState.UPGRADE_FAILED
        assert ctrl.context.error == "db_upgrade_failed"
        assert ctrl.context.detail is not None
        assert "migration error" in ctrl.context.detail

    @pytest.mark.asyncio
    async def test_proceed_after_upgrade_success_reinits(self, controller):
        ctrl, _ = controller
        ctrl._state = StartupState.UPGRADE_SUCCESS

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await ctrl.proceed_after_upgrade_success()

        assert ctrl.state == StartupState.READY

    @pytest.mark.asyncio
    async def test_upgrade_retry_calls_upgrade_again(self, controller):
        ctrl, _ = controller
        ctrl._state = StartupState.UPGRADE_FAILED

        await ctrl.upgrade_retry()

        ctrl._cache_manager.init_db.assert_awaited_once_with(force=True, auto_migrate=True)
        assert ctrl.state == StartupState.UPGRADE_SUCCESS

    @pytest.mark.asyncio
    async def test_upgrade_ignored_when_not_in_upgrade_state(self, controller):
        """D01-11：upgrade 仅限 NEED_UPGRADE/UPGRADE_FAILED，其他状态不触发 DB 迁移."""
        ctrl, transitions = controller
        ctrl._state = StartupState.INIT_FAILED

        await ctrl.upgrade()

        ctrl._cache_manager.init_db.assert_not_awaited()
        assert ctrl.state == StartupState.INIT_FAILED
        assert transitions == []

    @pytest.mark.asyncio
    async def test_upgrade_allowed_from_upgrade_failed(self, controller):
        """upgrade 在 UPGRADE_FAILED 仍可直接调用（upgrade_retry 复用同一入口）."""
        ctrl, _ = controller
        ctrl._state = StartupState.UPGRADE_FAILED

        await ctrl.upgrade()

        ctrl._cache_manager.init_db.assert_awaited_once_with(force=True, auto_migrate=True)
        assert ctrl.state == StartupState.UPGRADE_SUCCESS

    @pytest.mark.asyncio
    async def test_upgrade_double_click_runs_migration_once(self, controller):
        """D01-11：并发双击 upgrade 只触发一次 Alembic 迁移（不重复争 DDL 锁）."""
        ctrl, _ = controller
        ctrl._state = StartupState.NEED_UPGRADE

        async def slow_init_db(*args, **kwargs):
            await asyncio.sleep(0)  # 模拟 init_db 挂起，制造重入窗口
            return None

        ctrl._cache_manager.init_db.side_effect = slow_init_db
        await asyncio.gather(ctrl.upgrade(), ctrl.upgrade())

        ctrl._cache_manager.init_db.assert_awaited_once()
        assert ctrl.state == StartupState.UPGRADE_SUCCESS

    @pytest.mark.asyncio
    async def test_proceed_ignored_when_not_in_upgrade_success(self, controller):
        """D01-11：proceed_after_upgrade_success 仅限 UPGRADE_SUCCESS，其他状态不重入初始化."""
        ctrl, transitions = controller
        ctrl._state = StartupState.NEED_UPGRADE

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            await ctrl.proceed_after_upgrade_success()

        mock_init.assert_not_awaited()
        assert ctrl.state == StartupState.NEED_UPGRADE
        assert transitions == []

    @pytest.mark.asyncio
    async def test_proceed_double_click_inits_services_once(self, controller):
        """D01-11：并发双击确认升级成功只初始化一次服务（不重复 initialize_services）."""
        ctrl, _ = controller
        ctrl._state = StartupState.UPGRADE_SUCCESS

        async def slow_init(*args, **kwargs):
            await asyncio.sleep(0)
            return {"success": True, "error": None, "detail": None}

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.side_effect = slow_init
            await asyncio.gather(
                ctrl.proceed_after_upgrade_success(),
                ctrl.proceed_after_upgrade_success(),
            )

        mock_init.assert_awaited_once()
        assert ctrl.state == StartupState.READY

    @pytest.mark.asyncio
    async def test_upgrade_retry_ignored_when_not_in_upgrade_failed(self, controller):
        """D01-11：upgrade_retry 仅限 UPGRADE_FAILED，其他状态不触发 DB 迁移."""
        ctrl, transitions = controller
        ctrl._state = StartupState.NEED_UPGRADE

        await ctrl.upgrade_retry()

        ctrl._cache_manager.init_db.assert_not_awaited()
        assert ctrl.state == StartupState.NEED_UPGRADE
        assert transitions == []

    @pytest.mark.asyncio
    async def test_upgrade_retry_double_click_runs_migration_once(self, controller):
        """D01-11：并发双击「重试升级」只触发一次迁移（STATE 已 UPGRADE_IN_PROGRESS 拦截第二次）."""
        ctrl, _ = controller
        ctrl._state = StartupState.UPGRADE_FAILED

        async def slow_init_db(*args, **kwargs):
            await asyncio.sleep(0)
            return None

        ctrl._cache_manager.init_db.side_effect = slow_init_db
        await asyncio.gather(ctrl.upgrade_retry(), ctrl.upgrade_retry())

        ctrl._cache_manager.init_db.assert_awaited_once()
        assert ctrl.state == StartupState.UPGRADE_SUCCESS

    def test_upgrade_exit_calls_on_exit(self, controller):
        ctrl, _ = controller
        ctrl._state = StartupState.UPGRADE_FAILED

        ctrl.upgrade_exit()

        ctrl._on_exit.assert_called_once()

    @pytest.mark.asyncio
    async def test_upgrade_success_then_proceed(self):
        """Upgrade success -> UPGRADE_SUCCESS -> proceed -> READY."""
        transitions = []
        cache_manager = AsyncMock()
        controller = StartupController(
            cache_manager=cache_manager,
            on_state_change=lambda s, ctx: transitions.append(s),
        )
        controller._state = StartupState.NEED_UPGRADE

        await controller.upgrade()
        assert controller.state == StartupState.UPGRADE_SUCCESS

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await controller.proceed_after_upgrade_success()

        assert controller.state == StartupState.READY
        assert StartupState.UPGRADE_IN_PROGRESS in transitions
        assert StartupState.UPGRADE_SUCCESS in transitions
        assert StartupState.LOADING in transitions
        assert transitions[-1] == StartupState.READY

    @pytest.mark.asyncio
    async def test_upgrade_fail_then_retry_then_success(self):
        """Upgrade fails -> UPGRADE_FAILED -> retry -> UPGRADE_SUCCESS."""
        transitions = []
        cache_manager = AsyncMock()
        controller = StartupController(
            cache_manager=cache_manager,
            on_state_change=lambda s, ctx: transitions.append(s),
        )
        controller._state = StartupState.NEED_UPGRADE

        cache_manager.init_db.side_effect = RuntimeError("migration conflict")
        await controller.upgrade()
        assert controller.state == StartupState.UPGRADE_FAILED
        assert controller.context.detail is not None
        assert "migration conflict" in controller.context.detail

        cache_manager.init_db.side_effect = None
        await controller.upgrade_retry()
        assert controller.state == StartupState.UPGRADE_SUCCESS

    def test_upgrade_fail_then_exit(self):
        """Upgrade fails -> user clicks Exit -> on_exit called."""
        on_exit = MagicMock()
        cache_manager = AsyncMock()
        controller = StartupController(
            cache_manager=cache_manager,
            on_state_change=lambda s, ctx: None,
            on_exit=on_exit,
        )
        controller._state = StartupState.UPGRADE_FAILED

        controller.upgrade_exit()
        on_exit.assert_called_once()


class TestStartupOnboardingComplete:
    @pytest.mark.asyncio
    async def test_onboarding_complete_inits_services(self, controller):
        ctrl, _ = controller
        ctrl._state = StartupState.NEED_ONBOARDING

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await ctrl.onboarding_complete()

        mock_init.assert_awaited_once()
        assert ctrl.state == StartupState.READY

    @pytest.mark.asyncio
    async def test_onboarding_complete_reentry_guard_ignores_duplicate(self, controller):
        """M-UI-04 (UI-15 移交深验): complete 步重复点击防重入.

        首次调用后 state 已 transition 到 LOADING（_init_services 同步段）；
        重渲染 patch 下发前的双击窗口内第二次调用应被忽略，不再触发
        initialize_services（避免并发重入击穿 services_initialized 幂等保护）。
        """
        ctrl, transitions = controller
        ctrl._state = StartupState.NEED_ONBOARDING

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await ctrl.onboarding_complete()
            # 模拟双击窗口内的第二次点击（state 已是 LOADING）
            await ctrl.onboarding_complete()

        mock_init.assert_awaited_once()
        assert ctrl.state == StartupState.READY
        assert [s for s, _ in transitions].count(StartupState.LOADING) == 1

    @pytest.mark.asyncio
    async def test_onboarding_complete_ignored_when_not_in_onboarding_state(self, controller):
        """非 NEED_ONBOARDING 状态（如 READY/LOADING）下调用直接忽略."""
        ctrl, _ = controller
        ctrl._state = StartupState.READY

        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            await ctrl.onboarding_complete()

        mock_init.assert_not_awaited()
        assert ctrl.state == StartupState.READY


class TestStartupEmbeddedPgScenario:
    """UX 改进 spec §启动侧方案 A：embedded_pg_scenario 传递与跨状态保留."""

    def test_default_scenario_is_none(self, controller):
        ctrl, _ = controller
        assert ctrl.context.embedded_pg_scenario is None

    def test_scenario_injected_to_initial_context(self):
        from app.bootstrap import EmbeddedPgStartupScenario

        ctrl = StartupController(
            cache_manager=AsyncMock(),
            on_state_change=lambda s, ctx: None,
            embedded_pg_scenario=EmbeddedPgStartupScenario.FIRST_RUN,
        )
        assert ctrl.context.embedded_pg_scenario == EmbeddedPgStartupScenario.FIRST_RUN

    def test_scenario_preserved_across_transition(self):
        """_transition 不重置 embedded_pg_scenario（未显式传入时保留旧值）."""
        from app.bootstrap import EmbeddedPgStartupScenario

        ctrl = StartupController(
            cache_manager=AsyncMock(),
            on_state_change=lambda s, ctx: None,
            embedded_pg_scenario=EmbeddedPgStartupScenario.NORMAL,
        )
        ctrl._transition(StartupState.NEED_UPGRADE, error="db_upgrade_needed", detail="rev mismatch")
        assert ctrl.context.embedded_pg_scenario == EmbeddedPgStartupScenario.NORMAL
        assert ctrl.context.error == "db_upgrade_needed"

    def test_scenario_explicit_override_in_transition(self):
        """_transition 显式传入 embedded_pg_scenario 时覆盖旧值（用于测试或重置）."""
        from app.bootstrap import EmbeddedPgStartupScenario

        ctrl = StartupController(
            cache_manager=AsyncMock(),
            on_state_change=lambda s, ctx: None,
            embedded_pg_scenario=EmbeddedPgStartupScenario.NORMAL,
        )
        ctrl._transition(
            StartupState.INIT_FAILED,
            error="db_init_failed",
            embedded_pg_scenario=EmbeddedPgStartupScenario.FIRST_RUN,
        )
        assert ctrl.context.embedded_pg_scenario == EmbeddedPgStartupScenario.FIRST_RUN

    @pytest.mark.asyncio
    async def test_scenario_preserved_through_init_services_flow(self):
        """端到端：scenario 经 __init__ 注入后，_init_services 多次 _transition 仍保留."""
        from app.bootstrap import EmbeddedPgStartupScenario

        ctrl = StartupController(
            cache_manager=AsyncMock(),
            on_state_change=lambda s, ctx: None,
            embedded_pg_scenario=EmbeddedPgStartupScenario.FIRST_RUN,
        )
        with patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init:
            mock_init.return_value = {"success": True, "error": None, "detail": None}
            await ctrl._init_services()

        assert ctrl.state == StartupState.READY
        assert ctrl.context.embedded_pg_scenario == EmbeddedPgStartupScenario.FIRST_RUN


class TestLitellmPreheat:
    """P0-6：READY 后 litellm 后台预热的判定与失败降级。"""

    def test_should_preheat_skips_local_mode(self, monkeypatch):
        from utils.config_handler import ConfigHandler

        monkeypatch.setattr(ConfigHandler, "is_ai_local_only_mode", staticmethod(lambda: True))
        assert _should_preheat_litellm() is False

    def test_should_preheat_true_with_enabled_cloud_connection(self, monkeypatch):
        from utils.config_handler import ConfigHandler

        monkeypatch.setattr(ConfigHandler, "is_ai_local_only_mode", staticmethod(lambda: False))
        monkeypatch.setattr(
            ConfigHandler,
            "read_model_management_fresh",
            staticmethod(lambda: {"connections": [{"enabled": True, "adapter_kind": "litellm_chat"}]}),
        )
        assert _should_preheat_litellm() is True

    def test_should_preheat_false_for_disabled_or_gguf_connections(self, monkeypatch):
        from utils.config_handler import ConfigHandler

        monkeypatch.setattr(ConfigHandler, "is_ai_local_only_mode", staticmethod(lambda: False))
        monkeypatch.setattr(
            ConfigHandler,
            "read_model_management_fresh",
            staticmethod(
                lambda: {
                    "connections": [
                        {"enabled": False, "adapter_kind": "litellm_chat"},
                        {"enabled": True, "adapter_kind": "gguf_chat"},
                    ]
                }
            ),
        )
        assert _should_preheat_litellm() is False

    def test_should_preheat_degrades_on_config_error(self, monkeypatch):
        from utils.config_handler import ConfigHandler

        def _boom():
            raise RuntimeError("config unavailable")

        monkeypatch.setattr(ConfigHandler, "is_ai_local_only_mode", staticmethod(lambda: False))
        monkeypatch.setattr(ConfigHandler, "read_model_management_fresh", staticmethod(_boom))
        assert _should_preheat_litellm() is False

    @pytest.mark.asyncio
    async def test_preheat_loads_when_required(self, controller):
        ctrl, _ = controller
        with (
            patch("app.startup_controller._should_preheat_litellm", return_value=True),
            patch(
                "services.ai_service._ensure_litellm_loaded_async",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_load,
        ):
            await ctrl._preheat_litellm()
        mock_load.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_preheat_skips_load_when_not_required(self, controller, _mock_thread_pool):
        ctrl, _ = controller
        # 让线程池 mock 真正执行判定函数（否则 mock 恒返回 True 无法覆盖「不预热」分支）。
        _mock_thread_pool.return_value.run_async = AsyncMock(side_effect=lambda task_type, fn: fn())
        with (
            patch("app.startup_controller._should_preheat_litellm", return_value=False),
            patch(
                "services.ai_service._ensure_litellm_loaded_async",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_load,
        ):
            await ctrl._preheat_litellm()
        mock_load.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_preheat_propagates_cancellation(self, controller):
        ctrl, _ = controller
        with patch("utils.thread_pool.ThreadPoolManager") as mock_tpm:
            mock_tpm.return_value.run_async = AsyncMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await ctrl._preheat_litellm()
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert ctrl.state == StartupState.LOADING

    @pytest.mark.asyncio
    async def test_preheat_failure_is_non_fatal(self, controller):
        ctrl, _ = controller
        with (
            patch("app.startup_controller._should_preheat_litellm", return_value=True),
            patch(
                "services.ai_service._ensure_litellm_loaded_async",
                new_callable=AsyncMock,
                side_effect=RuntimeError("boom"),
            ),
        ):
            await ctrl._preheat_litellm()
        assert ctrl.state == StartupState.LOADING


class TestPreheatTaskRegistrationVisibility:
    """F-06：READY 状态回调必须能看到新建的 preheat_task，应用层才能登记停机管控。"""

    @pytest.mark.asyncio
    async def test_preheat_task_exists_when_ready_callback_fires(self, state_recorder):
        transitions, recorder = state_recorder
        holder: dict = {}
        observed: list = []

        def on_state(state, context):
            recorder(state, context)
            if state is StartupState.READY:
                observed.append(holder["ctrl"].preheat_task)

        ctrl = StartupController(
            cache_manager=AsyncMock(),
            on_state_change=on_state,
            on_show_toast=MagicMock(),
            on_exit=MagicMock(),
        )
        holder["ctrl"] = ctrl
        created: list[asyncio.Task] = []

        def _fake_start_preheat(*_args) -> None:
            task = asyncio.create_task(asyncio.sleep(10))
            created.append(task)
            ctrl._preheat_task = task

        try:
            with (
                patch("app.startup_controller.initialize_services", new_callable=AsyncMock) as mock_init,
                patch.object(StartupController, "_start_litellm_preheat", _fake_start_preheat),
            ):
                mock_init.return_value = {"success": True, "error": None, "detail": None}
                await ctrl._init_services()

            assert ctrl.state == StartupState.READY
            assert created
            # READY 回调触发时预热任务已创建，应用层状态回调才能登记它
            assert observed == [created[0]]
        finally:
            for task in created:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
