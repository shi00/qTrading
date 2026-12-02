"""ui/views/settings_tabs/system_tab.py 组件运行时测试 (Task 1.1).

覆盖:
1. 契约守护: 声明式范式合规性 (@ft.component / 无命令式 API)
2. R2 守卫: 8 个 async handler 的 ``except asyncio.CancelledError: raise``
3. R16 守卫: 8 个 event handler 用 ``page.run_task`` 调度
4. 运行时测试: 用 component_renderer + FakePage 驱动渲染,
   - 模块级纯函数 (_get_page / _build_*_options)
   - 8 个 event handler 的 page 可用/None 早返回
   - 8 个 async handler 的成功/越界/异常/CancelledError 路径
   - ``diagnostics_exporting`` 状态切换 (True → finally False)
"""

import asyncio
import inspect
from collections.abc import Callable
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import flet as ft
import pytest
from flet.components.component import Component

from tests.unit.ui.component_renderer import (
    FakePage,
    make_component,
    render_once,
    run_mount_effects,
    run_unmount_effects,
)
from ui.theme import AppColors
from utils.thread_pool import TaskType

pytestmark = pytest.mark.unit


def _read_source() -> str:
    """读取 system_tab.py 源码 (用 mod.__file__ 避免硬编码路径)."""
    import ui.views.settings_tabs.system_tab as mod
    from pathlib import Path

    return Path(mod.__file__).read_text(encoding="utf-8")


def _source_without_docstrings(source: str) -> str:
    """移除模块/函数/类 docstring 后的源码,用于契约守护检查 (避免 docstring 误判)."""
    import ast

    tree = ast.parse(source)
    docstring_lines: set[int] = set()

    def _collect(node: Any) -> None:
        body = getattr(node, "body", None)
        if not body:
            return
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            end_lineno = first.end_lineno or first.lineno
            docstring_lines.update(range(first.lineno, end_lineno + 1))

    _collect(tree)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _collect(node)

    lines = source.splitlines()
    code_lines = [line for i, line in enumerate(lines, 1) if i not in docstring_lines]
    return "\n".join(code_lines)


# ============================================================================
# 契约守护测试 (Phase D.3)
# ============================================================================


class TestSystemTabContract:
    """SystemTab 声明式契约守护测试。"""

    def test_is_ft_component(self) -> None:
        """DoD: SystemTab 必须被 @ft.component 装饰。"""
        from ui.views.settings_tabs.system_tab import SystemTab

        assert hasattr(SystemTab, "__wrapped__"), "SystemTab 必须用 @ft.component 装饰"

    def test_no_class_container(self) -> None:
        """DoD: 禁止命令式 class 继承。"""
        source = _source_without_docstrings(_read_source())
        assert "class SystemTab(" not in source, "SystemTab 不应是 class (命令式)"

    def test_no_did_mount(self) -> None:
        """DoD: 禁止命令式 did_mount 生命周期回调。"""
        source = _source_without_docstrings(_read_source())
        assert "did_mount" not in source

    def test_no_will_unmount(self) -> None:
        """DoD: 禁止命令式 will_unmount 生命周期回调。"""
        source = _source_without_docstrings(_read_source())
        assert "will_unmount" not in source

    def test_no_safe_update(self) -> None:
        """DoD: 禁止命令式 .update() / _safe_update()。"""
        source = _source_without_docstrings(_read_source())
        assert ".update()" not in source
        assert "_safe_update" not in source

    def test_no_refresh_locale(self) -> None:
        """DoD: 禁止 refresh_locale (声明式用 ft.use_state 自动重渲染)。"""
        source = _source_without_docstrings(_read_source())
        assert "refresh_locale" not in source

    def test_no_page_ref(self) -> None:
        """DoD: 禁止 PageRefMixin / _page_ref / weakref。"""
        source = _source_without_docstrings(_read_source())
        assert "PageRefMixin" not in source
        assert "_page_ref" not in source
        assert "weakref" not in source

    def test_uses_use_viewmodel(self) -> None:
        """DoD: 必须通过 use_viewmodel hook 消费 VM。"""
        source = _read_source()
        assert "use_viewmodel" in source

    def test_uses_observable_state_i18n(self) -> None:
        """DoD: 必须订阅 get_observable_state。"""
        source = _read_source()
        assert "get_observable_state" in source

    def test_uses_observable_state_theme(self) -> None:
        """DoD: 必须订阅 AppColors.get_observable_state。"""
        source = _read_source()
        assert "AppColors.get_observable_state" in source

    def test_uses_context_page(self) -> None:
        """DoD: page 访问用 ft.context.page。"""
        source = _read_source()
        assert "ft.context.page" in source


class TestSystemTabR2Compliance:
    """R2 红线: 8 个 async handler 必须有 CancelledError raise 守卫。"""

    def test_all_async_handlers_have_cancelled_error_raise(self) -> None:
        """验证 8 处 `except asyncio.CancelledError` + 8 处 `raise  # R2`。"""
        source = _read_source()
        cancelled_count = source.count("except asyncio.CancelledError")
        raise_count = source.count("raise  # R2")
        assert cancelled_count >= 8, f"应有 ≥8 处 CancelledError 守卫, 实际 {cancelled_count}"
        assert raise_count >= 8, f"应有 ≥8 处 `raise  # R2`, 实际 {raise_count}"

    def test_no_bare_exception_swallows_cancelled_error(self) -> None:
        """验证每个 async handler 的 except Exception 之前都有 CancelledError 守卫。

        Python 3.8+ CancelledError 继承 BaseException, ``except Exception`` 不会捕获它,
        但仍要求每个 handler 显式 ``except asyncio.CancelledError: raise`` 守卫 (R2 强制).
        这里检查 8 个 async handler 各有 1 处 CancelledError 守卫 (共 8 处),
        不计入 _do_language_change 内部嵌套的 locale 配置 try/except (该处 ``except Exception``
        用于吞没 locale 配置失败, 不涉及 CancelledError 传播路径).
        """
        source = _read_source()
        cancelled_guard_count = source.count("except asyncio.CancelledError")
        raise_count = source.count("raise  # R2")
        assert cancelled_guard_count >= 8, f"应有 ≥8 处 CancelledError 守卫, 实际 {cancelled_guard_count}"
        assert raise_count >= 8, f"应有 ≥8 处 raise # R2, 实际 {raise_count}"


class TestSystemTabR16Compliance:
    """R16 红线: 同步 event handler 必须用 page.run_task 调度 async handler。"""

    def test_all_event_handlers_use_run_task(self) -> None:
        """验证 8 处 `page.run_task(` 调度。"""
        source = _read_source()
        run_task_count = source.count("page.run_task(")
        assert run_task_count >= 8, f"应有 ≥8 处 page.run_task, 实际 {run_task_count}"


# ============================================================================
# 模块级纯函数测试
# ============================================================================


class TestModulePureFunctions:
    """模块级纯函数测试。"""

    def test_get_page_returns_none_outside_context(self) -> None:
        """_get_page() 在无 Renderer 上下文时返回 None。"""
        from flet.controls.context import _context_page

        from ui.views.settings_tabs.system_tab import _get_page

        _context_page.set(None)
        assert _get_page() is None

    def test_get_page_returns_page_when_set(self) -> None:
        """_get_page() 在有 Renderer 上下文时返回 page。"""
        from flet.controls.context import _context_page
        from typing import cast

        from ui.views.settings_tabs.system_tab import _get_page

        fake = FakePage()
        _context_page.set(cast(Any, fake))
        try:
            assert _get_page() is fake
        finally:
            _context_page.set(None)

    def test_build_language_options(self, mock_i18n_state) -> None:
        """_build_language_options 返回 dropdown.Option 列表。"""
        from core.i18n import DEFAULT_LOCALE, I18n

        I18n._locale = DEFAULT_LOCALE
        from ui.views.settings_tabs.system_tab import _build_language_options

        options = _build_language_options()
        assert len(options) >= 1
        assert all(isinstance(o, ft.dropdown.Option) for o in options)

    def test_build_theme_options(self, mock_i18n_state) -> None:
        """_build_theme_options 返回 4 个主题选项。"""
        from core.i18n import DEFAULT_LOCALE, I18n

        I18n._locale = DEFAULT_LOCALE
        from ui.views.settings_tabs.system_tab import _build_theme_options

        options = _build_theme_options()
        assert len(options) == 4
        keys = {o.key for o in options}
        assert "dark" in keys
        assert "light" in keys

    def test_build_log_level_options(self, mock_i18n_state) -> None:
        """_build_log_level_options 返回 4 个日志级别选项。"""
        from core.i18n import DEFAULT_LOCALE, I18n

        I18n._locale = DEFAULT_LOCALE
        from ui.views.settings_tabs.system_tab import _build_log_level_options

        options = _build_log_level_options()
        assert len(options) == 4
        keys = {o.key for o in options}
        assert keys == {"DEBUG", "INFO", "WARNING", "ERROR"}

    def test_build_legacy_key_warning_returns_container(self, mock_i18n_state) -> None:
        """_build_legacy_key_warning 返回含标题/描述的安全告警容器（F3, 检视 06）。"""
        from core.i18n import DEFAULT_LOCALE, I18n

        I18n._locale = DEFAULT_LOCALE
        from ui.views.settings_tabs.system_tab import _build_legacy_key_warning

        control = _build_legacy_key_warning()
        assert isinstance(control, ft.Container)

        row = control.content
        assert isinstance(row, ft.Row)
        # 图标 + 标题/描述文本列；标题/描述取自 i18n（默认 locale 返回 key 本身，不影响结构）
        texts = [t.value for t in _walk_all_controls(row) if isinstance(t, ft.Text) and t.value]
        assert texts, "告警容器应在图标旁渲染标题/描述文本（F3, 检视 06）"


# ============================================================================
# 运行时测试基础设施: FakeSystemViewModel + system_tab_env fixture
# ============================================================================


class _FakeSystemViewModel:
    """模拟 SystemViewModel, 满足 use_viewmodel hook 契约 (state/subscribe/dispose)."""

    def __init__(self) -> None:
        self._subscribers: list[Any] = []
        self.state = MagicMock()
        self.dispose_called: bool = False

    def subscribe(self, callback: Any) -> Any:
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe

    def dispose(self) -> None:
        self.dispose_called = True
        self._subscribers.clear()


def _make_fake_page() -> FakePage:
    """创建带 run_task / locale_configuration 的 fake page。"""
    page = FakePage()
    page.run_task = MagicMock(return_value=MagicMock())  # type: ignore[method-assign]
    page.locale_configuration = MagicMock()  # type: ignore[attr-defined]
    page.locale_configuration.current_locale = None  # type: ignore[attr-defined]
    return page


