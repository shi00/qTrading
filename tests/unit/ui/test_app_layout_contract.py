"""ui/app_layout.py 声明式契约守护测试 (Phase F.4).

声明式重写后 View 层测试聚焦:
1. 契约守护 (grep 检查禁止的命令式模式: class 继承/did_mount/.update()/weakref page_ref/
   _view_cache/PageRefMixin/schedule_resize/_handle_resize/_on_locale_change/refresh_locale)
2. 模块级纯函数测试 (_build_nav_destinations/_get_page) +
   _build_pages_stack 源码契约守护 (ft.Stack + visible prop, 项目内存硬约束 #34)

业务逻辑覆盖 (tab 切换 + 子视图消费) 由集成测试
(flet_test_page fixture) 承担, 声明式组件含 use_state 在无 renderer 下抛 RuntimeError。

Phase 10.2: ViewportState/resize 重渲染链删除 — TestViewportState 契约守护类随被测代码一并移除。
"""

# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）, Optional 成员访问（mock 返回 None）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import contextlib
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import flet as ft
import pytest

pytestmark = pytest.mark.unit


def _source_without_docstrings(source: str) -> str:
    """移除模块/函数/类 docstring 后的源码,用于契约守护检查。

    避免源码 docstring 中提及被禁止的方法名 (作为变更说明) 导致字符串匹配误判。
    """
    import ast

    tree = ast.parse(source)
    docstring_lines: set[int] = set()

    def _collect(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Module) -> None:
        body = getattr(node, "body", None)
        if not body:
            return
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            end_lineno = first.end_lineno or first.lineno
            docstring_lines.update(range(first.lineno, end_lineno + 1))

    _collect(tree)  # type: ignore[arg-type]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _collect(node)  # type: ignore[arg-type]

    lines = source.splitlines()
    code_lines = [line for i, line in enumerate(lines, 1) if i not in docstring_lines]
    return "\n".join(code_lines)


def _code_source() -> str:
    """源码（去除 docstring），用于禁止模式检查。"""
    import ui.app_layout as mod

    return _source_without_docstrings(Path(mod.__file__).read_text(encoding="utf-8"))


def _raw_source() -> str:
    """原始源码（含 docstring），用于正向契约检查。"""
    import ui.app_layout as mod

    return Path(mod.__file__).read_text(encoding="utf-8")


# ============================================================================
# 契约守护：声明式范式 (AppLayout)
# ============================================================================


