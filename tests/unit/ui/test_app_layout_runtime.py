"""ui/app_layout.py 组件运行时测试 (Task 4.1).

覆盖:
1. R2/R16 红线守卫: CancelledError raise / page.run_task 调度
2. _do_tab_switch: 防抖完成后切换 tab / CancelledError raise / new_tab == current_tab 早返回
3. _on_nav_change: page None / page.run_task / selected == current_tab 早返回
4. _toggle_nav: nav_collapsed 状态切换

测试范式参考 test_system_tab.py (FakePage + component_renderer + _invoke helper +
_await_run_task_handler + asyncio.run 异步 handler).
现有 test_app_layout_contract.py 覆盖契约守护 + 模块级纯函数, 本文件补充运行时测试, 不重复覆盖.

Phase 10.2: ViewportState/resize 重渲染链删除 — _setup_resize/_cleanup_resize/resize 防抖
测试块随被测代码一并移除。
"""

import asyncio
import inspect
from typing import Any, cast
from unittest.mock import MagicMock, patch

import flet as ft
import pytest

from tests.unit.ui.component_renderer import (
    FakePage,
    make_component,
    render_once,
    run_mount_effects,
    run_unmount_effects,
)

pytestmark = pytest.mark.unit


# ============================================================================
# 辅助函数
# ============================================================================


def _make_event(selected_index: int = 0) -> MagicMock:
    """构造 ft.ControlEvent mock, 支持 selected_index 属性."""
    e = MagicMock()
    e.control.selected_index = selected_index
    return e


def _invoke(handler: Any, *args: Any) -> None:
    """调用 Flet event handler (pyright safe).

    Flet 控件的 on_select/on_click 类型为 Optional[Callable], pyright 报 reportOptionalCall;
    且 stub 声明 0 参但运行时传入 ControlEvent, pyright 报 reportCallIssue。
    此 helper 用 Any 参数绕过两者。
    """
    handler(*args)


def _await_run_task_handler(page: Any) -> tuple[Any, tuple, dict]:
    """提取 page.run_task 最近一次调用的 handler 与参数。"""
    assert page.run_task.called, "page.run_task 未被调用"
    call = page.run_task.call_args
    handler = call.args[0]
    args = call.args[1:]
    kwargs = call.kwargs
    return handler, args, kwargs


def _host_component(app_result: Any) -> Any:
    """AppLayout 返回 Container(content=AgentDrawersHost 子组件)，取出壳层宿主。"""
    from flet.components.component import Component

    host = app_result.content
    assert isinstance(host, Component), "AppLayout 应挂载 AgentDrawersHost 壳层宿主"
    return host


def _rerender(env: dict) -> Any:
    """重新渲染组件并更新 env['result'].

    声明式范式下, on_change 触发 set_state 后需手动 render_once 让闭包捕获新 state,
    否则 event handler 中的 state 变量仍是旧值。

    P1-01: 壳层状态已下沉到 ``AgentDrawersHost`` 子组件；重渲染时须在新旧宿主实例间
    迁移 hook state（等价 Flet 真实 diff 的 ``_migrate_state``），否则子组件 state 丢失。
    """
    app_result = render_once(env["component"])
    host = _host_component(app_result)
    old_host = env.get("host_component")
    if old_host is not None and old_host is not host:
        host._migrate_state(old_host)
    env["host_component"] = host
    result = render_once(host)
    env["result"] = result
    return result


def _render_nested(env: dict, key: str, component: Any) -> Any:
    """渲染壳层内的子组件（NavRailShell / StatusBarShell），并跨重渲染迁移 state。"""
    old = env.get(key)
    if old is component:
        return render_once(component)
    if old is not None:
        component._migrate_state(old)
    env[key] = component
    if old is None:
        run_mount_effects(component, page=env["page"])
    return render_once(component)


def _make_fake_page() -> FakePage:
    """创建带 run_task + pubsub 的 fake page.

    P1-3 批次 2: 补 pubsub 属性 (AppLayout 订阅 TOPIC_NAVIGATE)。
    """
    page = FakePage()
    page.run_task = MagicMock(return_value=MagicMock())  # type: ignore[method-assign]
    page.schedule_update = MagicMock()  # type: ignore[method-assign]
    page.pubsub = MagicMock()  # type: ignore[method-assign]
    page.pubsub.subscribe_topic = MagicMock()  # type: ignore[method-assign]
    page.pubsub.unsubscribe_topic = MagicMock()  # type: ignore[method-assign]
    return page


# ============================================================================
# Fixture: 挂载 AppLayout
# ============================================================================


@pytest.fixture
def app_layout_env(mock_i18n_state, mock_app_colors_state, monkeypatch):
    """挂载 AppLayout, 返回 dict 含 component/page/result/mocks.

    Mock 外部依赖:
    - 6 个子视图 (HomeView/ScreenerView/BacktestView/DataExplorerView/TaskCenterView/SettingsView)
      替换为 MagicMock 避免触发各自 VM 渲染
    - I18n / AppColors 通过 fixture 注入 observable_state
    - UILogger 横切关注点
    """
    from ui import app_layout as mod

    # --- Mock 7 个子视图 (避免触发各自 VM 渲染) ---
    for view_name in [
        "HomeView",
        "ScreenerView",
        "BacktestView",
        "DataExplorerView",
        "TaskCenterView",
        "SettingsView",
        "WatchlistView",
    ]:
        monkeypatch.setattr(mod, view_name, MagicMock(return_value=MagicMock(name=view_name)))

    # --- Mock I18n.get (返回 key 而非真实 i18n 文案, 避免 locale 初始化依赖) ---
    mock_i18n = MagicMock()
    mock_i18n.get.side_effect = lambda key, *a, **kw: key
    monkeypatch.setattr(mod, "I18n", mock_i18n)

    # --- Mock UILogger ---
    monkeypatch.setattr(mod, "UILogger", MagicMock())

    # --- 挂载组件 (run_mount_effects 触发 use_effect 挂载, 如 TOPIC_NAVIGATE 订阅) ---
    component = make_component(mod.AppLayout)
    page = _make_fake_page()
    run_mount_effects(component, page=page)
    host = _host_component(render_once(component))
    run_mount_effects(host, page=page)
    result = render_once(host)
    column = result.content
    assert isinstance(column, ft.Column)
    body_region = cast(Any, column.controls[0])
    row = body_region.content
    assert isinstance(row, ft.Row)
    nav_shell = cast(Any, row.controls[0])
    run_mount_effects(nav_shell, page=page)
    render_once(nav_shell)
    status_shell = cast(Any, column.controls[-1])
    run_mount_effects(status_shell, page=page)
    render_once(status_shell)

    return {
        "mod": mod,
        "component": component,
        "host_component": host,
        "nav_shell": nav_shell,
        "status_shell": status_shell,
        "page": page,
        "result": result,
        "mock_i18n": mock_i18n,
    }


def _get_nav_rail(env: dict) -> ft.NavigationRail:
    """从渲染树提取 NavigationRail (root.content.controls[0].content.controls[0]).

    MINOR-10 起, 根布局为 Container > Column[
      Container(Row([nav_rail, VerticalDivider, body])), 状态栏
    ] (状态栏由 Stack overlay 改为 Column 真实布局行, 见 app_layout.py 注释)。
    """
    result = env["result"]
    assert isinstance(result, ft.Container)
    column = result.content
    assert isinstance(column, ft.Column)
    body_region = column.controls[0]  # Container(content=Row)
    assert isinstance(body_region, ft.Container)
    row = body_region.content
    assert isinstance(row, ft.Row)
    # P1-01: 导航栏为 NavRailShell 子组件，渲染后得到 NavigationRail
    nav_rail = _render_nested(env, "nav_shell", row.controls[0])
    assert isinstance(nav_rail, ft.NavigationRail)
    return nav_rail


def _get_status_bar(env: dict) -> ft.Container:
    """从渲染树提取底部状态栏 (root.content.controls[-1], Column 末行)。"""
    result = env["result"]
    assert isinstance(result, ft.Container)
    column = result.content
    assert isinstance(column, ft.Column)
    # P1-01: 状态栏为 StatusBarShell 子组件，渲染后得到 Container
    status_bar = _render_nested(env, "status_shell", column.controls[-1])
    assert isinstance(status_bar, ft.Container)
    return status_bar