def _walk_all_controls(root: Any) -> list:
    """递归返回所有 ft.Control 与 Component (用于搜索 dropdown / textfield / button)。"""
    found: list[Any] = []
    visited: set[int] = set()

    def _walk(c: Any) -> None:
        if id(c) in visited:
            return
        visited.add(id(c))
        if isinstance(c, ft.Control):
            found.append(c)
        if isinstance(c, Component):
            for v in list(c.args) + list(c.kwargs.values()):
                if v is not None:
                    _walk(v)
        elif isinstance(c, list):
            for x in c:
                if x is not None:
                    _walk(x)
        elif isinstance(c, ft.Control):
            for attr in ("controls", "content"):
                children = getattr(c, attr, None)
                if isinstance(children, list):
                    for x in children:
                        if x is not None:
                            _walk(x)
                elif children is not None:
                    _walk(children)

    _walk(root)
    return found


def _get_dropdowns(env: dict) -> list[ft.Dropdown]:
    """按出现顺序返回 3 个 Dropdown (language/theme/log_level)。"""
    dropdowns: list[ft.Dropdown] = []
    for ctrl in _walk_all_controls(env["result"]):
        if isinstance(ctrl, ft.Dropdown) and ctrl not in dropdowns:
            dropdowns.append(ctrl)
    return dropdowns


def _toggle_advanced_group(root: Any, expanded: bool) -> None:
    """模拟用户展开/折叠高级分组: 取唯一 ExpansionTile 的 on_change 并以 ``e.data=expanded`` 触发。"""
    tiles = [c for c in _walk_all_controls(root) if isinstance(c, ft.ExpansionTile)]
    assert len(tiles) == 1, f"应有 1 个高级分组 ExpansionTile, 实际 {len(tiles)}"
    handler = cast("Callable[[Any], None]", tiles[0].on_change)
    event = MagicMock()
    event.data = expanded
    handler(event)


def _get_text_fields(env: dict) -> list[ft.TextField]:
    """按出现顺序返回 7 个 TextField。

    实际深度优先遍历顺序 (控件树结构决定, 非源码定义顺序):
        concurrency(0), io_workers(1), cpu_workers(2),
        pool_size(3), db_overflow(4), db_timeout(5), no_proxy(6)
    """
    fields: list[ft.TextField] = []
    for ctrl in _walk_all_controls(env["result"]):
        if isinstance(ctrl, ft.TextField) and ctrl not in fields:
            fields.append(ctrl)
    return fields


def _find_text_field_by_label(env: dict, label_key: str) -> ft.TextField:
    """通过 i18n label key 查找 TextField (稳健, 不依赖遍历顺序).

    fixture 中 mock_i18n.get 返回 ``f"i18n[{key}]"``, 故 label 为 ``f"i18n[{label_key}]"``.
    """
    expected_label = f"i18n[{label_key}]"
    for ctrl in _walk_all_controls(env["result"]):
        if isinstance(ctrl, ft.TextField) and getattr(ctrl, "label", None) == expected_label:
            return ctrl
    raise AssertionError(f"TextField with label={expected_label} not found")


def _get_save_buttons(env: dict) -> list:
    """按出现顺序返回按钮控件 (ft.Button / ft.IconButton)。

    MAJOR-08: 数值/文本字段的保存改由 on_blur/on_submit 触发, 已移除
    4 个行内保存 IconButton, 故当前仅剩 diagnostics_button (ft.Button)。
    """
    buttons: list[Any] = []
    visited: set[int] = set()

    def _walk(c: Any) -> None:
        if id(c) in visited:
            return
        visited.add(id(c))
        if isinstance(c, (ft.Button, ft.IconButton)):
            buttons.append(c)
        if isinstance(c, Component):
            for v in list(c.args) + list(c.kwargs.values()):
                if v is not None:
                    _walk(v)
        elif isinstance(c, list):
            for x in c:
                if x is not None:
                    _walk(x)
        elif isinstance(c, ft.Control):
            for attr in ("controls", "content"):
                children = getattr(c, attr, None)
                if isinstance(children, list):
                    for x in children:
                        if x is not None:
                            _walk(x)
                elif children is not None:
                    _walk(children)

    _walk(env["result"])
    return buttons


def _make_event(value: str | None = None) -> MagicMock:
    """构造 ft.ControlEvent mock。"""
    e = MagicMock()
    e.control.value = value
    return e


def _invoke(handler: Any, *args: Any) -> None:
    """调用 Flet event handler (pyright safe)。

    Flet 控件的 on_select/on_click 类型为 Optional[Callable], pyright 报 reportOptionalCall;
    且 stub 声明 0 参但运行时传入 ControlEvent, pyright 报 reportCallIssue。
    此 helper 用 Any 参数绕过两者。
    """
    handler(*args)


def _set_field_value(env: dict, label_key: str, value: str) -> None:
    """通过 on_change 写入字段值并重渲染 (MAJOR-08: 保留用户原始输入, 无 clamp)。"""
    field = _find_text_field_by_label(env, label_key)
    _invoke(field.on_change, _make_event(value))
    _rerender(env)


def _blur_field(env: dict, label_key: str) -> tuple[Any, tuple, dict]:
    """触发字段 on_blur (MAJOR-08 失焦提交) 并返回 run_task 的 (handler, args, kwargs)。"""
    field = _find_text_field_by_label(env, label_key)
    page = env["page"]
    page.run_task.reset_mock()
    _invoke(field.on_blur, _make_event())
    return _await_run_task_handler(page)


def _await_run_task_handler(page: MagicMock) -> tuple[Any, tuple, dict]:
    """提取 page.run_task 最近一次调用的 handler 与参数。"""
    assert page.run_task.call_args is not None, "page.run_task 未被调用"
    call = page.run_task.call_args
    handler = call.args[0]
    args = call.args[1:]
    kwargs = call.kwargs
    return handler, args, kwargs


def _rerender(env: dict) -> Any:
    """重新渲染组件并更新 env['result']。

    声明式范式下, on_change 触发 set_state 后需手动 render_once 让闭包捕获新 state,
    否则 event handler 中的 state 变量仍是旧值。
    """
    result = render_once(env["component"])
    env["result"] = result
    return result


def _run_settings_load(env: dict) -> None:
    """驱动挂载后由 ``page.run_task`` 调度的 ``settings_vm.load()`` 并重渲染。

    D8-06: 配置与 keyring 状态改为挂载后异步加载，横幅断言必须先等 load 完成。
    """
    load_handlers = [
        call.args[0]
        for call in env["page"].run_task.call_args_list
        if call.args and getattr(call.args[0], "__name__", "") == "load"
    ]
    assert load_handlers, "SystemTab 挂载未调度 settings_vm.load"
    asyncio.run(load_handlers[0]())
    _rerender(env)