class TestAppLayoutContract:
    """AppLayout 声明式契约守护测试 (Phase F.4)。"""

    def test_app_layout_is_ft_component(self):
        """DoD: AppLayout 必须被 @ft.component 装饰。"""
        from ui.app_layout import AppLayout

        assert hasattr(AppLayout, "__wrapped__"), "AppLayout 必须用 @ft.component 装饰"

    def test_app_layout_uses_ft_component(self):
        """DoD: 必须使用 @ft.component 装饰。"""
        assert "@ft.component" in _raw_source(), "AppLayout 必须用 @ft.component 装饰"

    def test_no_class_container(self):
        """DoD: 禁止命令式 class 继承 ft.Container。"""
        assert "class AppLayout(" not in _code_source(), "AppLayout 不应是 class (命令式)"

    def test_signature_returns_container(self):
        """DoD: 函数签名必须为 def AppLayout(...) -> ft.Container。"""
        assert "def AppLayout(" in _code_source(), "必须是函数定义"
        assert "-> ft.Container" in _code_source(), "返回类型必须为 ft.Container"

    def test_no_did_mount(self):
        """DoD: 禁止命令式 did_mount 生命周期回调。"""
        assert "did_mount" not in _code_source(), "不应使用 did_mount (命令式)"

    def test_no_will_unmount(self):
        """DoD: 禁止命令式 will_unmount 生命周期回调。"""
        assert "will_unmount" not in _code_source(), "不应使用 will_unmount (命令式)"

    def test_no_on_locale_change(self):
        """DoD: 禁止命令式 _on_locale_change (声明式用 ft.use_state 自动重渲染)。"""
        assert "_on_locale_change" not in _code_source(), "不应使用 _on_locale_change (声明式自动重渲染)"

    def test_no_update_theme(self):
        """DoD: 禁止命令式 update_theme (声明式通过 Observable state 自动重渲染)。"""
        assert "update_theme" not in _code_source(), "不应使用 update_theme (声明式自动重渲染)"

    def test_no_refresh_locale(self):
        """DoD: 禁止命令式 refresh_locale (声明式自动重渲染)。"""
        assert "refresh_locale" not in _code_source(), "不应使用 refresh_locale (声明式自动重渲染)"

    def test_no_handle_resize(self):
        """DoD: 禁止命令式 handle_resize 级联 (子组件自管)。"""
        assert "handle_resize" not in _code_source(), "不应使用 handle_resize (命令式)"

    def test_no_schedule_resize(self):
        """DoD: 禁止命令式 schedule_resize (布局响应由 ResponsiveRow 客户端断点承担, 无需 resize 监听)。"""
        assert "schedule_resize" not in _code_source(), "不应使用 schedule_resize (命令式)"

    def test_no_handle_resize_method(self):
        """DoD: 禁止命令式 _handle_resize 防抖方法 (布局响应由 ResponsiveRow 客户端断点承担)。"""
        assert "_handle_resize" not in _code_source(), "不应使用 _handle_resize (命令式)"

    def test_no_safe_update(self):
        """DoD: 禁止命令式 .update() / _safe_update()。"""
        assert ".update()" not in _code_source(), "不应使用 .update() (命令式)"
        assert "_safe_update" not in _code_source(), "不应使用 _safe_update (命令式)"

    def test_no_page_ref_mixin(self):
        """DoD: 禁止 PageRefMixin (最后一个历史控件消除, 用 ft.context.page)。"""
        assert "PageRefMixin" not in _code_source(), "不应使用 PageRefMixin"

    def test_no_page_ref(self):
        """DoD: 禁止 _page_ref / weakref (用 ft.context.page)。"""
        assert "_page_ref" not in _code_source(), "不应使用 _page_ref"
        assert "weakref" not in _code_source(), "不应使用 weakref"

    def test_no_view_cache(self):
        """DoD: 禁止 _view_cache 命令式视图缓存 (声明式直接函数调用消费)。"""
        assert "_view_cache" not in _code_source(), "不应使用 _view_cache (声明式直接函数调用)"

    def test_no_use_ref_cache(self):
        """DoD: 禁止 use_ref cache 命令式控件实例（Future/非控件引用除外，R.1.3 例外）。

        全量校验所有 ft.use_ref(...) 调用的参数必须为 None，避免"存在一个 use_ref(None)
        即放行"的虚假保障（QA Critical + Skeptic M1）。
        """
        import re

        source = _code_source()
        use_ref_args = re.findall(r"ft\.use_ref\(([^)]*)\)", source)
        for arg in use_ref_args:
            assert arg.strip() == "None", f"use_ref 仅允许 None 初始值（非控件实例），实际: {arg}"

    def test_subscribes_i18n(self):
        """DoD: 必须订阅 get_observable_state (i18n 自动重渲染)。"""
        assert "get_observable_state" in _raw_source(), "必须订阅 get_observable_state"

    def test_subscribes_theme(self):
        """DoD: 必须订阅 AppColors.get_observable_state (theme 自动重渲染)。"""
        assert "AppColors.get_observable_state" in _raw_source(), "必须订阅 AppColors.get_observable_state"

    def test_uses_ft_context_page(self):
        """DoD: page 访问必须通过 ft.context.page (try/except 守卫)。"""
        assert "ft.context.page" in _code_source(), "page 访问必须通过 ft.context.page"

    def test_consumes_subviews_via_function_call(self):
        """DoD: 7 个子视图必须用函数调用消费 (HomeView(active=...)/ScreenerView(active=...)/...)。

        UX-01 后 SettingsView 为多行构造 (active + target_subtab 两个 prop),
        UX-04 后 ScreenerView 为多行构造 (active + stock_filter_request 两个 prop),
        F13 后 BacktestView 为多行构造 (active + prefill_request 两个 prop),
        成果卡深链后 WatchlistView 为多行构造 (active + stock_detail_request 两个 prop),
        断言放宽为 ``SettingsView(`` / ``ScreenerView(`` / ``BacktestView(`` /
        ``WatchlistView(`` 函数调用存在性;
        active prop 的 kwargs 验证由 test_app_layout_runtime.py 的深链测试覆盖。
        """
        source = _code_source()
        for view_name in [
            "ft.memo(HomeView)",
            "ft.memo(ScreenerView)",
            "ft.memo(BacktestView)",
            "ft.memo(DataExplorerView)",
            "ft.memo(TaskCenterView)",
            "ft.memo(SettingsView)",
            "ft.memo(WatchlistView)",
        ]:
            assert view_name in source, f"必须函数调用消费（P1-01 记忆化）{view_name}"

    def test_no_change_tab_method(self):
        """DoD: 禁止命令式 change_tab / _execute_tab_switch (声明式用 use_state)。"""
        assert "def change_tab" not in _code_source(), "不应使用 change_tab (声明式用 use_state)"
        assert "_execute_tab_switch" not in _code_source(), "不应使用 _execute_tab_switch (命令式)"

    def test_no_run_strategy_from_home(self):
        """DoD: 禁止命令式 run_strategy_from_home (HomeView 不再使用此回调)。"""
        assert "run_strategy_from_home" not in _code_source(), "不应使用 run_strategy_from_home (命令式)"

    def test_no_show_method(self):
        """DoD: 禁止命令式 show() 方法 (声明式由消费方 page.add 挂载)。"""
        assert "def show" not in _code_source(), "不应使用 show() 方法 (声明式由消费方挂载)"

    def test_no_init_ui_method(self):
        """DoD: 禁止命令式 _init_ui 方法 (声明式在函数体内直接渲染)。"""
        assert "_init_ui" not in _code_source(), "不应使用 _init_ui (命令式)"

    def test_app_layout_signature_no_page_param(self):
        """DoD: AppLayout 签名不应包含 page 参数 (声明式用 ft.context.page)。"""
        import inspect

        from ui.app_layout import AppLayout

        sig = inspect.signature(AppLayout.__wrapped__)
        params = list(sig.parameters.keys())
        assert "page" not in params, "AppLayout 不应接收 page 参数"
        assert "page_ref" not in params, "AppLayout 不应接收 page_ref 参数"