def _get_collapse_btn(env: dict) -> ft.IconButton:
    """从渲染树提取 collapse_btn (nav_rail.leading.content.controls[0])."""
    nav_rail = _get_nav_rail(env)
    brand_header = nav_rail.leading
    assert isinstance(brand_header, ft.Container)
    column = brand_header.content
    assert isinstance(column, ft.Column)
    collapse_btn = column.controls[0]
    assert isinstance(collapse_btn, ft.IconButton)
    return collapse_btn


# ============================================================================
# R2/R16 红线守护 (源码 grep 式)
# ============================================================================


class TestAppLayoutR2R16Compliance:
    """R2/R16 红线: CancelledError raise / page.run_task 调度."""

    def test_r2_cancelled_error_raise_guards(self) -> None:
        """R2: _do_tab_switch 必须有 CancelledError raise 守卫."""
        from pathlib import Path

        import ui.app_layout as mod

        source = Path(mod.__file__).read_text(encoding="utf-8")
        cancelled_count = source.count("except asyncio.CancelledError")
        raise_count = source.count("raise  # R2")
        assert cancelled_count >= 1, f"应有 ≥1 处 CancelledError 守卫, 实际 {cancelled_count}"
        assert raise_count >= 1, f"应有 ≥1 处 raise # R2, 实际 {raise_count}"

    def test_r16_on_nav_change_uses_run_task(self) -> None:
        """R16: _on_nav_change 必须用 page.run_task 调度 _do_tab_switch."""
        from pathlib import Path

        import ui.app_layout as mod

        source = Path(mod.__file__).read_text(encoding="utf-8")
        assert "page.run_task(_do_tab_switch" in source, "_on_nav_change 必须用 page.run_task 调度"


# ============================================================================
# _on_nav_change 测试: page None / page.run_task / 早返回
# ============================================================================


class TestOnNavChange:
    """_on_nav_change 行为测试."""

    def test_selected_equals_current_tab_early_return(self, app_layout_env) -> None:
        """selected == int(current_tab) 时早返回, 不调 page.run_task."""
        env = app_layout_env
        nav_rail = _get_nav_rail(env)
        page = env["page"]
        page.run_task.reset_mock()

        # current_tab 默认为 NavTabs.MARKET (0)
        _invoke(nav_rail.on_change, _make_event(selected_index=0))
        assert not page.run_task.called, "selected == current_tab 应早返回"

    def test_page_none_early_return(self, app_layout_env) -> None:
        """page=None 时早返回, 不抛异常."""
        env = app_layout_env
        nav_rail = _get_nav_rail(env)
        page = env["page"]
        page.run_task.reset_mock()

        with patch("ui.app_layout._get_page", return_value=None):
            _invoke(nav_rail.on_change, _make_event(selected_index=1))
        assert not page.run_task.called, "page=None 应早返回"

    def test_page_available_invokes_run_task(self, app_layout_env) -> None:
        """page 可用且 selected != current_tab → page.run_task(_do_tab_switch, selected)."""
        env = app_layout_env
        nav_rail = _get_nav_rail(env)
        page = env["page"]
        page.run_task.reset_mock()

        _invoke(nav_rail.on_change, _make_event(selected_index=1))
        handler, args, _ = _await_run_task_handler(page)
        assert inspect.iscoroutinefunction(handler), "handler 必须为协程函数"
        assert args == (1,), f"应传 selected=1, 实际 args={args}"


# ============================================================================
# _do_tab_switch 测试: 防抖完成 / CancelledError R2 守卫 / new_tab == current_tab
# ============================================================================


class TestDoTabSwitch:
    """_do_tab_switch 异步 handler 测试."""

    def _trigger(self, env, selected: int = 1) -> tuple:
        nav_rail = _get_nav_rail(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(nav_rail.on_change, _make_event(selected_index=selected))
        return _await_run_task_handler(page)

    def test_success_path_switches_tab(self, app_layout_env) -> None:
        """防抖完成后真正切换 tab: set_current_tab(new_tab) + UILogger.log_action."""
        env = app_layout_env
        handler, args, _ = self._trigger(env, selected=2)
        asyncio.run(handler(*args))

        # 重新渲染让 state 变化反映到控件树
        _rerender(env)
        nav_rail = _get_nav_rail(env)
        assert nav_rail.selected_index == 2, "set_current_tab(2) 后 selected_index 应为 2"
        env["mod"].UILogger.log_action.assert_called_with("AppLayout", "Navigate", "tab=screener")

    def test_cancelled_error_propagates(self, app_layout_env) -> None:
        """R2: CancelledError 必须传播, 不被吞没."""
        env = app_layout_env
        handler, args, _ = self._trigger(env, selected=1)
        with patch("ui.app_layout.asyncio.sleep", side_effect=asyncio.CancelledError()):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(handler(*args))

    def test_same_tab_does_not_switch(self, app_layout_env) -> None:
        """new_tab == current_tab 时不切换: set_current_tab 不被调用 (防抖完成后早返回)."""
        env = app_layout_env
        # current_tab 默认为 0 (MARKET); 模拟防抖期间用户取消, new_tab 仍是 0
        # 通过直接 await handler(0) 验证 (绕过 _on_nav_change 的 selected==current 早返回)
        nav_rail = _get_nav_rail(env)
        page = env["page"]
        page.run_task.reset_mock()
        # 用一个非 0 的 selected 触发 _on_nav_change (绕过外层早返回)
        _invoke(nav_rail.on_change, _make_event(selected_index=1))
        handler, _, _ = _await_run_task_handler(page)

        # patch current_tab 为 1, 然后 await handler(1) 验证 new_tab == current_tab 不切换
        # 但 current_tab 是闭包变量, 难以 patch。改用直接调用 handler(current_tab) 验证
        # handler 内部 if new_tab != current_tab 检查; current_tab 默认 0, 调 handler(0) 不切换
        env["mod"].UILogger.log_action.reset_mock()
        asyncio.run(handler(0))  # new_tab == current_tab (0) → 不切换
        assert not env["mod"].UILogger.log_action.called, "new_tab == current_tab 不应调用 log_action"

    def test_switch_back_to_initial_tab_via_stale_closure(self, app_layout_env) -> None:
        """APP-F1 回归 (_do_tab_switch 侧): 旧渲染闭包在 ref 更新后仍能切回初始 tab.

        缺陷机理: _do_tab_switch 由长期闭包 (_apply_navigate / 订阅渲染轮) 持有时,
        同页判断读闭包捕获的初始 current_tab=MARKET 快照 → 先切走后, 用同一旧闭包
        调 handler(MARKET) 会因 new_tab != stale current_tab 为 False 不 set,
        无法返回行情。修复后判断读 current_tab_ref 最新值。

        修复前行为: 第二次 asyncio.run(handler(0)) 读闭包 current_tab=0 → 0!=0
        False → 不切换, selected_index 停在 SCREENER → 断言失败。
        """
        env = app_layout_env
        nav_rail = _get_nav_rail(env)
        page = env["page"]

        # 1) 用初始渲染轮的 _do_tab_switch 闭包切到 SCREENER (2)
        page.run_task.reset_mock()
        _invoke(nav_rail.on_change, _make_event(selected_index=2))
        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))
        _rerender(env)
        assert _get_nav_rail(env).selected_index == int(env["mod"].NavTabs.SCREENER)

        # 2) 用同一旧闭包切回初始 MARKET (0): 须读 ref 最新值 (2) 而非闭包快照 (0)
        env["mod"].UILogger.log_action.reset_mock()
        asyncio.run(handler(0))
        _rerender(env)
        assert _get_nav_rail(env).selected_index == int(env["mod"].NavTabs.MARKET), (
            "旧闭包经 ref 重判后应能切回初始 tab (stale 快照判断会吞掉本次切换)"
        )
        env["mod"].UILogger.log_action.assert_called_with("AppLayout", "Navigate", "tab=market")

    def test_stale_closure_rereads_ref_no_repeat_switch_log(self, app_layout_env) -> None:
        """APP-F1: 旧闭包对已生效 tab 的重复调用不重复切换/日志 (ref 同页判断).

        第一次 handler(1) 切到 WATCHLIST 后 (ref 已同步为 1), 再用同一初始渲染轮
        旧闭包调 handler(1): 修复前读闭包 current_tab=0 → 1!=0 → 重复 set + 重复
        Navigate 日志; 修复后读 ref=1 → same-tab 早返回, 无日志。
        """
        env = app_layout_env
        nav_rail = _get_nav_rail(env)
        page = env["page"]

        # 用初始渲染轮闭包切到 WATCHLIST (1)
        page.run_task.reset_mock()
        _invoke(nav_rail.on_change, _make_event(selected_index=1))
        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        # 同一旧闭包再次 handler(1): ref 已是 1 → 不重复切换/日志
        env["mod"].UILogger.log_action.reset_mock()
        asyncio.run(handler(1))
        assert not env["mod"].UILogger.log_action.called, "ref 判 same-tab 不应重复 log_action"