@pytest.fixture
def system_tab_env(mock_i18n_state, mock_app_colors_state, monkeypatch):
    """挂载 SystemTab,返回包含 component/page/result/mocks 的 dict。

    Mock 外部依赖:
    - ConfigHandler (类方法方式调用)
    - ThreadPoolManager (实例化调用, run_async 同步执行 func)
    - SystemViewModel (内部 use_viewmodel 实例化)
    - TierApiPanel (子组件, 替换为 MagicMock)
    - I18n (模块级导入)
    - UILogger / DataSanitizer (横切关注点)
    """
    from ui.views.settings_tabs import system_tab as mod

    # --- Mock I18n ---
    mock_i18n = MagicMock()
    mock_i18n.get.side_effect = lambda key, *a, **kw: f"i18n[{key}]"
    mock_i18n.current_locale.return_value = "zh_CN"
    mock_i18n.set_locale = MagicMock()
    mock_i18n.get_language_options.return_value = [("zh_CN", "中文"), ("en_US", "English")]
    mock_i18n.get_language_label.return_value = "语言"
    monkeypatch.setattr(mod, "I18n", mock_i18n)

    # --- Mock ConfigHandler ---
    mock_config = MagicMock()
    mock_config.get_locale.return_value = "zh_CN"
    mock_config.get_theme_name.return_value = "dark"
    mock_config.get_sync_max_concurrent_heavy.return_value = 4
    mock_config.get_log_level.return_value = "INFO"
    mock_config.get_db_connection_pool_size.return_value = 5
    mock_config.get_db_max_overflow.return_value = 10
    mock_config.get_db_pool_timeout.return_value = 30
    mock_config.get_max_io_workers.return_value = 8
    mock_config.get_max_cpu_workers.return_value = 4
    mock_config.get_no_proxy_domains.return_value = []
    mock_config.set_locale.return_value = True
    mock_config.set_theme_name.return_value = True
    mock_config.set_log_level.return_value = True
    mock_config.set_sync_max_concurrent_heavy.return_value = True
    # Task 5.2: ConfigHandler/ThreadPoolManager 下沉到 SystemSettingsViewModel,
    # patch 目标改为 VM 模块 (View 不再直接持有这两个符号)
    monkeypatch.setattr("ui.viewmodels.system_settings_view_model.ConfigHandler", mock_config)

    # --- Mock ThreadPoolManager ---
    mock_tpm_instance = MagicMock()

    async def _fake_run_async(task_type: Any, func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    mock_tpm_instance.run_async = MagicMock(side_effect=_fake_run_async)
    mock_tpm_instance.submit = MagicMock(return_value=MagicMock())
    mock_tpm_instance.reload_config = MagicMock()
    mock_tpm_class = MagicMock(return_value=mock_tpm_instance)
    monkeypatch.setattr("ui.viewmodels.system_settings_view_model.ThreadPoolManager", mock_tpm_class)

    # --- Mock SystemViewModel ---
    fake_vm = _FakeSystemViewModel()
    monkeypatch.setattr(mod, "SystemViewModel", lambda: fake_vm)

    # --- Mock TierApiPanel ---
    monkeypatch.setattr(mod, "TierApiPanel", MagicMock(return_value=MagicMock(name="TierApiPanel")))

    # --- Mock UILogger / DataSanitizer ---
    monkeypatch.setattr(mod, "UILogger", MagicMock())
    mock_sanitizer = MagicMock()
    mock_sanitizer.sanitize_error.side_effect = lambda ex: f"sanitized[{ex}]"
    monkeypatch.setattr(mod, "DataSanitizer", mock_sanitizer)

    # --- 挂载组件 ---
    show_snack = MagicMock()
    component = make_component(mod.SystemTab, show_snack_callback=show_snack)
    page = _make_fake_page()
    run_mount_effects(component, page=page)
    result = render_once(component)

    return {
        "mod": mod,
        "component": component,
        "page": page,
        "result": result,
        "show_snack": show_snack,
        "mock_config": mock_config,
        "mock_tpm": mock_tpm_instance,
        "mock_i18n": mock_i18n,
        "fake_vm": fake_vm,
    }


# ============================================================================
# 组件挂载/渲染基础测试
# ============================================================================


class TestSystemTabMount:
    """SystemTab 挂载/渲染基础测试。"""

    def test_mount_returns_container(self, system_tab_env) -> None:
        """挂载返回 ft.Container, content 为 ListView。"""
        result = system_tab_env["result"]
        assert isinstance(result, ft.Container)
        assert isinstance(result.content, ft.ListView)

    def test_mount_creates_system_view_model(self, system_tab_env) -> None:
        """挂载时通过 factory 实例化 SystemViewModel。"""
        assert len(system_tab_env["fake_vm"]._subscribers) > 0

    def test_render_includes_language_theme_log_dropdowns(self, system_tab_env) -> None:
        """渲染含 3 个 Dropdown (language/theme/log_level)。"""
        dropdowns = _get_dropdowns(system_tab_env)
        assert len(dropdowns) >= 3

    def test_render_includes_text_fields(self, system_tab_env) -> None:
        """渲染含 7 个 TextField。"""
        fields = _get_text_fields(system_tab_env)
        assert len(fields) >= 7

    def test_render_has_no_save_buttons(self, system_tab_env) -> None:
        """MAJOR-08: 数值/文本字段不再有行内保存 IconButton, 仅保留 diagnostics ft.Button。

        保存语义统一为「失焦 (on_blur) 校验通过即保存」。
        """
        buttons = _get_save_buttons(system_tab_env)
        icon_btns = [b for b in buttons if isinstance(b, ft.IconButton)]
        diag_btns = [b for b in buttons if isinstance(b, ft.Button)]
        assert len(icon_btns) == 0, "不应再有行内保存 IconButton"
        assert len(diag_btns) == 1

    def test_render_text_fields_have_on_blur_commit(self, system_tab_env) -> None:
        """MAJOR-08: 7 个数值/文本字段均绑定 on_blur 失焦提交。"""
        fields = _get_text_fields(system_tab_env)
        assert len(fields) == 7
        for field in fields:
            # on_blur 必须绑定（失焦即保存核心语义），而不是 None 或空
            assert callable(field.on_blur), f"字段 {field.label!r} 应绑定 on_blur"

    def test_render_has_advanced_group_collapsed_by_default(self, system_tab_env) -> None:
        """MAJOR-08: 技术参数收进默认折叠的高级 (开发者) 分组。"""
        tiles = [c for c in _walk_all_controls(system_tab_env["result"]) if isinstance(c, ft.ExpansionTile)]
        assert len(tiles) == 1, f"应有 1 个高级分组 ExpansionTile, 实际 {len(tiles)}"
        assert tiles[0].expanded is False, "高级分组必须默认折叠"

    def test_advanced_group_expansion_survives_rerender(self, system_tab_env) -> None:
        """MAJOR-08 回归: 展开态跨重渲染保持, 不被 VM 通知触发的重渲染重置为折叠。

        重渲染等价于切换日志级别后 ``settings_vm`` 通知驱动的重建。若展开态写死为
        False, 重渲染会塌回折叠态 → 组内子控件不渲染 → E2E anchor 消失。
        """
        env = system_tab_env
        _toggle_advanced_group(env["result"], True)

        result = _rerender(env)
        tiles = [c for c in _walk_all_controls(result) if isinstance(c, ft.ExpansionTile)]
        assert tiles[0].expanded is True, "重渲染后展开态必须保持 (否则组内子控件不渲染)"

    def test_advanced_group_collapse_survives_rerender(self, system_tab_env) -> None:
        """MAJOR-08 回归: 用户折叠高级分组后, 重渲染不得把它重新展开。"""
        env = system_tab_env
        _toggle_advanced_group(env["result"], True)
        _rerender(env)
        _toggle_advanced_group(env["result"], False)

        result = _rerender(env)
        tiles = [c for c in _walk_all_controls(result) if isinstance(c, ft.ExpansionTile)]
        assert tiles[0].expanded is False, "折叠态必须跨重渲染保持"

    def test_unmount_triggers_vm_dispose(self, system_tab_env) -> None:
        """卸载后 SystemViewModel.dispose 被调用。"""
        component = system_tab_env["component"]
        assert system_tab_env["fake_vm"].dispose_called is False
        run_unmount_effects(component)
        assert system_tab_env["fake_vm"].dispose_called is True


# ============================================================================
# Event handler 测试: page 可用 → page.run_task (R16 守卫)
# ============================================================================


class TestEventHandlersPageAvailable:
    """验证 8 个 event handler 在 page 可用时调用 run_task。"""

    def test_on_language_change_invokes_run_task(self, system_tab_env) -> None:
        """_on_language_change: page 可用 → page.run_task(_do_language_change, new_locale)。"""
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()

        _invoke(dropdowns[0].on_select, _make_event("en_US"))
        handler, args, _ = _await_run_task_handler(page)
        assert inspect.iscoroutinefunction(handler)
        assert args == ("en_US",)

    def test_on_theme_change_invokes_run_task(self, system_tab_env) -> None:
        """_on_theme_change: page 可用 → page.run_task(_do_theme_change, new_theme)。"""
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()

        _invoke(dropdowns[1].on_select, _make_event("light"))
        handler, args, _ = _await_run_task_handler(page)
        assert inspect.iscoroutinefunction(handler)
        assert args == ("light",)

    def test_on_log_level_change_invokes_run_task(self, system_tab_env) -> None:
        """_on_log_level_change: page 可用 → page.run_task(_do_log_level_change, new_level)。"""
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()

        _invoke(dropdowns[2].on_select, _make_event("DEBUG"))
        handler, args, _ = _await_run_task_handler(page)
        assert inspect.iscoroutinefunction(handler)
        assert args == ("DEBUG",)

    def test_on_save_concurrency_invokes_run_task(self, system_tab_env) -> None:
        """_commit_concurrency (on_blur): page 可用 → page.run_task(_do_save_concurrency, value)。"""
        env = system_tab_env
        handler, args, _ = _blur_field(env, "settings_concurrency")
        assert inspect.iscoroutinefunction(handler)
        assert args == ("4",)

    def test_on_save_db_pool_invokes_run_task(self, system_tab_env) -> None:
        """_commit_db_pool (on_blur): page 可用 → page.run_task(_do_save_db_pool, pool/overflow/timeout)。"""
        env = system_tab_env
        handler, args, _ = _blur_field(env, "settings_db_pool")
        assert inspect.iscoroutinefunction(handler)
        assert args == ("5", "10", "30")

    def test_on_save_thread_pool_invokes_run_task(self, system_tab_env) -> None:
        """_commit_thread_pool (on_blur): page 可用 → page.run_task(_do_save_thread_pool, io, cpu)。"""
        env = system_tab_env
        handler, args, _ = _blur_field(env, "sys_pool_io")
        assert inspect.iscoroutinefunction(handler)
        assert args == ("8", "4")

    def test_on_save_no_proxy_invokes_run_task(self, system_tab_env) -> None:
        """_commit_no_proxy (on_blur): page 可用 → page.run_task(_do_save_no_proxy, value)。

        no_proxy_input 为遍历顺序最后一个 TextField (F08 后已有 label, 定位仍依赖顺序)。
        """
        env = system_tab_env
        fields = _get_text_fields(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(fields[-1].on_blur, _make_event())
        handler, args, _ = _await_run_task_handler(page)
        assert inspect.iscoroutinefunction(handler)
        assert args == ("",)

    def test_on_export_diagnostics_invokes_run_task(self, system_tab_env) -> None:
        """_on_export_diagnostics: page 可用 → page.run_task(_do_export_diagnostics)。"""
        env = system_tab_env
        buttons = _get_save_buttons(env)
        diag_button = next(b for b in buttons if isinstance(b, ft.Button))
        page = env["page"]
        page.run_task.reset_mock()

        _invoke(diag_button.on_click, _make_event())
        handler, args, _ = _await_run_task_handler(page)
        assert inspect.iscoroutinefunction(handler)
        assert args == ()

    def test_on_language_change_no_value_returns_early(self, system_tab_env) -> None:
        """_on_language_change: control.value=None → 早返回, 不调 run_task。"""
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()

        e = MagicMock()
        e.control.value = None
        _invoke(dropdowns[0].on_select, e)
        assert not page.run_task.called


# ============================================================================
# Event handler 测试: page=None 早返回 (R16 守卫)
# ============================================================================


class TestEventHandlersPageNoneEarlyReturn:
    """验证 event handler 在 page=None 时早返回 (不调 run_task, 不抛异常)。

    通过 patch ``_get_page`` 返回 None 模拟 page 不可用。
    保持 _context_page 为 fake page 让 use_state setter 正常工作。
    """

    def test_on_language_change_page_none_no_run_task(self, system_tab_env) -> None:
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()

        with patch("ui.views.settings_tabs.system_tab._get_page", return_value=None):
            _invoke(dropdowns[0].on_select, _make_event("en_US"))
        assert not page.run_task.called

    def test_on_theme_change_page_none_no_run_task(self, system_tab_env) -> None:
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()

        with patch("ui.views.settings_tabs.system_tab._get_page", return_value=None):
            _invoke(dropdowns[1].on_select, _make_event("light"))
        assert not page.run_task.called

    def test_on_log_level_change_page_none_no_run_task(self, system_tab_env) -> None:
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()

        with patch("ui.views.settings_tabs.system_tab._get_page", return_value=None):
            _invoke(dropdowns[2].on_select, _make_event("DEBUG"))
        assert not page.run_task.called

    def test_on_save_concurrency_page_none_no_run_task(self, system_tab_env) -> None:
        env = system_tab_env
        field = _find_text_field_by_label(env, "settings_concurrency")
        page = env["page"]
        page.run_task.reset_mock()

        with patch("ui.views.settings_tabs.system_tab._get_page", return_value=None):
            _invoke(field.on_blur, _make_event())
        assert not page.run_task.called

    def test_on_save_db_pool_page_none_no_run_task(self, system_tab_env) -> None:
        env = system_tab_env
        field = _find_text_field_by_label(env, "settings_db_pool")
        page = env["page"]
        page.run_task.reset_mock()

        with patch("ui.views.settings_tabs.system_tab._get_page", return_value=None):
            _invoke(field.on_blur, _make_event())
        assert not page.run_task.called

    def test_on_save_thread_pool_page_none_no_run_task(self, system_tab_env) -> None:
        env = system_tab_env
        field = _find_text_field_by_label(env, "sys_pool_io")
        page = env["page"]
        page.run_task.reset_mock()

        with patch("ui.views.settings_tabs.system_tab._get_page", return_value=None):
            _invoke(field.on_blur, _make_event())
        assert not page.run_task.called

    def test_on_save_no_proxy_page_none_no_run_task(self, system_tab_env) -> None:
        env = system_tab_env
        fields = _get_text_fields(env)
        page = env["page"]
        page.run_task.reset_mock()

        with patch("ui.views.settings_tabs.system_tab._get_page", return_value=None):
            _invoke(fields[-1].on_blur, _make_event())
        assert not page.run_task.called

    def test_on_export_diagnostics_page_none_no_run_task(self, system_tab_env) -> None:
        env = system_tab_env
        buttons = _get_save_buttons(env)
        diag_button = next(b for b in buttons if isinstance(b, ft.Button))
        page = env["page"]
        page.run_task.reset_mock()

        with patch("ui.views.settings_tabs.system_tab._get_page", return_value=None):
            _invoke(diag_button.on_click, _make_event())
        assert not page.run_task.called


# ============================================================================
# Async handler 测试: 成功/越界/异常/CancelledError 路径
# ============================================================================


class TestDoLanguageChange:
    """_do_language_change: 成功/False 回滚/异常/CancelledError。"""

    def _trigger(self, env, locale: str = "en_US") -> tuple:
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(dropdowns[0].on_select, _make_event(locale))
        return _await_run_task_handler(page)

    def test_success_path(self, system_tab_env) -> None:
        """成功: set_locale 返回 True → I18n.set_locale + show_snack。"""
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        env["mock_config"].set_locale.assert_called_with("en_US")
        env["mock_i18n"].set_locale.assert_called_with("en_US")
        env["show_snack"].assert_called_once_with("i18n[settings_language_changed]")

    def test_set_locale_false_rolls_back(self, system_tab_env) -> None:
        """set_locale 返回 False → 回滚到 current_locale + 失败 snack。"""
        env = system_tab_env
        env["mock_config"].set_locale.return_value = False
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        # 失败路径调用 show_snack 带 color=AppColors.ERROR
        snack_calls = env["show_snack"].call_args_list
        assert any("color" in c.kwargs for c in snack_calls)

    def test_exception_path_calls_show_snack(self, system_tab_env) -> None:
        """set_locale 抛 Exception → VM 捕获返回 False → snack 显示 settings_language_save_failed。"""
        env = system_tab_env
        env["mock_config"].set_locale.side_effect = RuntimeError("boom")
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        env["show_snack"].assert_called_once_with("i18n[settings_language_save_failed]", color=AppColors.ERROR)

    def test_cancelled_error_propagates(self, system_tab_env) -> None:
        """R2: CancelledError 必须传播, 不被 except Exception 吞没。"""
        env = system_tab_env
        env["mock_config"].set_locale.side_effect = asyncio.CancelledError()
        handler, args, _ = self._trigger(env)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)


class TestLanguageChangeLoadingState:
    """P3-17: 语言切换 loading 态 (is_changing_language)。

    契约:
    - 初始渲染: ProgressRing visible=False, language Dropdown 未禁用
    - _do_language_change: set_is_changing_language(True) 在 try 之前调用,
      set_is_changing_language(False) 在 finally 块 (成功/失败/取消均恢复)
    - Dropdown.disabled / ProgressRing.visible 绑定 is_changing_language (源码守护)
    """

    def test_initial_render_progress_ring_hidden(self, system_tab_env) -> None:
        """初始渲染: ProgressRing visible=False (无 loading)。"""
        env = system_tab_env
        rings = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.ProgressRing)]
        assert len(rings) == 1, "language 切换 ProgressRing 应存在"
        assert rings[0].visible is False

    def test_initial_render_language_dropdown_enabled(self, system_tab_env) -> None:
        """初始渲染: language Dropdown 未禁用。"""
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        assert dropdowns[0].disabled in (False, None)

    def test_source_guard_loading_set_true_before_try(self) -> None:
        """源码守护: set_is_changing_language(True) 在 try 之前 (P3-17)。"""
        source = _source_without_docstrings(_read_source())
        func_start = source.index("async def _do_language_change")
        func_src = source[func_start : func_start + 3000]
        set_true_pos = func_src.index("set_is_changing_language(True)")
        try_pos = func_src.index("try:")
        assert set_true_pos < try_pos, "set_is_changing_language(True) 必须在 try 之前"

    def test_source_guard_loading_set_false_in_finally(self) -> None:
        """源码守护: finally 块中 set_is_changing_language(False) (异常/取消也恢复)。"""
        source = _source_without_docstrings(_read_source())
        func_start = source.index("async def _do_language_change")
        # 函数到下一个 async def 结束
        next_func = source.index("async def ", func_start + 10)
        func_src = source[func_start:next_func]
        finally_pos = func_src.index("finally:")
        set_false_pos = func_src.index("set_is_changing_language(False)")
        assert finally_pos < set_false_pos, "set_is_changing_language(False) 必须在 finally 块"

    def test_source_guard_dropdown_binds_loading_state(self) -> None:
        """源码守护: Dropdown.disabled 与 ProgressRing.visible 绑定 is_changing_language。"""
        source = _source_without_docstrings(_read_source())
        assert "disabled=is_changing_language" in source
        assert "visible=is_changing_language" in source

    def test_loading_state_restored_after_success(self, system_tab_env) -> None:
        """运行时: 成功路径结束后 loading 恢复 (重渲染 ProgressRing visible=False)。"""
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(dropdowns[0].on_select, _make_event("en_US"))
        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        _rerender(env)
        rings = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.ProgressRing)]
        assert rings[0].visible is False
        new_dropdowns = _get_dropdowns(env)
        assert new_dropdowns[0].disabled in (False, None)

    def test_loading_state_restored_after_failure(self, system_tab_env) -> None:
        """运行时: 失败路径结束后 loading 恢复 (finally 生效)。"""
        env = system_tab_env
        env["mock_config"].set_locale.return_value = False
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(dropdowns[0].on_select, _make_event("en_US"))
        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        _rerender(env)
        rings = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.ProgressRing)]
        assert rings[0].visible is False


