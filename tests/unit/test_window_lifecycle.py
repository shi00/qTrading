"""Tests for app/window_lifecycle.

覆盖从 main.py 抽取的窗口生命周期相关函数与 WindowDialogManager 类：
- build_locale_configuration: locale 字符串解析与异常回退
- setup_window_geometry: 窗口几何属性设置与 center 错误处理
- WindowDialogManager: dialog 显示/隐藏、close confirm 流程
- perform_window_shutdown: coordinator cleanup + window destroy
- perform_upgrade_exit: upgrade 失败后的清理与强制退出
- handle_disconnect: disconnect 事件处理与失败/超时强制退出
"""

# pyright: reportAttributeAccessIssue=false, reportArgumentType=false
# 本文件使用 _DummyPage / _DummyWindow / _FakeCoordinator 替身类对 Flet 与
# Coordinator 进行结构性 mock，pyright 无法验证替身与 ft.Page/Window 及
# ShutdownCoordinator 的兼容性。统一在此文件局部禁用相关告警以避免大量
# typing.cast 噪音，替身类的行为由测试用例本身验证。

import asyncio
import time
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import flet as ft
import pytest

from app import window_lifecycle
from app.window_lifecycle import (
    WindowDialogManager,
    build_locale_configuration,
    handle_disconnect,
    perform_upgrade_exit,
    perform_window_shutdown,
    setup_window_geometry,
)
from utils.shutdown import ShutdownCoordinator

pytestmark = pytest.mark.unit


def _make_page() -> ft.Page:
    """Construct _DummyPage and cast to ft.Page for type-checking.

    _DummyPage is a structural stand-in; pyright cannot verify compatibility
    with ft.Page. Centralize the cast here to avoid per-call type: ignore.
    """
    return cast(ft.Page, _DummyPage())