# ============================================================================
# _toggle_nav 测试: nav_collapsed 状态切换
# ============================================================================


class TestToggleNav:
    """_toggle_nav nav_collapsed 状态切换测试."""

    def test_toggle_nav_flips_collapsed_state(self, app_layout_env) -> None:
        """点击 collapse_btn → nav_collapsed 翻转, nav_rail.extended 跟随变化."""
        env = app_layout_env
        collapse_btn = _get_collapse_btn(env)
        nav_rail_before = _get_nav_rail(env)
        assert nav_rail_before.extended is True, "初始 nav_collapsed=False → extended=True"

        _invoke(collapse_btn.on_click, _make_event())

        _rerender(env)
        nav_rail_after = _get_nav_rail(env)
        assert nav_rail_after.extended is False, "toggle 后 nav_collapsed=True → extended=False"

        # 再次 toggle 应回到 extended
        collapse_btn = _get_collapse_btn(env)
        _invoke(collapse_btn.on_click, _make_event())
        _rerender(env)
        nav_rail_final = _get_nav_rail(env)
        assert nav_rail_final.extended is True, "再次 toggle → extended=True"


# ============================================================================
# E2E 模式: _build_pages_stack 只构造激活视图, 非激活视图用空 Container
# ============================================================================


class TestBuildPagesStackE2E:
    """``_build_pages_stack`` E2E 模式惰性构造测试 (覆盖 app_layout.py L91-98).

    E2E 模式 (``E2E_TESTING=true``) 下, 非激活视图不应调用 view_factory(),
    避免 VM 构造链 (DataSourceViewModel → AIService → litellm import 18s+) 阻塞 MainThread.

    直接渲染 ``_build_pages_stack`` Component (不通过 AppLayout 间接渲染),
    因为 ``render_once`` 不递归渲染子 Component。
    """

    def test_e2e_mode_skips_non_active_view_construction(
        self, mock_i18n_state, mock_app_colors_state, monkeypatch
    ) -> None:
        """E2E 模式下非激活视图的 factory 不被调用 (只构造 current_tab=MARKET 对应的 HomeView)."""
        from ui import app_layout as mod

        # Mock 7 个子视图, 用 MagicMock 跟踪调用
        view_mocks: dict[str, MagicMock] = {}
        for view_name in [
            "HomeView",
            "ScreenerView",
            "BacktestView",
            "DataExplorerView",
            "TaskCenterView",
            "SettingsView",
            "WatchlistView",
        ]:
            mock = MagicMock(return_value=MagicMock(name=view_name))
            view_mocks[view_name] = mock
            monkeypatch.setattr(mod, view_name, mock)

        # 启用 E2E 模式, current_tab=MARKET (0) → 只构造 HomeView
        monkeypatch.setenv("E2E_TESTING", "true")
        try:
            component = make_component(mod._build_pages_stack, 0)
            render_once(component)
        finally:
            monkeypatch.delenv("E2E_TESTING", raising=False)

        # E2E 模式 + current_tab=MARKET (0): 只有 HomeView 被构造 (active=True)
        view_mocks["HomeView"].assert_called_once_with(active=True)
        # 其他 6 个视图不应被调用
        for view_name in [
            "ScreenerView",
            "BacktestView",
            "DataExplorerView",
            "TaskCenterView",
            "SettingsView",
            "WatchlistView",
        ]:
            view_mocks[view_name].assert_not_called(), f"E2E 模式下 {view_name} 不应被构造"

    def test_normal_mode_constructs_all_views(self, mock_i18n_state, mock_app_colors_state, monkeypatch) -> None:
        """正常模式下所有 7 个视图都被构造 (非 E2E 模式)."""
        from ui import app_layout as mod

        # Mock 7 个子视图
        view_mocks: dict[str, MagicMock] = {}
        for view_name in [
            "HomeView",
            "ScreenerView",
            "BacktestView",
            "DataExplorerView",
            "TaskCenterView",
            "SettingsView",
            "WatchlistView",
        ]:
            mock = MagicMock(return_value=MagicMock(name=view_name))
            view_mocks[view_name] = mock
            monkeypatch.setattr(mod, view_name, mock)

        # 不启用 E2E 模式, current_tab=MARKET (0)
        monkeypatch.delenv("E2E_TESTING", raising=False)
        component = make_component(mod._build_pages_stack, 0)
        render_once(component)

        # 正常模式下所有 7 个视图都被构造
        for view_name in [
            "HomeView",
            "ScreenerView",
            "BacktestView",
            "DataExplorerView",
            "TaskCenterView",
            "SettingsView",
            "WatchlistView",
        ]:
            view_mocks[view_name].assert_called_once(), f"正常模式下 {view_name} 应被构造"

    def test_e2e_full_mount_mode_constructs_all_views(
        self, mock_i18n_state, mock_app_colors_state, monkeypatch
    ) -> None:
        """F07: E2E 全量挂载模式 (E2E_TESTING=true + E2E_FULL_MOUNT=true) 下所有 7 个视图均被全量构造。"""
        from ui import app_layout as mod

        view_mocks: dict[str, MagicMock] = {}
        for view_name in [
            "HomeView",
            "ScreenerView",
            "BacktestView",
            "DataExplorerView",
            "TaskCenterView",
            "SettingsView",
            "WatchlistView",
        ]:
            mock = MagicMock(return_value=MagicMock(name=view_name))
            view_mocks[view_name] = mock
            monkeypatch.setattr(mod, view_name, mock)

        monkeypatch.setenv("E2E_TESTING", "true")
        monkeypatch.setenv("E2E_FULL_MOUNT", "true")
        try:
            component = make_component(mod._build_pages_stack, 0)
            render_once(component)
        finally:
            monkeypatch.delenv("E2E_TESTING", raising=False)
            monkeypatch.delenv("E2E_FULL_MOUNT", raising=False)

        # 全量挂载模式下所有 7 个视图都被构造 (parity with production)
        view_mocks["HomeView"].assert_called_once_with(active=True)
        view_mocks["ScreenerView"].assert_called_once_with(active=False, stock_filter_request=None)
        view_mocks["BacktestView"].assert_called_once_with(active=False, prefill_request=None)
        view_mocks["DataExplorerView"].assert_called_once_with(active=False)
        view_mocks["TaskCenterView"].assert_called_once_with(active=False)
        view_mocks["SettingsView"].assert_called_once_with(
            active=False,
            target_subtab=None,
            mcp_lifecycle=None,
            agent_service=None,
            user_scope="local-desktop",
            roles_catalog=None,
        )
        view_mocks["WatchlistView"].assert_called_once_with(active=False, stock_detail_request=None)

    def test_e2e_full_mount_alone_without_e2e_testing_constructs_all_views(
        self, mock_i18n_state, mock_app_colors_state, monkeypatch
    ) -> None:
        """单独设置 E2E_FULL_MOUNT 而非 E2E_TESTING 时（生产路径），所有 7 个视图正常构造。"""
        from ui import app_layout as mod

        view_mocks: dict[str, MagicMock] = {}
        for view_name in [
            "HomeView",
            "ScreenerView",
            "BacktestView",
            "DataExplorerView",
            "TaskCenterView",
            "SettingsView",
            "WatchlistView",
        ]:
            mock = MagicMock(return_value=MagicMock(name=view_name))
            view_mocks[view_name] = mock
            monkeypatch.setattr(mod, view_name, mock)

        monkeypatch.delenv("E2E_TESTING", raising=False)
        monkeypatch.setenv("E2E_FULL_MOUNT", "true")
        try:
            component = make_component(mod._build_pages_stack, 0)
            render_once(component)
        finally:
            monkeypatch.delenv("E2E_FULL_MOUNT", raising=False)

        view_mocks["HomeView"].assert_called_once_with(active=True)
        view_mocks["ScreenerView"].assert_called_once_with(active=False, stock_filter_request=None)
        view_mocks["BacktestView"].assert_called_once_with(active=False, prefill_request=None)
        view_mocks["DataExplorerView"].assert_called_once_with(active=False)
        view_mocks["TaskCenterView"].assert_called_once_with(active=False)
        view_mocks["SettingsView"].assert_called_once_with(
            active=False,
            target_subtab=None,
            mcp_lifecycle=None,
            agent_service=None,
            user_scope="local-desktop",
            roles_catalog=None,
        )
        view_mocks["WatchlistView"].assert_called_once_with(active=False, stock_detail_request=None)