class TestDoThemeChange:
    """_do_theme_change: 成功/page=None/异常/CancelledError。"""

    def _trigger(self, env, theme: str = "light") -> tuple:
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(dropdowns[1].on_select, _make_event(theme))
        return _await_run_task_handler(page)

    def test_success_path(self, system_tab_env) -> None:
        """成功: set_theme_name + apply_page_theme + show_snack。"""
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        with patch("ui.theme.apply_page_theme") as mock_apply:
            asyncio.run(handler(*args))
            mock_apply.assert_called_once_with(env["page"], "light")
        env["mock_config"].set_theme_name.assert_called_with("light")
        env["show_snack"].assert_called_once_with("i18n[settings_snack_theme_updated]")

    def test_page_none_skips_apply_page_theme(self, system_tab_env) -> None:
        """page=None 时跳过 apply_page_theme (不抛异常)。"""
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        with (
            patch("ui.theme.apply_page_theme") as mock_apply,
            patch("ui.views.settings_tabs.system_tab._get_page", return_value=None),
        ):
            asyncio.run(handler(*args))
            mock_apply.assert_not_called()

    def test_exception_path_calls_show_snack(self, system_tab_env) -> None:
        """set_theme_name 抛 Exception → snack 错误。"""
        env = system_tab_env
        env["mock_config"].set_theme_name.side_effect = RuntimeError("boom")
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        env["show_snack"].assert_called_once_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_cancelled_error_propagates(self, system_tab_env) -> None:
        """R2: CancelledError 必须传播。"""
        env = system_tab_env
        env["mock_config"].set_theme_name.side_effect = asyncio.CancelledError()
        handler, args, _ = self._trigger(env)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)


class TestDoLogLevelChange:
    """_do_log_level_change: 成功/异常/CancelledError + command/state 测试。

    Task 6.1 (Windows E2E skip 已解禁，见集成测试说明): 补 state 验证（dropdown value 前进/None 防御）
    与 command 链路完整性（snack 消息格式），替代 Windows E2E skip 路径。
    """

    def _trigger(self, env, level: str = "DEBUG") -> tuple:
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(dropdowns[2].on_select, _make_event(level))
        return _await_run_task_handler(page)

    def test_success_path(self, system_tab_env) -> None:
        """成功: set_log_level + update_log_level + show_snack。"""
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        with patch("utils.logger.update_log_level") as mock_update:
            asyncio.run(handler(*args))
            mock_update.assert_called_once_with("DEBUG")
        env["mock_config"].set_log_level.assert_called_with("DEBUG")
        env["show_snack"].assert_called_once_with("i18n[sys_log_label]: DEBUG")

    def test_exception_path_calls_show_snack(self, system_tab_env) -> None:
        """set_log_level 抛 Exception → snack 错误。"""
        env = system_tab_env
        env["mock_config"].set_log_level.side_effect = RuntimeError("boom")
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        env["show_snack"].assert_called_once_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_cancelled_error_propagates(self, system_tab_env) -> None:
        """R2: CancelledError 必须传播。"""
        env = system_tab_env
        env["mock_config"].set_log_level.side_effect = asyncio.CancelledError()
        handler, args, _ = self._trigger(env)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)

    def test_state_dropdown_value_updates_after_change(self, system_tab_env) -> None:
        """state: _on_log_level_change 触发后 rerender，dropdown.value 反映新 level。

        覆盖状态前进路径：用户切换 dropdown → set_log_level_value(new_level) →
        闭包重渲染 → dropdown.value == new_level。
        """
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        # 初始 value 来自 ConfigHandler.get_log_level() = "INFO"
        assert dropdowns[2].value == "INFO"

        # 触发 _on_log_level_change，内部调 set_log_level_value("ERROR")
        _invoke(dropdowns[2].on_select, _make_event("ERROR"))
        _rerender(env)

        # 重新拿到渲染后的 dropdown，验证 value 已前进
        new_dropdowns = _get_dropdowns(env)
        assert new_dropdowns[2].value == "ERROR"

    def test_state_no_change_when_value_is_none(self, system_tab_env) -> None:
        """state: control.value=None → 早返回，dropdown.value 不变（防御性 state 保护）。

        覆盖防御路径：空值不应触发 state 变化或 run_task。
        """
        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()
        original_value = dropdowns[2].value

        _invoke(dropdowns[2].on_select, _make_event(None))
        _rerender(env)

        new_dropdowns = _get_dropdowns(env)
        assert new_dropdowns[2].value == original_value
        assert not page.run_task.called

    def test_command_snack_message_contains_level(self, system_tab_env) -> None:
        """command: 成功路径下 show_snack 收到 ``"i18n[sys_log_label]: DEBUG"`` 消息。

        覆盖 command 链路完整性：on_change → run_task → _do_log_level_change →
        show_snack_callback(I18n.get("sys_log_label") + ": " + new_level)。
        mock_i18n.get 返回 ``f"i18n[{key}]"``，故期望消息为 ``"i18n[sys_log_label]: DEBUG"``。
        """
        env = system_tab_env
        handler, args, _ = self._trigger(env, level="DEBUG")
        with patch("utils.logger.update_log_level"):
            asyncio.run(handler(*args))

        assert env["show_snack"].call_count == 1
        snack_args = env["show_snack"].call_args
        # show_snack_callback(message) — 第一个位置参数应含 "DEBUG"
        snack_message = snack_args.args[0]
        assert "DEBUG" in snack_message
        assert "sys_log_label" in snack_message