async def _wait_until(predicate: Any, timeout: float = 2.0) -> None:
    """轮询 predicate 直至为真；超时即断言失败（避免测试无限等待）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition not met within timeout")
        await asyncio.sleep(0.005)


class _DummyWindow:
    """Flet Page.window 替身，记录属性变更与 destroy/center 调用。"""

    def __init__(self) -> None:
        self.prevent_close = True
        self.min_width = 0
        self.min_height = 0
        self.width: int | None = None
        self.height: int | None = None
        self.maximized = False
        self.destroy_calls = 0
        self.center_calls = 0
        self.center_exc: Exception | None = None
        self.destroy_exc: Exception | None = None

    async def destroy(self) -> None:
        self.destroy_calls += 1
        if self.destroy_exc is not None:
            raise self.destroy_exc

    async def center(self) -> None:
        self.center_calls += 1
        if self.center_exc is not None:
            raise self.center_exc


class _DummyPage:
    """Flet Page 替身，维护 dialog 栈与 run_task 调用记录。"""

    def __init__(self) -> None:
        self.window = _DummyWindow()
        self.dialog_stack: list[Any] = []
        self.run_task_handlers: list[Any] = []

    @property
    def active_dialog(self) -> Any:
        return self.dialog_stack[-1] if self.dialog_stack else None

    def show_dialog(self, dialog: Any) -> None:
        self.dialog_stack.append(dialog)

    def pop_dialog(self) -> Any:
        if not self.dialog_stack:
            return None
        return self.dialog_stack.pop()

    def run_task(self, handler: Any, *args: Any, **kwargs: Any) -> Any:
        self.run_task_handlers.append(handler)
        return None


class _FakeCoordinator:
    """ShutdownCoordinator 替身，记录调用与可控返回值。"""

    def __init__(
        self,
        *,
        cleanup_ok: bool = True,
        cleanup_done: bool = False,
        cleanup_exc: BaseException | None = None,
    ) -> None:
        self.cleanup_done = cleanup_done
        self._cleanup_ok = cleanup_ok
        self._cleanup_exc = cleanup_exc
        self.start_watchdog_calls = 0
        self.start_watchdog_args: list[float | None] = []
        self.cancel_watchdog_calls = 0
        self.do_cleanup_calls = 0
        self.do_cleanup_kwargs: dict[str, Any] = {}
        self.force_exit_codes: list[int] = []
        self.step_results: list[Any] = []

    def start_watchdog(self, timeout_s: float | None = None) -> None:
        self.start_watchdog_calls += 1
        self.start_watchdog_args.append(timeout_s)

    def cancel_watchdog(self) -> None:
        self.cancel_watchdog_calls += 1

    async def do_cleanup(self, **kwargs: Any) -> bool:
        self.do_cleanup_calls += 1
        self.do_cleanup_kwargs = dict(kwargs)
        if self._cleanup_exc is not None:
            raise self._cleanup_exc
        return self._cleanup_ok

    def force_exit(self, code: int) -> None:
        self.force_exit_codes.append(code)


class _HangingDestroyWindow(_DummyWindow):
    """destroy() 永不返回的 window 替身（模拟 Flet session 已断开时的挂起）。"""

    def __init__(self) -> None:
        super().__init__()
        self.destroy_cancelled = False

    async def destroy(self) -> None:
        self.destroy_calls += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.destroy_cancelled = True
            raise


class _OrderRecordingCoordinator(_FakeCoordinator):
    """把 force_exit 追加到共享顺序列表，用于断言「先 flush 日志、后强退」。"""

    def __init__(self, order: list[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._order = order

    def force_exit(self, code: int) -> None:
        self._order.append("force_exit")
        super().force_exit(code)


# ============================================================================
# build_locale_configuration
# ============================================================================


class TestBuildLocaleConfiguration:
    def test_normal_zh_CN(self) -> None:
        config = build_locale_configuration("zh_CN")
        assert config.current_locale is not None
        assert config.current_locale.language_code == "zh"
        assert config.current_locale.country_code == "CN"
        assert len(config.supported_locales) == 2

    def test_normal_en_US(self) -> None:
        config = build_locale_configuration("en_US")
        assert config.current_locale is not None
        assert config.current_locale.language_code == "en"
        assert config.current_locale.country_code == "US"

    def test_supported_locales_contains_zh_and_en(self) -> None:
        config = build_locale_configuration("zh_CN")
        langs = {(loc.language_code, loc.country_code) for loc in config.supported_locales}
        assert ("zh", "CN") in langs
        assert ("en", "US") in langs

    def test_invalid_locale_falls_back_to_zh_CN(self) -> None:
        """无下划线的字符串 split 后只能解包 1 个值，触发 ValueError."""
        config = build_locale_configuration("invalid")
        assert config.current_locale is not None
        assert config.current_locale.language_code == "zh"
        assert config.current_locale.country_code == "CN"

    def test_empty_string_falls_back_to_zh_CN(self) -> None:
        config = build_locale_configuration("")
        assert config.current_locale is not None
        assert config.current_locale.language_code == "zh"
        assert config.current_locale.country_code == "CN"

    def test_single_word_falls_back_to_zh_CN(self) -> None:
        """无下划线的字符串 split 后只能解包 1 个值，触发 ValueError."""
        config = build_locale_configuration("xyz")
        assert config.current_locale is not None
        assert config.current_locale.language_code == "zh"
        assert config.current_locale.country_code == "CN"

    def test_three_part_string_falls_back_to_zh_CN(self) -> None:
        """三段字符串 split 后 3 个值无法解包到 2 个变量，触发 ValueError."""
        config = build_locale_configuration("a_b_c")
        assert config.current_locale is not None
        assert config.current_locale.language_code == "zh"
        assert config.current_locale.country_code == "CN"


# ============================================================================
# setup_window_geometry
# ============================================================================


class TestSetupWindowGeometry:
    @pytest.mark.asyncio
    async def test_desktop_maximizes_with_min_dimensions(self) -> None:
        """桌面模式：设置 min 下限 (MAJOR-07: 1024×640) 并将窗口最大化以实现自适应。"""
        page = _make_page()
        await setup_window_geometry(page, is_web_mode=False)
        assert page.window.min_width == 1024
        assert page.window.min_height == 640
        assert page.window.maximized is True
        assert page.window.center_calls == 0

    @pytest.mark.asyncio
    async def test_desktop_does_not_force_pixel_dimensions(self) -> None:
        """桌面模式：不再强制写入固定 width/height，由最大化接管尺寸。"""
        page = _make_page()
        page.window.width = 1920
        page.window.height = 1080
        await setup_window_geometry(page, is_web_mode=False)
        assert page.window.width == 1920
        assert page.window.height == 1080
        assert page.window.maximized is True

    @pytest.mark.asyncio
    async def test_web_mode_skips_geometry_setup(self) -> None:
        page = _make_page()
        await setup_window_geometry(page, is_web_mode=True)
        assert page.window.min_width == 0
        assert page.window.min_height == 0
        assert page.window.maximized is False
        assert page.window.center_calls == 0


# ============================================================================
# WindowDialogManager
# ============================================================================


class TestWindowDialogManagerShowHideDialog:
    def test_show_dialog_sets_active_dialog_and_calls_page_show_dialog(self) -> None:
        page = _make_page()
        manager = WindowDialogManager(page)
        dialog = ft.AlertDialog(title=ft.Text("test"))
        manager._show_dialog(dialog)
        assert page.active_dialog is dialog
        assert manager.active_dialog is dialog

    def test_hide_dialog_calls_pop_dialog_and_clears_active(self) -> None:
        page = _make_page()
        manager = WindowDialogManager(page)
        dialog = ft.AlertDialog(title=ft.Text("test"))
        manager._show_dialog(dialog)
        manager._hide_dialog(dialog)
        assert manager.active_dialog is None
        assert page.dialog_stack == []

    def test_hide_dialog_does_not_clear_active_when_dialog_mismatches(self) -> None:
        """弹出 dialog A 后再弹出 B，隐藏 A 时不应清空 active_dialog=B."""
        page = _make_page()
        manager = WindowDialogManager(page)
        dialog_a = ft.AlertDialog(title=ft.Text("A"))
        dialog_b = ft.AlertDialog(title=ft.Text("B"))
        manager._show_dialog(dialog_a)
        manager._show_dialog(dialog_b)
        manager._hide_dialog(dialog_a)  # active is dialog_b, mismatch
        assert manager.active_dialog is dialog_b


class TestWindowDialogManagerCloseConfirm:
    def test_show_close_confirm_dialog_sets_visible_and_active(self) -> None:
        page = _make_page()
        manager = WindowDialogManager(page)
        dialog = ft.AlertDialog(title=ft.Text("close"))
        manager._show_close_confirm_dialog(dialog)
        assert manager.close_confirm_visible is True
        assert manager.current_close_confirm_dialog is dialog
        assert manager.active_dialog is dialog
        assert page.active_dialog is dialog

    def test_show_close_confirm_dialog_skips_when_already_visible(self) -> None:
        page = _make_page()
        manager = WindowDialogManager(page)
        dialog1 = ft.AlertDialog(title=ft.Text("first"))
        dialog2 = ft.AlertDialog(title=ft.Text("second"))
        manager._show_close_confirm_dialog(dialog1)
        manager._show_close_confirm_dialog(dialog2)
        # 第二次被跳过，仍是第一个 dialog
        assert manager.current_close_confirm_dialog is dialog1
        assert page.dialog_stack == [dialog1]

    def test_show_close_confirm_dialog_skips_when_shutdown_requested(self) -> None:
        page = _make_page()
        manager = WindowDialogManager(page)
        manager.shutdown_requested = True
        dialog = ft.AlertDialog(title=ft.Text("close"))
        manager._show_close_confirm_dialog(dialog)
        assert manager.close_confirm_visible is False
        assert manager.current_close_confirm_dialog is None
        assert page.dialog_stack == []

    def test_hide_close_confirm_dialog_clears_state(self) -> None:
        page = _make_page()
        manager = WindowDialogManager(page)
        dialog = ft.AlertDialog(title=ft.Text("close"))
        manager._show_close_confirm_dialog(dialog)
        manager._hide_close_confirm_dialog()
        assert manager.close_confirm_visible is False
        assert manager.current_close_confirm_dialog is None
        assert manager.active_dialog is None
        assert page.dialog_stack == []

    def test_hide_close_confirm_dialog_no_op_when_no_dialog(self) -> None:
        page = _make_page()
        manager = WindowDialogManager(page)
        manager._hide_close_confirm_dialog()  # 不应抛异常
        assert manager.close_confirm_visible is False
        assert page.dialog_stack == []

    def test_on_close_cancel_hides_dialog(self) -> None:
        page = _make_page()
        manager = WindowDialogManager(page)
        dialog = ft.AlertDialog(title=ft.Text("close"))
        manager._show_close_confirm_dialog(dialog)
        event = ft.Event(name="click", data="", control=page)
        with patch("app.window_lifecycle.UILogger.log_action") as mock_log:
            manager._on_close_cancel(event)
            mock_log.assert_called_once_with("MainWindow", action="close_cancel")
        assert manager.close_confirm_visible is False
        assert page.dialog_stack == []

    def test_on_close_confirm_triggers_shutdown_request(self) -> None:
        page = _make_page()
        shutdown_calls: list[None] = []
        manager = WindowDialogManager(page, on_shutdown_request=lambda: shutdown_calls.append(None))
        dialog = ft.AlertDialog(title=ft.Text("close"))
        manager._show_close_confirm_dialog(dialog)
        event = ft.Event(name="click", data="", control=page)
        with patch("app.window_lifecycle.UILogger.log_action") as mock_log:
            manager._on_close_confirm(event)
            mock_log.assert_called_once_with("MainWindow", action="close_confirm")
        assert manager.shutdown_requested is True
        assert manager.close_confirm_visible is False
        assert len(shutdown_calls) == 1

    def test_on_close_confirm_skips_when_shutdown_already_requested(self) -> None:
        """重复 confirm 不会重复触发 shutdown."""
        page = _make_page()
        shutdown_calls: list[None] = []
        manager = WindowDialogManager(page, on_shutdown_request=lambda: shutdown_calls.append(None))
        manager.shutdown_requested = True
        event = ft.Event(name="click", data="", control=page)
        manager._on_close_confirm(event)
        assert len(shutdown_calls) == 0

    def test_on_close_confirm_without_shutdown_callback_does_not_raise(self) -> None:
        """未注入 on_shutdown_request 时不抛异常（仅设置标志位）."""
        page = _make_page()
        manager = WindowDialogManager(page)
        dialog = ft.AlertDialog(title=ft.Text("close"))
        manager._show_close_confirm_dialog(dialog)
        event = ft.Event(name="click", data="", control=page)
        with patch("app.window_lifecycle.UILogger.log_action"):
            manager._on_close_confirm(event)
        assert manager.shutdown_requested is True


class TestWindowDialogManagerPageDialogMatches:
    def test_matches_when_active_dialog_is_close_confirm(self) -> None:
        page = _make_page()
        manager = WindowDialogManager(page)
        dialog = ft.AlertDialog(title=ft.Text("close"))
        manager._show_close_confirm_dialog(dialog)
        assert manager._page_dialog_matches_close_confirm() is True

    def test_returns_true_when_both_none(self) -> None:
        """初始状态 active_dialog=None, current_close_confirm_dialog=None 时返回 True.

        与 main.py 原逻辑 `active_dialog is current_close_confirm_dialog` 一致：
        两者均为 None 时 `None is None` 为 True（仅用于 debug log，不影响功能）。
        """
        page = _make_page()
        manager = WindowDialogManager(page)
        assert manager._page_dialog_matches_close_confirm() is True

    def test_no_match_when_active_dialog_is_other(self) -> None:
        """显示 close confirm 后被其他 dialog 覆盖 active_dialog."""
        page = _make_page()
        manager = WindowDialogManager(page)
        close_dialog = ft.AlertDialog(title=ft.Text("close"))
        other_dialog = ft.AlertDialog(title=ft.Text("other"))
        manager._show_close_confirm_dialog(close_dialog)
        manager._show_dialog(other_dialog)  # active_dialog 变为 other_dialog
        assert manager._page_dialog_matches_close_confirm() is False


# ============================================================================
# perform_window_shutdown
# ============================================================================


class TestPerformWindowShutdown:
    @pytest.mark.asyncio
    async def test_success_path_cancels_watchdog_and_returns_true(self) -> None:
        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_ok=True)
        result = await perform_window_shutdown(
            coordinator,
            page,
            is_web_mode_fn=lambda: False,
        )
        assert result is True
        assert coordinator.start_watchdog_calls == 1
        # Phase 2 Step 8 调整：watchdog 70s + do_cleanup 60s 容纳 55s 步骤之和 + 5s margin
        assert coordinator.start_watchdog_args == [70.0]
        assert coordinator.do_cleanup_calls == 1
        assert coordinator.do_cleanup_kwargs == {"timeout_s": 60.0, "step_timeout_s": 35.0}
        assert coordinator.cancel_watchdog_calls == 1
        assert coordinator.force_exit_codes == []
        assert page.window.destroy_calls == 1
        assert page.window.prevent_close is False
        # cleanup 成功后进度对话框已关闭
        assert page.dialog_stack == []

    @pytest.mark.asyncio
    async def test_web_mode_does_not_destroy_window(self) -> None:
        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_ok=True)
        await perform_window_shutdown(
            coordinator,
            page,
            is_web_mode_fn=lambda: True,
        )
        assert page.window.destroy_calls == 0
        # prevent_close 未被修改
        assert page.window.prevent_close is True
        # cleanup 成功后进度对话框已关闭（web_mode 不影响对话框关闭逻辑）
        assert page.dialog_stack == []

    @pytest.mark.asyncio
    async def test_cleanup_failure_force_exits_and_returns_false(self) -> None:
        """D01-04：失败路径不得 await sleep，改为同步 flush 日志后立即强退。"""
        page = _make_page()
        order: list[str] = []
        coordinator = _OrderRecordingCoordinator(order, cleanup_ok=False)
        with (
            patch("app.window_lifecycle.flush_log_handlers", side_effect=lambda: order.append("flush")),
            patch("app.window_lifecycle.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            result = await perform_window_shutdown(
                coordinator,
                page,
                is_web_mode_fn=lambda: False,
            )
        assert result is False
        assert coordinator.cancel_watchdog_calls == 0
        assert coordinator.force_exit_codes == [1]
        assert order == ["flush", "force_exit"]
        mock_sleep.assert_not_called()
        # cleanup 失败：进度对话框不关闭（进程即将被 force_exit 强制退出）
        assert len(page.dialog_stack) == 1

    @pytest.mark.asyncio
    async def test_cleanup_cancelled_force_exits_and_reraises(self) -> None:
        """do_cleanup 抛 CancelledError：force_exit(1) + re-raise（R2 合规，P1-1 修复）."""
        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_exc=asyncio.CancelledError())
        with patch("app.window_lifecycle.flush_log_handlers") as mock_flush:
            with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 红线契约仅验证 CancelledError 类型传播即可，无有意义 message 可 match；块外 force_exit_codes/dialog_stack 已强断言
                await perform_window_shutdown(
                    coordinator,
                    page,
                    is_web_mode_fn=lambda: False,
                )
        mock_flush.assert_called_once_with()
        assert coordinator.force_exit_codes == [1]
        # 对话框不关闭（进程即将被 force_exit 强制退出）
        assert len(page.dialog_stack) == 1

    @pytest.mark.asyncio
    async def test_cleanup_exception_force_exits_and_returns_false(self) -> None:
        """do_cleanup 抛其他 Exception：flush 日志后立即 force_exit(1) + return False（P1-1 修复）.

        注：真实 ShutdownCoordinator.do_cleanup 内部 except Exception 返回 False，
        不会向调用方传播普通 Exception（仅 CancelledError 会 re-raise）。
        本测试验证 perform_window_shutdown 的防御性 except 分支，生产中不可能触发。
        """
        page = _make_page()
        order: list[str] = []
        coordinator = _OrderRecordingCoordinator(order, cleanup_exc=RuntimeError("cleanup boom"))
        with (
            patch("app.window_lifecycle.flush_log_handlers", side_effect=lambda: order.append("flush")),
            patch("app.window_lifecycle.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            result = await perform_window_shutdown(
                coordinator,
                page,
                is_web_mode_fn=lambda: False,
            )
        assert result is False
        assert order == ["flush", "force_exit"]
        assert coordinator.force_exit_codes == [1]
        mock_sleep.assert_not_called()
        # 对话框不关闭（进程即将被 force_exit 强制退出）
        assert len(page.dialog_stack) == 1

    @pytest.mark.asyncio
    async def test_window_destroy_failure_logged_via_log_exception_with_severity(self) -> None:
        page = _make_page()
        page.window.destroy_exc = RuntimeError("destroy boom")
        coordinator = _FakeCoordinator(cleanup_ok=True)
        with patch("app.window_lifecycle.log_exception_with_severity") as mock_log:
            await perform_window_shutdown(
                coordinator,
                page,
                is_web_mode_fn=lambda: False,
            )
            mock_log.assert_called_once_with(
                page.window.destroy_exc,
                context="general",
                operation_label="Main window destroy failed",
            )
        # 即使 destroy 失败，cleanup_ok=True 仍 cancel_watchdog 并返回 True
        assert coordinator.cancel_watchdog_calls == 1
        # cleanup 成功后进度对话框已关闭
        assert page.dialog_stack == []

    @pytest.mark.asyncio
    async def test_success_destroy_timeout_forces_exit_and_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """X-10：cleanup 成功后 destroy 挂起须由统一超时预算收口并转为受控强退。

        cleanup 成功时看门狗已被撤销（D01-04），成功分支的 ``destroy()`` 若挂起即无任何兜底，
        进程僵尸驻留并占用内嵌 PG 锁。此处断言：限时预算内放弃等待、同步 flush 日志、
        ``force_exit(1)``，且不得静默返回 True。
        """
        monkeypatch.setattr(window_lifecycle, "_WINDOW_DESTROY_TIMEOUT_S", 0.05)
        page = _make_page()
        window = _HangingDestroyWindow()
        page.window = window
        order: list[str] = []
        coordinator = _OrderRecordingCoordinator(order, cleanup_ok=True)
        with patch("app.window_lifecycle.flush_log_handlers", side_effect=lambda: order.append("flush")):
            started = time.monotonic()
            result = await asyncio.wait_for(
                perform_window_shutdown(coordinator, page, is_web_mode_fn=lambda: False),
                timeout=2.0,
            )
            elapsed = time.monotonic() - started
        assert elapsed < 1.0  # 未无界等待挂起的 destroy
        assert window.destroy_cancelled is True  # 超时由取消挂起的 destroy 达成
        assert result is False
        # 看门狗已在 destroy 前撤销，超时后只能由同步强退收口
        assert coordinator.cancel_watchdog_calls == 1
        assert order == ["flush", "force_exit"]
        assert coordinator.force_exit_codes == [1]
        # 进度对话框在 destroy 前已关闭，不因超时残留
        assert page.dialog_stack == []

    @pytest.mark.asyncio
    async def test_cancelled_during_success_destroy_forces_exit_and_reraises(self) -> None:
        """X-10：成功分支 destroy 期间被取消同样须强退，并保持 CancelledError 上抛（R2）。"""
        page = _make_page()
        window = _HangingDestroyWindow()
        page.window = window
        coordinator = _FakeCoordinator(cleanup_ok=True)
        with patch("app.window_lifecycle.flush_log_handlers") as mock_flush:
            task = asyncio.create_task(perform_window_shutdown(coordinator, page, is_web_mode_fn=lambda: False))
            try:
                await _wait_until(lambda: window.destroy_calls > 0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 红线契约仅验证 CancelledError 类型传播即可；块外 flush/force_exit 已强断言
                    await task
            finally:
                if not task.done():
                    task.cancel()
        mock_flush.assert_called_once_with()
        assert coordinator.force_exit_codes == [1]

    @pytest.mark.asyncio
    async def test_shutdown_progress_dialog_displayed_with_i18n_title_and_content(self) -> None:
        """入口立即显示进度对话框，title/content 使用 i18n key 渲染，无 actions 不可取消.

        使用 cleanup_ok=False 让对话框保留在 dialog_stack 中以便验证内容
        （cleanup 成功路径会 pop 对话框，无法在事后断言内容）。
        """
        from core.i18n import I18n

        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_ok=False)
        with patch("app.window_lifecycle.asyncio.sleep", new_callable=AsyncMock):
            await perform_window_shutdown(
                coordinator,
                page,
                is_web_mode_fn=lambda: False,
            )
        assert len(page.dialog_stack) == 1
        dialog = page.dialog_stack[0]
        assert isinstance(dialog, ft.AlertDialog)
        assert dialog.modal is True
        # 无 actions（不可手动取消）
        assert not dialog.actions
        # title/content 使用 i18n key 渲染（conftest _reset_i18n_state 默认 zh_CN）
        assert dialog.title is not None
        assert dialog.content is not None
        assert dialog.title.value == I18n.get("shutdown_in_progress_title")
        assert dialog.content.value == I18n.get("shutdown_in_progress_content")

    @pytest.mark.asyncio
    async def test_close_gate_not_ready_blocks_cleanup_and_keeps_resources(self) -> None:
        """关闭门未就绪：不 cleanup/destroy/强退，保留依赖并提示（R2-I35）。"""
        from core.i18n import I18n

        page = _make_page()
        coordinator = _FakeCoordinator()
        calls: list[str] = []

        async def _gate() -> bool:
            calls.append("gate")
            return False

        result = await perform_window_shutdown(
            coordinator,
            page,
            is_web_mode_fn=lambda: False,
            before_cleanup=_gate,
        )

        assert result is False
        assert calls == ["gate"]
        assert coordinator.start_watchdog_calls == 0
        assert coordinator.do_cleanup_calls == 0
        assert coordinator.force_exit_codes == []
        assert page.window.destroy_calls == 0
        assert len(page.dialog_stack) == 1
        dialog = page.dialog_stack[0]
        assert isinstance(dialog, ft.AlertDialog)
        assert dialog.title is not None
        assert dialog.content is not None
        assert dialog.title.value == I18n.get("shutdown_blocked_title")
        assert dialog.content.value == I18n.get("shutdown_blocked_content")

    @pytest.mark.asyncio
    async def test_close_gate_ready_then_cleanup_runs(self) -> None:
        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_ok=True)
        calls: list[str] = []

        async def _gate() -> bool:
            calls.append("gate")
            return True

        assert await perform_window_shutdown(
            coordinator,
            page,
            is_web_mode_fn=lambda: False,
            before_cleanup=_gate,
        )
        assert calls == ["gate"]
        assert coordinator.do_cleanup_calls == 1
        assert coordinator.cancel_watchdog_calls == 1

    @pytest.mark.asyncio
    async def test_close_gate_cancellation_propagates_without_cleanup(self) -> None:
        page = _make_page()
        coordinator = _FakeCoordinator()

        async def _gate() -> bool:
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await perform_window_shutdown(
                coordinator,
                page,
                is_web_mode_fn=lambda: False,
                before_cleanup=_gate,
            )
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert coordinator.do_cleanup_calls == 0
        assert coordinator.force_exit_codes == []


class TestPerformWindowShutdownStep8FailureIntegration:
    """D02-F03: Step 8（停内置 PG）关键失败经真实 ShutdownCoordinator 传播到窗口关闭流程。

    验证受控超时/异常下：do_cleanup 返回 False → perform_window_shutdown 返回 False、
    force_exit(1)、且不标记优雅停机（watchdog 未取消，registry 退出兜底保留）。
    """

    @staticmethod
    def _stub_all_steps_ok_except_step8(coord: Any) -> None:
        async def ok_step():
            return None

        for method in (
            "_step0_cancel_tasks",
            "_step1_stop_services",
            "_step2_flush_db_writes",
            "_step3_stop_processor_workers",
            "_step3b_dispose_async_engine",
            "_step4_clear_toast",
            "_step5_unload_ai_model",
            "_step5b_stop_sentiment_scorer",
            "_step6_shutdown_thread_pools",
            "_step7_close_database_managers",
        ):
            setattr(coord, method, ok_step)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stop_exc", [TimeoutError("pg stop timeout"), RuntimeError("pg stop boom")])
    async def test_step8_failure_returns_false_and_force_exits(self, stop_exc: Exception) -> None:
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService
        from utils.shutdown import ShutdownCoordinator

        page = _make_page()
        exit_codes: list[int] = []
        coordinator = ShutdownCoordinator(
            service_stop_delay=0,
            force_exit_callback=exit_codes.append,
        )
        self._stub_all_steps_ok_except_step8(coordinator)

        mock_service = MagicMock()
        mock_service.stop_sync = MagicMock(side_effect=stop_exc)

        with (
            patch.object(EmbeddedPostgresService, "get_instance", classmethod(lambda cls: mock_service)),
            patch("utils.shutdown.mark_graceful_shutdown_completed", new_callable=MagicMock) as mock_mark,
            patch("app.window_lifecycle.flush_log_handlers") as mock_flush,
        ):
            result = await perform_window_shutdown(
                coordinator,
                page,
                is_web_mode_fn=lambda: False,
            )

        assert result is False
        assert coordinator.cleanup_success is False
        assert exit_codes == [1]
        # D01-04：失败路径先同步 flush 日志再强退（不再 await sleep 留出被取消窗口）
        mock_flush.assert_called_once_with()
        mock_mark.assert_not_called()
        # 失败路径对话框不关闭（进程即将被 force_exit 强制退出）
        assert len(page.dialog_stack) == 1
        # 测试收尾：确保 daemon watchdog 线程已停止，避免跨用例残留
        coordinator.cancel_watchdog()

    @pytest.mark.asyncio
    async def test_step8_normal_stop_returns_true(self) -> None:
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService
        from utils.shutdown import ShutdownCoordinator

        page = _make_page()
        exit_codes: list[int] = []
        coordinator = ShutdownCoordinator(
            service_stop_delay=0,
            force_exit_callback=exit_codes.append,
        )
        self._stub_all_steps_ok_except_step8(coordinator)

        mock_service = MagicMock()
        mock_service.stop_sync = MagicMock(return_value=None)

        with (
            patch.object(EmbeddedPostgresService, "get_instance", classmethod(lambda cls: mock_service)),
            patch("utils.shutdown.mark_graceful_shutdown_completed", new_callable=MagicMock) as mock_mark,
        ):
            result = await perform_window_shutdown(
                coordinator,
                page,
                is_web_mode_fn=lambda: False,
            )

        assert result is True
        assert coordinator.cleanup_success is True
        assert exit_codes == []
        mock_mark.assert_called_once_with()
        assert coordinator.watchdog_started is False
        assert page.window.destroy_calls == 1


# ============================================================================
# D01-10: CancelledError 处理期间的二次取消
# ============================================================================


class _SecondCancelFakeCoordinator(_FakeCoordinator):
    """do_cleanup 被取消后立即对当前 task 发起二次取消的替身（D01-10 回归用）."""

    def __init__(self) -> None:
        super().__init__(cleanup_ok=True)
        self.entered = asyncio.Event()

    async def do_cleanup(self, **kwargs: Any) -> bool:
        self.do_cleanup_calls += 1
        self.do_cleanup_kwargs = dict(kwargs)
        self.entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            current = asyncio.current_task()
            assert current is not None
            # 模拟外部在 CancelledError 处理期间再次取消：处理分支若含 await，
            # 二次取消会在该 await 处抛出并跳过 force_exit(1)，导致进程残留。
            current.cancel()
            raise
        return True


class TestSecondCancellationStillForceExits:
    """D01-10：CancelledError 处理分支不得含 await，二次取消仍须 force_exit(1) 并上抛."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("entry", ["window_shutdown", "upgrade_exit", "disconnect"])
    async def test_second_cancel_still_forces_exit_and_reraises(self, entry: str) -> None:
        page = _make_page()
        coordinator = _SecondCancelFakeCoordinator()
        if entry == "window_shutdown":
            coro = perform_window_shutdown(coordinator, page, is_web_mode_fn=lambda: False)
        elif entry == "upgrade_exit":
            coro = perform_upgrade_exit(coordinator, page, is_web_mode_fn=lambda: False)
        else:
            coro = handle_disconnect(coordinator)

        task = asyncio.create_task(coro)
        try:
            await coordinator.entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 红线契约仅验证 CancelledError 类型传播即可；块外 force_exit_codes 已强断言
                await task
        finally:
            if not task.done():
                task.cancel()

        assert coordinator.force_exit_codes == [1]