# ============================================================================
# _on_navigate 测试: TOPIC_NAVIGATE PubSub 事件处理
# ============================================================================


def _get_navigate_handler(env: dict) -> Any:
    """从 pubsub.subscribe_topic 调用中提取 _on_navigate handler."""
    page = env["page"]
    subscribe_calls = page.pubsub.subscribe_topic.call_args_list
    assert len(subscribe_calls) >= 1, "subscribe_topic 未被调用"
    for call in subscribe_calls:
        args, _ = call
        if args and args[0] == env["mod"].TOPIC_NAVIGATE:
            return args[1]
    raise AssertionError(f"未找到 {env['mod'].TOPIC_NAVIGATE} 订阅的 handler")


class TestOnNavigate:
    """_on_navigate PubSub 事件处理测试 (P1-1 覆盖率补缺).

    F07-FULLMOUNT-1 修复后行为契约: _on_navigate 由 PubSubHub 经 ThreadPoolExecutor
    分发 (池线程执行), 只做纯解析 + page.run_task(_apply_navigate, target, subtab);
    hook setter 与切页在 _apply_navigate (事件循环 task) 中执行。
    """

    def test_unknown_topic_early_return(self, app_layout_env) -> None:
        """topic != TOPIC_NAVIGATE 时早返回, 不调 page.run_task."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()

        handler("unknown_topic", "screener")
        assert not page.run_task.called, "未知 topic 应早返回"

    def test_valid_target_invokes_run_task_with_subtab_arg(self, app_layout_env) -> None:
        """合法 tab 名 → page.run_task(_apply_navigate, target, None)."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()

        # current_tab 默认 MARKET (0), 导航到 SCREENER (2, MINOR-10 顺序)
        handler(env["mod"].TOPIC_NAVIGATE, "screener")
        run_task_calls = page.run_task.call_args_list
        assert len(run_task_calls) >= 1, "合法导航应调用 run_task"
        call = run_task_calls[0]
        handler_fn = call.args[0]
        args = call.args[1:]
        assert inspect.iscoroutinefunction(handler_fn), "handler 必须为协程函数 (_apply_navigate)"
        assert args == (2, None), f"应传 target_tab=2 (SCREENER) + subtab=None, 实际 args={args}"

    def test_unknown_target_keyerror_logged(self, app_layout_env) -> None:
        """非法 tab 名 → KeyError 捕获 + logger.warning, 不调 run_task."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()

        with patch.object(env["mod"].logger, "warning") as mock_warn:
            handler(env["mod"].TOPIC_NAVIGATE, "nonexistent_tab")
            mock_warn.assert_called_once_with("[AppLayout] Unknown navigation target: %s", "nonexistent_tab")
        assert page.run_task.call_count == 0, "非法 tab 名不应调用 run_task"

    def test_same_tab_does_not_switch_tab(self, app_layout_env) -> None:
        """target_tab == current_tab 时 _apply_navigate 早返回, 不切换.

        F07-FULLMOUNT-1 修复后 same-tab 判断移入 _apply_navigate (stale current_tab
        快照, 语义与修复前同步侧判断一致) → handler("market") 仍会 run_task,
        但协程执行后不切换 (selected_index 保持不变)。
        """
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()

        # current_tab 默认 MARKET (0), 导航到 market → 相同 tab
        handler(env["mod"].TOPIC_NAVIGATE, "market")
        handler_fn, args, _ = _await_run_task_handler(page)
        asyncio.run(handler_fn(*args))

        _rerender(env)
        nav_rail = _get_nav_rail(env)
        assert nav_rail.selected_index == int(env["mod"].NavTabs.MARKET), "相同 tab 不应切换"

    def test_navigate_back_to_initial_tab_after_switching_away(self, app_layout_env) -> None:
        """APP-F1 核心回归: 先切走再导航回初始 tab 须生效, 不被 stale 快照吞掉.

        缺陷机理: _on_navigate 是 use_effect(dependencies=[]) 订阅闭包, 调度的
        _apply_navigate 与其内部 _do_tab_switch 均捕获挂载时 current_tab=MARKET
        快照 → 经导航切到 SCREENER 后发送合法 "market", _apply_navigate 仍与
        初始 MARKET 比较误判 same-tab 直接 return, 界面不返回行情。

        修复前行为: 最终 selected_index 停在 SCREENER → 断言失败。
        """
        env = app_layout_env
        nav_rail = _get_nav_rail(env)
        page = env["page"]

        # 1) 经导航切到 SCREENER (2)
        page.run_task.reset_mock()
        _invoke(nav_rail.on_change, _make_event(selected_index=2))
        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))
        _rerender(env)
        assert _get_nav_rail(env).selected_index == int(env["mod"].NavTabs.SCREENER)

        # 2) 经 TOPIC_NAVIGATE 发送合法 "market" 消息 (目标=初始 tab)
        nav_handler = _get_navigate_handler(env)
        page.run_task.reset_mock()
        nav_handler(env["mod"].TOPIC_NAVIGATE, "market")
        apply_fn, apply_args, _ = _await_run_task_handler(page)
        assert apply_args == (int(env["mod"].NavTabs.MARKET), None)
        asyncio.run(apply_fn(*apply_args))

        # 3) 须返回行情页 (修复前 stale 快照误判 same-tab 吞掉导航)
        _rerender(env)
        assert _get_nav_rail(env).selected_index == int(env["mod"].NavTabs.MARKET), (
            "先切走再导航回初始 tab 不应被 stale current_tab 快照吞掉"
        )

    def test_same_tab_navigate_after_return_no_repeat_log(self, app_layout_env) -> None:
        """APP-F1: 返回初始 tab 后再发同页导航消息, 不重复切换且无重复日志.

        same-tab 早返回改读 ref 后须保持原语义: 判断命中 → 不进 _do_tab_switch,
        无 Navigate 日志、无多余 set。
        """
        env = app_layout_env
        nav_rail = _get_nav_rail(env)
        page = env["page"]

        # 1) 切到 SCREENER 再经导航返回 MARKET (见核心回归用例)
        page.run_task.reset_mock()
        _invoke(nav_rail.on_change, _make_event(selected_index=2))
        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))
        _rerender(env)
        nav_handler = _get_navigate_handler(env)
        page.run_task.reset_mock()
        nav_handler(env["mod"].TOPIC_NAVIGATE, "market")
        apply_fn, apply_args, _ = _await_run_task_handler(page)
        asyncio.run(apply_fn(*apply_args))
        _rerender(env)
        assert _get_nav_rail(env).selected_index == int(env["mod"].NavTabs.MARKET)

        # 2) 再发同页 "market": same-tab 早返回, 无 Navigate 日志
        env["mod"].UILogger.log_action.reset_mock()
        page.run_task.reset_mock()
        nav_handler(env["mod"].TOPIC_NAVIGATE, "market")
        apply_fn, apply_args, _ = _await_run_task_handler(page)
        asyncio.run(apply_fn(*apply_args))
        assert not env["mod"].UILogger.log_action.called, "同页导航不应产生 Navigate 日志"
        _rerender(env)
        assert _get_nav_rail(env).selected_index == int(env["mod"].NavTabs.MARKET)

    def test_on_navigate_body_has_no_context_dependent_calls(self, app_layout_env) -> None:
        """F07-FULLMOUNT-1 结构守卫: _on_navigate 池线程执行, 函数体内禁止 hook setter.

        PubSubHub 经 ThreadPoolExecutor 分发 sync handler → 池线程 ft.context.page
        不可用, _on_navigate 内调用任何 hook state setter (→ _schedule_update →
        context.page) 都会抛 RuntimeError。守卫: 源码层面 _on_navigate 函数体内
        不出现 setter 调用与 _get_page() (上下文依赖段只允许在 _apply_navigate)。
        """
        import inspect

        env = app_layout_env
        handler = _get_navigate_handler(env)
        source = inspect.getsource(handler)
        for forbidden in (
            "set_backtest_prefill_request",
            "set_settings_subtab_request",
            "set_screener_stock_request",
            "_get_page(",
        ):
            assert forbidden not in source, f"_on_navigate 池线程闭包内禁止出现 {forbidden}"


# ============================================================================
# F07-FULLMOUNT-1 回归: pubsub handler 在无 context 线程执行 (池线程模拟)
# ============================================================================


class TestOnNavigateThreadPoolContext:
    """F07-FULLMOUNT-1 核心回归: pubsub sync handler 在无 ContextVar 线程安全执行.

    生产链路 (flet.app 恒配 ThreadPoolExecutor): PubSubHub.__send 对 sync handler
    经 loop.run_in_executor 分发 → _on_navigate 在池线程执行, ft.context.page
    (ContextVar) 不跨线程传播 → 修复前 F13 hook setter (set_backtest_prefill_request)
    在此抛 ``RuntimeError: The context is not associated with any page`` ×N,
    导航不发生。

    复现方式: 在新建裸线程 (无 _context_page 注入) 中调用 handler ——
    测试主线程经 component_renderer.attach_fake_page 注入过 FakePage, 不能暴露
    本缺陷, 必须换线程。修复后 _on_navigate 只做纯解析 + 经 holder 中 page 的
    run_task 调度 (MagicMock), 全程无 context 访问。
    """

    def test_handler_on_bare_thread_dispatches_and_applies(self, app_layout_env) -> None:
        """裸线程调 handler: 不抛异常 + run_task 调度 + 主线程执行协程后 prefill 生效."""
        import threading

        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()
        env["mod"].BacktestView.reset_mock()

        errors: list[BaseException] = []

        def _worker() -> None:
            try:
                # 模拟 PubSubHub.__send 在池线程 inline 调用 handler
                handler(env["mod"].TOPIC_NAVIGATE, "backtest")
            except BaseException as ex:  # noqa: BLE001 - 收集线程内异常供断言
                errors.append(ex)

        worker = threading.Thread(target=_worker)
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive(), "worker 线程超时未结束"
        assert not errors, f"池线程调用 handler 不应抛异常, 实际: {errors!r}"

        # _await_run_task_handler 内部断言 run_task 已调用, 并提取调度参数做强断言
        handler_fn, args, _ = _await_run_task_handler(page)
        assert inspect.iscoroutinefunction(handler_fn)
        assert args == (int(env["mod"].NavTabs.BACKTEST), None)

        # 主线程 (context 有 FakePage) 执行 _apply_navigate → setter 安全生效
        asyncio.run(handler_fn(*args))
        backtest_mock = self._render_pages_stack(env)
        assert backtest_mock.call_args.kwargs.get("prefill_request") == 1, "池线程调度后 prefill 序号应生效"

    def _render_pages_stack(self, env: dict) -> MagicMock:
        """重渲染并展开 _build_pages_stack 子组件 (与 TestOnNavigateDeepLink 同款)。"""
        from flet.components.component import Component

        app_result = render_once(env["component"])
        host = app_result.content
        assert isinstance(host, Component)
        old_host = env.get("host_component")
        if old_host is not None and old_host is not host:
            host._migrate_state(old_host)
        env["host_component"] = host
        result = render_once(host)
        env["result"] = result
        column = result.content
        body_region = column.controls[0]
        main_row = body_region.content
        body = main_row.controls[2]
        stack_component = body.content
        render_once(stack_component)
        return env["mod"].BacktestView


# ============================================================================
# _setup_navigate 测试: page=None 边界
# ============================================================================


class TestSetupNavigatePageNone:
    """_setup_navigate page=None 早返回测试 (P1-1 覆盖率补缺)."""

    def test_page_none_skips_subscribe(self, mock_i18n_state, mock_app_colors_state, monkeypatch) -> None:
        """page=None 时 _setup_navigate 早返回, pubsub.subscribe_topic 不被调用."""
        from ui import app_layout as mod

        for view_name in [
            "HomeView",
            "ScreenerView",
            "BacktestView",
            "DataExplorerView",
            "TaskCenterView",
            "SettingsView",
            "WatchlistView",
        ]:
            monkeypatch.setattr(mod, view_name, MagicMock(return_value=MagicMock(name=view_name)))
        monkeypatch.setattr(mod, "I18n", MagicMock(get=lambda key, *a, **kw: key))
        monkeypatch.setattr(mod, "UILogger", MagicMock())

        component = make_component(mod.AppLayout)
        # 不调用 run_mount_effects (会触发 _setup_navigate), 改为手动 patch _get_page 返回 None
        page = FakePage()
        page.pubsub = MagicMock()
        page.pubsub.subscribe_topic = MagicMock()
        page.pubsub.unsubscribe_topic = MagicMock()

        with patch("ui.app_layout._get_page", return_value=None):
            run_mount_effects(component, page=page)

        assert not page.pubsub.subscribe_topic.called, "page=None 时不应订阅 TOPIC_NAVIGATE"


# ============================================================================
# _cleanup_navigate 测试: unmount 取消订阅
# ============================================================================


class TestCleanupNavigate:
    """_cleanup_navigate unmount 取消订阅测试 (P1-1 覆盖率补缺)."""

    def test_unmount_calls_unsubscribe(self, app_layout_env) -> None:
        """组件 unmount 时 _cleanup_navigate 调用 page.pubsub.unsubscribe_topic."""
        env = app_layout_env
        component = env["component"]
        page = env["page"]
        page.pubsub.unsubscribe_topic.reset_mock()

        run_unmount_effects(component)

        page.pubsub.unsubscribe_topic.assert_called_once_with(env["mod"].TOPIC_NAVIGATE)


class TestCleanupUsesSubscriptionPage:
    """cleanup 须使用订阅时捕获的 page, 不依赖卸载时的 ft.context.page."""

    def test_navigate_cleanup_unsubscribes_without_page_context(self, app_layout_env) -> None:
        """卸载时 _get_page() 返回 None → 仍用 holder 退订 TOPIC_NAVIGATE."""
        env = app_layout_env
        page = env["page"]
        page.pubsub.unsubscribe_topic.reset_mock()

        with patch("ui.app_layout._get_page", return_value=None):
            run_unmount_effects(env["component"])

        page.pubsub.unsubscribe_topic.assert_called_once_with(env["mod"].TOPIC_NAVIGATE)

    def test_keyboard_cleanup_clears_handler_without_page_context(self, app_layout_env) -> None:
        """卸载时 _get_page() 返回 None → 仍用 holder 清除 page.on_keyboard_event."""
        env = app_layout_env
        page = env["page"]
        assert callable(page.on_keyboard_event), "挂载后应安装键盘回调"

        with patch("ui.app_layout._get_page", return_value=None):
            run_unmount_effects(env["component"])

        assert page.on_keyboard_event is None, "卸载后应清除键盘回调"


# ============================================================================
# SEC-03 / UIR-X01-001: egress listener 退订句柄须跨重渲染稳定
# ============================================================================


class TestEgressListenerLifecycle:
    """EgressAudit 会话计数 listener 的订阅/退订生命周期守护 (UIR-X01-001).

    缺陷机理: 退订句柄原存于普通局部 ``list`` (每次渲染新建). Flet ``use_effect``
    在**每次渲染**重写 ``hook.cleanup`` 为最新闭包 (见 flet ``use_effect`` 源码),
    ``dependencies=[]`` 只保证 setup 不在重渲染时重跑; 于是卸载时执行的是最后一次
    渲染的 cleanup 闭包, 其捕获的 list 恒为空 → 挂载时注册的 listener 永不被退订
    (监听泄漏 + 重复 mount 叠加同名回调)。修复后 holder 为 ``ft.use_ref(None)``
    (MutableRef 实例跨渲染稳定), setup 写入与 cleanup 读取同一 ``.current``。
    """

    @pytest.fixture
    def egress_env(self, mock_i18n_state, mock_app_colors_state, monkeypatch):
        """挂载 AppLayout → 再渲染一轮 (重写 cleanup 闭包), 返回订阅/退订 mock。"""
        from ui import app_layout as mod
        from utils.egress_audit import EgressAudit

        for view_name in [
            "HomeView",
            "ScreenerView",
            "BacktestView",
            "DataExplorerView",
            "TaskCenterView",
            "SettingsView",
            "WatchlistView",
        ]:
            monkeypatch.setattr(mod, view_name, MagicMock(return_value=MagicMock(name=view_name)))
        mock_i18n = MagicMock()
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        monkeypatch.setattr(mod, "I18n", mock_i18n)
        monkeypatch.setattr(mod, "UILogger", MagicMock())

        unsub = MagicMock(name="egress_unsubscribe")
        add_listener = MagicMock(return_value=unsub)
        monkeypatch.setattr(EgressAudit, "add_listener", add_listener)

        component = make_component(mod.AppLayout)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        host = _host_component(render_once(component))
        run_mount_effects(host, page=page)
        host_result = render_once(host)
        column = host_result.content
        assert isinstance(column, ft.Column)
        status_component = column.controls[-1]
        run_mount_effects(status_component, page=page)  # 挂载状态栏壳层 (setup 注册 listener)
        render_once(status_component)  # render #2: use_effect 重写 hook.cleanup 为最新闭包

        return {
            "component": component,
            "status_component": status_component,
            "add_listener": add_listener,
            "unsub": unsub,
        }

    def test_unsubscribe_called_once_after_rerender(self, egress_env) -> None:
        """重渲染后卸载: 挂载时注册的退订句柄被调用, 且恰好一次 (无参调用)。"""
        unsub = egress_env["unsub"]
        unsub.assert_not_called()

        run_unmount_effects(egress_env["status_component"])

        unsub.assert_called_once_with()

    def test_listener_registered_once_on_mount_only(self, egress_env) -> None:
        """dependencies=[]: 重渲染不重复注册 listener (add_listener 恰好一次, 传 notify_egress_count)。"""
        from ui.egress_status_state import notify_egress_count

        egress_env["add_listener"].assert_called_once_with(notify_egress_count)

    def test_double_unmount_does_not_repeat_unsubscribe(self, egress_env) -> None:
        """重复卸载: 退订句柄仍只调用一次 (cleanup 读后即清空 holder, 不会二次调用)。"""
        unsub = egress_env["unsub"]
        component = egress_env["status_component"]

        run_unmount_effects(component)
        run_unmount_effects(component)

        unsub.assert_called_once_with()


# ============================================================================
# UX-01: _parse_navigate_message 纯函数测试 (导航深链协议 "<tab>[:<subtab>]")
# ============================================================================


class TestParseNavigateMessage:
    """UX-01: _parse_navigate_message 解析 "<tab>[:<subtab>]" 协议."""

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("screener", ("screener", None)),
            ("settings:data", ("settings", "data")),
            ("Settings:DATA", ("Settings", "data")),  # tab 段原样 (upper 查 NavTabs) / subtab 段 lower
            ("a:b:c", ("", None)),  # 多段非法
            (":data", ("", None)),  # 空 tab 非法
            ("settings:", ("", None)),  # 空 subtab 非法
            ("", ("", None)),  # 空消息非法
        ],
    )
    def test_parse(self, message: str, expected: tuple[str, str | None]) -> None:
        """合法/非法消息格式解析."""
        from ui.app_layout import _parse_navigate_message

        assert _parse_navigate_message(message) == expected


# ============================================================================
# UX-01: _on_navigate 深链协议处理测试
# ============================================================================


class TestOnNavigateDeepLink:
    """UX-01: 深链 "<tab>:<subtab>" 端到端处理测试 (两段式: 调度 + 协程执行).

    F07-FULLMOUNT-1 修复后行为契约: _on_navigate (池线程) 只做纯解析并
    run_task(_apply_navigate, target, subtab); hook setter 与切页在
    _apply_navigate (事件循环 task) 中执行 —— 测试以 asyncio.run 驱动协程。

    覆盖:
    - 深链切页: run_task(target, subtab) + SettingsView 收到 target_subtab
    - 重复深链: seq 递增 (函数式更新防 stale closure)
    - 未知子页: 降级切主 tab + target_subtab 保持 None (warning 在 _apply_navigate)
    - 格式非法: warning + 不 run_task (handler 内早返回)
    - 非设置页带子页: 子页段忽略 + 正常切主 tab
    - UX-04: screener 段语义 = 股票代码, ScreenerView 收到 stock_filter_request,
      且不污染 settings request
    - F13: backtest 导航递增 prefill_request 序号, BacktestView 收到透传序号
      (常驻回测页不重新 mount, 靠序号驱动消费 pending prefill)
    """

    def _render_pages_stack(self, env: dict) -> MagicMock:
        """重渲染 AppLayout 并渲染 _build_pages_stack 子组件.

        render_once 不递归渲染子 Component, 需手动渲染 _build_pages_stack
        才会调用 SettingsView/ScreenerView mock (携带最新 request props)。
        """
        from flet.components.component import Component

        app_result = render_once(env["component"])
        host = app_result.content
        assert isinstance(host, Component)
        old_host = env.get("host_component")
        if old_host is not None and old_host is not host:
            host._migrate_state(old_host)
        env["host_component"] = host
        result = render_once(host)
        env["result"] = result
        # Container > Column[ Container(Row([NavRailShell, VerticalDivider, body])), 状态栏 ]
        column = result.content
        body_region = column.controls[0]
        main_row = body_region.content
        body = main_row.controls[2]
        stack_component = body.content
        render_once(stack_component)
        settings_mock = env["mod"].SettingsView
        assert "active" in settings_mock.call_args.kwargs, "SettingsView 应被 _build_pages_stack 构造 (含 active prop)"
        return settings_mock

    def test_deep_link_switches_tab_and_passes_subtab(self, app_layout_env) -> None:
        """MARKET → "settings:data": run_task(SETTINGS, "data") + 协程执行后
        SettingsView 收到 target_subtab=("data",1)."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()
        env["mod"].SettingsView.reset_mock()

        handler(env["mod"].TOPIC_NAVIGATE, "settings:data")
        handler_fn, args, _ = _await_run_task_handler(page)
        assert args == (int(env["mod"].NavTabs.SETTINGS), "data"), "深链应调度到 SETTINGS 主 tab 并携带子页段"

        asyncio.run(handler_fn(*args))
        settings_mock = self._render_pages_stack(env)
        assert settings_mock.call_args.kwargs.get("target_subtab") == ("data", 1)

    def test_repeated_deep_link_increments_seq(self, app_layout_env) -> None:
        """两次 "settings:data" → seq 递增为 2 (函数式更新防 stale closure)."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        env["mod"].SettingsView.reset_mock()

        for _ in range(2):
            page.run_task.reset_mock()
            handler(env["mod"].TOPIC_NAVIGATE, "settings:data")
            handler_fn, args, _ = _await_run_task_handler(page)
            asyncio.run(handler_fn(*args))
        settings_mock = self._render_pages_stack(env)
        assert settings_mock.call_args.kwargs.get("target_subtab") == ("data", 2)

    def test_screener_deep_link_passes_stock_filter(self, app_layout_env) -> None:
        """UX-04: MARKET → "screener:000001": run_task(SCREENER) + ScreenerView 收到
        stock_filter_request=("000001", 1) + SettingsView target_subtab 为 None
        (防 settings request 污染回归)."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()
        env["mod"].ScreenerView.reset_mock()
        env["mod"].SettingsView.reset_mock()

        handler(env["mod"].TOPIC_NAVIGATE, "screener:000001")
        handler_fn, args, _ = _await_run_task_handler(page)
        assert args == (int(env["mod"].NavTabs.SCREENER), "000001"), "深链应调度到 SCREENER 主 tab 并携带股票代码段"
        asyncio.run(handler_fn(*args))

        self._render_pages_stack(env)
        screener_mock = env["mod"].ScreenerView
        assert "active" in screener_mock.call_args.kwargs, "ScreenerView 应被 _build_pages_stack 构造 (含 active prop)"
        assert screener_mock.call_args.kwargs.get("stock_filter_request") == ("000001", 1)
        settings_mock = env["mod"].SettingsView
        assert settings_mock.call_args.kwargs.get("target_subtab") is None, "screener 深链不应污染 settings request"

    def test_screener_repeated_deep_link_increments_seq(self, app_layout_env) -> None:
        """UX-04: 两次 "screener:000001" → seq 递增为 2 (函数式更新防 stale closure)."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        env["mod"].ScreenerView.reset_mock()

        for _ in range(2):
            page.run_task.reset_mock()
            handler(env["mod"].TOPIC_NAVIGATE, "screener:000001")
            handler_fn, args, _ = _await_run_task_handler(page)
            asyncio.run(handler_fn(*args))
        self._render_pages_stack(env)
        screener_mock = env["mod"].ScreenerView
        assert screener_mock.call_args.kwargs.get("stock_filter_request") == ("000001", 2)

    def test_backtest_navigation_passes_prefill_request(self, app_layout_env) -> None:
        """F13: MARKET → "backtest": run_task(BACKTEST) + BacktestView 收到
        prefill_request=1 (含 active prop), 且不污染 settings/screener request."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()
        env["mod"].BacktestView.reset_mock()
        env["mod"].SettingsView.reset_mock()
        env["mod"].ScreenerView.reset_mock()

        handler(env["mod"].TOPIC_NAVIGATE, "backtest")
        handler_fn, args, _ = _await_run_task_handler(page)
        assert args == (int(env["mod"].NavTabs.BACKTEST), None), "应调度到 BACKTEST tab (无子页段)"
        asyncio.run(handler_fn(*args))

        self._render_pages_stack(env)
        backtest_mock = env["mod"].BacktestView
        assert "active" in backtest_mock.call_args.kwargs, "BacktestView 应被构造 (含 active prop)"
        assert backtest_mock.call_args.kwargs.get("prefill_request") == 1, "首次回测导航应透传序号 1"
        assert env["mod"].SettingsView.call_args.kwargs.get("target_subtab") is None
        assert env["mod"].ScreenerView.call_args.kwargs.get("stock_filter_request") is None

    def test_backtest_repeated_navigation_increments_prefill_seq(self, app_layout_env) -> None:
        """F13: 两次回测导航 → prefill_request 递增为 2 (函数式更新防 stale closure)."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        env["mod"].BacktestView.reset_mock()

        for _ in range(2):
            page.run_task.reset_mock()
            handler(env["mod"].TOPIC_NAVIGATE, "backtest")
            handler_fn, args, _ = _await_run_task_handler(page)
            asyncio.run(handler_fn(*args))
        self._render_pages_stack(env)
        backtest_mock = env["mod"].BacktestView
        assert backtest_mock.call_args.kwargs.get("prefill_request") == 2

    def test_screener_deep_link_code_with_suffix_normalized_lower(self, app_layout_env) -> None:
        """UX-04 契约锚定: "screener:000001.SZ" → 协议解析 .lower() 归一为 "000001.sz".

        匹配语义不受影响 (VM 层 str.contains case=False); 过滤框显示小写值
        为已知接受行为 (对抗检视 MINOR-2, 化妆级瑕疵记录在案).
        """
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        env["mod"].ScreenerView.reset_mock()

        handler(env["mod"].TOPIC_NAVIGATE, "screener:000001.SZ")
        handler_fn, args, _ = _await_run_task_handler(page)
        asyncio.run(handler_fn(*args))
        self._render_pages_stack(env)
        screener_mock = env["mod"].ScreenerView
        assert screener_mock.call_args.kwargs.get("stock_filter_request") == ("000001.sz", 1)

    def test_unknown_subtab_falls_back_to_main_tab(self, app_layout_env) -> None:
        """ "settings:nonexistent" → warning (在 _apply_navigate 中) + 仍切 settings
        + target_subtab 保持 None."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()
        env["mod"].SettingsView.reset_mock()

        handler(env["mod"].TOPIC_NAVIGATE, "settings:nonexistent")
        handler_fn, args, _ = _await_run_task_handler(page)
        assert args == (int(env["mod"].NavTabs.SETTINGS), "nonexistent"), "未知子页仍调度切主 tab (携原始子页段)"

        with patch.object(env["mod"].logger, "warning") as mock_warn:
            asyncio.run(handler_fn(*args))
            assert mock_warn.call_count == 1, "未知子页应记录 warning"

        settings_mock = self._render_pages_stack(env)
        assert settings_mock.call_args.kwargs.get("target_subtab") is None

    def test_invalid_format_message_ignored(self, app_layout_env) -> None:
        """ "settings:data:extra" → warning (含原消息) + 不 run_task."""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()

        with patch.object(env["mod"].logger, "warning") as mock_warn:
            handler(env["mod"].TOPIC_NAVIGATE, "settings:data:extra")
            mock_warn.assert_called_once_with(
                "[AppLayout] Invalid navigation message format: %s", "settings:data:extra"
            )
        assert not page.run_task.called, "格式非法消息不应调用 run_task"

    def test_non_settings_tab_with_subtab_ignores_subtab(self, app_layout_env) -> None:
        """ "backtest:data" → warning + 正常切 backtest 主 tab + settings/screener request 均为 None.

        UX-04 后 screener 段为合法深链 (股票代码), 降级语义样本改用 backtest
        (非当前 tab, 避开 same-tab 早返回路径)。warning 移入 _apply_navigate
        (F07-FULLMOUNT-1: handler 池线程只做纯解析)。
        """
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()
        env["mod"].SettingsView.reset_mock()
        env["mod"].ScreenerView.reset_mock()

        handler(env["mod"].TOPIC_NAVIGATE, "backtest:data")
        handler_fn, args, _ = _await_run_task_handler(page)
        assert args == (int(env["mod"].NavTabs.BACKTEST), "data"), "应正常调度到 BACKTEST 主 tab (携原始子页段)"

        with patch.object(env["mod"].logger, "warning") as mock_warn:
            asyncio.run(handler_fn(*args))
            assert mock_warn.call_count == 1, "未知深链 tab 带子页应记录 warning"

        self._render_pages_stack(env)
        settings_mock = env["mod"].SettingsView
        assert settings_mock.call_args.kwargs.get("target_subtab") is None
        screener_mock = env["mod"].ScreenerView
        assert screener_mock.call_args.kwargs.get("stock_filter_request") is None
        watchlist_mock = env["mod"].WatchlistView
        assert watchlist_mock.call_args.kwargs.get("stock_detail_request") is None

    def test_watchlist_deep_link_passes_stock_detail_request(self, app_layout_env) -> None:
        """成果卡「查看当前个股」: "watchlist:000001.SZ" → WatchlistView 收到
        stock_detail_request=("000001.sz", 1) (小写由消费端 upper 归一)。"""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        page.run_task.reset_mock()
        env["mod"].WatchlistView.reset_mock()
        env["mod"].SettingsView.reset_mock()
        env["mod"].ScreenerView.reset_mock()

        handler(env["mod"].TOPIC_NAVIGATE, "watchlist:000001.SZ")
        handler_fn, args, _ = _await_run_task_handler(page)
        assert args == (int(env["mod"].NavTabs.WATCHLIST), "000001.sz"), "深链应调度到 WATCHLIST 并携带个股代码段"
        asyncio.run(handler_fn(*args))

        self._render_pages_stack(env)
        watchlist_mock = env["mod"].WatchlistView
        assert watchlist_mock.call_args.kwargs.get("stock_detail_request") == ("000001.sz", 1)
        assert env["mod"].SettingsView.call_args.kwargs.get("target_subtab") is None
        assert env["mod"].ScreenerView.call_args.kwargs.get("stock_filter_request") is None

    def test_watchlist_repeated_deep_link_increments_seq(self, app_layout_env) -> None:
        """两次 "watchlist:000001" → seq 递增为 2 (函数式更新防 stale closure)。"""
        env = app_layout_env
        handler = _get_navigate_handler(env)
        page = env["page"]
        env["mod"].WatchlistView.reset_mock()

        for _ in range(2):
            page.run_task.reset_mock()
            handler(env["mod"].TOPIC_NAVIGATE, "watchlist:000001")
            handler_fn, args, _ = _await_run_task_handler(page)
            asyncio.run(handler_fn(*args))
        self._render_pages_stack(env)
        assert env["mod"].WatchlistView.call_args.kwargs.get("stock_detail_request") == ("000001", 2)