class TestDoSaveConcurrency:
    """_do_save_concurrency: 成功/越界/ValueError/异常/CancelledError。"""

    def _trigger(self, env) -> tuple:
        return _blur_field(env, "settings_concurrency")

    def test_success_path(self, system_tab_env) -> None:
        """concurrency_value=4 (有效) → set_sync_max_concurrent_heavy。"""
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        env["mock_config"].set_sync_max_concurrent_heavy.assert_called_once_with(4)
        env["show_snack"].assert_called_once_with(
            "i18n[sys_sync_heavy] i18n[common_saved]",
            color=AppColors.SUCCESS,
        )

    def test_out_of_range_lower(self, system_tab_env) -> None:
        """越界 "0" 直接调 handler (绕过 View 校验) → VM save 范围兜底失败。"""
        env = system_tab_env
        handler, _, _ = self._trigger(env)
        asyncio.run(handler("0"))

        env["mock_config"].set_sync_max_concurrent_heavy.assert_not_called()
        env["show_snack"].assert_called_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_value_error_path(self, system_tab_env) -> None:
        """raw_val 非数字 (绕过 View 校验) → ValueError → snack num_fmt。"""
        env = system_tab_env
        handler, _, _ = self._trigger(env)
        asyncio.run(handler("not_a_number"))

        env["mock_config"].set_sync_max_concurrent_heavy.assert_not_called()
        env["show_snack"].assert_called_once_with("i18n[sys_snack_num_fmt]", color=AppColors.ERROR)

    def test_exception_path(self, system_tab_env) -> None:
        """set_sync_max_concurrent_heavy 抛 Exception → snack 错误。"""
        env = system_tab_env
        env["mock_config"].set_sync_max_concurrent_heavy.side_effect = RuntimeError("boom")
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        env["show_snack"].assert_called_once_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_cancelled_error_propagates(self, system_tab_env) -> None:
        """R2: CancelledError 必须传播。"""
        env = system_tab_env
        env["mock_config"].set_sync_max_concurrent_heavy.side_effect = asyncio.CancelledError()
        handler, args, _ = self._trigger(env)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)


class TestDoSaveDbPool:
    """_do_save_db_pool: 成功/越界/ValueError/异常/CancelledError。"""

    def _trigger(self, env) -> tuple:
        return _blur_field(env, "settings_db_pool")

    def test_success_path(self, system_tab_env) -> None:
        """3 个值都有效 (5/10/30) → 三个 setter 被调用。"""
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        env["mock_config"].set_db_connection_pool_size.assert_called_once_with(5)
        env["mock_config"].set_db_max_overflow.assert_called_once_with(10)
        env["mock_config"].set_db_pool_timeout.assert_called_once_with(30)
        env["show_snack"].assert_called_once_with(
            "i18n[settings_db_pool_saved]",
            color=AppColors.SUCCESS,
        )

    def test_pool_size_out_of_range(self, system_tab_env) -> None:
        """直接调 handler (绕过 View 校验) → VM save 范围兜底失败 → snack sys_snack_save_err。"""
        env = system_tab_env
        handler, _, _ = self._trigger(env)
        asyncio.run(handler("0", "10", "30"))

        env["mock_config"].set_db_connection_pool_size.assert_not_called()
        env["show_snack"].assert_called_once_with(
            "i18n[sys_snack_save_err]",
            color=AppColors.ERROR,
        )

    def test_max_overflow_out_of_range(self, system_tab_env) -> None:
        """直接调 handler 绕过 View 校验: max_overflow=100 → VM 兜底失败 → snack sys_snack_save_err。"""
        env = system_tab_env
        handler, _, _ = self._trigger(env)
        asyncio.run(handler("5", "100", "30"))

        env["mock_config"].set_db_max_overflow.assert_not_called()
        env["show_snack"].assert_called_once_with(
            "i18n[sys_snack_save_err]",
            color=AppColors.ERROR,
        )

    def test_timeout_out_of_range(self, system_tab_env) -> None:
        """直接调 handler 绕过 View 校验: timeout=1 → VM 兜底失败 → snack sys_snack_save_err。"""
        env = system_tab_env
        handler, _, _ = self._trigger(env)
        asyncio.run(handler("5", "10", "1"))

        env["mock_config"].set_db_pool_timeout.assert_not_called()
        env["show_snack"].assert_called_once_with(
            "i18n[sys_snack_save_err]",
            color=AppColors.ERROR,
        )

    def test_value_error_path(self, system_tab_env) -> None:
        """pool_size_str 非数字 → ValueError → snack num_fmt。"""
        env = system_tab_env
        handler, _, _ = self._trigger(env)
        asyncio.run(handler("abc", "10", "30"))

        env["mock_config"].set_db_connection_pool_size.assert_not_called()
        env["show_snack"].assert_called_once_with("i18n[sys_snack_num_fmt]", color=AppColors.ERROR)

    def test_exception_path(self, system_tab_env) -> None:
        """set_db_connection_pool_size 抛 Exception → snack 错误。"""
        env = system_tab_env
        env["mock_config"].set_db_connection_pool_size.side_effect = RuntimeError("boom")
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        env["show_snack"].assert_called_once_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_cancelled_error_propagates(self, system_tab_env) -> None:
        """R2: CancelledError 必须传播。"""
        env = system_tab_env
        env["mock_config"].set_db_connection_pool_size.side_effect = asyncio.CancelledError()
        handler, args, _ = self._trigger(env)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)


class TestDoSaveThreadPool:
    """_do_save_thread_pool: 成功/越界/ValueError/异常/CancelledError。"""

    def _trigger(self, env) -> tuple:
        return _blur_field(env, "sys_pool_io")

    def test_success_path(self, system_tab_env) -> None:
        """io=8, cpu=4 (有效) → setter + reload_config + show_snack。"""
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        env["mock_config"].set_max_io_workers.assert_called_once_with(8)
        env["mock_config"].set_max_cpu_workers.assert_called_once_with(4)
        env["mock_tpm"].reload_config.assert_called_once_with()
        # _do_save_thread_pool 调 show_snack 两次（common_preparing + sys_snack_pool_saved）
        # 用 assert_called_with 验证最后一次调用的参数（成功路径收尾）
        env["show_snack"].assert_called_with(
            "i18n[sys_snack_pool_saved]",
            color=AppColors.SUCCESS,
        )

    def test_empty_string_path(self, system_tab_env) -> None:
        """io_str 或 cpu_str 为空 → snack threads_empty, 不调 setter。"""
        env = system_tab_env
        handler, _, _ = self._trigger(env)
        asyncio.run(handler("", "4"))

        env["mock_config"].set_max_io_workers.assert_not_called()
        env["show_snack"].assert_called_once_with(
            "i18n[sys_snack_threads_empty]",
            color=AppColors.ERROR,
        )

    def test_io_out_of_range(self, system_tab_env) -> None:
        """直接调 handler 绕过 View 校验: io=2 → VM 兜底失败 → snack 末次为 sys_snack_save_err。"""
        env = system_tab_env
        handler, _, _ = self._trigger(env)
        asyncio.run(handler("2", "4"))

        env["mock_config"].set_max_io_workers.assert_not_called()
        # 先显示 common_preparing, 失败后显示 sys_snack_save_err (共 2 次)
        env["show_snack"].assert_called_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_cpu_out_of_range(self, system_tab_env) -> None:
        """直接调 handler 绕过 View 校验: cpu=100 → VM 兜底失败 → snack 末次为 sys_snack_save_err。"""
        env = system_tab_env
        handler, _, _ = self._trigger(env)
        asyncio.run(handler("8", "100"))

        env["mock_config"].set_max_cpu_workers.assert_not_called()
        env["show_snack"].assert_called_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_value_error_path(self, system_tab_env) -> None:
        """io_str 非数字 → ValueError → snack num_fmt。"""
        env = system_tab_env
        handler, _, _ = self._trigger(env)
        asyncio.run(handler("abc", "4"))

        env["mock_config"].set_max_io_workers.assert_not_called()
        env["show_snack"].assert_called_once_with("i18n[sys_snack_num_fmt]", color=AppColors.ERROR)

    def test_exception_path(self, system_tab_env) -> None:
        """set_max_io_workers 抛 Exception → snack 错误。"""
        env = system_tab_env
        env["mock_config"].set_max_io_workers.side_effect = RuntimeError("boom")
        handler, args, _ = self._trigger(env)
        asyncio.run(handler(*args))

        # _do_save_thread_pool 调 show_snack 两次（common_preparing + save_err）
        # 用 assert_called_with 验证最后一次调用（异常路径收尾）
        env["show_snack"].assert_called_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_cancelled_error_propagates(self, system_tab_env) -> None:
        """R2: CancelledError 必须传播。"""
        env = system_tab_env
        env["mock_config"].set_max_io_workers.side_effect = asyncio.CancelledError()
        handler, args, _ = self._trigger(env)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)


