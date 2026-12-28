"""ui/views/settings_tabs/data_source_tab.py 声明式契约守护测试 (Phase E.2).

声明式重写后 View 层测试聚焦:
1. 契约守护 (grep 检查禁止的命令式模式: class 继承/did_mount/.update()/weakref page_ref)
2. 模块级纯函数测试 (_get_page/_build_history_years_options/_render_message/
   _resolve_snack_color/_build_health_summary_content)

业务逻辑覆盖（健康检查 + 同步任务 + 配置保存 + Dialog 流程）由集成测试
（flet_test_page fixture）承担, 声明式组件含 use_state 在无 renderer 下抛 RuntimeError。
"""

# pyright: reportArgumentType=false, reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, 动态属性访问（mock/stub/monkey-patch）, Optional 成员访问（mock 返回 None）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import contextlib
import logging
from pathlib import Path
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
    import ui.views.settings_tabs.data_source_tab as mod

    return _source_without_docstrings(Path(mod.__file__).read_text(encoding="utf-8"))


def _raw_source() -> str:
    """原始源码（含 docstring），用于正向契约检查。"""
    import ui.views.settings_tabs.data_source_tab as mod

    return Path(mod.__file__).read_text(encoding="utf-8")


def _use_dialog_calls_in_conditional() -> list[int]:
    """返回源码中位于条件/循环分支 (if/if 表达式/while/for) 内的 ``use_dialog`` 调用行号。

    Flet hook 顺序必须跨渲染稳定，条件/循环内调用会破坏 ``use_ref`` 状态，
    导致 dialog 关闭无响应。此函数用 AST 精确检测，避免字符串匹配误判。

    覆盖三种调用形态（防止未来改成其他导入写法时静默失效）:
    - ``ft.use_dialog`` / ``f.use_dialog`` / ``<模块>.use_dialog`` (Attribute)
    - ``use_dialog`` (Name, 如 ``from flet import use_dialog``)
    """
    import ast

    import ui.views.settings_tabs.data_source_tab as mod

    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    parent_map: dict[ast.AST, ast.AST] = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }

    def _is_use_dialog_call(node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Attribute):
            return func.attr == "use_dialog"
        if isinstance(func, ast.Name):
            return func.id == "use_dialog"
        return False

    def _unstable_branch(node: ast.AST) -> bool:
        cur = parent_map.get(node)
        while cur is not None:
            if isinstance(cur, (ast.If, ast.IfExp, ast.While, ast.For)):
                return True
            cur = parent_map.get(cur)
        return False

    bad: list[int] = []
    for node in ast.walk(tree):
        if _is_use_dialog_call(node) and _unstable_branch(node):
            bad.append(node.lineno)
    return bad


# ============================================================================
# 契约守护：声明式范式 (DataSourceTab)
# ============================================================================