# ============================================================================
# _build_nav_destinations(running_count > 0) 测试: nav_tasks 角标分支
# ============================================================================


class TestBuildNavDestinationsWithBadge:
    """_build_nav_destinations running_count > 0 角标构造测试 (P1-1 覆盖率补缺)."""

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n):
        self.mock_i18n = mock_i18n
        self.mock_i18n.get.side_effect = lambda key, *a, **kw: key
        with patch("ui.app_layout.I18n", self.mock_i18n):
            yield

    def test_running_count_positive_adds_badge_to_nav_tasks(self):
        """running_count > 0 时 nav_tasks 项 icon 为 ft.Stack (带角标), 其他项仍为 IconData."""
        from ui.app_layout import _build_nav_destinations

        destinations = _build_nav_destinations(running_count=5)
        assert len(destinations) == 7

        # nav_tasks 是第 5 项 (index=4), running_count > 0 → icon 为 ft.Stack
        nav_tasks_dest = destinations[4]
        assert isinstance(nav_tasks_dest.icon, ft.Stack), "running_count > 0 时 nav_tasks icon 应为 ft.Stack (带角标)"

        # 其他项 icon 仍为 str (ft.IconData)
        for i, dest in enumerate(destinations):
            if i != 4:
                assert not isinstance(dest.icon, ft.Stack), f"第 {i} 项不应有角标"

    def test_running_count_zero_no_badge(self):
        """running_count=0 时所有项 icon 均为 IconData (无角标)."""
        from ui.app_layout import _build_nav_destinations

        destinations = _build_nav_destinations(running_count=0)
        for dest in destinations:
            assert not isinstance(dest.icon, ft.Stack), "running_count=0 时不应有角标"