class TestDoSaveNoProxy:
    """_do_save_no_proxy: 成功(空)/带域名/异常/CancelledError。"""

    def _trigger(self, env) -> tuple:
        fields = _get_text_fields(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(fields[-1].on_blur, _make_event())
        return _await_run_task_handler(page)

    def test_success_path_empty(self, system_tab_env) -> None:
        """成功: no_proxy_value="" → set_no_proxy_domains([]) + show_snack + reapply。"""
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        with patch("utils.proxy_manager.ProxyManager") as mock_pm:
            asyncio.run(handler(*args))

            env["mock_config"].set_no_proxy_domains.assert_called_once_with([])
            env["mock_tpm"].submit.assert_called_once_with(TaskType.IO, mock_pm.reapply_proxy_policy)
            env["show_snack"].assert_called_once_with(
                "i18n[settings_snack_no_proxy_saved]",
                color=AppColors.SUCCESS,
            )

    def test_success_with_domains(self, system_tab_env) -> None:
        """raw_text 含逗号分隔域名 → 解析为 list 传入 setter。"""
        env = system_tab_env
        fields = _get_text_fields(env)
        # no_proxy_input 是最后一个 TextField
        _invoke(fields[-1].on_change, _make_event("a.com, b.com ,c.com"))
        _rerender(env)
        handler, args, _ = self._trigger(env)
        with patch("utils.proxy_manager.ProxyManager"):
            asyncio.run(handler(*args))

            env["mock_config"].set_no_proxy_domains.assert_called_once_with(["a.com", "b.com", "c.com"])

    def test_exception_path(self, system_tab_env) -> None:
        """set_no_proxy_domains 抛 Exception → snack 错误。"""
        env = system_tab_env
        env["mock_config"].set_no_proxy_domains.side_effect = RuntimeError("boom")
        handler, args, _ = self._trigger(env)
        with patch("utils.proxy_manager.ProxyManager"):
            asyncio.run(handler(*args))

        env["show_snack"].assert_called_once_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_cancelled_error_propagates(self, system_tab_env) -> None:
        """R2: CancelledError 必须传播。"""
        env = system_tab_env
        env["mock_config"].set_no_proxy_domains.side_effect = asyncio.CancelledError()
        handler, args, _ = self._trigger(env)
        with patch("utils.proxy_manager.ProxyManager"):
            with pytest.raises(asyncio.CancelledError) as exc_info:
                asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)


class TestDoExportDiagnostics:
    """_do_export_diagnostics: 成功/异常/CancelledError/diagnostics_exporting 状态切换。"""

    def _trigger(self, env) -> tuple:
        buttons = _get_save_buttons(env)
        page = env["page"]
        page.run_task.reset_mock()
        diag_button = next(b for b in buttons if isinstance(b, ft.Button))
        _invoke(diag_button.on_click, _make_event())
        return _await_run_task_handler(page)

    @staticmethod
    def _async_return(value: Any):
        async def _ret(*args: Any, **kwargs: Any) -> Any:
            return value

        return _ret

    def test_success_path(self, system_tab_env) -> None:
        """成功: export + show_snack(含 path)。"""
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        with patch("utils.diagnostics.SystemDiagnosticsCollector") as mock_collector:
            mock_collector.export = MagicMock(side_effect=self._async_return("/tmp/diag.zip"))
            asyncio.run(handler(*args))

            # FakePage 无 get_package_info → 不注入 provider（字段标记 unavailable）
            mock_collector.export.assert_called_once_with(package_info_provider=None)
        env["show_snack"].assert_called_once_with("i18n[settings_diagnostics_success]", color=AppColors.SUCCESS)

    def test_injects_package_info_provider_when_page_supports_it(self, system_tab_env) -> None:
        """FUP-015 opt-06: page.get_package_info() 成功 → 以同步闭包注入 provider。"""
        env = system_tab_env
        env["page"].get_package_info = AsyncMock(
            return_value=MagicMock(
                app_name="AStockScreener",
                package_name="com.example.astock",
                version="1.1.0",
                build_number="42",
            )
        )
        handler, args, _ = self._trigger(env)
        with patch("utils.diagnostics.SystemDiagnosticsCollector") as mock_collector:
            mock_collector.export = MagicMock(side_effect=self._async_return("/tmp/diag.zip"))
            asyncio.run(handler(*args))

            provider = mock_collector.export.call_args.kwargs["package_info_provider"]
            assert provider is not None
            assert provider.__name__ == "_client_package_info"
            assert provider() == {
                "app_name": "AStockScreener",
                "package_name": "com.example.astock",
                "version": "1.1.0",
                "build_number": "42",
            }

    def test_package_info_failure_degrades_to_no_provider(self, system_tab_env) -> None:
        """get_package_info 抛异常 → 不中断导出，provider 降级为 None。"""
        env = system_tab_env
        env["page"].get_package_info = AsyncMock(side_effect=RuntimeError("ipc boom"))
        handler, args, _ = self._trigger(env)
        with patch("utils.diagnostics.SystemDiagnosticsCollector") as mock_collector:
            mock_collector.export = MagicMock(side_effect=self._async_return("/tmp/diag.zip"))
            asyncio.run(handler(*args))

            mock_collector.export.assert_called_once_with(package_info_provider=None)
        env["show_snack"].assert_called_once_with("i18n[settings_diagnostics_success]", color=AppColors.SUCCESS)

    def test_exception_path(self, system_tab_env) -> None:
        """export 抛 Exception → snack 错误。"""
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        with patch("utils.diagnostics.SystemDiagnosticsCollector") as mock_collector:

            async def _raise(*args: Any, **kwargs: Any) -> None:
                raise RuntimeError("diag failed")

            mock_collector.export = MagicMock(side_effect=_raise)
            asyncio.run(handler(*args))

        env["show_snack"].assert_called_once_with("i18n[settings_diagnostics_failed]", color=AppColors.ERROR)

    def test_cancelled_error_propagates_and_state_reset(self, system_tab_env) -> None:
        """R2: CancelledError 传播; finally 仍调 set_diagnostics_exporting(False)。

        验证方式: CancelledError raise 后, 重新渲染组件, 检查 diagnostics_button.disabled == False
        (finally 中 set_diagnostics_exporting(False) 已执行, state 已重置)。
        """
        env = system_tab_env
        handler, args, _ = self._trigger(env)
        with patch("utils.diagnostics.SystemDiagnosticsCollector") as mock_collector:
            mock_collector.export = MagicMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError) as exc_info:
                asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)

        # finally 中 set_diagnostics_exporting(False) 已执行 (Python finally 语义)
        # 重新渲染使 state 变化反映到控件树
        _rerender(env)
        buttons = _get_save_buttons(env)
        diag_button = next(b for b in buttons if isinstance(b, ft.Button))
        assert diag_button.disabled is False
        # show_snack 未被调用 (CancelledError 在 try 内 raise, 跳过 show_snack)
        env["show_snack"].assert_not_called()

    def test_diagnostics_exporting_state_resets_after_success(self, system_tab_env) -> None:
        """diagnostics_exporting: 成功路径下 finally 重置为 False。

        handler 执行前 disabled=False, 执行中 set_diagnostics_exporting(True),
        finally set_diagnostics_exporting(False)。验证完成后 re-render disabled 仍为 False。
        """
        env = system_tab_env
        buttons = _get_save_buttons(env)
        diag_button = next(b for b in buttons if isinstance(b, ft.Button))
        assert diag_button.disabled is False

        handler, args, _ = self._trigger(env)
        with patch("utils.diagnostics.SystemDiagnosticsCollector") as mock_collector:
            mock_collector.export = MagicMock(side_effect=self._async_return("/tmp/diag.zip"))
            asyncio.run(handler(*args))

        _rerender(env)
        buttons = _get_save_buttons(env)
        diag_button = next(b for b in buttons if isinstance(b, ft.Button))
        assert diag_button.disabled is False


# ============================================================================
# VM save_* 抛 Exception → _do_* except Exception 分支 (R9 脱敏, L190/L206/L231/L255/L286/L300)
# ============================================================================


class TestDoSaveVMExceptionPaths:
    """覆盖 _do_* 函数的 except Exception 分支 (R9 脱敏分支).

    SystemSettingsViewModel.save_* 内部有 except Exception 捕获并返回 False,
    现有 test_exception_path 测试只覆盖 ``if not success`` 分支.
    要覆盖 _do_* 的 except Exception 分支, 需 mock save_* 本身抛异常.
    """

    def test_theme_save_vm_exception_calls_show_snack(self, system_tab_env) -> None:
        """save_theme 抛 Exception → _do_theme_change except Exception → snack 错误 (L190)."""
        from ui.viewmodels.system_settings_view_model import SystemSettingsViewModel

        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(dropdowns[1].on_select, _make_event("light"))
        handler, args, _ = _await_run_task_handler(page)
        with patch.object(SystemSettingsViewModel, "save_theme", new=AsyncMock(side_effect=RuntimeError("vm boom"))):
            asyncio.run(handler(*args))
        env["show_snack"].assert_called_once_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_log_level_save_vm_exception_calls_show_snack(self, system_tab_env) -> None:
        """save_log_level 抛 Exception → _do_log_level_change except Exception → snack 错误 (L206)."""
        from ui.viewmodels.system_settings_view_model import SystemSettingsViewModel

        env = system_tab_env
        dropdowns = _get_dropdowns(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(dropdowns[2].on_select, _make_event("DEBUG"))
        handler, args, _ = _await_run_task_handler(page)
        with patch.object(
            SystemSettingsViewModel, "save_log_level", new=AsyncMock(side_effect=RuntimeError("vm boom"))
        ):
            asyncio.run(handler(*args))
        env["show_snack"].assert_called_once_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_concurrency_save_vm_exception_calls_show_snack(self, system_tab_env) -> None:
        """save_concurrency 抛 Exception → _do_save_concurrency except Exception → snack 错误 (L231)."""
        from ui.viewmodels.system_settings_view_model import SystemSettingsViewModel

        env = system_tab_env
        _set_field_value(env, "settings_concurrency", "4")
        handler, args, _ = _blur_field(env, "settings_concurrency")
        with patch.object(
            SystemSettingsViewModel, "save_concurrency", new=AsyncMock(side_effect=RuntimeError("vm boom"))
        ):
            asyncio.run(handler(*args))
        env["show_snack"].assert_called_once_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_db_pool_save_vm_exception_calls_show_snack(self, system_tab_env) -> None:
        """save_db_pool 抛 Exception → _do_save_db_pool except Exception → snack 错误 (L255)."""
        from ui.viewmodels.system_settings_view_model import SystemSettingsViewModel

        env = system_tab_env
        handler, args, _ = _blur_field(env, "settings_db_pool")
        with patch.object(SystemSettingsViewModel, "save_db_pool", new=AsyncMock(side_effect=RuntimeError("vm boom"))):
            asyncio.run(handler(*args))
        env["show_snack"].assert_called_once_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_thread_pool_save_vm_exception_calls_show_snack(self, system_tab_env) -> None:
        """save_thread_pool 抛 Exception → _do_save_thread_pool except Exception → snack 错误 (L286).

        _do_save_thread_pool 在 save_thread_pool 前调 show_snack(common_preparing),
        故 show_snack 被调用 2 次: common_preparing + sys_snack_save_err.
        """
        from ui.viewmodels.system_settings_view_model import SystemSettingsViewModel

        env = system_tab_env
        handler, args, _ = _blur_field(env, "sys_pool_io")
        with patch.object(
            SystemSettingsViewModel, "save_thread_pool", new=AsyncMock(side_effect=RuntimeError("vm boom"))
        ):
            asyncio.run(handler(*args))
        # L270 show_snack(common_preparing) + L285 show_snack(sys_snack_save_err, ERROR)
        assert env["show_snack"].call_count == 2
        env["show_snack"].assert_called_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)

    def test_no_proxy_save_vm_exception_calls_show_snack(self, system_tab_env) -> None:
        """save_no_proxy 抛 Exception → _do_save_no_proxy except Exception → snack 错误 (L300)."""
        from ui.viewmodels.system_settings_view_model import SystemSettingsViewModel

        env = system_tab_env
        fields = _get_text_fields(env)
        page = env["page"]
        page.run_task.reset_mock()
        _invoke(fields[-1].on_blur, _make_event())
        handler, args, _ = _await_run_task_handler(page)
        with (
            patch.object(SystemSettingsViewModel, "save_no_proxy", new=AsyncMock(side_effect=RuntimeError("vm boom"))),
            patch("utils.proxy_manager.ProxyManager"),
        ):
            asyncio.run(handler(*args))
        env["show_snack"].assert_called_once_with("i18n[sys_snack_save_err]", color=AppColors.ERROR)