# ============================================================================
# 模块级纯函数测试
# ============================================================================


class TestBuildPagesStack:
    """``_build_pages_stack`` 源码契约守护测试 (项目内存硬约束 #34)。

    ``_build_pages_stack`` 是 ``@ft.component``, 在无 renderer 上下文下直接调用会抛
    ``RuntimeError`` (与 AppLayout 同), 故改为源码契约守护 (grep 式) 验证其符合
    ft.Stack + visible prop 范式。行为覆盖由集成测试 (flet_test_page fixture) 承担。
    """

    def test_build_pages_stack_is_ft_component(self):
        """DoD: ``_build_pages_stack`` 必须被 ``@ft.component`` 装饰 (硬约束 #31)。"""
        from ui.app_layout import _build_pages_stack

        assert hasattr(_build_pages_stack, "__wrapped__"), "_build_pages_stack 必须用 @ft.component 装饰"

    def test_build_pages_stack_signature_returns_stack(self):
        """DoD: 函数签名必须为 ``def _build_pages_stack(...) -> ft.Stack``。"""
        source = _code_source()
        assert "def _build_pages_stack(" in source, "必须是函数定义"
        assert "-> ft.Stack" in source, "返回类型必须为 ft.Stack"

    def test_build_pages_stack_uses_ft_stack(self):
        """DoD: 必须使用 ``ft.Stack`` 容器 (硬约束 #34: state-driven rendering)。"""
        source = _code_source()
        assert "ft.Stack(" in source, "必须使用 ft.Stack 替代条件渲染"

    def test_build_pages_stack_uses_visible_prop(self):
        """DoD: 页面切换必须用 ``visible`` prop 而非 if/else 创建不同控件 (硬约束 #34)。"""
        source = _code_source()
        assert "visible=current_tab" in source, "页面切换必须用 visible prop 控制"

    def test_no_conditional_view_rendering(self):
        """DoD: 不应保留 ``_build_view`` 条件渲染旧函数 (已迁移至 ft.Stack + visible prop)。"""
        source = _code_source()
        assert "def _build_view(" not in source, "不应再有 _build_view 条件渲染函数"

    def test_consumes_all_seven_subviews_in_stack(self):
        """DoD: ``_build_pages_stack`` 必须预先创建所有 7 个子视图放入 Stack。

        UX-01 后 SettingsView 为多行构造 (active + target_subtab),
        UX-04 后 ScreenerView 为多行构造 (active + stock_filter_request),
        F13 后 BacktestView 为多行构造 (active + prefill_request),
        成果卡深链后 WatchlistView 为多行构造 (active + stock_detail_request),
        断言为 ``SettingsView(`` / ``ScreenerView(`` / ``BacktestView(`` /
        ``WatchlistView(`` 构造存在性; active prop 由 runtime 深链测试覆盖。
        """
        source = _code_source()
        for view_name in [
            "ft.memo(HomeView)",
            "ft.memo(ScreenerView)",
            "ft.memo(BacktestView)",
            "ft.memo(DataExplorerView)",
            "ft.memo(TaskCenterView)",
            "ft.memo(SettingsView)",
            "ft.memo(WatchlistView)",
        ]:
            assert view_name in source, f"_build_pages_stack 必须预创建（P1-01 记忆化）{view_name}"