# ============================================================================
# MINOR-10: 键盘快捷键 (Ctrl+1..7 切页 / Ctrl+F 聚焦导航栏)
# ============================================================================


def _make_key_event(
    key: str,
    *,
    ctrl: bool = False,
    shift: bool = False,
    alt: bool = False,
    meta: bool = False,
) -> ft.KeyboardEvent:
    """构造 ft.KeyboardEvent (name, control, key, shift, ctrl, alt, meta)。"""
    return ft.KeyboardEvent("keydown", cast(Any, None), key, shift, ctrl, alt, meta)


class TestKeyboardShortcutInstallation:
    """DoD: 挂载安装 page.on_keyboard_event, 卸载清除。"""

    def test_mount_installs_handler(self, app_layout_env) -> None:
        """挂载 effect 安装 page.on_keyboard_event 并同步到客户端。"""
        page = app_layout_env["page"]
        assert page.on_keyboard_event.__name__ == "_on_keyboard", "挂载后应安装 _on_keyboard 回调"
        page.schedule_update.assert_called_once_with()

    def test_unmount_clears_handler(self, app_layout_env) -> None:
        """卸载 cleanup 清除 page.on_keyboard_event。"""
        env = app_layout_env
        run_unmount_effects(env["component"])
        assert env["page"].on_keyboard_event is None, "卸载后应清除键盘回调"