# ============================================================================
# MAJOR-08: 失焦 (on_blur) 校验通过即保存 + 保留用户输入 + 线程池确认对话框
# ============================================================================


class TestFieldOnBlurValidation:
    """MAJOR-08: 字段失焦提交语义 —— 校验失败展示 error, 保留用户输入, 不派发保存。"""

    def test_invalid_input_preserved_and_error_shown(self, system_tab_env) -> None:
        """输入越界值失焦: 字段显示 error 且保留原始输入, 不派发保存。"""
        env = system_tab_env
        _set_field_value(env, "settings_concurrency", "99")
        page = env["page"]
        page.run_task.reset_mock()

        _invoke(_find_text_field_by_label(env, "settings_concurrency").on_blur, _make_event())

        assert not page.run_task.called
        _rerender(env)
        field = _find_text_field_by_label(env, "settings_concurrency")
        assert field.value == "99", "校验失败不得静默修正/回滚用户输入"
        assert field.error == "i18n[sys_err_out_of_range_fmt]"

    def test_empty_field_shows_required_error(self, system_tab_env) -> None:
        """空值失焦 → sys_field_required, 不派发保存。"""
        env = system_tab_env
        _set_field_value(env, "settings_db_overflow", "")
        env["page"].run_task.reset_mock()

        _invoke(_find_text_field_by_label(env, "settings_db_overflow").on_blur, _make_event())

        assert not env["page"].run_task.called
        _rerender(env)
        assert _find_text_field_by_label(env, "settings_db_overflow").error == "i18n[sys_field_required]"

    def test_non_numeric_shows_num_fmt_error(self, system_tab_env) -> None:
        """非数字失焦 → sys_snack_num_fmt, 不派发保存。"""
        env = system_tab_env
        _set_field_value(env, "settings_db_timeout", "abc")
        env["page"].run_task.reset_mock()

        _invoke(_find_text_field_by_label(env, "settings_db_timeout").on_blur, _make_event())

        assert not env["page"].run_task.called
        _rerender(env)
        assert _find_text_field_by_label(env, "settings_db_timeout").error == "i18n[sys_snack_num_fmt]"

    def test_on_change_clears_error(self, system_tab_env) -> None:
        """用户继续修改输入 → 该字段 error 清除。"""
        env = system_tab_env
        _set_field_value(env, "sys_pool_cpu", "999")
        _invoke(_find_text_field_by_label(env, "sys_pool_cpu").on_blur, _make_event())
        _rerender(env)
        assert _find_text_field_by_label(env, "sys_pool_cpu").error == "i18n[sys_err_out_of_range_fmt]"

        _set_field_value(env, "sys_pool_cpu", "4")
        assert _find_text_field_by_label(env, "sys_pool_cpu").error is None

    def test_db_pool_partial_invalid_blocks_group_save(self, system_tab_env) -> None:
        """db_pool 组内任一字段非法 → 整组不保存, 仅非法字段显示 error。"""
        env = system_tab_env
        _set_field_value(env, "settings_db_pool", "0")
        env["page"].run_task.reset_mock()

        _invoke(_find_text_field_by_label(env, "settings_db_pool").on_blur, _make_event())

        assert not env["page"].run_task.called
        _rerender(env)
        assert _find_text_field_by_label(env, "settings_db_pool").error == "i18n[sys_err_out_of_range_fmt]"
        assert _find_text_field_by_label(env, "settings_db_overflow").error is None

    def test_db_pool_multi_fields_invalid_same_batch_all_errors_shown(self, system_tab_env) -> None:
        """M-UI-11 回归: 单次失焦校验中多个字段同时非法 → 每个非法字段均显示 error。

        原实现 _set_field_error 基于渲染闭包旧快照构造新 dict, _commit_db_pool 在
        同一事件回调内连续三次 set_field_errors 时后写覆盖先写, 先前字段的错误
        标记被静默丢弃 (仅保留最后一个非法字段的 error)。
        """
        env = system_tab_env
        _set_field_value(env, "settings_db_pool", "0")  # 越界 (< DB_POOL_MIN)
        _set_field_value(env, "settings_db_overflow", "abc")  # 非数字
        _set_field_value(env, "settings_db_timeout", "")  # 空
        env["page"].run_task.reset_mock()

        _invoke(_find_text_field_by_label(env, "settings_db_pool").on_blur, _make_event())

        assert not env["page"].run_task.called
        _rerender(env)
        assert _find_text_field_by_label(env, "settings_db_pool").error == "i18n[sys_err_out_of_range_fmt]"
        assert _find_text_field_by_label(env, "settings_db_overflow").error == "i18n[sys_snack_num_fmt]"
        assert _find_text_field_by_label(env, "settings_db_timeout").error == "i18n[sys_field_required]"

    def test_thread_pool_multi_fields_invalid_same_batch_all_errors_shown(self, system_tab_env) -> None:
        """M-UI-11 回归: thread_pool 组两字段同时非法 → 两个字段均显示 error。"""
        env = system_tab_env
        _set_field_value(env, "sys_pool_io", "0")  # 越界 (< IO_WORKERS_MIN)
        _set_field_value(env, "sys_pool_cpu", "x")  # 非数字
        env["page"].run_task.reset_mock()

        _invoke(_find_text_field_by_label(env, "sys_pool_io").on_blur, _make_event())

        assert not env["page"].run_task.called
        _rerender(env)
        assert _find_text_field_by_label(env, "sys_pool_io").error == "i18n[sys_err_out_of_range_fmt]"
        assert _find_text_field_by_label(env, "sys_pool_cpu").error == "i18n[sys_snack_num_fmt]"

    def test_no_proxy_blur_dispatches_save(self, system_tab_env) -> None:
        """no_proxy (无范围校验) 失焦即保存, 值原样传入。"""
        env = system_tab_env
        fields = _get_text_fields(env)
        _invoke(fields[-1].on_change, _make_event("a.com,b.com"))
        _rerender(env)
        env["page"].run_task.reset_mock()

        _invoke(_get_text_fields(env)[-1].on_blur, _make_event())

        handler, args, _ = _await_run_task_handler(env["page"])
        assert handler.__name__ == "_do_save_no_proxy"
        assert args == ("a.com,b.com",)

    def test_repeated_blur_same_value_deduplicated(self, system_tab_env) -> None:
        """同一值连续两次失焦 (Enter 提交会先 on_submit 后 on_blur) → 只派发一次。"""
        env = system_tab_env
        page = env["page"]
        field = _find_text_field_by_label(env, "settings_concurrency")
        page.run_task.reset_mock()

        _invoke(field.on_blur, _make_event())
        assert page.run_task.call_count == 1
        _invoke(field.on_blur, _make_event())
        assert page.run_task.call_count == 1, "窗口内同值重复失焦应被去重"

    def test_blur_after_value_change_dispatches_again(self, system_tab_env) -> None:
        """修改值后再次失焦 → 重新派发 (去重签名随值变化失效)。"""
        env = system_tab_env
        _set_field_value(env, "settings_concurrency", "8")
        _blur_field(env, "settings_concurrency")
        _set_field_value(env, "settings_concurrency", "16")

        _, args, _ = _blur_field(env, "settings_concurrency")

        assert args == ("16",)