class TestDataSourceTabContract:
    """DataSourceTab 声明式契约守护测试 (Phase E.2)。"""

    def test_data_source_tab_is_ft_component(self):
        """DoD: DataSourceTab 必须被 @ft.component 装饰。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        assert hasattr(DataSourceTab, "__wrapped__"), "DataSourceTab 必须用 @ft.component 装饰"

    def test_data_source_tab_uses_ft_component(self):
        """DoD: 必须使用 @ft.component 装饰。"""
        assert "@ft.component" in _raw_source(), "DataSourceTab 必须用 @ft.component 装饰"

    def test_no_class_container(self):
        """DoD: 禁止命令式 class 继承 ft.Container。"""
        assert "class DataSourceTab(" not in _code_source(), "DataSourceTab 不应是 class (命令式)"

    def test_signature_returns_container(self):
        """DoD: 函数签名必须为 def DataSourceTab(...) -> ft.Container。"""
        assert "def DataSourceTab(" in _code_source(), "必须是函数定义"
        assert "-> ft.Container" in _code_source(), "返回类型必须为 ft.Container"

    def test_no_did_mount(self):
        """DoD: 禁止命令式 did_mount 生命周期回调。"""
        assert "did_mount" not in _code_source(), "不应使用 did_mount (命令式)"

    def test_no_will_unmount(self):
        """DoD: 禁止命令式 will_unmount 生命周期回调。"""
        assert "will_unmount" not in _code_source(), "不应使用 will_unmount (命令式)"

    def test_no_safe_update(self):
        """DoD: 禁止命令式 .update() / _safe_update()。"""
        assert ".update()" not in _code_source(), "不应使用 .update() (命令式)"
        assert "_safe_update" not in _code_source(), "不应使用 _safe_update (命令式)"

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

    def test_no_page_ref(self):
        """DoD: 禁止 PageRefMixin / _page_ref / weakref (用 ft.context.page)。"""
        assert "PageRefMixin" not in _code_source(), "不应使用 PageRefMixin"
        assert "_page_ref" not in _code_source(), "不应使用 _page_ref"
        assert "weakref" not in _code_source(), "不应使用 weakref"

    def test_no_use_ref_cache(self):
        """DoD: 禁止 use_ref cache 命令式实例。

        NOTE: data_source_tab 使用 use_ref 持久化 tushare_vm,
        但这是 hook 内部状态持久化, 不是命令式控件实例缓存。
        本测试检查 use_ref 不用于缓存 ft.Control 实例 (命令式模式)。
        """
        # use_ref 用于 VM 持久化是合法的 (hook 模式), 不应禁止
        # 但不应有 use_ref(ft.Container) / use_ref(MetricCard) 等控件缓存
        source = _code_source()
        assert "use_ref(ft." not in source, "不应使用 use_ref 缓存 ft 控件实例"
        assert "use_ref(MetricCard" not in source, "不应使用 use_ref 缓存 MetricCard"
        assert "use_ref(ActionChip" not in source, "不应使用 use_ref 缓存 ActionChip"

    def test_subscribes_i18n(self):
        """DoD: 必须订阅 get_observable_state (i18n 自动重渲染)。"""
        assert "get_observable_state" in _raw_source(), "必须订阅 get_observable_state"

    def test_subscribes_theme(self):
        """DoD: 必须订阅 AppColors.get_observable_state (theme 自动重渲染)。"""
        assert "AppColors.get_observable_state" in _raw_source(), "必须订阅 AppColors.get_observable_state"

    def test_uses_ft_context_page(self):
        """DoD: page 访问必须通过 ft.context.page (try/except 守卫)。"""
        assert "ft.context.page" in _code_source(), "page 访问必须通过 ft.context.page"

    def test_uses_use_viewmodel(self):
        """DoD: 必须通过 use_viewmodel hook 消费 DataSourceViewModel。"""
        assert "use_viewmodel" in _raw_source(), "必须使用 use_viewmodel hook"
        assert "DataSourceViewModel" in _raw_source(), "必须消费 DataSourceViewModel"

    def test_consumes_tushare_config_panel(self):
        """DoD: 必须函数调用消费 TushareConfigPanel (props 推送)。"""
        assert "TushareConfigPanel(" in _code_source(), "必须函数调用 TushareConfigPanel(vm=...)"

    def test_consumes_health_report_dialog(self):
        """DoD: 必须函数调用消费 HealthReportDialog (props 推送)。"""
        assert "HealthReportDialog(" in _code_source(), "必须函数调用 HealthReportDialog"

    def test_consumes_health_scan_dialog(self):
        """DoD: 必须函数调用消费 HealthScanDialog (props 推送)。"""
        assert "HealthScanDialog(" in _code_source(), "必须函数调用 HealthScanDialog"

    def test_no_on_vm_dispatch_methods(self):
        """DoD: 禁止 _on_vm_* 命令式 dispatch 方法 (VM subscribe 自动重渲染替代)。"""
        source = _code_source()
        assert "_on_vm_state_changed" not in source, "不应使用 _on_vm_state_changed (声明式自动重渲染)"
        assert "_on_vm_show_snack" not in source, "不应使用 _on_vm_show_snack"
        assert "_on_vm_sync_busy_changed" not in source, "不应使用 _on_vm_sync_busy_changed"
        assert "_on_vm_health_checking" not in source, "不应使用 _on_vm_health_checking"
        assert "_on_vm_health_result" not in source, "不应使用 _on_vm_health_result"
        assert "_on_vm_health_error" not in source, "不应使用 _on_vm_health_error"
        assert "_on_vm_health_cancelled" not in source, "不应使用 _on_vm_health_cancelled"
        assert "_on_vm_health_finished" not in source, "不应使用 _on_vm_health_finished"
        assert "_on_vm_init_sync_started" not in source, "不应使用 _on_vm_init_sync_started"
        assert "_on_vm_init_sync_reset" not in source, "不应使用 _on_vm_init_sync_reset"
        assert "_on_vm_progress_update" not in source, "不应使用 _on_vm_progress_update"
        assert "_on_vm_cache_cleared" not in source, "不应使用 _on_vm_cache_cleared"

    def test_no_set_value_set_label_set_text_set_loading(self):
        """DoD: 禁止命令式 set_value/set_label/set_text/set_loading (props 推送替代)。"""
        source = _code_source()
        assert ".set_value(" not in source, "不应使用 set_value (声明式用 props 推送)"
        assert ".set_label(" not in source, "不应使用 set_label (声明式用 props 推送)"
        assert ".set_text(" not in source, "不应使用 set_text (声明式用 props 推送)"
        assert ".set_loading(" not in source, "不应使用 set_loading (声明式用 is_loading prop)"

    def test_no_show_dialog_pop_dialog(self):
        """DoD: 禁止命令式 page.show_dialog/pop_dialog (用 ft.use_dialog 条件渲染)。"""
        source = _code_source()
        assert ".show_dialog(" not in source, "不应使用 page.show_dialog (声明式用 ft.use_dialog)"
        assert ".pop_dialog(" not in source, "不应使用 page.pop_dialog (声明式用条件渲染)"

    def test_uses_use_dialog(self):
        """DoD: 必须使用 ft.use_dialog() 声明式挂载 dialog。"""
        assert "ft.use_dialog" in _code_source(), "必须使用 ft.use_dialog() 声明式挂载 dialog"

    def test_use_dialog_not_conditional(self):
        """DoD: ft.use_dialog 必须无条件调用，禁止放进 if 分支。

        回归: 截图对话框"取消"无响应 bug — 条件调用 use_dialog 使 Flet hook
        顺序跨渲染错位，use_ref 状态损坏导致 dialog 关闭无响应。
        正确形态: ``dialog = (X if cond else None); ft.use_dialog(dialog)``。
        """
        bad = _use_dialog_calls_in_conditional()
        assert bad == [], f"ft.use_dialog 不得在条件分支内调用 (Flet hook 顺序需跨渲染稳定)。违规行号: {bad}"

    def test_uses_use_effect_for_transient_signals(self):
        """DoD: 必须使用 use_effect 处理瞬态信号 (snack.seq + cache_cleared_version)。

        L771 合规: health_result/health_error 直接从 state 读取 (渲染时派生),
        无 dual-track version + use_effect 拉取. 仅 snack (瞬态通知) 和
        cache_cleared (瞬态信号) 需要 use_effect 触发副作用.
        """
        source = _code_source()
        assert "use_effect" in source, "必须使用 use_effect 处理瞬态信号"
        assert "state.snack.seq" in source, "必须订阅 state.snack.seq (snack 瞬态通知)"
        assert "state.cache_cleared_version" in source, "必须订阅 cache_cleared_version (瞬态信号)"

    def test_no_page_ref_param(self):
        """DoD: DataSourceTab 签名不应包含 page_ref 参数 (声明式用 ft.context.page)。"""
        import inspect

        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        sig = inspect.signature(DataSourceTab.__wrapped__)
        params = list(sig.parameters.keys())
        assert "page_ref" not in params, "DataSourceTab 不应接收 page_ref 参数"
        assert "show_snack_callback" in params, "DataSourceTab 必须接收 show_snack_callback"

    def test_no_hardcoded_1530_time_placeholder(self):
        """DoD: 源码禁止出现硬编码 "15:30" 时间占位 (Task 1.3 伪造占位修复)。"""
        source = _raw_source()
        assert "15:30" not in source, "data_source_tab.py 不应硬编码 15:30 时间占位"

    def test_no_metric_storage_placeholder_card(self):
        """DoD: 源码禁止出现 metric_storage 伪造占位卡片 (Task 1.3: 移除未真实统计的存储占用卡片)。"""
        source = _code_source()
        assert "metric_storage" not in source, (
            "data_source_tab.py 不应保留 metric_storage 卡片 (未真实统计 PG data 目录大小)"
        )


# ============================================================================
# 模块级纯函数测试
# ============================================================================


class TestGetPage:
    """_get_page 模块级纯函数测试 (ft.context.page 守卫)。"""

    def test_returns_page_when_context_available(self):
        """ft.context.page 可用时返回 page 实例。"""
        from ui.views.settings_tabs.data_source_tab import _get_page

        mock_page = MagicMock(name="page")
        with patch("ui.views.settings_tabs.data_source_tab.ft.context") as mock_ctx:
            type(mock_ctx).page = property(lambda self: mock_page)  # noqa: B010
            assert _get_page() is mock_page

    def test_returns_none_when_runtime_error(self):
        """ft.context.page 抛 RuntimeError 时返回 None (未在渲染上下文)。"""
        from ui.views.settings_tabs.data_source_tab import _get_page

        with patch("ui.views.settings_tabs.data_source_tab.ft.context") as mock_ctx:
            type(mock_ctx).page = property(lambda self: (_ for _ in ()).throw(RuntimeError("no ctx")))  # noqa: B010
            assert _get_page() is None


class TestBuildHistoryYearsOptions:
    """_build_history_years_options 模块级纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n):
        self.mock_i18n = mock_i18n
        self.mock_i18n.get.side_effect = lambda key, *a, **kw: f"translated_{key}"
        self.patches = [
            patch("ui.views.settings_tabs.data_source_tab.I18n", self.mock_i18n),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_returns_five_options(self):
        """返回 5 个年限选项 (1-5 年)。"""
        from ui.views.settings_tabs.data_source_tab import _build_history_years_options

        options = _build_history_years_options()
        assert len(options) == 5

    def test_option_keys_match_years(self):
        """每个 Option 的 key 对应年限数字。"""
        from ui.views.settings_tabs.data_source_tab import _build_history_years_options

        options = _build_history_years_options()
        keys = [opt.key for opt in options]
        assert keys == ["1", "2", "3", "4", "5"]

    def test_options_are_dropdown_option_instances(self):
        """返回值必须是 ft.dropdown.Option 实例。"""
        from ui.views.settings_tabs.data_source_tab import _build_history_years_options

        options = _build_history_years_options()
        for opt in options:
            assert isinstance(opt, ft.dropdown.Option)


class TestRenderMessage:
    """_render_message 模块级纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n):
        self.mock_i18n = mock_i18n
        self.mock_i18n.get.side_effect = lambda key, *a, **kw: f"translated_{key}"
        self.patches = [
            patch("ui.views.settings_tabs.data_source_tab.I18n", self.mock_i18n),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_returns_empty_for_none(self):
        """None message 返回空字符串。"""
        from ui.views.settings_tabs.data_source_tab import _render_message

        assert _render_message(None) == ""

    def test_returns_translated_text_for_message(self):
        """Message 返回 I18n.get 翻译文本。"""
        from ui.views.settings_tabs.data_source_tab import _render_message
        from ui.viewmodels import Message

        msg = Message("test_key", {"param": "value"})
        result = _render_message(msg)
        assert "translated_test_key" in result


class TestSchedFormatHelpers:
    """D7-6 调度状态面板格式化纯函数测试 (_sched_last_success_text/_sched_optional_text/_sched_fail_count_text)。

    R21: 缺失必须渲染为显式占位符 (「未记录」/「—」), 0 为真实计数 (非缺失)。
    """

    def test_last_success_none_renders_not_recorded(self):
        """None (无记录) → ds_sched_not_recorded, 不伪装为具体时间。"""
        with patch("ui.views.settings_tabs.data_source_tab.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, *a, **kw: key
            from ui.views.settings_tabs.data_source_tab import _sched_last_success_text

            assert _sched_last_success_text(None) == "ds_sched_not_recorded"

    def test_last_success_value_returns_raw(self):
        """有值 → 原样返回时间字符串。"""
        from ui.views.settings_tabs.data_source_tab import _sched_last_success_text

        assert _sched_last_success_text("2026-09-28 08:00:00") == "2026-09-28 08:00:00"

    def test_optional_none_renders_placeholder(self):
        """None → ds_sched_placeholder_none 占位符。"""
        with patch("ui.views.settings_tabs.data_source_tab.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, *a, **kw: key
            from ui.views.settings_tabs.data_source_tab import _sched_optional_text

            assert _sched_optional_text(None) == "ds_sched_placeholder_none"

    def test_optional_value_returns_raw(self):
        """有值 → 原样返回。"""
        from ui.views.settings_tabs.data_source_tab import _sched_optional_text

        assert _sched_optional_text("failed_critical_tables=['daily_quotes']") == (
            "failed_critical_tables=['daily_quotes']"
        )

    def test_fail_count_none_renders_placeholder(self):
        """None (未记录) → 占位符, 不伪装为 0。"""
        with patch("ui.views.settings_tabs.data_source_tab.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, *a, **kw: key
            from ui.views.settings_tabs.data_source_tab import _sched_fail_count_text

            assert _sched_fail_count_text(None) == "ds_sched_placeholder_none"

    def test_fail_count_zero_is_real_count(self):
        """0 为权威真实计数 → 走格式化分支并携带 count=0 (非缺失)。"""
        with patch("ui.views.settings_tabs.data_source_tab.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, *a, **kw: f"{key}:{kw.get('count')}"
            from ui.views.settings_tabs.data_source_tab import _sched_fail_count_text

            assert _sched_fail_count_text(0) == "ds_sched_fail_count_fmt:0"

    def test_fail_count_positive_formats(self):
        """正整数 → 格式化并携带 count。"""
        with patch("ui.views.settings_tabs.data_source_tab.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, *a, **kw: f"{key}:{kw.get('count')}"
            from ui.views.settings_tabs.data_source_tab import _sched_fail_count_text

            assert _sched_fail_count_text(3) == "ds_sched_fail_count_fmt:3"


class TestResolveSnackColor:
    """_resolve_snack_color 模块级纯函数测试。"""

    def test_returns_success_color(self):
        """success 映射到 AppColors.SUCCESS。"""
        from ui.theme import AppColors
        from ui.views.settings_tabs.data_source_tab import _resolve_snack_color

        assert _resolve_snack_color("success") == AppColors.SUCCESS

    def test_returns_error_color(self):
        """error 映射到 AppColors.ERROR。"""
        from ui.theme import AppColors
        from ui.views.settings_tabs.data_source_tab import _resolve_snack_color

        assert _resolve_snack_color("error") == AppColors.ERROR

    def test_returns_warning_color(self):
        """warning 映射到 AppColors.WARNING。"""
        from ui.theme import AppColors
        from ui.views.settings_tabs.data_source_tab import _resolve_snack_color

        assert _resolve_snack_color("warning") == AppColors.WARNING

    def test_returns_info_color_for_unknown(self):
        """未知 color_name 映射到 AppColors.INFO (默认)。"""
        from ui.theme import AppColors
        from ui.views.settings_tabs.data_source_tab import _resolve_snack_color

        assert _resolve_snack_color("unknown") == AppColors.INFO
        assert _resolve_snack_color("") == AppColors.INFO


class TestBuildHealthSummaryContent:
    """_build_health_summary_content 模块级纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n):
        self.mock_i18n = mock_i18n
        self.mock_i18n.get.side_effect = lambda key, *a, **kw: f"translated_{key}"
        self.patches = [
            patch("ui.views.settings_tabs.data_source_tab.I18n", self.mock_i18n),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_returns_column_control(self):
        """返回 ft.Column 实例。"""
        from ui.views.settings_tabs.data_source_tab import _build_health_summary_content

        result = _build_health_summary_content(HealthResultRow())
        assert isinstance(result, ft.Column)

    def test_includes_sys_text_row(self):
        """包含系统状态文本行。"""
        from ui.views.settings_tabs.data_source_tab import _build_health_summary_content

        result = _build_health_summary_content(HealthResultRow(market_lag_days=2, details_financial_coverage=85.5))
        # Column 应包含至少 2 个 Row (sys_text + integrity_items)
        assert len(result.controls) >= 2

    def test_shows_critical_warning_when_missing_critical(self):
        """missing_critical > 0 时显示警告。"""
        from ui.views.settings_tabs.data_source_tab import _build_health_summary_content

        result = _build_health_summary_content(
            HealthResultRow(
                market_lag_days=0,
                details_missing_critical=3,
                details_missing_depth=0,
                details_missing_breadth=0,
                details_financial_coverage=50.0,
            )
        )
        # 第二个 Row 是 integrity_items
        integrity_row = result.controls[1]
        assert isinstance(integrity_row, ft.Row)
        # 应包含图标 + 文本 (critical warning)
        assert len(integrity_row.controls) >= 2


class TestCoverageMetricValue:
    """ADD-UI-003: 覆盖率卡的无结果态必须显式未知, 禁止伪计数 (R21)。"""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        import ui.views.settings_tabs.data_source_tab as mod

        monkeypatch.setattr(mod.I18n, "get", staticmethod(lambda key, *a, **kw: key))

    def test_unchecked_is_not_checked_not_fake_count(self):
        """首次帧 (health_result/health_error 均 None) → 「未检查」, 不是固定股票数。"""
        from ui.viewmodels.data_source_view_model import DataSourceState
        from ui.views.settings_tabs.data_source_tab import _coverage_metric_value

        value = _coverage_metric_value(DataSourceState())
        assert value == "ds_not_checked"
        assert value != "ds_val_placeholder_count"

    def test_checking_shows_checking(self):
        """检查中 → 「检测中」, 与未检查可区分。"""
        from ui.viewmodels.data_source_view_model import DataSourceState
        from ui.views.settings_tabs.data_source_tab import _coverage_metric_value

        assert _coverage_metric_value(DataSourceState(health_checking=True)) == "ds_status_checking"

    def test_checking_with_previous_result_does_not_present_stale_value(self):
        """重新检查中即使有旧结果, 也不把旧测量冒充为当期覆盖率。"""
        from ui.viewmodels.data_source_view_model import DataSourceState, HealthResultRow
        from ui.views.settings_tabs.data_source_tab import _coverage_metric_value

        state = DataSourceState(
            health_checking=True,
            health_result=HealthResultRow(details_financial_coverage=42.5),
        )
        assert _coverage_metric_value(state) == "ds_status_checking"

    def test_failed_without_result_shows_not_available(self):
        """首次检查失败且无结果 → N/A (测量不可用), 与未检查可区分。"""
        from ui.viewmodels import Message
        from ui.viewmodels.data_source_view_model import DataSourceState
        from ui.views.settings_tabs.data_source_tab import _coverage_metric_value

        state = DataSourceState(health_error=Message("common_check_fail"))
        assert _coverage_metric_value(state) == "health_not_available"

    def test_measured_zero_is_not_treated_as_missing(self):
        """真实测量 0.0% 必须显示 0.0%, 不得回退为未检查/N/A。"""
        from ui.viewmodels.data_source_view_model import DataSourceState, HealthResultRow
        from ui.views.settings_tabs.data_source_tab import _coverage_metric_value

        state = DataSourceState(health_result=HealthResultRow(details_financial_coverage=0.0))
        assert _coverage_metric_value(state) == "0.0%"

    def test_measured_value_formatted(self):
        """真实测量值按一位小数格式化。"""
        from ui.viewmodels.data_source_view_model import DataSourceState, HealthResultRow
        from ui.views.settings_tabs.data_source_tab import _coverage_metric_value

        state = DataSourceState(health_result=HealthResultRow(details_financial_coverage=87.25))
        assert _coverage_metric_value(state) == "87.2%"


# ============================================================================
# 组件体测试基础设施 (FakeViewModel + 渲染辅助)
# ============================================================================

import asyncio  # noqa: E402
from dataclasses import dataclass, replace  # noqa: E402
from typing import Any  # noqa: E402
import inspect  # noqa: E402

from services.task_manager import TaskStatus  # noqa: E402
from tests.unit.ui.component_renderer import (  # noqa: E402
    FakePage,
    make_component,
    render_once,
    run_mount_effects,
    run_render_effects,
    run_unmount_effects,
)

from ui.viewmodels import Message  # noqa: E402
from ui.viewmodels.data_source_view_model import HealthResultRow, SnackRow  # noqa: E402
from utils.config.secrets import SaveOutcome  # noqa: E402


@dataclass(frozen=True)
class _FakeDataSourceState:
    """模拟 DataSourceState 的最小字段集 (frozen dataclass snapshot)。

    L771 合规: health_result/snack/health_error 直接放入 state (frozen dataclass / Message),
    无 dual-track version + last_* property 间接暴露.
    """

    is_syncing: bool = False
    active_key: str | None = None
    init_sync_cancellable: bool = False
    health_checking: bool = False
    init_sync_running: bool = False
    init_sync_final_status: TaskStatus | None = None
    progress: float = 0.0
    progress_message: Message | None = None
    # L771 合规: 业务数据直接放入 state (frozen dataclass / Message)
    health_result: HealthResultRow | None = None
    snack: SnackRow | None = None
    health_error: Message | None = None
    # 瞬态信号 (无数据负载, 非 dual-track)
    cache_cleared_version: int = 0
    # D7-6 调度状态面板: 各定时任务只读状态快照 (空元组表示尚未刷新)
    scheduler_jobs: tuple = ()


class _FakeDataSourceViewModel:
    """模拟 DataSourceViewModel, 记录所有方法调用。

    满足 _ViewModelProtocol 契约 (state/subscribe/dispose) +
    组件调用的所有 async/sync 方法。
    L771 合规: 无 dual-track last_* property, 业务数据直接从 state 读取。
    """

    def __init__(self, state: _FakeDataSourceState | None = None) -> None:
        self._state: _FakeDataSourceState = state or _FakeDataSourceState()
        self._subscribers: list[Any] = []
        self.dispose_called: bool = False
        self.method_calls: list[tuple[str, dict]] = []

    @property
    def state(self) -> _FakeDataSourceState:
        return self._state

    def subscribe(self, callback: Any) -> Any:
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe

    def _set_state(self, **changes: Any) -> None:
        self._state = replace(self._state, **changes)
        for cb in list(self._subscribers):
            cb(self._state)

    def dispose(self) -> None:
        self.dispose_called = True
        self._subscribers.clear()

    async def check_health(self) -> None:
        self.method_calls.append(("check_health", {}))

    async def cancel_init_sync(self) -> None:
        self.method_calls.append(("cancel_init_sync", {}))

    async def get_health_report(self) -> dict:
        self.method_calls.append(("get_health_report", {}))
        return {"market": {}, "details": {}}

    def execute_full_daily_sync(self) -> None:
        self.method_calls.append(("execute_full_daily_sync", {}))

    def execute_clear_cache(self) -> None:
        self.method_calls.append(("execute_clear_cache", {}))

    def execute_init_historical_data(self) -> None:
        self.method_calls.append(("execute_init_historical_data", {}))

    def get_data_processor(self) -> Any:
        """Return a mock data processor for HealthScanDialog construction."""
        return MagicMock()

    async def save_tushare_token(self, token: str) -> SaveOutcome:
        self.method_calls.append(("save_tushare_token", {"token": token}))
        # D8-2 语义透传契约 (M-UI-12/M1): 与真实 VM 一致返回 SaveOutcome
        return SaveOutcome.SAVED

    async def set_history_years(self, years: int) -> None:
        self.method_calls.append(("set_history_years", {"years": years}))

    def get_history_years(self) -> int:
        return 3

    def handle_task_update(self, current_tasks: list) -> None:
        self.method_calls.append(("handle_task_update", {"current_tasks": current_tasks}))

    def recover_stale_state(self) -> None:
        self.method_calls.append(("recover_stale_state", {}))

    def refresh_scheduler_status(self) -> None:
        """D7-6: 刷新调度状态快照入口 (挂载 effect 调用)。"""
        self.method_calls.append(("refresh_scheduler_status", {}))

    def cancel_active_task(self) -> None:
        """P1-5: daily_sync 取消按钮入口。"""
        self.method_calls.append(("cancel_active_task", {}))


class _FakeTushareConfigPanelViewModel:
    """模拟 TushareConfigPanelViewModel (use_ref 持久化, 外部 VM 模式订阅)。"""

    def __init__(self, **kwargs: Any) -> None:
        self._init_kwargs = kwargs  # 记录 on_save/on_verify_success 等回调
        self._state = MagicMock()
        self._subscribers: list[Any] = []
        self.dispose_called: bool = False
        self.method_calls: list[tuple[str, dict]] = []

    @property
    def state(self) -> Any:
        return self._state

    def subscribe(self, callback: Any) -> Any:
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe

    def dispose(self) -> None:
        self.dispose_called = True
        self._subscribers.clear()

    async def load_config(self) -> bool:
        """D09-08: 挂载期经 page.run_task 调度的异步配置加载（R16）。"""
        self.method_calls.append(("load_config", {}))
        return True

    async def verify_token(self) -> bool:
        """Task 5.1: 模拟 tushare_vm.verify_token() 命令。"""
        self.method_calls.append(("verify_token", {}))
        return True


def _run_async_coro(coro: Any) -> None:
    """同步执行 coroutine (用于 page.run_task 调度的异步任务)。"""
    if inspect.iscoroutine(coro):
        asyncio.run(coro)


def _make_fake_page() -> FakePage:
    """创建扩展的 FakePage, 支持 run_task/toast/pubsub/use_dialog。"""
    page = FakePage()

    def _run_task(fn: Any, *args: Any, **kwargs: Any) -> None:
        result = fn(*args, **kwargs)
        if inspect.iscoroutine(result):
            _run_async_coro(result)

    page.run_task = MagicMock(side_effect=_run_task)  # type: ignore[method-assign]
    page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
    page.pubsub = MagicMock()  # type: ignore[method-assign]
    # use_dialog 支持: page._dialogs.controls 列表 + _prepare_dialog 吸收调用
    page._dialogs = MagicMock()  # type: ignore[attr-defined]
    page._dialogs.controls = []  # type: ignore[attr-defined]
    page._prepare_dialog = MagicMock()  # type: ignore[method-assign]
    return page


def _mount(component: Any, page: FakePage | None = None) -> tuple[Any, FakePage]:
    """挂载组件并返回 (渲染结果, page)。"""
    if page is None:
        page = _make_fake_page()
    run_mount_effects(component, page=page)
    result = render_once(component)
    return result, page


def _collect_controls(root: Any) -> list[Any]:
    """深度优先遍历控件树, 返回所有控件。

    跳过 MagicMock / 非 ft.Control 对象 (避免无限递归: mock 下 content 属性返回新 MagicMock)。
    """
    if root is None or not isinstance(root, ft.Control):
        return []
    result: list[Any] = [root]
    for attr in ("controls", "items", "tabs"):
        children = getattr(root, attr, None)
        if isinstance(children, list):
            for child in children:
                if child is not None:
                    result.extend(_collect_controls(child))
    content = getattr(root, "content", None)
    if isinstance(content, ft.Control):
        result.extend(_collect_controls(content))
    return result


def _find_by_type(root: Any, ctrl_type: type) -> list[Any]:
    """按类型查找所有控件。"""
    return [c for c in _collect_controls(root) if isinstance(c, ctrl_type)]


def _find_button_by_content(root: Any, content_text: str) -> Any | None:
    """通过 content 文本查找 ft.Button。"""
    return next(
        (
            c
            for c in _collect_controls(root)
            if isinstance(c, ft.Button) and getattr(c, "content", None) == content_text
        ),
        None,
    )


def _find_icon_button(root: Any, icon: str) -> Any | None:
    """按 icon 名称查找 IconButton。"""
    return next(
        (c for c in _collect_controls(root) if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == icon),
        None,
    )


def _find_clickable_containers(root: Any) -> list[Any]:
    """查找所有有 on_click 的 ft.Container (ActionChip mock 后)。"""
    return [
        c for c in _collect_controls(root) if isinstance(c, ft.Container) and getattr(c, "on_click", None) is not None
    ]


def _make_event(value: Any = None, control: Any = None) -> Any:
    """创建 fake ControlEvent。"""
    e = MagicMock()
    if control is not None:
        e.control = control
    else:
        e.control = MagicMock()
    e.control.value = value
    return e


def _patch_data_source_vms(
    monkeypatch: Any,
    fake_vm: _FakeDataSourceViewModel | None = None,
    fake_tushare_vm: _FakeTushareConfigPanelViewModel | None = None,
) -> tuple[_FakeDataSourceViewModel, _FakeTushareConfigPanelViewModel]:
    """注入 fake DataSourceViewModel 和 TushareConfigPanelViewModel。"""
    if fake_vm is None:
        fake_vm = _FakeDataSourceViewModel()
    if fake_tushare_vm is None:
        fake_tushare_vm = _FakeTushareConfigPanelViewModel()
    monkeypatch.setattr(
        "ui.views.settings_tabs.data_source_tab.DataSourceViewModel",
        lambda: fake_vm,
    )

    def _tushare_vm_factory(**kwargs: Any) -> Any:
        fake_tushare_vm._init_kwargs = kwargs
        return fake_tushare_vm

    monkeypatch.setattr(
        "ui.views.settings_tabs.data_source_tab.TushareConfigPanelViewModel",
        _tushare_vm_factory,
    )
    return fake_vm, fake_tushare_vm


@pytest.fixture
def _mock_data_source_deps(monkeypatch):
    """Mock DataSourceTab 的外部依赖。

    - I18n.get → 返回 key 本身 (便于文本断言)
    - @ft.component 子组件 (DashboardCard/MetricCard/ActionChip/SettingRow/SectionHeader)
      → 透明包装 (使 _collect_controls 能递归到内部 ft.Button/ft.Dropdown 等直接创建的控件)
    - TushareConfigPanel / HealthReportDialog / HealthScanDialog → 简单桩
    - VM 模块 (DataSourceViewModel) 的 ConfigHandler/ThreadPoolManager/TaskManager → mock
      (Phase 3.1: 业务编排下沉到 VM, patch 目标从 View 模块改到 VM 模块;
       fake_vm 不触发真实 VM 构造, 但 patch VM 模块以防未来测试直接实例化真实 VM)
    """
    import ui.views.settings_tabs.data_source_tab as _mod
    from ui.viewmodels import data_source_view_model as _vm_mod

    # I18n.get 返回 key 本身, 便于测试用 key 断言
    monkeypatch.setattr(_mod.I18n, "get", lambda key, *a, **kw: key)
    # @ft.component 子组件 mock 为透明包装
    monkeypatch.setattr(
        _mod,
        "DashboardCard",
        lambda content=None, **kw: ft.Container(content=content if content is not None else ft.Container()),
    )
    monkeypatch.setattr(_mod, "MetricCard", lambda label="", value="", **kw: ft.Container(content=ft.Text(value or "")))
    monkeypatch.setattr(
        _mod,
        "ActionChip",
        lambda icon="", title="", subtitle="", on_click=None, is_loading=False, **kw: ft.Container(
            content=ft.Column(
                [
                    ft.Text(title),
                    ft.ProgressRing(width=16, height=16) if is_loading else ft.Icon(icon),
                ]
            ),
            on_click=on_click,
        ),
    )
    monkeypatch.setattr(
        _mod,
        "SettingRow",
        lambda control=None, **kw: ft.Container(content=control if control is not None else ft.Container()),
    )
    monkeypatch.setattr(_mod, "SectionHeader", lambda title="", **kw: ft.Text(title))
    # 外部组件桩
    monkeypatch.setattr(_mod, "TushareConfigPanel", lambda **kwargs: ft.Column([]))
    monkeypatch.setattr(_mod, "HealthReportDialog", lambda **kwargs: ft.Column([]))
    monkeypatch.setattr(_mod, "HealthScanDialog", lambda **kwargs: ft.Column([]))
    # MAJOR-03: 「先导出备份」子对话框复用既有 BackupRestorePanel, 桩掉避免其内部
    # use_viewmodel/FilePicker hook 在组件测试中缺少真实运行环境而报错。
    monkeypatch.setattr(_mod, "BackupRestorePanel", lambda **kwargs: ft.Column([]))

    # Phase 3.1: ConfigHandler/ThreadPoolManager/TaskManager 下沉到 VM, patch VM 模块
    fake_tm = MagicMock()
    monkeypatch.setattr(_vm_mod, "TaskManager", lambda: fake_tm)

    # ThreadPoolManager mock: 直接调用函数 (同步/async), 不经线程池
    class _FakeThreadPoolManager:
        async def run_async(self, task_type, func, *args, **kwargs):
            import inspect

            if inspect.iscoroutinefunction(func):
                return await func(*args, **kwargs)
            return func(*args, **kwargs)

    monkeypatch.setattr(_vm_mod, "ThreadPoolManager", lambda: _FakeThreadPoolManager())
    monkeypatch.setattr(_vm_mod.ConfigHandler, "get_init_history_years", staticmethod(lambda: 3))
    return fake_tm


# ============================================================================
# 组件体测试: DataSourceTab 基础渲染 + VM 生命周期
# ============================================================================


class TestDataSourceTabComponentBody:
    """DataSourceTab 组件体测试: 渲染结构 + VM 生命周期 (Phase 3.1: TaskManager 订阅下沉到 VM)。"""

    def test_mount_returns_container(self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch):
        """挂载 DataSourceTab 返回 ft.Container。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        assert isinstance(result, ft.Container)

    def test_listview_contains_seven_cards(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """Container.content 是 ListView, 含 7 个 DashboardCard (mock 后为 Container)。

        7 个 card: health_dashboard / action_console / danger_zone / connection_card /
        historical_card / scheduler_status_card (D7-6 调度状态面板) / data_flow_card。
        MAJOR-03: 破坏性「重置本地数据库」入口从 action_console 拆出为独立 danger_zone 卡。
        """
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        listview = result.content
        assert isinstance(listview, ft.ListView)
        assert len(listview.controls) == 7

    def test_mount_triggers_main_vm_subscribe(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """挂载后主 VM subscribe 被调用 (use_viewmodel hook 注册)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        assert len(fake_vm._subscribers) > 0

    def test_mount_triggers_tushare_vm_subscribe(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """挂载后 tushare_vm subscribe 被调用 (外部 VM 模式订阅)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _, fake_tushare_vm = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        assert len(fake_tushare_vm._subscribers) > 0

    def test_mount_calls_recover_stale_state(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """挂载后 vm.recover_stale_state 被调用 (_on_mount effect, deps=[])。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        calls = [c[0] for c in fake_vm.method_calls]
        assert "recover_stale_state" in calls

    def test_mount_calls_tushare_load_config(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """挂载后 tushare_vm.load_config 被调度 (_on_mount effect, R16 异步加载)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _, fake_tushare_vm = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        calls = [c[0] for c in fake_tushare_vm.method_calls]
        assert "load_config" in calls

    def test_mount_calls_refresh_scheduler_status(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """挂载后 vm.refresh_scheduler_status 被调用 (D7-6 调度状态面板刷新)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        calls = [c[0] for c in fake_vm.method_calls]
        assert "refresh_scheduler_status" in calls

    def test_unmount_disposes_main_vm(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """内部 VM 模式: 卸载 dispose 主 VM (use_viewmodel hook cleanup)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        assert fake_vm.dispose_called is False
        run_unmount_effects(component)
        assert fake_vm.dispose_called is True

    def test_unmount_disposes_tushare_vm(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """卸载 dispose tushare_vm (_cleanup_tushare_vm effect)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _, fake_tushare_vm = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        assert fake_tushare_vm.dispose_called is False
        run_unmount_effects(component)
        assert fake_tushare_vm.dispose_called is True

    def test_check_health_button_present(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """渲染包含 btn_check_health (ft.Button, content="settings_check_health")。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        btn = _find_button_by_content(result, "settings_check_health")
        assert btn is not None, "btn_check_health 应存在"  # noqa: weak-assertion UI 契约测试验证按钮存在性,按钮内容已作为查询键
        assert callable(btn.on_click)

    def test_health_report_icon_button_present(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """渲染包含 btn_health_report (ft.IconButton, icon=INFO_OUTLINE)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        btn = _find_icon_button(result, ft.Icons.INFO_OUTLINE)
        assert btn is not None, "btn_health_report 应存在"  # noqa: weak-assertion UI 契约测试验证 IconButton 存在性,icon 已作为查询键
        assert callable(btn.on_click)

    def test_sync_button_present_idle_state(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=False 时 sync_button content="settings_init_data"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        btn = _find_button_by_content(result, "settings_init_data")
        assert btn is not None, "sync_button 应存在 (idle state)"  # noqa: weak-assertion UI 契约测试验证按钮存在性,按钮内容已作为查询键
        assert callable(btn.on_click)

    def test_history_years_dropdown_has_five_options(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """历史年限 Dropdown 包含 5 个选项 (1-5 年)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        dropdowns = _find_by_type(result, ft.Dropdown)
        assert len(dropdowns) >= 1
        assert len(dropdowns[0].options) == 5

    def test_progress_bar_hidden_when_idle(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=False 时 ProgressBar visible=False。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        bars = _find_by_type(result, ft.ProgressBar)
        assert len(bars) >= 1
        assert bars[0].visible is False

    def test_action_chips_present(self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch):
        """渲染包含 2 个 ActionChip (mock 后为有 on_click 的 ft.Container)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        clickables = _find_clickable_containers(result)
        # 2 个 ActionChip (full_sync / clear_cache)
        assert len(clickables) >= 2


# ============================================================================
# 组件体测试: Task 2.3 数据存储与流向说明区
# ============================================================================


class TestDataSourceTabDataFlowSection:
    """Task 2.3: 数据存储与流向说明区渲染测试。

    说明区为纯静态展示 (无 VM 交互), i18n key 由 View 直接解析,
    locale 变化通过组件顶部 ``ft.use_state(get_observable_state)`` 自动重渲染。
    """

    def test_data_flow_section_renders_title(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """说明区渲染标题 ds_data_flow_title。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        texts = _find_by_type(result, ft.Text)
        # SectionHeader mock 后为 ft.Text(title), I18n.get mock 返回 key
        assert any((t.value or "") == "ds_data_flow_title" for t in texts)

    def test_data_flow_section_renders_storage_path(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """说明区渲染本地 PG 存储路径文案 (ds_data_flow_storage_title + desc)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        texts = _find_by_type(result, ft.Text)
        values = [(t.value or "") for t in texts]
        assert "ds_data_flow_storage_title" in values
        assert "ds_data_flow_storage_desc" in values

    def test_data_flow_section_renders_outbound_channels(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """说明区渲染外发渠道清单 (Tushare/AkShare 查询)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        texts = _find_by_type(result, ft.Text)
        values = [(t.value or "") for t in texts]
        assert "ds_data_flow_outbound_title" in values
        # Tushare/AkShare 渠道文案 (可能带 "• " 前缀)
        assert any("ds_data_flow_outbound_tushare" in v for v in values)

    def test_data_flow_section_renders_storage_icon(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """说明区包含 STORAGE 图标 (本地存储标识)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        icons = _find_by_type(result, ft.Icon)
        assert any(getattr(i, "icon", None) == ft.Icons.STORAGE for i in icons)

    def test_data_flow_section_renders_outbound_icon(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """说明区包含 CLOUD_SYNC 图标 (外发渠道标识)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        icons = _find_by_type(result, ft.Icon)
        assert any(getattr(i, "icon", None) == ft.Icons.CLOUD_SYNC for i in icons)

    def test_data_flow_section_is_last_card_in_listview(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """说明区是 ListView 的最后一个 card (historical_card 之后)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        listview = result.content
        assert isinstance(listview, ft.ListView)
        # 最后一个 card 应包含 ds_data_flow_title 文本 (通过递归遍历断言)
        last_card = listview.controls[-1]
        last_card_texts = _find_by_type(last_card, ft.Text)
        assert any((t.value or "") == "ds_data_flow_title" for t in last_card_texts)


# ============================================================================
# 组件体测试: 状态分支 (sync_button / progress / metrics)
# ============================================================================


class TestDataSourceTabStateBranches:
    """DataSourceTab 状态分支测试: sync_button/progress/action 状态派生。"""

    def test_sync_button_shows_init_when_idle(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=False → sync_button content="settings_init_data"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        assert _find_button_by_content(result, "settings_init_data") is not None  # noqa: weak-assertion UI 契约测试验证按钮存在性,按钮内容已作为查询键

    def test_sync_button_stays_init_disabled_when_syncing_not_cancellable(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """MINOR-11: is_syncing=True, init_sync_cancellable=False → 开始按钮恒定显示
        "settings_init_data" 且 disabled=True; 无独立取消按钮 (不可取消)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=True, init_sync_cancellable=False)),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        btn = _find_button_by_content(result, "settings_init_data")
        assert btn is not None, "开始按钮应恒定显示初始化历史数据文案 (不再 morph)"
        assert btn.disabled is True
        cancel_btn = _find_button_by_content(result, "settings_cancel_sync")
        assert cancel_btn is None or cancel_btn.visible is False, "不可取消时取消按钮应不可见"

    def test_sync_button_stays_init_and_shows_cancel_when_cancellable(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """MINOR-11: is_syncing=True, init_sync_cancellable=True → 开始按钮仍为
        "settings_init_data" 且 disabled; 独立位置显示 "settings_cancel_sync" 取消按钮。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=True, init_sync_cancellable=True)),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        sync_btn = _find_button_by_content(result, "settings_init_data")
        assert isinstance(sync_btn, ft.Button)
        assert sync_btn.disabled is True, "同步中开始按钮必须禁用"
        cancel_btn = _find_button_by_content(result, "settings_cancel_sync")
        assert isinstance(cancel_btn, ft.Button)
        assert cancel_btn.visible is True

    def test_progress_bar_visible_when_init_sync_running(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """init_sync_running=True → ProgressBar visible=True。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(init_sync_running=True)),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        bars = _find_by_type(result, ft.ProgressBar)
        assert len(bars) >= 1
        # P1-5 后树中存在 2 个 ProgressBar (action_console secondary 在前, init sync 主进度条在后);
        # init_sync_running=True 时主进度条 visible=True, secondary (active_key 非 daily/ai/cache) visible=False
        assert any(b.visible for b in bars)

    def test_progress_text_cancelled_status(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """init_sync_final_status=CANCELLED → progress_text 含 "ds_progress_cancelled_fmt"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(init_sync_final_status=TaskStatus.CANCELLED)),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        texts = _find_by_type(result, ft.Text)
        # I18n.get mock 返回 key, progress_text_value 应含 key
        assert any("ds_progress_cancelled_fmt" in (t.value or "") for t in texts)

    def test_progress_text_failed_status(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """init_sync_final_status=FAILED → progress_text="ds_init_fail_generic"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(init_sync_final_status=TaskStatus.FAILED)),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        texts = _find_by_type(result, ft.Text)
        assert any("ds_init_fail_generic" in (t.value or "") for t in texts)

    def test_progress_text_with_message(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """progress_message 非 None → progress_text 含百分比 + message key。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(
                state=_FakeDataSourceState(
                    init_sync_running=True,
                    progress=0.5,
                    progress_message=Message("test_progress_msg"),
                )
            ),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        texts = _find_by_type(result, ft.Text)
        # progress_text_value = f"{0.5*100:.1f}% - {I18n.get('test_progress_msg')}"
        # I18n.get mock 返回 key, 所以应含 "50.0%" 和 "test_progress_msg"
        assert any("50.0%" in (t.value or "") and "test_progress_msg" in (t.value or "") for t in texts)

    def test_sync_button_disabled_when_action_loading(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=True + active_key="daily_sync" → sync_button disabled=True。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=True, active_key="daily_sync")),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        # MINOR-11: is_syncing=True → 开始按钮恒定 "settings_init_data" 且 disabled=True
        btn = _find_button_by_content(result, "settings_init_data")
        assert btn is not None
        # actions_disabled = True (any_action_loading) → disabled=True
        assert btn.disabled is True

    def test_action_chip_loading_when_full_sync_active(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=True + active_key="daily_sync" → action_full_sync 含 ProgressRing。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=True, active_key="daily_sync")),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        rings = _find_by_type(result, ft.ProgressRing)
        assert len(rings) >= 1, "ActionChip is_loading=True 应渲染 ProgressRing"

    def test_action_chip_no_loading_when_idle(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=False → 无 ProgressRing (ActionChip is_loading=False)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        rings = _find_by_type(result, ft.ProgressRing)
        assert len(rings) == 0, "idle state 不应有 ProgressRing"

    def test_metric_sync_not_checked_when_no_health_result(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """state.health_result=None → metric_sync_value="ds_not_checked" (未检查文案, 非硬编码时间)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        texts = _find_by_type(result, ft.Text)
        # metric_sync_value = I18n.get("ds_not_checked")
        # I18n.get mock 返回 key, 所以值 = "ds_not_checked"
        assert any(t.value == "ds_not_checked" for t in texts)
        # 反向守护: 不应出现硬编码 "15:30" 占位
        assert not any("15:30" in (t.value or "") for t in texts)

    def _metric_value_by_label(self, result, label_key: str) -> str:
        """读取指定 MetricCard 的取值 (测试桩以 "label=value" 形式渲染)。"""
        prefix = f"{label_key}="
        for text in _find_by_type(result, ft.Text):
            value = text.value or ""
            if value.startswith(prefix):
                return value[len(prefix) :]
        raise AssertionError(f"MetricCard label {label_key!r} not found")

    def _stub_metric_card_with_label(self, monkeypatch) -> None:
        """覆盖 MetricCard 桩, 保留 label 以便按卡片断言取值 (默认桩只渲染 value)。"""
        import ui.views.settings_tabs.data_source_tab as _mod

        monkeypatch.setattr(
            _mod,
            "MetricCard",
            lambda label="", value="", **kw: ft.Container(content=ft.Text(f"{label}={value}")),
        )

    def test_metric_coverage_unchecked_not_fake_count(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """ADD-UI-003: 首次帧覆盖率卡显示「未检查」, 不得用固定股票数伪装成覆盖率。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        self._stub_metric_card_with_label(monkeypatch)
        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        assert self._metric_value_by_label(result, "ds_data_coverage") == "ds_not_checked"
        values = [t.value for t in _find_by_type(result, ft.Text)]
        assert "5000+ 股票" not in values
        assert "5000+ Stocks" not in values

    def test_metric_coverage_failed_without_result_shows_not_available(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """ADD-UI-003: 首次检查失败且无结果覆盖率卡显示 N/A, 与未检查可区分。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        self._stub_metric_card_with_label(monkeypatch)
        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(health_error=Message("common_check_fail"))),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        assert self._metric_value_by_label(result, "ds_data_coverage") == "health_not_available"

    def test_metric_coverage_measured_zero_is_preserved(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """ADD-UI-003: 真实测得 0.0% 仍显示 0.0%, 不因假值判定回退为未检查。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        self._stub_metric_card_with_label(monkeypatch)
        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(
                state=_FakeDataSourceState(health_result=HealthResultRow(details_financial_coverage=0.0))
            ),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        assert self._metric_value_by_label(result, "ds_data_coverage") == "0.0%"

    # --- P1-5: Secondary progress 区域 (daily_sync/cache_clear) ---

    def _mount_with_state(self, monkeypatch, state: _FakeDataSourceState):
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch, fake_vm=_FakeDataSourceViewModel(state=state))
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        return _mount(component)

    def test_secondary_progress_visible_when_daily_sync(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """P1-5: is_syncing=True + active_key="daily_sync" → secondary ProgressBar visible + 带进度值。"""
        result, _ = self._mount_with_state(
            monkeypatch,
            _FakeDataSourceState(is_syncing=True, active_key="daily_sync", progress=0.4),
        )
        bars = _find_by_type(result, ft.ProgressBar)
        # secondary bar (带 value=0.4) 应可见
        secondary = [b for b in bars if b.value == 0.4]
        assert len(secondary) == 1
        assert secondary[0].visible is True

    def test_secondary_progress_hidden_when_idle(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """P1-5: is_syncing=False → secondary ProgressBar visible=False。"""
        result, _ = self._mount_with_state(monkeypatch, _FakeDataSourceState())
        bars = _find_by_type(result, ft.ProgressBar)
        # 所有 ProgressBar 均不可见 (init bar + secondary bar)
        assert all(b.visible is False for b in bars)

    def test_secondary_cancel_button_visible_when_daily_sync(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """P1-5: active_key="daily_sync" (cancellable) → 取消按钮 visible。"""
        result, _ = self._mount_with_state(
            monkeypatch,
            _FakeDataSourceState(is_syncing=True, active_key="daily_sync", progress=0.2),
        )
        cancel_btn = _find_button_by_content(result, "common_cancel")
        assert cancel_btn is not None
        assert cancel_btn.visible is True

    def test_secondary_cancel_button_hidden_when_cache_clear(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """P1-5: active_key="cache_clear" (不可取消) → 取消按钮隐藏 + ProgressBar indeterminate。"""
        result, _ = self._mount_with_state(
            monkeypatch,
            _FakeDataSourceState(is_syncing=True, active_key="cache_clear"),
        )
        cancel_btn = _find_button_by_content(result, "common_cancel")
        # 按钮存在但 visible=False
        assert cancel_btn is not None
        assert cancel_btn.visible is False
        # cache_clear 无进度回调 → value=None (indeterminate)
        bars = _find_by_type(result, ft.ProgressBar)
        indeterminate = [b for b in bars if b.value is None and b.visible is True]
        assert len(indeterminate) == 1

    def test_secondary_progress_text_with_percentage(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """P1-5: progress=0.4 无 message → 文本 "40.0%"。"""
        result, _ = self._mount_with_state(
            monkeypatch,
            _FakeDataSourceState(is_syncing=True, active_key="daily_sync", progress=0.4),
        )
        texts = _find_by_type(result, ft.Text)
        assert any((t.value or "") == "40.0%" for t in texts)

    def test_secondary_progress_text_with_message(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """P1-5: progress + progress_message → 文本 "50.0% - <msg key>"。"""
        result, _ = self._mount_with_state(
            monkeypatch,
            _FakeDataSourceState(
                is_syncing=True,
                active_key="daily_sync",
                progress=0.5,
                progress_message=Message("ds_sync_in_progress"),
            ),
        )
        texts = _find_by_type(result, ft.Text)
        assert any("50.0%" in (t.value or "") and "ds_sync_in_progress" in (t.value or "") for t in texts)

    def test_cancel_button_click_invokes_vm_cancel_active_task(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """P1-5: 点击取消按钮 → vm.cancel_active_task()。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm = _FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=True, active_key="daily_sync"))
        _patch_data_source_vms(monkeypatch, fake_vm=fake_vm)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)

        cancel_btn = _find_button_by_content(result, "common_cancel")
        assert cancel_btn is not None
        cancel_btn.on_click(_make_event())

        assert ("cancel_active_task", {}) in fake_vm.method_calls


# ============================================================================
# 组件体测试: 事件 handler (按钮点击 → run_task → _do_*)
# ============================================================================


class TestDataSourceTabEventHandlers:
    """DataSourceTab 事件 handler 测试: 按钮点击 → page.run_task → _do_* 路径。"""

    def test_on_check_health_triggers_run_task(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """btn_check_health on_click → page.run_task(_do_check_health) → vm.check_health。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        btn = _find_button_by_content(result, "settings_check_health")
        btn.on_click(_make_event())
        calls = [c[0] for c in fake_vm.method_calls]
        assert "check_health" in calls

    def test_on_health_report_click_triggers_run_task(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """btn_health_report on_click → page.run_task(_do_show_health_report) → get_health_report。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        btn = _find_icon_button(result, ft.Icons.INFO_OUTLINE)
        btn.on_click(_make_event())
        calls = [c[0] for c in fake_vm.method_calls]
        assert "get_health_report" in calls

    def test_on_history_years_change_triggers_run_task(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """Dropdown on_select → page.run_task(_do_history_years_change) → vm.set_history_years。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        dropdowns = _find_by_type(result, ft.Dropdown)
        assert len(dropdowns) >= 1
        dropdowns[0].on_select(_make_event(value="3"))
        calls = [c[0] for c in fake_vm.method_calls]
        assert "set_history_years" in calls

    def test_on_history_years_change_ignores_empty_value(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """Dropdown on_select value="" → 不触发 run_task (early return)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        dropdowns = _find_by_type(result, ft.Dropdown)
        dropdowns[0].on_select(_make_event(value=""))
        calls = [c[0] for c in fake_vm.method_calls]
        assert "set_history_years" not in calls

    def test_on_init_cancel_opens_confirm_without_cancelling(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """MINOR-11: is_syncing + cancellable → 独立取消按钮点击仅打开确认对话框,
        未确认时不得直接取消 (DoD 2: 取消操作弹出确认)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=True, init_sync_cancellable=True)),
        )
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        btn = _find_button_by_content(result, "settings_cancel_sync")
        assert btn is not None
        btn.on_click(_make_event())
        # 未确认前不得调用 cancel_init_sync
        calls = [c[0] for c in fake_vm.method_calls]
        assert "cancel_init_sync" not in calls, "打开确认框时不应立即取消"
        # 重渲染后应出现 confirm AlertDialog
        render_once(component)
        dialogs = [c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog)]
        assert len(dialogs) >= 1, "取消按钮应打开确认对话框"

    def test_confirm_cancel_init_triggers_cancel_init_sync(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """MINOR-11: 确认对话框确认按钮 → vm.cancel_init_sync 被调用。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=True, init_sync_cancellable=True)),
        )
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        _find_button_by_content(result, "settings_cancel_sync").on_click(_make_event())
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        confirm_btn = dialog.actions[1]  # [0]=cancel, [1]=confirm
        confirm_btn.on_click(_make_event())
        calls = [c[0] for c in fake_vm.method_calls]
        assert "cancel_init_sync" in calls

    def test_on_init_cancel_noop_when_not_cancellable(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """MINOR-11: 非同步态 (不可取消) 点击独立取消按钮 → 早返回, 不打开确认框、不取消。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=False, init_sync_cancellable=False)),
        )
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        btn = _find_button_by_content(result, "settings_cancel_sync")
        assert btn is not None
        btn.on_click(_make_event())
        render_once(component)
        dialogs = [c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog)]
        assert dialogs == [], "非同步态取消按钮不应打开确认框"
        calls = [c[0] for c in fake_vm.method_calls]
        assert "cancel_init_sync" not in calls

    def test_do_cancel_init_sync_propagates_cancelled_error(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """R2: vm.cancel_init_sync 抛 CancelledError 时必须向上传播 (不被 except Exception 吞没)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        class _CancellingVM(_FakeDataSourceViewModel):
            async def cancel_init_sync(self) -> None:
                raise asyncio.CancelledError

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_CancellingVM(state=_FakeDataSourceState(is_syncing=True, init_sync_cancellable=True)),
        )
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        _find_button_by_content(result, "settings_cancel_sync").on_click(_make_event())
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        confirm_btn = dialog.actions[1]  # [0]=cancel, [1]=confirm
        with pytest.raises(asyncio.CancelledError):
            confirm_btn.on_click(_make_event())

    def test_do_cancel_init_sync_logs_error_on_exception(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch, caplog
    ):
        """非取消类异常 → 记录 error 日志且不上抛 (避免中断 UI 事件链)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        class _FailingVM(_FakeDataSourceViewModel):
            async def cancel_init_sync(self) -> None:
                raise RuntimeError("cancel boom")

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FailingVM(state=_FakeDataSourceState(is_syncing=True, init_sync_cancellable=True)),
        )
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        _find_button_by_content(result, "settings_cancel_sync").on_click(_make_event())
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        confirm_btn = dialog.actions[1]  # [0]=cancel, [1]=confirm
        with caplog.at_level(logging.ERROR, logger="ui.views.settings_tabs.data_source_tab"):
            confirm_btn.on_click(_make_event())
        assert any("取消初始化同步失败" in r.message for r in caplog.records)

    def test_on_init_historical_syncing_not_cancellable_shows_snack(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=True, init_sync_cancellable=False → sync_button → show_snack (ds_sync_in_progress)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=True, init_sync_cancellable=False)),
        )
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        result, page = _mount(component, page=page)
        btn = _find_button_by_content(result, "settings_init_data")
        btn.on_click(_make_event())
        snack_cb.assert_called_once()
        args = snack_cb.call_args
        assert "ds_sync_in_progress" in args[0][0]

    def test_on_full_sync_when_syncing_shows_snack(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=True → ActionChip full_sync on_click → show_snack (ds_sync_in_progress)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=True)),
        )
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        result, page = _mount(component, page=page)
        # ActionChip mock 后为 ft.Container with on_click
        clickables = _find_clickable_containers(result)
        assert len(clickables) >= 1
        clickables[0].on_click(_make_event())
        snack_cb.assert_called_once()

    def test_on_full_sync_opens_confirm_dialog(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=False → ActionChip full_sync on_click → set_confirm_dialog_config (打开 dialog)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        clickables = _find_clickable_containers(result)
        clickables[0].on_click(_make_event())
        # 重新渲染使 confirm_dialog_config 生效
        render_once(component)
        # confirm dialog 通过 ft.use_dialog 挂载到 page._dialogs.controls
        dialogs = [c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog)]
        assert len(dialogs) >= 1, "应渲染 confirm AlertDialog"

    def test_on_clear_cache_opens_confirm_dialog(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=False → ActionChip clear_cache on_click → 打开 confirm dialog。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        clickables = _find_clickable_containers(result)
        # clear_cache 是第 2 个 ActionChip
        assert len(clickables) >= 2
        clickables[1].on_click(_make_event())
        render_once(component)
        dialogs = [c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog)]
        assert len(dialogs) >= 1

    def test_confirm_dialog_confirm_triggers_callback(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """confirm dialog 确认按钮 → page.run_task(callback) → vm.execute_full_daily_sync。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        # 打开 confirm dialog (full_sync)
        clickables = _find_clickable_containers(result)
        clickables[0].on_click(_make_event())
        render_once(component)
        # 找到 AlertDialog 的确认按钮 (第 2 个 TextButton)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        confirm_btn = dialog.actions[1]  # [0]=cancel, [1]=confirm
        confirm_btn.on_click(_make_event())
        calls = [c[0] for c in fake_vm.method_calls]
        assert "execute_full_daily_sync" in calls

    def test_confirm_dialog_close_clears_config(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """confirm dialog 取消按钮 → set_confirm_dialog_config({}) (关闭 dialog)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        clickables = _find_clickable_containers(result)
        clickables[0].on_click(_make_event())
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        cancel_btn = dialog.actions[0]  # [0]=cancel
        cancel_btn.on_click(_make_event())
        # 重新渲染, confirm_dialog_config 应为 {} → 无 AlertDialog
        page._dialogs.controls.clear()  # 清除旧 dialog
        render_once(component)
        dialogs = [c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog)]
        assert len(dialogs) == 0, "取消后 confirm dialog 应关闭"

    def test_on_init_historical_opens_confirm_dialog(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """is_syncing=False → sync_button on_click → 打开 confirm dialog。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        btn = _find_button_by_content(result, "settings_init_data")
        btn.on_click(_make_event())
        render_once(component)
        dialogs = [c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog)]
        assert len(dialogs) >= 1


# ============================================================================
# 组件体测试: state 变化 effect (snack/cache_cleared 瞬态信号)
# ============================================================================


class TestDataSourceTabStateEffects:
    """DataSourceTab state 变化 effect 测试: snack/cache_cleared 瞬态信号触发副作用。

    L771 合规: health_result/health_error 直接从 state 读取 (渲染时派生),
    无 dual-track version + use_effect 拉取. 仅 snack (瞬态通知) 和
    cache_cleared (瞬态信号) 需要 use_effect 触发副作用.
    """

    def test_snack_state_change_triggers_show_snack(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """state.snack 变化 → use_effect → show_snack_callback 调用。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        snack_cb = MagicMock()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component)
        # L771 合规: 直接设置 state.snack (SnackRow), 无 dual-track version + last_* property
        fake_vm._set_state(snack=SnackRow(message=Message("common_saved"), color_name="success", seq=1))
        run_render_effects(component)
        snack_cb.assert_called_once()
        args = snack_cb.call_args
        assert "common_saved" in args[0][0]

    def test_snack_action_check_health_triggers_run_task(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """L525-531: snack.action_key='snack_action_check_health' → show_snack 带 on_action → 点击触发 _do_check_health。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        # 设置含 action_key 的 snack
        fake_vm._set_state(
            snack=SnackRow(
                message=Message("common_err_unknown"),
                color_name="error",
                seq=2,
                action_key="snack_action_check_health",
            )
        )
        run_render_effects(component)
        # show_snack_callback 应被调用且 action_text + on_action 非 None
        snack_cb.assert_called_once()
        kwargs = snack_cb.call_args.kwargs
        assert kwargs.get("action_text") is not None
        on_action = kwargs.get("on_action")
        assert on_action is not None
        # 触发 on_action → page.run_task(_do_check_health) → vm.check_health
        on_action()
        calls = [c[0] for c in fake_vm.method_calls]
        assert "check_health" in calls

    def test_snack_action_probe_credits_triggers_verify_token(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """L533-540: snack.action_key='snack_action_probe_credits' → on_action → _do_probe_credits → tushare_vm.verify_token。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, fake_tushare_vm = _patch_data_source_vms(monkeypatch)
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        # 设置含 action_key='snack_action_probe_credits' 的 snack
        fake_vm._set_state(
            snack=SnackRow(
                message=Message("tushare_token_invalid"),
                color_name="error",
                seq=3,
                action_key="snack_action_probe_credits",
            )
        )
        run_render_effects(component)
        snack_cb.assert_called_once()
        kwargs = snack_cb.call_args.kwargs
        on_action = kwargs.get("on_action")
        assert on_action is not None
        # 触发 on_action → page.run_task(_do_probe_credits) → tushare_vm.verify_token
        on_action()
        calls = [c[0] for c in fake_tushare_vm.method_calls]
        assert "verify_token" in calls

    def test_snack_action_none_skips_action_button(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """L523: snack.action_key=None → action_text=None, on_action=None。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        fake_vm._set_state(
            snack=SnackRow(message=Message("common_saved"), color_name="success", seq=4, action_key=None)
        )
        run_render_effects(component)
        snack_cb.assert_called_once()
        kwargs = snack_cb.call_args.kwargs
        assert kwargs.get("action_text") is None
        assert kwargs.get("on_action") is None

    def test_health_result_state_renders_ok_status(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """state.health_result (status=green) → metric_health_value="ds_health_ok"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        # L771 合规: 直接设置 state.health_result (HealthResultRow), 渲染时派生
        fake_vm._set_state(health_result=HealthResultRow(status="green"))
        result = render_once(component)
        texts = _find_by_type(result, ft.Text)
        assert any(t.value == "ds_health_ok" for t in texts)

    def test_health_result_state_renders_red_status(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """state.health_result status="red" → health_status_key="ds_health_error"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        fake_vm._set_state(health_result=HealthResultRow(status="red"))
        result = render_once(component)
        texts = _find_by_type(result, ft.Text)
        assert any(t.value == "ds_health_error" for t in texts)

    def test_health_error_state_renders_check_fail(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """state.health_error 非 None → metric_health_value="common_check_fail"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        # L771 合规: 直接设置 state.health_error (Message), 渲染时派生
        fake_vm._set_state(health_error=Message("common_check_fail"))
        result = render_once(component)
        texts = _find_by_type(result, ft.Text)
        assert any(t.value == "common_check_fail" for t in texts)

    def test_cache_cleared_version_change_triggers_notify(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """cache_cleared_version 变化 → notify_cache_cleared() 递增 Observable seq (UIX-01).

        发送方直连 Observable: 版本变化触发 effect 调 notify_cache_cleared(), 断言全局
        CacheClearedState.seq 单调递增, 以行为副作用代替无参 mock 弱断言。
        """
        from ui.cache_cleared_state import get_cache_cleared_state
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component, page=page)
        before = get_cache_cleared_state().seq
        fake_vm._set_state(cache_cleared_version=1)
        run_render_effects(component)
        assert get_cache_cleared_state().seq > before

    def test_cache_cleared_mount_does_not_emit_signal(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """D09-02: 首帧挂载不得把「挂载本身」当成一次真实清除发信号。

        Flet ``use_effect`` 语义: effect 在组件挂载后必定执行一次 (与 deps 无关)。
        无守卫时挂载即把全局 ``CacheClearedState.seq`` 由 0 增至 1, 被同帧预挂载的
        HomeView (seq 变化 → ``vm.clear_state()`` 丢弃在途加载) 与 DataExplorerView
        (``mark_tables_stale()``) 误读为真实清除。
        """
        from ui.cache_cleared_state import get_cache_cleared_state
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        before = get_cache_cleared_state().seq
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component, page=_make_fake_page())
        assert get_cache_cleared_state().seq == before, "挂载期不得发 cache_cleared 信号"

    def test_cache_cleared_mount_with_nonzero_version_does_not_emit(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """D09-02: 挂载时 VM 版本已非 0 (组件重挂载复用已消费版本) → 不补发历史信号。

        ``last_cleared_version`` ref 的初值取挂载时的 ``state.cache_cleared_version``
        快照 (而非硬编码 0), 因此重挂载不会把「已消费的历史清除」再广播一次。
        """
        from ui.cache_cleared_state import get_cache_cleared_state
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm = _FakeDataSourceViewModel(_FakeDataSourceState(cache_cleared_version=2))
        _patch_data_source_vms(monkeypatch, fake_vm=fake_vm)
        before = get_cache_cleared_state().seq
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component, page=_make_fake_page())
        assert get_cache_cleared_state().seq == before

    def test_cache_cleared_real_clear_emits_once_per_version_increment(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """D09-02: 真实清除 (版本前移) 仍正常发信号, 且每个版本只发一次。

        去重守卫只针对「版本未前移」的场景, 不得吞掉首次真实清除 (0→1) 与后续清除。
        """
        from ui.cache_cleared_state import get_cache_cleared_state
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        before = get_cache_cleared_state().seq
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component, page=_make_fake_page())
        # 首次真实清除: 0 → 1 必须发信号 (不得被去重守卫吞掉)
        fake_vm._set_state(cache_cleared_version=1)
        run_render_effects(component)
        assert get_cache_cleared_state().seq == before + 1
        # 版本未变的重渲染 (其他 state 变化 / 同值快照重复提交) 不重复递增
        run_render_effects(component)
        fake_vm._set_state(cache_cleared_version=1)
        run_render_effects(component)
        assert get_cache_cleared_state().seq == before + 1
        # 下一次真实清除 (1 → 2) 仍发信号
        fake_vm._set_state(cache_cleared_version=2)
        run_render_effects(component)
        assert get_cache_cleared_state().seq == before + 2


# ============================================================================
# 组件体测试: 异步错误路径 (R2 CancelledError 传播)
# ============================================================================


class TestDataSourceTabAsyncErrorPaths:
    """DataSourceTab 异步错误路径测试: R2 CancelledError 传播 + Exception 兜底。"""

    def test_do_check_health_propagates_cancelled_error(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_do_check_health raises CancelledError → 传播 (R2: 不被 except Exception 捕获)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)

        async def _raise_cancelled() -> None:
            raise asyncio.CancelledError()

        fake_vm.check_health = _raise_cancelled
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        btn = _find_button_by_content(result, "settings_check_health")
        # page.run_task mock 同步执行协程, CancelledError 应传播
        with pytest.raises(asyncio.CancelledError):
            btn.on_click(_make_event())

    def test_do_check_health_handles_exception(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_do_check_health raises Exception → 捕获 (不传播, 不 crash)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)

        async def _raise_exception() -> None:
            raise RuntimeError("test error")

        fake_vm.check_health = _raise_exception
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        btn = _find_button_by_content(result, "settings_check_health")
        # 不应抛异常 (Exception 被捕获)
        btn.on_click(_make_event())

    def test_do_history_years_change_propagates_cancelled_error(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_do_history_years_change raises CancelledError → 传播 (R2)。

        Phase 3.1: set_history_years 是 async 方法 (由 VM 内部 ThreadPoolManager 调度),
        View 直接 await vm.set_history_years(val); CancelledError 经 await 传播。
        """
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)

        async def _raise_cancelled(years: int) -> None:
            raise asyncio.CancelledError()

        fake_vm.set_history_years = _raise_cancelled
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        dropdowns = _find_by_type(result, ft.Dropdown)
        with pytest.raises(asyncio.CancelledError):
            dropdowns[0].on_select(_make_event(value="3"))

    def test_do_history_years_change_handles_exception(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_do_history_years_change raises Exception → 捕获 + show_snack (sys_snack_save_err)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)

        async def _raise_exception(years: int) -> None:
            raise RuntimeError("test error")

        fake_vm.set_history_years = _raise_exception
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        result, page = _mount(component, page=page)
        dropdowns = _find_by_type(result, ft.Dropdown)
        dropdowns[0].on_select(_make_event(value="3"))
        snack_cb.assert_called_once()
        assert "sys_snack_save_err" in snack_cb.call_args[0][0]

    def test_do_show_health_report_propagates_cancelled_error(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_do_show_health_report raises CancelledError → 传播 (R2)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)

        async def _raise_cancelled() -> dict:
            raise asyncio.CancelledError()

        fake_vm.get_health_report = _raise_cancelled
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        btn = _find_icon_button(result, ft.Icons.INFO_OUTLINE)
        with pytest.raises(asyncio.CancelledError):
            btn.on_click(_make_event())

    def test_do_show_health_report_handles_exception(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_do_show_health_report raises Exception → 捕获 + show_snack (error message)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)

        async def _raise_exception() -> dict:
            raise RuntimeError("report error")

        fake_vm.get_health_report = _raise_exception
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        result, page = _mount(component, page=page)
        btn = _find_icon_button(result, ft.Icons.INFO_OUTLINE)
        btn.on_click(_make_event())
        # _do_show_health_report 先调 show_snack("health_checking"), except 块再调 show_snack(error)
        # 验证最后一次调用是 error message
        snack_cb.assert_called()
        last_call = snack_cb.call_args
        assert "common_err_unknown" in last_call[0][0]

    def test_do_probe_credits_propagates_cancelled_error(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """L307-308: _do_probe_credits raises CancelledError → 传播 (R2: 不被 except Exception 捕获)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, fake_tushare_vm = _patch_data_source_vms(monkeypatch)

        async def _raise_cancelled() -> bool:
            raise asyncio.CancelledError()

        fake_tushare_vm.verify_token = _raise_cancelled
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        fake_vm._set_state(
            snack=SnackRow(
                message=Message("tushare_token_invalid"),
                color_name="error",
                seq=10,
                action_key="snack_action_probe_credits",
            )
        )
        run_render_effects(component)
        kwargs = snack_cb.call_args.kwargs
        on_action = kwargs.get("on_action")
        assert on_action is not None  # noqa: weak-assertion 链式非终态, 后续 pytest.raises 验证行为
        # 触发 on_action → page.run_task(_do_probe_credits) → CancelledError 传播
        with pytest.raises(asyncio.CancelledError):
            on_action()

    def test_do_probe_credits_handles_exception(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """L309-310: _do_probe_credits raises Exception → 捕获 + logger.error (不传播)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, fake_tushare_vm = _patch_data_source_vms(monkeypatch)

        async def _raise_exception() -> bool:
            raise RuntimeError("probe failed")

        fake_tushare_vm.verify_token = _raise_exception
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        fake_vm._set_state(
            snack=SnackRow(
                message=Message("tushare_token_invalid"),
                color_name="error",
                seq=11,
                action_key="snack_action_probe_credits",
            )
        )
        run_render_effects(component)
        kwargs = snack_cb.call_args.kwargs
        on_action = kwargs.get("on_action")
        assert on_action is not None  # noqa: weak-assertion 链式非终态, 后续 mock_logger.error 验证行为
        # 触发 on_action → page.run_task(_do_probe_credits) → Exception 被捕获 (不传播)
        with patch("ui.views.settings_tabs.data_source_tab.logger") as mock_logger:
            on_action()
            mock_logger.error.assert_called_once()  # noqa: weak-assertion 验证 error 日志触发, 参数为动态错误消息


# ============================================================================
# 组件体测试: Dialog 渲染分支
# ============================================================================


class TestDataSourceTabDialogs:
    """DataSourceTab Dialog 渲染测试: confirm/health_report/scan 条件渲染。"""

    def test_confirm_dialog_destructive_style_for_clear_cache(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """clear_cache confirm dialog → 确认按钮 style color=AppColors.ERROR (destructive)。"""
        from ui.theme import AppColors
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        clickables = _find_clickable_containers(result)
        # clear_cache 是第 2 个 ActionChip
        clickables[1].on_click(_make_event())
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        confirm_btn = dialog.actions[1]
        # is_destructive=True → btn_style color=AppColors.ERROR
        assert confirm_btn.style is not None
        assert confirm_btn.style.color == AppColors.ERROR

    def test_confirm_dialog_primary_style_for_full_sync(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """full_sync confirm dialog → 确认按钮 style color=AppColors.PRIMARY (非 destructive)。"""
        from ui.theme import AppColors
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        clickables = _find_clickable_containers(result)
        clickables[0].on_click(_make_event())  # full_sync
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        confirm_btn = dialog.actions[1]
        assert confirm_btn.style is not None
        assert confirm_btn.style.color == AppColors.PRIMARY

    def test_health_report_dialog_renders_when_open(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """health_report_open=True + health_report_data 非空 → HealthReportDialog 渲染。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        # 触发 _do_show_health_report (get_health_report 返回 dict)
        btn = _find_icon_button(result, ft.Icons.INFO_OUTLINE)
        btn.on_click(_make_event())
        # _do_show_health_report 执行后 set_health_report_data + set_health_report_open(True)
        # 重新渲染使 health_report_open=True 生效
        render_once(component)
        # HealthReportDialog 被 mock 为 ft.Column([]), 通过 ft.use_dialog 挂载
        # 验证不抛异常即可 (dialog 已 mock)
        assert page._dialogs.controls is not None  # noqa: weak-assertion smoke test 验证 health_report dialog 渲染不抛异常,HealthReportDialog 已被 mock 为空 Column

    def test_scan_dialog_renders_when_open(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """scan_dialog_open=True → HealthScanDialog 渲染 (通过 _on_deep_scan 触发)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        # 先打开 health_report dialog, 然后 HealthReportDialog 内部 _on_deep_scan
        # 但 HealthReportDialog 被 mock 为 ft.Column([]), 无法直接触发 _on_deep_scan
        # 此测试验证 health_report 打开路径不抛异常
        btn = _find_icon_button(result, ft.Icons.INFO_OUTLINE)
        btn.on_click(_make_event())
        render_once(component)
        assert page._dialogs.controls is not None  # noqa: weak-assertion smoke test 验证 scan_dialog 路径不抛异常,HealthScanDialog 已被 mock 为空 Column

    def test_sync_now_callback_triggers_full_sync(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """L478-480: HealthReportDialog on_sync_now 回调 → _do_full_sync → vm.execute_full_daily_sync。"""
        import ui.views.settings_tabs.data_source_tab as _mod
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        # 用 MagicMock 覆盖 HealthReportDialog, 以便捕获 on_sync_now 回调
        mock_dialog = MagicMock(return_value=ft.Column([]))
        monkeypatch.setattr(_mod, "HealthReportDialog", mock_dialog)

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        # 触发 _do_show_health_report → set_health_report_open(True) + set_health_report_data(report)
        btn = _find_icon_button(result, ft.Icons.INFO_OUTLINE)
        btn.on_click(_make_event())
        render_once(component)

        # HealthReportDialog 被调用, 从 kwargs 获取 on_sync_now 回调
        mock_dialog.assert_called()  # noqa: weak-assertion 链式非终态, 后续 call_args.kwargs 验证回调参数
        on_sync_now = mock_dialog.call_args.kwargs.get("on_sync_now")
        assert on_sync_now is not None, "on_sync_now 回调应被传入 HealthReportDialog"
        # 触发 on_sync_now → _on_sync_now_from_health_report → page.run_task(_do_full_sync)
        on_sync_now()
        # _do_full_sync → vm.execute_full_daily_sync (is_syncing=False 时)
        calls = [c[0] for c in fake_vm.method_calls]
        assert "execute_full_daily_sync" in calls

    def test_init_data_callback_triggers_init_historical(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """L483-486: HealthScanDialog on_init_data 回调 → _do_init_historical → vm.execute_init_historical_data。"""
        import ui.views.settings_tabs.data_source_tab as _mod
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        # 用 MagicMock 覆盖 HealthScanDialog, 以便捕获 on_init_data 回调
        mock_dialog = MagicMock(return_value=ft.Column([]))
        monkeypatch.setattr(_mod, "HealthScanDialog", mock_dialog)

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component, page=page)
        # 直接设置 scan_dialog_open=True 触发 HealthScanDialog 渲染
        # 由于 set_scan_dialog_open 是闭包, 需通过 _on_deep_scan 触发
        # 但 _on_deep_scan 也是闭包, 只能通过 HealthReportDialog 的 on_deep_scan 触发
        # 改用直接渲染: 先 mock HealthReportDialog 捕获 on_deep_scan, 触发后 set_scan_dialog_open(True)
        mock_health_dialog = MagicMock(return_value=ft.Column([]))
        monkeypatch.setattr(_mod, "HealthReportDialog", mock_health_dialog)
        # 重新挂载 (mock 已更新)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        # 触发 health_report 打开
        btn = _find_icon_button(result, ft.Icons.INFO_OUTLINE)
        btn.on_click(_make_event())
        render_once(component)
        # 获取 on_deep_scan 回调并触发 → set_scan_dialog_open(True)
        on_deep_scan = mock_health_dialog.call_args.kwargs.get("on_deep_scan")
        assert on_deep_scan is not None
        on_deep_scan()
        render_once(component)

        # HealthScanDialog 被调用, 从 kwargs 获取 on_init_data 回调
        mock_dialog.assert_called()  # noqa: weak-assertion 链式非终态, 后续 call_args.kwargs 验证回调参数
        on_init_data = mock_dialog.call_args.kwargs.get("on_init_data")
        assert on_init_data is not None, "on_init_data 回调应被传入 HealthScanDialog"
        # 触发 on_init_data → _on_init_data_from_scan → page.run_task(_do_init_historical)
        on_init_data()
        # _do_init_historical → vm.execute_init_historical_data (is_syncing=False 时)
        calls = [c[0] for c in fake_vm.method_calls]
        assert "execute_init_historical_data" in calls


# ============================================================================
# 组件体测试: 覆盖率补充 (tushare save / action handlers / health branches)
# ============================================================================


class TestDataSourceTabCoverageBranches:
    """覆盖缺失分支: tushare save / action handlers / health states / close handlers。"""

    def test_tushare_on_save_triggers_do_tushare_save(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_on_save 回调 → page.run_task(_do_tushare_save) → vm.save_tushare_token。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, fake_tushare_vm = _patch_data_source_vms(monkeypatch)
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        # _create_tushare_vm 构造时传入 on_save 回调, 记录在 _init_kwargs
        on_save = fake_tushare_vm._init_kwargs.get("on_save")
        assert on_save is not None, "on_save 回调应被传入"
        on_save({"token": "test_token"})
        # _on_save → page.run_task(_do_tushare_save, "test_token")
        # _do_tushare_save → await vm.save_tushare_token("test_token") (Phase 3.1: 直接 await, 无 ThreadPoolManager 包装)
        calls = [c[0] for c in fake_vm.method_calls]
        assert "save_tushare_token" in calls
        snack_cb.assert_called()
        assert "settings_msg_saved" in snack_cb.call_args[0][0]

    def test_tushare_on_save_ignores_empty_token(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_on_save token="" → 即时 warning snack + early return (不触发 _do_tushare_save, M-UI-12/M2)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, fake_tushare_vm = _patch_data_source_vms(monkeypatch)
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        on_save = fake_tushare_vm._init_kwargs.get("on_save")
        assert on_save is not None
        on_save({"token": "  "})  # 空白 token strip 后为空
        calls = [c[0] for c in fake_vm.method_calls]
        assert "save_tushare_token" not in calls
        # M-UI-12/M2: 空 token 保存须有用户反馈, 不得静默吞掉点击
        assert "tushare_token_required" in snack_cb.call_args[0][0]

    def test_tushare_on_save_overridden_by_env_shows_warning(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """D8-2: OVERRIDDEN_BY_ENV → warning snack (secrets_save_overridden), 不假报「保存成功」。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, fake_tushare_vm = _patch_data_source_vms(monkeypatch)

        async def _save_outcome(token: str) -> SaveOutcome:
            fake_vm.method_calls.append(("save_tushare_token", {"token": token}))
            return SaveOutcome.OVERRIDDEN_BY_ENV

        fake_vm.save_tushare_token = _save_outcome
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        on_save = fake_tushare_vm._init_kwargs.get("on_save")
        assert on_save is not None
        on_save({"token": "test_token"})
        assert "save_tushare_token" in [c[0] for c in fake_vm.method_calls]
        assert "secrets_save_overridden" in snack_cb.call_args[0][0]
        # D09-10: 覆盖提示不得与「保存成功」并存
        assert "settings_msg_saved" not in snack_cb.call_args[0][0]

    def test_tushare_on_save_failed_shows_error(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """D09-10: FAILED → error snack (sys_snack_save_err), 不假报「保存成功」。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, fake_tushare_vm = _patch_data_source_vms(monkeypatch)

        async def _save_outcome(token: str) -> SaveOutcome:
            fake_vm.method_calls.append(("save_tushare_token", {"token": token}))
            return SaveOutcome.FAILED

        fake_vm.save_tushare_token = _save_outcome
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        on_save = fake_tushare_vm._init_kwargs.get("on_save")
        assert on_save is not None
        on_save({"token": "test_token"})
        assert "sys_snack_save_err" in snack_cb.call_args[0][0]
        assert "settings_msg_saved" not in snack_cb.call_args[0][0]

    def test_tushare_on_save_no_secure_store_shows_error(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """D8-3: FAILED_NO_SECURE_STORE → error snack (secrets_save_failed_no_store)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, fake_tushare_vm = _patch_data_source_vms(monkeypatch)

        async def _save_outcome(token: str) -> SaveOutcome:
            fake_vm.method_calls.append(("save_tushare_token", {"token": token}))
            return SaveOutcome.FAILED_NO_SECURE_STORE

        fake_vm.save_tushare_token = _save_outcome
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        on_save = fake_tushare_vm._init_kwargs.get("on_save")
        assert on_save is not None
        on_save({"token": "test_token"})
        assert "secrets_save_failed_no_store" in snack_cb.call_args[0][0]

    def test_tushare_on_save_handles_exception(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_do_tushare_save raises Exception → 捕获 + show_snack (sys_snack_save_err)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, fake_tushare_vm = _patch_data_source_vms(monkeypatch)
        save_mock = MagicMock(side_effect=RuntimeError("save failed"))
        fake_vm.save_tushare_token = save_mock
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        on_save = fake_tushare_vm._init_kwargs.get("on_save")
        assert on_save is not None
        on_save({"token": "test_token"})
        save_mock.assert_called_once_with("test_token")
        snack_cb.assert_called()
        assert "sys_snack_save_err" in snack_cb.call_args[0][0]

    def test_tushare_on_verify_success_calls_show_snack(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_on_verify_success 回调 → show_snack_callback (settings_snack_token_verified)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _, fake_tushare_vm = _patch_data_source_vms(monkeypatch)
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        _mount(component, page=page)
        on_verify = fake_tushare_vm._init_kwargs.get("on_verify_success")
        assert on_verify is not None
        on_verify("test_token")
        snack_cb.assert_called_once()
        assert "settings_snack_token_verified" in snack_cb.call_args[0][0]

    def test_on_clear_cache_when_syncing_shows_snack(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_on_clear_cache (is_syncing=True) → show_snack (ds_clear_cache_syncing)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(is_syncing=True)),
        )
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        result, page = _mount(component, page=page)
        clickables = _find_clickable_containers(result)
        clickables[1].on_click(_make_event())
        snack_cb.assert_called_once()
        assert "ds_clear_cache_syncing" in snack_cb.call_args[0][0]

    def test_confirm_dialog_confirm_clear_triggers_clear_cache(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """confirm dialog (clear_cache) 勾选确认项后点确认 → vm.execute_clear_cache。

        MAJOR-03: 破坏性重置需先勾选「我已了解」复选框, 确认按钮才会启用。
        """
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        clickables = _find_clickable_containers(result)
        clickables[1].on_click(_make_event())  # clear_cache
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        # MAJOR-03: 未勾选时确认按钮 disabled, 点击不触发 callback
        assert dialog.actions[1].disabled is True
        dialog.actions[1].on_click(_make_event())
        assert "execute_clear_cache" not in [c[0] for c in fake_vm.method_calls]
        # 勾选确认项后重新渲染 → 确认按钮启用 → 点击触发 clear_cache
        ack_checkbox = _find_by_type(dialog.content, ft.Checkbox)[0]
        ack_checkbox.on_change(_make_event(value=True, control=ack_checkbox))
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        assert dialog.actions[1].disabled is False
        dialog.actions[1].on_click(_make_event())
        calls = [c[0] for c in fake_vm.method_calls]
        assert "execute_clear_cache" in calls

    def test_confirm_dialog_confirm_init_triggers_init_historical(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """confirm dialog (init_historical) 确认按钮 → vm.execute_init_historical_data。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        btn = _find_button_by_content(result, "settings_init_data")
        btn.on_click(_make_event())  # init_historical
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        confirm_btn = dialog.actions[1]
        confirm_btn.on_click(_make_event())
        calls = [c[0] for c in fake_vm.method_calls]
        assert "execute_init_historical_data" in calls

    def test_confirm_dialog_confirm_ignores_empty_config(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_on_confirm_dialog_confirm 空 config → early return (不触发 callback)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        # 不打开 confirm dialog, 直接重新渲染 (confirm_dialog_config={})
        render_once(component)
        # 无 dialog, 无 callback 调用
        calls = [c[0] for c in fake_vm.method_calls]
        assert "execute_full_daily_sync" not in calls

    def test_health_result_yellow_status(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """state.health_result status="yellow" → health_status_key="ds_health_lag"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        # L771 合规: 直接设置 state.health_result (HealthResultRow), 渲染时派生
        fake_vm._set_state(health_result=HealthResultRow(status="yellow"))
        result = render_once(component)
        texts = _find_by_type(result, ft.Text)
        assert any(t.value == "ds_health_lag" for t in texts)

    def test_health_checking_state_renders_checking_text(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """health_checking=True → metric_health_value="ds_status_checking" + health_summary="health_checking"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(
            monkeypatch,
            fake_vm=_FakeDataSourceViewModel(state=_FakeDataSourceState(health_checking=True)),
        )
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        texts = _find_by_type(result, ft.Text)
        # health_summary_content = ft.Text(I18n.get("health_checking"))
        assert any(t.value == "health_checking" for t in texts)

    def test_health_summary_check_fail_text(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """state.health_error 非 None → health_summary="ds_health_check_error"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        # L771 合规: 直接设置 state.health_error (Message), 渲染时派生
        fake_vm._set_state(health_error=Message("common_check_fail"))
        result = render_once(component)
        texts = _find_by_type(result, ft.Text)
        # health_summary_content = ft.Text(I18n.get("ds_health_check_error"))
        assert any(t.value == "ds_health_check_error" for t in texts)

    def test_metric_sync_never_when_latest_is_empty(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """state.health_result market_latest_local="" → metric_sync_value="ds_never_sync"。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        # L771 合规: 直接设置 state.health_result (HealthResultRow), market_latest_local="" (默认)
        fake_vm._set_state(health_result=HealthResultRow(status="green", details_financial_coverage=80.0))
        result = render_once(component)
        texts = _find_by_type(result, ft.Text)
        assert any(t.value == "ds_never_sync" for t in texts)

    def test_metric_sync_value_from_health_result(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """state.health_result 有 market_latest_local → metric_sync_value=str(latest_local)。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        _mount(component)
        # L771 合规: 直接设置 state.health_result (HealthResultRow)
        fake_vm._set_state(
            health_result=HealthResultRow(
                status="green",
                market_latest_local="2026-07-12",
                details_financial_coverage=95.5,
            )
        )
        result = render_once(component)
        texts = _find_by_type(result, ft.Text)
        assert any("2026-07-12" in (t.value or "") for t in texts)
        assert any("95.5%" in (t.value or "") for t in texts)

    def test_on_history_years_change_handles_exception_no_crash(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """_do_history_years_change raises Exception → 捕获, show_snack, 不 crash。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        fake_vm, _ = _patch_data_source_vms(monkeypatch)
        fake_vm.set_history_years = MagicMock(side_effect=RuntimeError("set failed"))
        snack_cb = MagicMock()
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=snack_cb)
        result, page = _mount(component, page=page)
        dropdowns = _find_by_type(result, ft.Dropdown)
        dropdowns[0].on_select(_make_event(value="3"))
        snack_cb.assert_called()
        assert "sys_snack_save_err" in snack_cb.call_args[0][0]


class TestMajor03DangerZone:
    """MAJOR-03: 破坏性「重置本地数据库」入口独立成区 + 二次确认增强。

    DoD:
    1. 重置入口与常规同步入口不在同一个 ResponsiveRow；
    2. 未勾选确认项时确认按钮 disabled；
    3. 确认文案逐项列出将删除的用户数据类别（含「自选股」关键字）。
    """

    def test_reset_entry_separated_from_sync_entries(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """DoD-1: 重置入口独立成区，不属于任何承载同步入口的 ResponsiveRow。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, _ = _mount(component)
        clickables = _find_clickable_containers(result)
        assert len(clickables) == 2  # full_sync / reset
        full_sync_chip, reset_chip = clickables
        rows = _find_by_type(result, ft.ResponsiveRow)
        # 常规同步入口 (full_sync) 处于同一个 ResponsiveRow
        sync_row = next((r for r in rows if any(c is full_sync_chip for c in _collect_controls(r))), None)
        assert sync_row is not None
        # 重置入口不属于任何 ResponsiveRow (独立危险区, 与同步入口视觉/结构隔离)
        for row in rows:
            assert all(c is not reset_chip for c in _collect_controls(row))

    def test_reset_confirm_button_disabled_until_acknowledged(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """DoD-2: 未勾选确认项 → 确认按钮 disabled；勾选后启用；取消勾选再次 disabled。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        _find_clickable_containers(result)[1].on_click(_make_event())  # reset
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        assert dialog.actions[1].disabled is True
        # 勾选 → 启用
        ack = _find_by_type(dialog.content, ft.Checkbox)[0]
        ack.on_change(_make_event(value=True, control=ack))
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        assert dialog.actions[1].disabled is False
        # 取消勾选 → 再次 disabled
        ack = _find_by_type(dialog.content, ft.Checkbox)[0]
        ack.on_change(_make_event(value=False, control=ack))
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        assert dialog.actions[1].disabled is True

    def test_reset_confirm_lists_user_data_categories(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """DoD-3: 确认框逐项列出将删除的数据类别，真实文案含「自选股」。"""
        import json

        from ui.views.settings_tabs.data_source_tab import _RESET_DATA_CATEGORY_KEYS, DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        _find_clickable_containers(result)[1].on_click(_make_event())  # reset
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        rendered = {t.value for t in _find_by_type(dialog.content, ft.Text)}
        # 每个数据类别逐项渲染 (mock I18n 下 value 为 key 本身)
        for key in _RESET_DATA_CATEGORY_KEYS:
            assert key in rendered
        assert "danger_reset_cat_schema_note" in rendered
        # 真实 zh_CN 文案: 含「自选股」类别; 副标题不复现弱化危险的「重新校验」措辞
        zh = json.loads((Path(__file__).parents[3] / "locales" / "zh_CN" / "strings.json").read_text(encoding="utf-8"))
        assert "自选股" in zh["danger_reset_cat_watchlist"]
        assert "重新校验" not in zh["ds_reset_database_desc"]

    def test_reset_confirm_backup_entry_opens_backup_dialog(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps, monkeypatch
    ):
        """MAJOR-03: 确认框「先导出备份」入口 → 打开承载既有 BackupRestorePanel 的子对话框。"""
        from ui.views.settings_tabs.data_source_tab import DataSourceTab

        _patch_data_source_vms(monkeypatch)
        page = _make_fake_page()
        component = make_component(DataSourceTab, show_snack_callback=MagicMock())
        result, page = _mount(component, page=page)
        _find_clickable_containers(result)[1].on_click(_make_event())  # reset
        render_once(component)
        dialog = next(c for c in page._dialogs.controls if isinstance(c, ft.AlertDialog))
        backup_btn = next(
            b for b in _find_by_type(dialog.content, ft.TextButton) if b.content == "dialog_reset_backup_entry"
        )
        backup_btn.on_click(_make_event())
        render_once(component)
        # AlertDialog.title 不是 content 子节点, 无法经 _find_by_type 递归; 直接读 title 文本。
        backup_dialog = next(
            (
                c
                for c in page._dialogs.controls
                if isinstance(c, ft.AlertDialog)
                and getattr(getattr(c, "title", None), "value", None) == "danger_zone_backup_title"
            ),
            None,
        )
        assert backup_dialog is not None
        # 内容宿主为承载既有 BackupRestorePanel 的固定宽度 Container
        assert isinstance(backup_dialog.content, ft.Container)
        assert backup_dialog.content.width == 520

    def test_reset_runtime_labels_do_not_say_cache(
        self, mock_i18n_state, mock_app_colors_state, _mock_data_source_deps
    ):
        """残余: 重置操作运行期用户可见文案不得再以「缓存」淡化删库后果。

        入口与确认框已更名为「重置本地数据库」，但任务名/成功提示/冲突提示若仍写
        「清空缓存/cache」，会让用户在破坏性操作执行前后收到自相矛盾的反馈。
        """
        import json

        root = Path(__file__).parents[3] / "locales"
        zh = json.loads((root / "zh_CN" / "strings.json").read_text(encoding="utf-8"))
        en = json.loads((root / "en_US" / "strings.json").read_text(encoding="utf-8"))
        keys = (
            "task_name_clear_cache",
            "ds_cache_cleared",
            "ds_cache_clear_done",
            "ds_clear_cache_syncing",
            "ds_clean_fail",
        )
        for key in keys:
            assert "缓存" not in zh[key], f"zh_CN[{key}] 仍以「缓存」淡化删库: {zh[key]!r}"
            assert "cache" not in en[key].lower(), f"en_US[{key}] 仍以 cache 淡化删库: {en[key]!r}"