class TestKeyboardTabShortcut:
    """DoD: 切页快捷键真实生效 (改变当前页)。"""

    def test_ctrl_digit_switches_tab(self, app_layout_env) -> None:
        """Ctrl+4 (回测) → run_task(_do_tab_switch, 4) → rerender 后 selected_index 变化。"""
        env = app_layout_env
        page = env["page"]
        page.run_task.reset_mock()

        on_keyboard = page.on_keyboard_event
        on_keyboard(_make_key_event("4", ctrl=True))

        handler, args, _ = _await_run_task_handler(page)
        assert inspect.iscoroutinefunction(handler), "handler 必须为协程函数"
        assert args == (int(env["mod"].NavTabs.BACKTEST),), f"应切到 BACKTEST, 实际 {args}"

        asyncio.run(handler(*args))
        _rerender(env)
        nav_rail = _get_nav_rail(env)
        assert nav_rail.selected_index == int(env["mod"].NavTabs.BACKTEST), "快捷键应切换当前页"

    def test_non_shortcut_key_does_not_schedule(self, app_layout_env) -> None:
        """非快捷键按键不触发 run_task。"""
        env = app_layout_env
        page = env["page"]
        page.run_task.reset_mock()

        on_keyboard = page.on_keyboard_event
        on_keyboard(_make_key_event("A"))
        on_keyboard(_make_key_event("1"))  # 无 Ctrl
        assert not page.run_task.called, "非快捷键不应调度任务"