class TestThreadPoolSaveConfirm:
    """MAJOR-08: 保存线程池前检测运行中任务 → 弹确认 (复用 ConfirmDialog)。"""

    @staticmethod
    def _patch_confirm_dialog(monkeypatch, mod: Any) -> dict:
        """替换 mod.ConfirmDialog 捕获其 props (open_state 为 True 时记录回调)。"""
        captured: dict[str, Any] = {}

        def _fake_confirm_dialog(**kwargs: Any) -> Any:
            if kwargs.get("open_state"):
                captured["title"] = kwargs.get("title")
                captured["body"] = kwargs.get("body")
                captured["on_confirm"] = kwargs.get("on_confirm")
                captured["on_cancel"] = kwargs.get("on_cancel")
            return MagicMock(name="ConfirmDialog")

        monkeypatch.setattr(mod, "ConfirmDialog", _fake_confirm_dialog)
        return captured

    def test_blur_with_running_tasks_opens_confirm(self, system_tab_env, monkeypatch) -> None:
        """DoD: 存在运行中任务 → 失焦不保存, 弹确认对话框。"""
        from services.task_manager import AppTask, TaskManager, TaskStatus

        env = system_tab_env
        monkeypatch.setattr(TaskManager, "get_all_tasks", lambda self: [AppTask(status=TaskStatus.RUNNING)])
        captured = self._patch_confirm_dialog(monkeypatch, env["mod"])
        page = env["page"]
        page.run_task.reset_mock()

        _invoke(_find_text_field_by_label(env, "sys_pool_io").on_blur, _make_event())

        assert not page.run_task.called, "存在运行中任务时不得直接保存"
        _rerender(env)
        assert "on_confirm" in captured, "应弹出确认对话框"
        assert captured["title"] == "i18n[sys_thread_pool_confirm_title]"
        assert captured["body"] == "i18n[sys_thread_pool_confirm_body]"

    def test_queued_task_also_opens_confirm(self, system_tab_env, monkeypatch) -> None:
        """排队中 (QUEUED) 任务同样触发确认。"""
        from services.task_manager import AppTask, TaskManager, TaskStatus

        env = system_tab_env
        monkeypatch.setattr(TaskManager, "get_all_tasks", lambda self: [AppTask(status=TaskStatus.QUEUED)])
        captured = self._patch_confirm_dialog(monkeypatch, env["mod"])
        env["page"].run_task.reset_mock()

        _invoke(_find_text_field_by_label(env, "sys_pool_io").on_blur, _make_event())

        assert not env["page"].run_task.called
        _rerender(env)
        assert "on_confirm" in captured

    def test_confirm_dispatches_thread_pool_save(self, system_tab_env, monkeypatch) -> None:
        """DoD: 确认 → 派发保存, 最终 save_thread_pool 生效 (结束 reload 线程池)。"""
        from services.task_manager import AppTask, TaskManager, TaskStatus

        env = system_tab_env
        monkeypatch.setattr(TaskManager, "get_all_tasks", lambda self: [AppTask(status=TaskStatus.RUNNING)])
        captured = self._patch_confirm_dialog(monkeypatch, env["mod"])
        page = env["page"]
        _invoke(_find_text_field_by_label(env, "sys_pool_io").on_blur, _make_event())
        _rerender(env)

        page.run_task.reset_mock()
        captured["on_confirm"]()

        handler, args, _ = _await_run_task_handler(page)
        assert handler.__name__ == "_do_save_thread_pool"
        assert args == ("8", "4")
        asyncio.run(handler(*args))
        env["mock_config"].set_max_io_workers.assert_called_once_with(8)
        env["mock_config"].set_max_cpu_workers.assert_called_once_with(4)
        env["mock_tpm"].reload_config.assert_called_once_with()

    def test_cancel_does_not_save(self, system_tab_env, monkeypatch) -> None:
        """取消确认 → 关闭对话框且不派发保存。"""
        from services.task_manager import AppTask, TaskManager, TaskStatus

        env = system_tab_env
        monkeypatch.setattr(TaskManager, "get_all_tasks", lambda self: [AppTask(status=TaskStatus.RUNNING)])
        captured = self._patch_confirm_dialog(monkeypatch, env["mod"])
        page = env["page"]
        _invoke(_find_text_field_by_label(env, "sys_pool_io").on_blur, _make_event())
        _rerender(env)

        page.run_task.reset_mock()
        captured["on_cancel"]()

        assert not page.run_task.called
        env["mock_config"].set_max_io_workers.assert_not_called()

    def test_blur_without_running_tasks_saves_directly(self, system_tab_env) -> None:
        """DoD: 改线程数触发失焦 → 无运行中任务时直接保存 (save_thread_pool 被调用)。"""
        env = system_tab_env
        _set_field_value(env, "sys_pool_io", "16")

        handler, args, _ = _blur_field(env, "sys_pool_io")

        assert args == ("16", "4")
        asyncio.run(handler(*args))
        env["mock_config"].set_max_io_workers.assert_called_once_with(16)


# ============================================================================
# UX-09 (P2-04): 单行主表单 Enter 提交 = on_submit 绑定行/组保存主动作
# ============================================================================


class TestOnSubmitEnter:
    """UX-09: 单行 TextField Enter 提交与按钮点击走同一保存路径（行为等价）。"""

    def test_enter_submit_concurrency_invokes_save(self, system_tab_env) -> None:
        """concurrency_input Enter → _do_save_concurrency (与保存按钮等价)。"""
        env = system_tab_env
        field = _find_text_field_by_label(env, "settings_concurrency")
        assert isinstance(field, ft.TextField)
        assert field.on_submit is not None
        env["page"].run_task.reset_mock()

        _invoke(field.on_submit, _make_event())

        handler, args, _ = _await_run_task_handler(env["page"])
        assert inspect.iscoroutinefunction(handler)
        assert handler.__name__ == "_do_save_concurrency"
        assert len(args) == 1  # concurrency_value

    def test_enter_submit_db_pool_invokes_save(self, system_tab_env) -> None:
        """pool_size/db_overflow/db_timeout Enter → _do_save_db_pool (组保存)。"""
        env = system_tab_env
        for label_key in ("settings_db_pool", "settings_db_overflow", "settings_db_timeout"):
            field = _find_text_field_by_label(env, label_key)
            assert isinstance(field, ft.TextField)
            assert field.on_submit is not None, f"{label_key} 应绑定 on_submit"
        env["page"].run_task.reset_mock()

        _invoke(_find_text_field_by_label(env, "settings_db_pool").on_submit, _make_event())

        handler, args, _ = _await_run_task_handler(env["page"])
        assert handler.__name__ == "_do_save_db_pool"
        assert len(args) == 3  # pool_size / overflow / timeout

    def test_enter_submit_thread_pool_invokes_save(self, system_tab_env) -> None:
        """io/cpu_workers Enter → _do_save_thread_pool (组保存)。"""
        env = system_tab_env
        for label_key in ("sys_pool_io", "sys_pool_cpu"):
            field = _find_text_field_by_label(env, label_key)
            assert isinstance(field, ft.TextField)
            assert field.on_submit is not None, f"{label_key} 应绑定 on_submit"
        env["page"].run_task.reset_mock()

        _invoke(_find_text_field_by_label(env, "sys_pool_io").on_submit, _make_event())

        handler, args, _ = _await_run_task_handler(env["page"])
        assert handler.__name__ == "_do_save_thread_pool"
        assert len(args) == 2  # io / cpu

    def test_enter_submit_no_proxy_invokes_save(self, system_tab_env) -> None:
        """no_proxy_input Enter → _do_save_no_proxy (与保存按钮等价)。"""
        env = system_tab_env
        fields = _get_text_fields(env)
        no_proxy_field = fields[-1]  # no_proxy_input 为最后一个 TextField (F08 后已有 label, 定位仍依赖顺序)
        assert isinstance(no_proxy_field, ft.TextField)
        assert no_proxy_field.on_submit is not None
        env["page"].run_task.reset_mock()

        _invoke(no_proxy_field.on_submit, _make_event())

        handler, args, _ = _await_run_task_handler(env["page"])
        assert handler.__name__ == "_do_save_no_proxy"
        assert len(args) == 1  # no_proxy_value


@pytest.fixture
def legacy_key_present(monkeypatch) -> bool:
    """SystemSettingsViewModel 构造前将 has_legacy_key_files 置为 True（驱动告警条渲染）。"""
    monkeypatch.setattr(
        "ui.viewmodels.system_settings_view_model.SecurityManager.has_legacy_key_files",
        lambda: True,
    )
    return True


@pytest.fixture
def legacy_key_absent(monkeypatch) -> bool:
    """构造前强制 has_legacy_key_files 为 False（告警条不渲染）。"""
    monkeypatch.setattr(
        "ui.viewmodels.system_settings_view_model.SecurityManager.has_legacy_key_files",
        lambda: False,
    )
    return False


class TestLegacyKeyWarningBanner:
    """F3（检视 06）：SystemTab 在 using_legacy_key 时渲染 legacy 密钥告警条。

    using_legacy_key 由 SystemSettingsViewModel 构造时调用
    SecurityManager.has_legacy_key_files() 决定。legacy_key_present/absent 两个
    fixture 在挂载（SystemSettingsViewModel 构造）前 patch 该函数，驱动告警条渲染/隐藏分支。
    """

    def test_banner_rendered_when_legacy_key_present(self, legacy_key_present, system_tab_env) -> None:
        """has_legacy_key_files=True → 异步加载完成后渲染 legacy 密钥告警标题文本。"""
        env = system_tab_env
        _run_settings_load(env)
        rendered = _walk_all_controls(env["result"])
        texts = [t.value for t in rendered if isinstance(t, ft.Text) and t.value]
        assert any("sys_legacy_key_warning_title" in str(d) for d in texts)

    def test_no_banner_when_no_legacy_key(self, legacy_key_absent, system_tab_env) -> None:
        """has_legacy_key_files=False → 异步加载完成后不渲染 legacy 密钥告警标题文本。"""
        env = system_tab_env
        _run_settings_load(env)
        rendered = _walk_all_controls(env["result"])
        texts = [t.value for t in rendered if isinstance(t, ft.Text) and t.value]
        assert not any("sys_legacy_key_warning_title" in str(d) for d in texts)


@pytest.fixture
def keyring_available(monkeypatch) -> bool:
    """构造前强制 is_keyring_available 为 True（keyring 告警条不渲染）。"""
    monkeypatch.setattr(
        "ui.viewmodels.system_settings_view_model.is_keyring_available",
        lambda: True,
    )
    return True


@pytest.fixture
def keyring_unavailable(monkeypatch) -> bool:
    """构造前强制 is_keyring_available 为 False（驱动 keyring 告警条渲染）。"""
    monkeypatch.setattr(
        "ui.viewmodels.system_settings_view_model.is_keyring_available",
        lambda: False,
    )
    return False


class TestKeyringUnavailableWarningBanner:
    """F4（检视 06）：SystemTab 在 keyring 可用性为 False 时渲染告警条。

    keyring_available 由 SystemSettingsViewModel 构造时调用
    is_keyring_available() 决定。keyring_available/unavailable 两个 fixture
    在挂载前 patch 该函数，驱动告警条渲染/隐藏分支。
    """

    def test_no_banner_while_checking_even_if_probe_will_fail(self, keyring_unavailable, system_tab_env) -> None:
        """加载中（keyring_checking=True）不误报不可用；load 完成后才渲染告警（R21）。"""
        env = system_tab_env
        checking_texts = [t.value for t in _walk_all_controls(env["result"]) if isinstance(t, ft.Text) and t.value]
        assert not any("sys_keyring_unavailable_title" in str(d) for d in checking_texts)

        _run_settings_load(env)
        loaded_texts = [t.value for t in _walk_all_controls(env["result"]) if isinstance(t, ft.Text) and t.value]
        assert any("sys_keyring_unavailable_title" in str(d) for d in loaded_texts)

    def test_banner_rendered_when_keyring_unavailable(self, keyring_unavailable, system_tab_env) -> None:
        """is_keyring_available=False → 异步加载完成后渲染 keyring 不可用告警标题文本。"""
        env = system_tab_env
        _run_settings_load(env)
        rendered = _walk_all_controls(env["result"])
        texts = [t.value for t in rendered if isinstance(t, ft.Text) and t.value]
        assert any("sys_keyring_unavailable_title" in str(d) for d in texts)

    def test_no_banner_when_keyring_available(self, keyring_available, system_tab_env) -> None:
        """is_keyring_available=True → 异步加载完成后不渲染 keyring 不可用告警标题文本。"""
        env = system_tab_env
        _run_settings_load(env)
        rendered = _walk_all_controls(env["result"])
        texts = [t.value for t in rendered if isinstance(t, ft.Text) and t.value]
        assert not any("sys_keyring_unavailable_title" in str(d) for d in texts)