class TestBuildNavDestinations:
    """_build_nav_destinations 模块级纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n):
        self.mock_i18n = mock_i18n
        self.mock_i18n.get.side_effect = lambda key, *a, **kw: key
        self.patches = [
            patch("ui.app_layout.I18n", self.mock_i18n),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_returns_seven_destinations(self):
        """返回 7 个 NavigationRailDestination (market/watchlist/screener/backtest/tasks/data/settings)。"""
        from ui.app_layout import _build_nav_destinations

        destinations = _build_nav_destinations()
        assert len(destinations) == 7

    def test_destinations_are_correct_type(self):
        """返回值必须是 ft.NavigationRailDestination 实例。"""
        from ui.app_layout import _build_nav_destinations

        destinations = _build_nav_destinations()
        for dest in destinations:
            assert isinstance(dest, ft.NavigationRailDestination)

    def test_labels_match_nav_keys(self):
        """每个 destination 的 label 文本对应 i18n key。"""
        from ui.app_layout import _build_nav_destinations

        destinations = _build_nav_destinations()
        expected_keys = [
            "nav_market",
            "nav_watchlist",
            "nav_screener",
            "nav_backtest",
            "nav_tasks",
            "nav_data",
            "nav_settings",
        ]
        for dest, key in zip(destinations, expected_keys, strict=True):
            # label 是 ft.Text 控件, 文本通过 .value 访问
            assert dest.label.value == key


class TestGetPage:
    """_get_page 模块级纯函数测试 (ft.context.page 守卫)。"""

    def test_returns_page_when_context_available(self):
        """ft.context.page 可用时返回 page 实例。"""
        from ui.app_layout import _get_page

        mock_page = MagicMock(name="page")
        with patch("ui.app_layout.ft.context") as mock_ctx:
            type(mock_ctx).page = property(lambda self: mock_page)
            assert _get_page() is mock_page

    def test_returns_none_when_runtime_error(self):
        """ft.context.page 抛 RuntimeError 时返回 None (未在渲染上下文)。"""
        from ui.app_layout import _get_page

        with patch("ui.app_layout.ft.context") as mock_ctx:
            type(mock_ctx).page = property(lambda self: (_ for _ in ()).throw(RuntimeError("no ctx")))
            assert _get_page() is None


class TestNavTabs:
    """NavTabs IntEnum 契约测试。"""

    def test_nav_tabs_has_seven_members(self):
        """NavTabs 必须有 7 个成员 (MARKET/WATCHLIST/SCREENER/BACKTEST/TASKS/DATA/SETTINGS)。"""
        from ui.app_layout import NavTabs

        assert len(NavTabs) == 7

    def test_nav_tabs_values_are_sequential(self):
        """NavTabs 值必须从 0 开始连续 (NavigationRail selected_index 依赖)。"""
        from ui.app_layout import NavTabs

        values = [int(tab) for tab in NavTabs]
        assert values == [0, 1, 2, 3, 4, 5, 6]


class TestNavOrder:
    """MINOR-10: 导航顺序契约守护 (自选排在行情之后, 设置排在末位)。"""

    def test_nav_tabs_order_matches_requirement(self):
        """DoD: 导航项顺序 = 行情 / 自选 / 选股 / 回测 / 任务 / 数据 / 设置。"""
        from ui.app_layout import NavTabs

        assert [tab.name for tab in NavTabs] == [
            "MARKET",
            "WATCHLIST",
            "SCREENER",
            "BACKTEST",
            "TASKS",
            "DATA",
            "SETTINGS",
        ]


class TestResolveShortcut:
    """MINOR-10: _resolve_shortcut 纯函数契约 (Ctrl+1..7 切页 / Ctrl+F 聚焦导航)。"""

    @staticmethod
    def _event(
        key: str,
        *,
        ctrl: bool = False,
        shift: bool = False,
        alt: bool = False,
        meta: bool = False,
    ) -> ft.KeyboardEvent:
        """构造 ft.KeyboardEvent (name, control, key, shift, ctrl, alt, meta)。"""
        return ft.KeyboardEvent("keydown", cast(Any, None), key, shift, ctrl, alt, meta)

    def test_ctrl_digit_maps_to_tab_action(self):
        """Ctrl+1..7 → "tab:<index>" (index 0-based, 覆盖全部 7 个导航项)。"""
        from ui.app_layout import _resolve_shortcut

        for position in range(1, 8):
            assert _resolve_shortcut(self._event(str(position), ctrl=True)) == f"tab:{position - 1}"

    def test_ctrl_digit_out_of_range_ignored(self):
        """Ctrl+0 / Ctrl+8 超出导航项数量 → None。"""
        from ui.app_layout import _resolve_shortcut

        assert _resolve_shortcut(self._event("0", ctrl=True)) is None
        assert _resolve_shortcut(self._event("8", ctrl=True)) is None

    def test_key_name_variants_normalized(self):
        """跨平台键名变体 Digit3 / Numpad3 归一为同一动作。"""
        from ui.app_layout import _resolve_shortcut

        assert _resolve_shortcut(self._event("Digit3", ctrl=True)) == "tab:2"
        assert _resolve_shortcut(self._event("Numpad3", ctrl=True)) == "tab:2"

    def test_numpad_space_variant_maps_to_tab_action(self):
        """Flutter 上报的小键盘键名带空格 ("Numpad 1".."Numpad 7"), 归一后同样命中导航项。"""
        from ui.app_layout import _resolve_shortcut

        for position in range(1, 8):
            assert _resolve_shortcut(self._event(f"Numpad {position}", ctrl=True)) == f"tab:{position - 1}"

    def test_ctrl_f_maps_to_focus_action(self):
        """Ctrl+F (含 KeyF 变体) → "focus_nav"。"""
        from ui.app_layout import _resolve_shortcut

        assert _resolve_shortcut(self._event("F", ctrl=True)) == "focus_nav"
        assert _resolve_shortcut(self._event("KeyF", ctrl=True)) == "focus_nav"

    def test_modifier_combinations_ignored(self):
        """无 Ctrl / 带 Alt / Meta / Shift 的组合一律忽略 (避免与系统/输入法冲突)。"""
        from ui.app_layout import _resolve_shortcut

        assert _resolve_shortcut(self._event("1")) is None
        assert _resolve_shortcut(self._event("1", ctrl=True, alt=True)) is None
        assert _resolve_shortcut(self._event("1", ctrl=True, meta=True)) is None
        assert _resolve_shortcut(self._event("1", ctrl=True, shift=True)) is None

    def test_non_shortcut_key_ignored(self):
        """非快捷键按键 (如 A / F5 / 空键) → None。"""
        from ui.app_layout import _resolve_shortcut

        assert _resolve_shortcut(self._event("A", ctrl=True)) is None
        assert _resolve_shortcut(self._event("F5", ctrl=True)) is None
        assert _resolve_shortcut(self._event("", ctrl=True)) is None