class TestKeyboardFocusShortcut:
    """Ctrl+F 聚焦导航栏切换按钮。"""

    def test_ctrl_f_focuses_nav_toggle(self, app_layout_env) -> None:
        """Ctrl+F → log_action(Shortcut, focus_nav) + run_task(最新导航栏切换按钮.focus)。"""
        env = app_layout_env
        page = env["page"]
        page.run_task.reset_mock()
        env["mod"].UILogger.log_action.reset_mock()
        collapse_btn = _get_collapse_btn(env)

        on_keyboard = page.on_keyboard_event
        on_keyboard(_make_key_event("F", ctrl=True))

        env["mod"].UILogger.log_action.assert_called_once_with("AppLayout", "Shortcut", "focus_nav")
        page.run_task.assert_called_once_with(collapse_btn.focus)


class TestStatusBarLayout:
    """DoD: 状态栏为 Column 真实布局行 (不再 Stack overlay 遮挡 body 底部)。"""

    def test_root_is_column_not_stack_overlay(self, app_layout_env) -> None:
        """根布局为 Column (非 Stack overlay), 状态栏为第二行且无 overlay 定位。"""
        env = app_layout_env
        result = env["result"]
        assert isinstance(result, ft.Container)
        column = result.content
        assert isinstance(column, ft.Column), "根布局应为 Column (真实布局行), 非 Stack overlay"
        assert column.expand is True
        assert len(column.controls) == 2, "Column 应有 body 区与状态栏两行"
        # 根 Column 必须 STRETCH: 保证 body 区 / 状态栏撑满宽度 (Flet 默认 START
        # 仅给子控件固有宽度); 结合两行 Column 布局, 状态栏不遮挡 body 底部内容。
        assert column.horizontal_alignment == ft.CrossAxisAlignment.STRETCH

        body_region = column.controls[0]
        assert isinstance(body_region, ft.Container)
        assert body_region.expand is True, "body 区应 expand 占满剩余高度"

        status_bar = _get_status_bar(env)
        assert status_bar.top is None and status_bar.left is None
        assert status_bar.right is None and status_bar.bottom is None

    def test_status_bar_renders_integer_egress_count(self, app_layout_env) -> None:
        """SEC-03 回归守护: ft.use_state(get_egress_status_state) 必须解包 (state, _),
        状态栏文本须渲染整数 count 而非 tuple.count built-in method。"""
        from ui.egress_status_state import notify_egress_count

        env = app_layout_env
        env["mock_i18n"].get.side_effect = lambda key, *a, **kw: (
            "本会话外发 {count} 次" if key == "egress_session_indicator" else key
        )
        notify_egress_count(7)
        _rerender(env)

        status_bar = _get_status_bar(env)
        row = status_bar.content
        assert isinstance(row, ft.Row)
        text_ctrl = row.controls[1]
        assert isinstance(text_ctrl, ft.Text)
        assert text_ctrl.value == "本会话外发 7 次"
        assert "built-in method" not in (text_ctrl.value or "")