# ============================================================================
# perform_upgrade_exit
# ============================================================================


class TestPerformUpgradeExit:
    @pytest.mark.asyncio
    async def test_success_path_cleans_up_and_force_exits(self) -> None:
        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_ok=True)
        await perform_upgrade_exit(
            coordinator,
            page,
            is_web_mode_fn=lambda: False,
        )
        assert coordinator.do_cleanup_calls == 1
        assert coordinator.do_cleanup_kwargs == {"timeout_s": 5.0, "step_timeout_s": 10.0}
        assert page.window.destroy_calls == 1
        assert page.window.prevent_close is False
        assert coordinator.force_exit_codes == [1]

    @pytest.mark.asyncio
    async def test_web_mode_does_not_destroy_window(self) -> None:
        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_ok=True)
        await perform_upgrade_exit(
            coordinator,
            page,
            is_web_mode_fn=lambda: True,
        )
        assert page.window.destroy_calls == 0

    @pytest.mark.asyncio
    async def test_cleanup_failure_logs_error(self, caplog: pytest.LogCaptureFixture) -> None:
        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_ok=False)
        with patch("app.window_lifecycle.flush_log_handlers"):
            await perform_upgrade_exit(
                coordinator,
                page,
                is_web_mode_fn=lambda: True,
            )
        assert coordinator.force_exit_codes == [1]
        assert any("Cleanup incomplete after upgrade failure exit" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_window_destroy_failure_logged(self) -> None:
        page = _make_page()
        page.window.destroy_exc = RuntimeError("destroy fail")
        coordinator = _FakeCoordinator(cleanup_ok=True)
        with patch("app.window_lifecycle.log_exception_with_severity") as mock_log:
            await perform_upgrade_exit(
                coordinator,
                page,
                is_web_mode_fn=lambda: False,
            )
            mock_log.assert_called_once_with(
                page.window.destroy_exc,
                context="general",
                operation_label="Main window destroy failed during upgrade exit",
            )
        assert coordinator.force_exit_codes == [1]

    @pytest.mark.asyncio
    async def test_cleanup_cancelled_force_exits_and_reraises(self) -> None:
        """do_cleanup 抛 CancelledError：force_exit(1) + re-raise（R2 合规，app-002 修复）.

        与 perform_window_shutdown.test_cleanup_cancelled_force_exits_and_reraises 对齐：
        未处理 CancelledError 会导致 force_exit 被跳过，进程悬挂。
        """
        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_exc=asyncio.CancelledError())
        with patch("app.window_lifecycle.flush_log_handlers") as mock_flush:
            with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 红线契约仅验证 CancelledError 类型传播即可，无有意义 message 可 match；块外 force_exit_codes 已强断言
                await perform_upgrade_exit(
                    coordinator,
                    page,
                    is_web_mode_fn=lambda: False,
                )
        # D01-04：强退由 try/finally 保证（finally 内为同步 flush + 幂等 force_exit）
        mock_flush.assert_called_once_with()
        assert coordinator.force_exit_codes == [1]
        # window destroy 不应被调用（CancelledError 在 do_cleanup 后立即 raise）
        assert page.window.destroy_calls == 0

    @pytest.mark.asyncio
    async def test_unexpected_cleanup_exception_still_force_exits(self) -> None:
        """D01-04：do_cleanup 抛非 CancelledError 异常时也必须强退（原实现会跳过 force_exit 挂死）。"""
        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_exc=RuntimeError("cleanup boom"))
        with patch("app.window_lifecycle.flush_log_handlers") as mock_flush:
            with pytest.raises(RuntimeError):  # noqa: weak-assertion 验证异常透传而非内容；块外 flush/force_exit/destroy 次数已强断言
                await perform_upgrade_exit(
                    coordinator,
                    page,
                    is_web_mode_fn=lambda: False,
                )
        mock_flush.assert_called_once_with()
        assert coordinator.force_exit_codes == [1]
        assert page.window.destroy_calls == 0

    @pytest.mark.asyncio
    async def test_success_path_flushes_logs_before_force_exit(self) -> None:
        """D01-04：升级退出成功路径同样先同步 flush 日志，再强退。"""
        page = _make_page()
        order: list[str] = []
        coordinator = _OrderRecordingCoordinator(order, cleanup_ok=True)
        with patch("app.window_lifecycle.flush_log_handlers", side_effect=lambda: order.append("flush")):
            await perform_upgrade_exit(
                coordinator,
                page,
                is_web_mode_fn=lambda: False,
            )
        assert order == ["flush", "force_exit"]
        assert coordinator.force_exit_codes == [1]

    @pytest.mark.asyncio
    async def test_destroy_timeout_still_force_exits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """D01-04：window.destroy() 挂起时由 wait_for 限时放弃，仍须强退（不留僵尸进程）。"""
        monkeypatch.setattr(window_lifecycle, "_WINDOW_DESTROY_TIMEOUT_S", 0.05)
        page = _make_page()
        window = _HangingDestroyWindow()
        page.window = window
        coordinator = _FakeCoordinator(cleanup_ok=True)
        with patch("app.window_lifecycle.flush_log_handlers") as mock_flush:
            started = time.monotonic()
            await perform_upgrade_exit(
                coordinator,
                page,
                is_web_mode_fn=lambda: False,
            )
            elapsed = time.monotonic() - started
        assert elapsed < 1.0  # 未无界等待挂起的 destroy
        assert window.destroy_cancelled is True
        mock_flush.assert_called_once_with()
        assert coordinator.force_exit_codes == [1]

    @pytest.mark.asyncio
    async def test_cancelled_during_destroy_still_force_exits_and_reraises(self) -> None:
        """D01-04：destroy 阶段被取消同样经 finally 强退，并保持 CancelledError 上抛（R2）。"""
        page = _make_page()
        window = _HangingDestroyWindow()
        page.window = window
        coordinator = _FakeCoordinator(cleanup_ok=True)
        with patch("app.window_lifecycle.flush_log_handlers"):
            task = asyncio.create_task(perform_upgrade_exit(coordinator, page, is_web_mode_fn=lambda: False))
            try:
                await _wait_until(lambda: window.destroy_calls > 0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 红线契约仅验证 CancelledError 类型传播即可；块外 force_exit_codes 已强断言
                    await task
            finally:
                if not task.done():
                    task.cancel()
        assert coordinator.force_exit_codes == [1]

    @pytest.mark.asyncio
    async def test_close_gate_not_ready_blocks_upgrade_exit(self) -> None:
        """升级退出同样先消费关闭门；未就绪不得 cleanup/destroy/强退（R2-I35）。"""
        page = _make_page()
        coordinator = _FakeCoordinator(cleanup_ok=True)

        async def _gate() -> bool:
            return False

        await perform_upgrade_exit(
            coordinator,
            page,
            is_web_mode_fn=lambda: False,
            before_cleanup=_gate,
        )
        assert coordinator.do_cleanup_calls == 0
        assert coordinator.force_exit_codes == []
        assert page.window.destroy_calls == 0


# ============================================================================
# handle_disconnect
# ============================================================================


_CLEANUP_STEP_METHODS = (
    "_step0_cancel_tasks",
    "_step1_stop_services",
    "_step2_flush_db_writes",
    "_step3_stop_processor_workers",
    "_step3b_dispose_async_engine",
    "_step4_clear_toast",
    "_step5_unload_ai_model",
    "_step5b_stop_sentiment_scorer",
    "_step6_shutdown_thread_pools",
    "_step7_close_database_managers",
    "_step8_stop_embedded_postgres",
)


def _install_cleanup_step_stubs(
    coordinator: Any,
    *,
    executed: list[str],
    failing: str | None = None,
) -> None:
    """把真实 ShutdownCoordinator 的清理步骤替换为记录器（D02-001 回归用）.

    保留 ``_run_cleanup_steps`` / ``_execute_cleanup`` 的真实编排与错误隔离，
    仅替换步骤实现，避免触发真实单例与外部资源。
    """
    for method_name in _CLEANUP_STEP_METHODS:

        async def _step(_name: str = method_name) -> None:
            executed.append(_name)
            if _name == failing:
                raise RuntimeError(f"{_name} boom")

        setattr(coordinator, method_name, _step)


class TestHandleDisconnect:
    """D02-001: disconnect 清理失败/超时必须真正 force_exit(1).

    ``cleanup_done`` 只表示「清理尝试已结束」，不得据此短路退出；
    是否退出只由 ``cleanup_ok``（即 ``cleanup_success``）决定。
    """

    @pytest.mark.asyncio
    async def test_cleanup_done_with_failed_cleanup_still_force_exits(self) -> None:
        """cleanup_done=True 且 cleanup_ok=False：仍须 force_exit(1)（旧短路契约已废止）."""
        coordinator = _FakeCoordinator(cleanup_ok=False, cleanup_done=True)
        with patch("app.window_lifecycle.flush_log_handlers"):
            await handle_disconnect(coordinator)
        assert coordinator.start_watchdog_calls == 1
        # Phase 2 Step 8 调整：watchdog 70s + do_cleanup 60s
        assert coordinator.start_watchdog_args == [70]
        assert coordinator.do_cleanup_calls == 1
        assert coordinator.do_cleanup_kwargs == {"timeout_s": 60.0, "step_timeout_s": 35.0}
        assert coordinator.cancel_watchdog_calls == 0
        assert coordinator.force_exit_codes == [1]

    @pytest.mark.asyncio
    async def test_cleanup_ok_cancels_watchdog(self) -> None:
        """cleanup_ok=True：cancel_watchdog 并返回，不 force_exit."""
        coordinator = _FakeCoordinator(cleanup_ok=True, cleanup_done=False)
        await handle_disconnect(coordinator)
        assert coordinator.cancel_watchdog_calls == 1
        assert coordinator.force_exit_codes == []

    @pytest.mark.asyncio
    async def test_cleanup_ok_with_cleanup_done_cancels_watchdog(self) -> None:
        """其他入口已完成清理（cleanup_done=True）且成功：不重复 force_exit."""
        coordinator = _FakeCoordinator(cleanup_ok=True, cleanup_done=True)
        await handle_disconnect(coordinator)
        assert coordinator.cancel_watchdog_calls == 1
        assert coordinator.force_exit_codes == []

    @pytest.mark.asyncio
    async def test_cleanup_failure_force_exits(self) -> None:
        """cleanup_ok=False：flush 日志后立即 force_exit(1)，不 await sleep."""
        order: list[str] = []
        coordinator = _OrderRecordingCoordinator(order, cleanup_ok=False, cleanup_done=False)
        with (
            patch("app.window_lifecycle.flush_log_handlers", side_effect=lambda: order.append("flush")),
            patch("app.window_lifecycle.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            await handle_disconnect(coordinator)
        assert coordinator.cancel_watchdog_calls == 0
        assert order == ["flush", "force_exit"]
        assert coordinator.force_exit_codes == [1]
        mock_sleep.assert_not_called()

    @pytest.mark.asyncio
    async def test_start_watchdog_uses_70_second_timeout(self) -> None:
        """disconnect 路径下 watchdog 超时为 70s（Phase 2 Step 8 调整，容纳 55s 步骤和 + margin）."""
        coordinator = _FakeCoordinator(cleanup_ok=True, cleanup_done=True)
        await handle_disconnect(coordinator)
        # Phase 2 Step 8 调整：watchdog 70s
        assert coordinator.start_watchdog_args == [70]

    @pytest.mark.asyncio
    async def test_cleanup_cancelled_force_exits_and_reraises(self) -> None:
        """do_cleanup 抛 CancelledError：force_exit(1) + re-raise（R2 合规，app-003 修复）.

        与 perform_window_shutdown.test_cleanup_cancelled_force_exits_and_reraises 对齐：
        未处理 CancelledError 会导致 force_exit 被跳过，进程悬挂。
        """
        coordinator = _FakeCoordinator(cleanup_exc=asyncio.CancelledError())
        with patch("app.window_lifecycle.flush_log_handlers") as mock_flush:
            with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 红线契约仅验证 CancelledError 类型传播即可，无有意义 message 可 match；块外 force_exit_codes 已强断言
                await handle_disconnect(coordinator)
        mock_flush.assert_called_once_with()
        assert coordinator.force_exit_codes == [1]
        # cancel_watchdog 不应被调用（CancelledError 在 do_cleanup 后立即 raise）
        assert coordinator.cancel_watchdog_calls == 0

    @pytest.mark.asyncio
    async def test_close_gate_not_ready_blocks_disconnect_cleanup(self) -> None:
        """断连同样先消费关闭门；未就绪不得 cleanup/强退（R2-I35）。"""
        coordinator = _FakeCoordinator(cleanup_ok=True)

        async def _gate() -> bool:
            return False

        await handle_disconnect(coordinator, before_cleanup=_gate)
        assert coordinator.start_watchdog_calls == 0
        assert coordinator.do_cleanup_calls == 0
        assert coordinator.force_exit_codes == []


class TestHandleDisconnectRealCoordinator:
    """D02-001: 真实 ShutdownCoordinator 的 disconnect 退出语义回归."""

    @pytest.mark.asyncio
    async def test_critical_step_failure_forces_exit_once_and_continues_release(self) -> None:
        """critical 步骤抛异常：cleanup_done/success 语义不变，exit 恰一次，后续释放步骤仍执行."""
        exit_codes: list[int] = []
        executed: list[str] = []
        coordinator = ShutdownCoordinator(service_stop_delay=0, force_exit_callback=exit_codes.append)
        _install_cleanup_step_stubs(coordinator, executed=executed, failing="_step1_stop_services")

        with patch("app.window_lifecycle.flush_log_handlers"):
            await handle_disconnect(coordinator)

        assert coordinator.cleanup_done is True
        assert coordinator.cleanup_success is False
        assert exit_codes == [1]
        # 失败步骤之后的资源释放步骤仍执行（错误隔离不跳过）
        assert executed[-1] == "_step8_stop_embedded_postgres"
        assert "_step6_shutdown_thread_pools" in executed
        assert len(executed) == len(_CLEANUP_STEP_METHODS)
        # D01-04：失败路径不撤销 watchdog（保留强退兜底），此处测试收尾手动撤销
        assert coordinator.watchdog_started is True
        coordinator.cancel_watchdog()

    @pytest.mark.asyncio
    async def test_total_timeout_forces_exit(self) -> None:
        """do_cleanup 总超时（TimeoutError 分支）：cleanup_done=True 仍须 force_exit(1)."""
        exit_codes: list[int] = []
        coordinator = ShutdownCoordinator(service_stop_delay=0, force_exit_callback=exit_codes.append)

        def _raise_timeout(coro, *args, **kwargs):
            # 被替换的 wait_for 不会 await 传入的 _run_cleanup_steps coroutine，
            # 必须显式 close，否则 GC 期报 RuntimeWarning: coroutine ... was never awaited。
            coro.close()
            raise TimeoutError()

        with (
            patch("utils.shutdown.asyncio.wait_for", new=AsyncMock(side_effect=_raise_timeout)),
            patch("app.window_lifecycle.flush_log_handlers"),
        ):
            await handle_disconnect(coordinator)

        assert coordinator.cleanup_done is True
        assert coordinator.cleanup_success is False
        assert exit_codes == [1]
        # D01-04：总超时路径同样保留 watchdog 作为兜底，测试收尾手动撤销
        assert coordinator.watchdog_started is True
        coordinator.cancel_watchdog()

    @pytest.mark.asyncio
    async def test_success_path_cancels_watchdog_without_exit(self) -> None:
        """全部步骤成功：cleanup_done/success=True，撤销 watchdog 且不 force_exit."""
        exit_codes: list[int] = []
        executed: list[str] = []
        coordinator = ShutdownCoordinator(service_stop_delay=0, force_exit_callback=exit_codes.append)
        _install_cleanup_step_stubs(coordinator, executed=executed)

        await handle_disconnect(coordinator)

        assert coordinator.cleanup_done is True
        assert coordinator.cleanup_success is True
        assert exit_codes == []
        assert coordinator.watchdog_started is False
        assert len(executed) == len(_CLEANUP_STEP_METHODS)

    @pytest.mark.asyncio
    async def test_window_close_and_disconnect_overlap_forces_exit_once(self) -> None:
        """窗口关闭与 disconnect 并发重叠：共享一次清理，force_exit 只触发一次."""
        page = _make_page()
        exit_codes: list[int] = []
        executed: list[str] = []
        coordinator = ShutdownCoordinator(service_stop_delay=0, force_exit_callback=exit_codes.append)
        _install_cleanup_step_stubs(coordinator, executed=executed, failing="_step1_stop_services")

        with patch("app.window_lifecycle.flush_log_handlers"):
            results = await asyncio.gather(
                perform_window_shutdown(coordinator, page, is_web_mode_fn=lambda: False),
                handle_disconnect(coordinator),
            )

        assert results[0] is False
        assert coordinator.cleanup_success is False
        assert exit_codes == [1]
        assert len(executed) == len(_CLEANUP_STEP_METHODS)
        # D01-04：失败路径保留 watchdog 作为兜底，测试收尾手动撤销
        coordinator.cancel_watchdog()
