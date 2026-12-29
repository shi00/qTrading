"""ui/views/data_view.py 声明式契约守护 + 组件体 + 事件 handler 测试.

测试层次:
1. 纯函数测试 (_format_cell_value / _build_*_options / _ceil_div / _table_rows_to_paginated_rows 等)
2. 契约守护 (声明式范式: @ft.component / use_viewmodel / 禁止命令式 API)
3. 组件体测试 (attach_fake_page 驱动 mount/unmount, 验证控件树结构 + VM 生命周期)
4. 事件 handler 测试 (触发 on_click/on_select → page.run_task → async _do_* 路径)
"""

# pyright: reportArgumentType=false, reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, 动态属性访问（mock/stub/monkey-patch）, Optional 成员访问（mock 返回 None）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

from __future__ import annotations

import asyncio
import datetime
import inspect
import json
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import flet as ft
import flet_code_editor as fce
import pandas as pd
import pytest

from data.persistence.metadata_manager import MetaDataManager
from tests.unit.ui.component_renderer import (
    FakePage,
    make_component,
    render_once,
    run_mount_effects,
    run_render_effects,
    run_unmount_effects,
)
from ui.viewmodels import Message
from ui.viewmodels.data_explorer_view_model import (
    MAX_EXPORT_ROWS,
    SqlErrorInfo,
    SqlResultRow,
    TableRow,
    _sql_result_to_state_fields,
)

pytestmark = pytest.mark.unit


# ============================================================================
# 源码读取辅助 (契约守护)
# ============================================================================


def _source_without_docstrings(source: str) -> str:
    """移除模块/函数/类 docstring 后的源码, 用于契约守护检查。"""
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
    import ui.views.data_view as mod

    return _source_without_docstrings(Path(mod.__file__).read_text(encoding="utf-8"))


def _raw_source() -> str:
    import ui.views.data_view as mod

    return Path(mod.__file__).read_text(encoding="utf-8")


# ============================================================================
# 纯函数测试
# ============================================================================


class TestFormatCellValue:
    """_format_cell_value: 单元格值格式化。"""

    def test_none_returns_dash(self):
        """None 值返回 '-'。"""
        from ui.views.data_view import _format_cell_value

        assert _format_cell_value(None, "col") == "-"

    def test_nan_float_returns_dash(self):
        """NaN float 返回 '-'。"""
        from ui.views.data_view import _format_cell_value

        assert _format_cell_value(float("nan"), "col") == "-"

    def test_pandas_na_and_nat_returns_dash(self):
        """pd.NA 和 pd.NaT 均返回 '-'。"""
        import pandas as pd

        from ui.views.data_view import _format_cell_value

        assert _format_cell_value(pd.NA, "col") == "-"
        assert _format_cell_value(pd.NaT, "col") == "-"

    def test_date_column_formats_datetime(self):
        """date 列的 datetime 对象格式化为 YYYY-MM-DD。"""
        from ui.views.data_view import _format_cell_value

        d = datetime.date(2024, 1, 15)
        assert _format_cell_value(d, "trade_date") == "2024-01-15"

    def test_date_column_formats_8digit_string(self):
        """date 列的 8 位数字字符串格式化为 YYYY-MM-DD。"""
        from ui.views.data_view import _format_cell_value

        assert _format_cell_value("20240115", "end_date") == "2024-01-15"

    def test_non_date_returns_str(self):
        """非 date 列的值直接 str() 化。"""
        from ui.views.data_view import _format_cell_value

        assert _format_cell_value(42, "amount") == "42"
        assert _format_cell_value("hello", "name") == "hello"


class TestBuildFilterOpOptions:
    """_build_filter_op_options: 构建过滤操作符选项。"""

    def test_returns_7_options(self):
        from ui.views.data_view import _build_filter_op_options

        opts = _build_filter_op_options()
        assert len(opts) == 7
        keys = [o.key for o in opts]
        assert "=" in keys
        assert "LIKE" in keys
        assert "!=" in keys


class TestCeilDiv:
    """_ceil_div: 向上取整除法。"""

    def test_exact_division(self):
        from ui.views.data_view import _ceil_div

        assert _ceil_div(100, 50) == 2

    def test_partial_division_rounds_up(self):
        from ui.views.data_view import _ceil_div

        assert _ceil_div(101, 50) == 3

    def test_zero_divisor_returns_1(self):
        from ui.views.data_view import _ceil_div

        assert _ceil_div(100, 0) == 1

    def test_small_numerator(self):
        from ui.views.data_view import _ceil_div

        assert _ceil_div(1, 50) == 1


class TestTableRowsToPaginatedRows:
    """_table_rows_to_paginated_rows: tuple[TableRow, ...] → PaginatedTable rows。"""

    def test_empty_rows_returns_empty_list(self):
        from ui.views.data_view import _table_rows_to_paginated_rows

        assert _table_rows_to_paginated_rows((), ("col1",)) == []

    def test_formats_date_columns(self):
        from ui.views.data_view import _table_rows_to_paginated_rows

        rows = (TableRow(values=("20240115", "测试")),)
        result = _table_rows_to_paginated_rows(rows, ("trade_date", "name"))
        assert result[0]["trade_date"] == "2024-01-15"
        assert result[0]["name"] == "测试"

    def test_none_values_become_dash(self):
        from ui.views.data_view import _table_rows_to_paginated_rows

        rows = (TableRow(values=(None, 1.0)),)
        result = _table_rows_to_paginated_rows(rows, ("col1", "col2"))
        assert result[0]["col1"] == "-"


class TestBuildTableSelectorOptions:
    """_build_table_selector_options: 构建表选择器选项。"""

    def _make_vm(self) -> MagicMock:
        """Task 5.1: helper 需要 vm.get_table_alias 参数。"""
        vm = MagicMock()
        vm.get_table_alias.side_effect = lambda t: t
        return vm

    def test_returns_options_for_each_table(self):
        from ui.views.data_view import _build_table_selector_options

        MetaDataManager._alias_cache.clear()
        opts = _build_table_selector_options(("stock_basic", "daily_quotes"), self._make_vm())
        assert len(opts) == 2
        assert opts[0].key == "stock_basic"

    def test_empty_tuple_returns_empty_list(self):
        from ui.views.data_view import _build_table_selector_options

        assert _build_table_selector_options((), self._make_vm()) == []


class TestBuildFilterColOptions:
    """_build_filter_col_options: 构建过滤列选项。"""

    def _make_vm(self) -> MagicMock:
        """Task 5.1: helper 需要 vm.get_column_alias 参数。"""
        vm = MagicMock()
        vm.get_column_alias.side_effect = lambda t, c: c
        return vm

    def test_returns_options_for_each_column(self):
        from ui.views.data_view import _build_filter_col_options

        MetaDataManager._alias_cache.clear()
        opts = _build_filter_col_options("stock_basic", ("ts_code", "name"), self._make_vm())
        assert len(opts) == 2
        assert opts[0].key == "ts_code"


class TestBuildTableColumnsSpec:
    """_build_table_columns_spec: 构建 PaginatedTable columns spec。"""

    def _make_vm(self) -> MagicMock:
        """Task 5.1: helper 需要 vm.get_column_alias 参数。"""
        vm = MagicMock()
        vm.get_column_alias.side_effect = lambda t, c: c
        return vm

    def test_returns_spec_with_id_label_width(self):
        from ui.views.data_view import _build_table_columns_spec

        MetaDataManager._alias_cache.clear()
        spec = _build_table_columns_spec("stock_basic", ("ts_code", "name"), self._make_vm())
        assert len(spec) == 2
        assert spec[0]["id"] == "ts_code"
        assert spec[0]["width"] == 140


class TestBuildSqlColumnsSpec:
    """_build_sql_columns_spec: 构建 SQL 结果表 columns spec (从 tuple[str, ...])。"""

    def _make_vm(self) -> MagicMock:
        """Task 5.1: helper 需要 vm.get_column_alias 参数。"""
        vm = MagicMock()
        vm.get_column_alias.side_effect = lambda t, c: c
        return vm

    def test_returns_spec_from_columns_tuple(self):
        from ui.views.data_view import _build_sql_columns_spec

        MetaDataManager._alias_cache.clear()
        spec = _build_sql_columns_spec(("col1", "col2"), self._make_vm())
        assert len(spec) == 2
        assert spec[0]["id"] == "col1"
        assert spec[0]["width"] == 140


class TestSqlRowsToPaginatedRows:
    """_sql_rows_to_paginated_rows: tuple[SqlResultRow, ...] → PaginatedTable rows。"""

    def test_empty_rows_returns_empty_list(self):
        from ui.views.data_view import _sql_rows_to_paginated_rows

        assert _sql_rows_to_paginated_rows((), ()) == []

    def test_converts_rows_to_dict(self):
        from ui.views.data_view import _sql_rows_to_paginated_rows

        rows = (SqlResultRow(values=(1, "a")), SqlResultRow(values=(2, "b")))
        result = _sql_rows_to_paginated_rows(rows, ("col1", "col2"))
        assert len(result) == 2
        assert result[0]["col1"] == "1"
        assert result[0]["col2"] == "a"


class TestGetPage:
    """_get_page: 安全获取 ft.context.page。"""

    def test_returns_none_when_no_context(self):
        """无渲染上下文时返回 None (不抛 RuntimeError)。"""
        from ui.views.data_view import _get_page

        with patch("ui.views.data_view.ft.context") as mock_ctx:
            type(mock_ctx).page = property(lambda self: (_ for _ in ()).throw(RuntimeError("no ctx")))
            assert _get_page() is None


# ============================================================================
# 契约守护: 声明式范式
# ============================================================================


class TestDataViewDeclarativeContract:
    """data_view.py 声明式契约守护测试。"""

    def test_table_viewer_tab_is_ft_component(self):
        """DoD: TableViewerTab 必须 @ft.component 装饰。"""
        from ui.views.data_view import TableViewerTab

        assert hasattr(TableViewerTab, "__wrapped__"), "TableViewerTab 必须用 @ft.component 装饰"

    def test_sql_console_tab_is_ft_component(self):
        from ui.views.data_view import SQLConsoleTab

        assert hasattr(SQLConsoleTab, "__wrapped__"), "SQLConsoleTab 必须用 @ft.component 装饰"

    def test_data_explorer_view_is_ft_component(self):
        from ui.views.data_view import DataExplorerView

        assert hasattr(DataExplorerView, "__wrapped__"), "DataExplorerView 必须用 @ft.component 装饰"

    def test_no_did_mount(self):
        assert "did_mount" not in _code_source(), "不应使用 did_mount"

    def test_no_will_unmount(self):
        assert "will_unmount" not in _code_source(), "不应使用 will_unmount"

    def test_no_page_ref_mixin(self):
        assert "PageRefMixin" not in _code_source(), "不应使用 PageRefMixin"

    def test_uses_use_viewmodel(self):
        assert "use_viewmodel" in _code_source(), "必须使用 use_viewmodel hook"

    def test_uses_ft_context_page(self):
        assert "ft.context.page" in _code_source(), "page 访问必须用 ft.context.page"

    def test_no_class_container(self):
        assert "class TableViewerTab(" not in _code_source()
        assert "class SQLConsoleTab(" not in _code_source()
        assert "class DataExplorerView(" not in _code_source()

    def test_no_bare_ft_colors_red_green_blue(self):
        """P1-2 契约: data_view 不再裸用 ft.Colors.RED/GREEN/BLUE/YELLOW/ORANGE/PURPLE/TEAL/CYAN/INDIGO。

        这些裸色值必须替换为 AppColors token (RED→ERROR/GREEN→SUCCESS/BLUE→INFO 等)。
        灰阶色 (GREY/WHITE/BLACK/TRANSPARENT) 与 Layer 1 语义 token (SURFACE/ON_SURFACE 等)
        不在拦截名单内 (灰阶豁免 warning / Layer 1 完全放行)。
        """
        source = _raw_source()
        bare_colors = ["RED", "RED_400", "GREEN", "BLUE", "YELLOW", "ORANGE", "PURPLE", "TEAL", "CYAN", "INDIGO"]
        for color in bare_colors:
            forbidden = f"ft.Colors.{color}"
            assert forbidden not in source, (
                f"P1-2 契约违反: data_view.py 含裸色值 {forbidden}, 必须替换为 AppColors token"
            )


# ============================================================================
# FakeVM 基础设施
# ============================================================================


@dataclass(frozen=True)
class _FakeDataExplorerState:
    """模拟 DataExplorerState 的最小字段集 (声明式: tuple[Row, ...])."""

    current_table: str = "stock_basic"
    current_page: int = 1
    page_size: int = 50
    total_rows: int = 0
    sort_col_index: int | None = None
    sort_asc: bool = True
    filter_col: str | None = None
    filter_op: str = "="
    filter_val: str = ""
    # D4: 过滤草稿字段 (镜像 DataExplorerState, View 读 state.filter_*_draft)
    filter_col_draft: str | None = None
    filter_op_draft: str = "="
    filter_val_draft: str = ""
    is_loading: bool = False
    tables_loaded: bool = True
    error_message: Message | None = None
    tables_list: tuple[str, ...] = ("stock_basic", "daily_quotes")
    table_columns: tuple[str, ...] = ("ts_code", "name", "trade_date")
    numeric_cols: frozenset[str] = frozenset()
    table_rows: tuple[TableRow, ...] = ()
    sql_is_executing: bool = False
    sql_success: bool = False
    sql_result_columns: tuple[str, ...] = ()
    sql_result_rows: tuple[SqlResultRow, ...] = ()
    # D6: 镜像 DataExplorerState — sql_error 为 SqlErrorInfo(key, params, raw_detail)
    sql_error: SqlErrorInfo | None = None
    # Phase 6.4 (FR-UX-006): 数据新鲜度字段 (对齐 DataExplorerState)
    data_latest_date: str = ""
    data_lag_days: int = 0


class _FakeDataExplorerViewModel:
    """模拟 DataExplorerViewModel, 记录所有方法调用。

    满足 _ViewModelProtocol 契约 (state/subscribe/dispose) +
    组件调用的所有 async/sync 方法。
    """

    def __init__(self, state: _FakeDataExplorerState | None = None) -> None:
        self._state: _FakeDataExplorerState = state or _FakeDataExplorerState()
        self._subscribers: list[Any] = []
        # 测试 fixture: 驱动 export_data 返回值 / execute_sql state 更新 (非 dual-track property)
        self._current_data: pd.DataFrame = pd.DataFrame()
        self._sql_result: dict | None = None
        self.dispose_called: bool = False
        self.method_calls: list[tuple[str, dict]] = []

    @property
    def state(self) -> _FakeDataExplorerState:
        return self._state

    def subscribe(self, callback: Any) -> Any:
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe

    def _set_state(self, **changes: Any) -> None:
        self._state = replace(self._state, **changes)
        for cb in self._subscribers:
            cb(self._state)

    def dispose(self) -> None:
        self.dispose_called = True
        self._subscribers.clear()

    # --- async methods ---

    async def init_tables(self) -> list[str]:
        self.method_calls.append(("init_tables", {}))
        self._set_state(tables_loaded=True, tables_list=("stock_basic", "daily_quotes"))
        return ["stock_basic", "daily_quotes"]

    async def load_data_freshness(self) -> None:
        """Phase 6.4 (FR-UX-006): 数据新鲜度加载桩 (fake state 已有默认值)."""
        self.method_calls.append(("load_data_freshness", {}))

    async def load_table_schema(self, table_name: str) -> list:
        self.method_calls.append(("load_table_schema", {"table_name": table_name}))
        return []

    async def query_data(self, **kwargs: Any) -> pd.DataFrame:
        self.method_calls.append(("query_data", kwargs))
        return self._current_data

    async def export_data(self, current_page_only: bool = True) -> pd.DataFrame:
        self.method_calls.append(("export_data", {"current_page_only": current_page_only}))
        return self._current_data

    async def execute_sql(self, sql: str) -> dict:
        self.method_calls.append(("execute_sql", {"sql": sql}))
        result = self._sql_result or {"success": False, "data": None, "error": "no result"}
        # 声明式: 从 result 更新 state (镜像真实 VM execute_sql 行为, 含 D6 SqlErrorInfo 包装)
        state_fields = _sql_result_to_state_fields(result)
        raw_err = state_fields.get("sql_error")
        if isinstance(raw_err, str):
            state_fields["sql_error"] = SqlErrorInfo("_raw_msg_", {"default": raw_err}, raw_detail=raw_err)
        self._set_state(**state_fields)
        return result

    # --- sync methods ---

    def set_table(self, table_name: str) -> None:
        self.method_calls.append(("set_table", {"table_name": table_name}))
        self._set_state(current_table=table_name)

    def get_table_alias(self, table_name: str) -> str:
        """Mock vm.get_table_alias (Task 5.1: 从 View 迁入 VM)."""
        return table_name

    def get_column_alias(self, table_name: str | None, col: str) -> str:
        """Mock vm.get_column_alias (Task 5.1: 从 View 迁入 VM)."""
        return col

    def reset_table_state(self) -> None:
        self.method_calls.append(("reset_table_state", {}))

    def set_filter(self, col: str, op: str, val: str) -> None:
        self.method_calls.append(("set_filter", {"col": col, "op": op, "val": val}))

    # --- D4: 过滤草稿 (镜像真实 VM) ---

    def set_filter_draft_col(self, col: str | None) -> None:
        self.method_calls.append(("set_filter_draft_col", {"col": col}))

    def set_filter_draft_op(self, op: str) -> None:
        self.method_calls.append(("set_filter_draft_op", {"op": op}))

    def set_filter_draft_val(self, val: str) -> None:
        self.method_calls.append(("set_filter_draft_val", {"val": val}))

    def commit_filter(self) -> None:
        self.method_calls.append(("commit_filter", {}))

    def clear_filter(self) -> None:
        """UX-07: 清除过滤桩 (记录 method_calls; 状态由测试按需 replace)."""
        self.method_calls.append(("clear_filter", {}))
        self._set_state(
            filter_col=None,
            filter_op="=",
            filter_val="",
            filter_col_draft=None,
            filter_op_draft="=",
            filter_val_draft="",
        )

    def set_sort(self, col_index: int | None, ascending: bool) -> None:
        self.method_calls.append(("set_sort", {"col_index": col_index, "ascending": ascending}))

    def clear_error(self) -> None:
        self.method_calls.append(("clear_error", {}))

    def mark_tables_stale(self) -> None:
        self.method_calls.append(("mark_tables_stale", {}))


# --- 辅助函数 ---


def _run_async_coro(coro: Any) -> None:
    """同步执行 coroutine。"""
    if inspect.iscoroutine(coro):
        asyncio.run(coro)


def _method_call_count(vm: _FakeDataExplorerViewModel, method_name: str) -> int:
    """统计 FakeVM 指定方法的调用次数。"""
    return sum(1 for name, _ in vm.method_calls if name == method_name)


def _make_fake_page() -> FakePage:
    """创建扩展的 FakePage, 支持 run_task/show_toast/pubsub。"""
    page = FakePage()

    def _run_task(fn: Any, *args: Any, **kwargs: Any) -> None:
        result = fn(*args, **kwargs)
        if inspect.iscoroutine(result):
            _run_async_coro(result)

    page.run_task = MagicMock(side_effect=_run_task)  # type: ignore[method-assign]
    page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
    page.pubsub = MagicMock()  # type: ignore[method-assign]
    return page


def _mount(component: Any, page: FakePage | None = None) -> tuple[Any, FakePage]:
    """挂载组件并返回 (渲染结果, page)。

    run_mount_effects 返回 page 而非渲染结果, 需额外调 render_once 获取控件树。
    """
    if page is None:
        page = _make_fake_page()
    run_mount_effects(component, page=page)
    result = render_once(component)
    return result, page


def _collect_controls(root: Any) -> list[Any]:
    """深度优先遍历控件树, 返回所有控件 (含 Component 描述)。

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


def _find_icon_button(root: Any, icon: str) -> Any | None:
    """按 icon 名称查找 IconButton。"""
    return next(
        (c for c in _collect_controls(root) if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == icon),
        None,
    )


def _find_control_by_attr(root: Any, attr: str, value: Any) -> Any | None:
    """按属性值查找控件。"""
    return next((c for c in _collect_controls(root) if getattr(c, attr, None) == value), None)


def _find_dropdown(root: Any) -> Any | None:
    """查找第一个 Dropdown。"""
    return next((c for c in _collect_controls(root) if isinstance(c, ft.Dropdown)), None)


def _make_event(value: Any = None, control: Any = None) -> Any:
    """创建 fake ControlEvent。"""
    e = MagicMock()
    if control is not None:
        e.control = control
    else:
        e.control = MagicMock()
    e.control.value = value
    return e


@pytest.fixture
def mock_metadata(monkeypatch):
    """Mock MetaDataManager 别名方法 + 清缓存。"""
    MetaDataManager._alias_cache.clear()
    monkeypatch.setattr(MetaDataManager, "get_table_alias", classmethod(lambda cls, t: t))
    monkeypatch.setattr(MetaDataManager, "get_column_alias", classmethod(lambda cls, t, c: c))


# ============================================================================
# 组件体测试: TableViewerTab
# ============================================================================


class TestTableViewerTabComponentBody:
    """TableViewerTab 组件体测试: 渲染结构 + VM 生命周期。"""

    def test_mount_returns_column(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """挂载 TableViewerTab 返回 ft.Column。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        assert isinstance(result, ft.Column)

    def test_mount_does_not_subscribe_vm(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """D13: 子组件不再 use_viewmodel(vm=) 自订阅 — 挂载后无 VM 订阅注册.

        原行为（三重订阅）: 子组件挂载即 subscribe, 每次 _notify 触发三棵子树重渲染.
        现契约（唯一订阅在父组件 DataExplorerView）: 子组件仅消费 props state, 零订阅.
        """
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        _mount(component)

        assert len(vm._subscribers) == 0

    def test_mount_registers_file_picker_in_services(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """挂载后 FilePicker 被注册到 page.services。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        _mount(component, page=page)

        assert len(page.services) > 0
        assert any(isinstance(s, ft.FilePicker) for s in page.services)

    def test_mount_shows_loading_widget_when_loading(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """is_loading=True 时渲染 loading widget (ProgressRing)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(is_loading=True))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        rings = _find_by_type(result, ft.ProgressRing)
        assert len(rings) > 0, "loading 状态应显示 ProgressRing"

    def test_mount_shows_paginated_table_when_columns_present(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """有 table_columns 时渲染 PaginatedTable (非 loading widget)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(table_columns=("ts_code", "name"), tables_loaded=True)
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        # PaginatedTable 渲染为 Column, 不应有 ProgressRing (loading widget)
        rings = _find_by_type(result, ft.ProgressRing)
        # ProgressBar in toolbar is allowed, but ProgressRing only in loading widget
        assert len(rings) == 0, "非 loading 状态不应显示 ProgressRing"

    def test_mount_shows_loading_when_no_columns(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """无 table_columns 且非 loading 时显示 loading widget (兜底)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=(), tables_loaded=True))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        rings = _find_by_type(result, ft.ProgressRing)
        assert len(rings) > 0

    def test_mount_shows_error_state_over_stale_rows(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """UIR-F13-002: error_message 优先于表格/空态 — 失败时渲染 ErrorState 而非旧行/「无数据」。

        遵循既有范式: @ft.component 子组件在测试渲染中不被展开, 用 mock 捕获 ErrorState 调用参数。
        """
        from ui.views import data_view as mod
        from ui.views.data_view import TableViewerTab

        captured: list[dict] = []

        def _fake_error_state(**kwargs: Any) -> Any:
            captured.append(kwargs)
            return MagicMock(name="ErrorState")

        monkeypatch.setattr(mod, "ErrorState", _fake_error_state)

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(
                table_columns=("ts_code",),
                table_rows=(TableRow(values=("STALE_ROW",)),),
                total_rows=0,
                error_message=Message("db_err_timeout", {}),
                tables_loaded=True,
            )
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        assert captured, "失败态应渲染 ErrorState"
        assert captured[-1]["on_retry"] is not None, "ErrorState 应携带重试回调"
        assert len(_find_by_type(result, ft.ProgressRing)) == 0, "失败态不应停留在 loading"
        texts = [getattr(t, "value", None) for t in _find_by_type(result, ft.Text)]
        assert "STALE_ROW" not in texts, "失败态不得继续显示旧查询结果"

    def test_mount_shows_empty_filter_result_when_filter_applied(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """L607-614: 有 table_columns + total_rows=0 + filter_applied=True → EmptyState(FILTER_ALT_OFF).

        覆盖 Task 8.5: 区分「表无数据」与「筛选无结果」空态引导.
        条件: filter_col 与 filter_val 均非空 → filter_applied=True → 显示 empty_filter_result.
        """
        from ui.views import data_view as mod
        from ui.views.data_view import TableViewerTab

        # Mock EmptyState 捕获调用参数 (子组件在测试渲染中不被展开, 通过 mock 验证调用契约)
        captured_calls: list[dict] = []

        def _fake_empty_state(**kwargs: Any) -> Any:
            captured_calls.append(kwargs)
            return MagicMock(name="EmptyState")

        monkeypatch.setattr(mod, "EmptyState", _fake_empty_state)

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(
                table_columns=("ts_code", "name"),
                total_rows=0,
                filter_col="ts_code",
                filter_val="600000",
                tables_loaded=True,
            )
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        _mount(component)

        # 验证: EmptyState 被调用且 icon=FILTER_ALT_OFF (筛选无结果空态)
        # _mount 调用 render_once 2 次 (run_mount_effects 内 1 次 + _mount 内 1 次), 每次都触发 EmptyState
        assert len(captured_calls) >= 1, "应至少调用 EmptyState 1 次"
        assert all(c["icon"] == ft.Icons.FILTER_ALT_OFF for c in captured_calls), "所有调用都应使用 FILTER_ALT_OFF 图标"

    def test_mount_shows_empty_table_hint_when_no_filter(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """L615-619: 有 table_columns + total_rows=0 + filter_applied=False → EmptyState(INBOX).

        覆盖 Task 8.5 互补分支: 表本身无数据, 显示 empty_table_hint.
        条件: filter_col=None 或 filter_val="" → filter_applied=False.
        """
        from ui.views import data_view as mod
        from ui.views.data_view import TableViewerTab

        captured_calls: list[dict] = []

        def _fake_empty_state(**kwargs: Any) -> Any:
            captured_calls.append(kwargs)
            return MagicMock(name="EmptyState")

        monkeypatch.setattr(mod, "EmptyState", _fake_empty_state)

        # 场景 1: filter_col=None
        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(
                table_columns=("ts_code", "name"),
                total_rows=0,
                filter_col=None,
                filter_val="",
                tables_loaded=True,
            )
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        _mount(component)

        assert len(captured_calls) >= 1, "应至少调用 EmptyState 1 次"
        assert all(c["icon"] == ft.Icons.INBOX for c in captured_calls), "所有调用都应使用 INBOX 图标"

    def test_mount_shows_empty_table_hint_when_filter_val_empty(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """L609: filter_col 设置但 filter_val="" → filter_applied=False → EmptyState(INBOX).

        边界场景: bool(state.filter_col and state.filter_val) 因 filter_val="" 为 False.
        """
        from ui.views import data_view as mod
        from ui.views.data_view import TableViewerTab

        captured_calls: list[dict] = []

        def _fake_empty_state(**kwargs: Any) -> Any:
            captured_calls.append(kwargs)
            return MagicMock(name="EmptyState")

        monkeypatch.setattr(mod, "EmptyState", _fake_empty_state)

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(
                table_columns=("ts_code",),
                total_rows=0,
                filter_col="ts_code",
                filter_val="",
                tables_loaded=True,
            )
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        _mount(component)

        assert len(captured_calls) >= 1, "应至少调用 EmptyState 1 次"
        assert all(c["icon"] == ft.Icons.INBOX for c in captured_calls), (
            "filter_val='' 时 filter_applied=False, 所有调用应使用 INBOX 图标"
        )

    def test_table_selector_has_options(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """table_selector Dropdown 包含 tables_list 对应的 options。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(tables_list=("stock_basic", "daily_quotes"), tables_loaded=True)
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        dropdowns = _find_by_type(result, ft.Dropdown)
        assert len(dropdowns) >= 1
        # 第一个 Dropdown 是 table_selector
        table_selector = dropdowns[0]
        assert len(table_selector.options) == 2

    def test_pagination_buttons_present(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """分页栏包含上一页/下一页 IconButton。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        prev_btn = _find_icon_button(result, ft.Icons.CHEVRON_LEFT)
        next_btn = _find_icon_button(result, ft.Icons.CHEVRON_RIGHT)
        assert isinstance(prev_btn, ft.IconButton)
        assert isinstance(next_btn, ft.IconButton)

    def test_export_menu_items_present(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """PopupMenuButton 包含导出当前页/导出全部/导出 Excel 三个菜单项。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        assert len(popup_menus) == 1
        assert len(popup_menus[0].items) == 3

    def test_unmount_does_not_dispose_vm(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """D13: 子组件纯 props (零订阅) — 不 dispose VM, 也无订阅需退订。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        _mount(component)

        assert vm.dispose_called is False
        assert len(vm._subscribers) == 0, "D13: 子组件不注册 VM 订阅 (唯一订阅在父组件)"

        run_unmount_effects(component)

        assert vm.dispose_called is False, "子组件不 dispose VM (父组件管理生命周期)"
        assert len(vm._subscribers) == 0


class TestTableRowsMemo:
    """OSS B1: rows_data use_memo — deps=[table_rows, table_columns].

    无关重渲染 (locale/loading/error/filter 草稿) 命中跳过 _table_rows_to_paginated_rows
    重建; table_rows 真变 → 重算; locale 不参与 deps (行格式化纯值, 与列名翻译解耦)。
    """

    @pytest.fixture
    def rows_memo_env(self, mock_i18n_state, mock_app_colors_state, mock_metadata, monkeypatch):
        """挂载 TableViewerTab (含 1 行数据), 安装 _table_rows_to_paginated_rows 计数包裹.

        首次渲染用真实函数建立 memo; 之后重渲染经计数包裹判定命中/失效。
        """
        from ui.views import data_view as mod
        from ui.views.data_view import TableViewerTab

        rows = (TableRow(values=("000001.SZ", "平安银行", "20260922")),)
        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(
                table_rows=rows,
                table_columns=("ts_code", "name", "trade_date"),
                total_rows=1,
                tables_loaded=True,
            )
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        real_fn = mod._table_rows_to_paginated_rows
        calls = {"n": 0}

        def _counting(rows_, columns_):
            calls["n"] += 1
            return real_fn(rows_, columns_)

        monkeypatch.setattr(mod, "_table_rows_to_paginated_rows", _counting)
        return {"mod": mod, "component": component, "vm": vm, "calls": calls}

    @staticmethod
    def _rerender(env: dict, state: Any | None = None) -> None:
        if state is not None:
            env["component"].kwargs["state"] = state
        render_once(env["component"])

    def test_unrelated_rerender_hits_memo(self, rows_memo_env) -> None:
        """table_rows/table_columns 引用未变 → 命中 memo, 不再调用格式化函数."""
        env = rows_memo_env
        self._rerender(env)
        assert env["calls"]["n"] == 0, "同 state 重渲染应命中 rows_data memo"

        self._rerender(env)
        assert env["calls"]["n"] == 0, "再次同 state 重渲染仍应命中"

    def test_table_rows_change_invalidates(self, rows_memo_env) -> None:
        """table_rows 内容真变 (新引用) → 重算 rows_data."""
        env = rows_memo_env
        self._rerender(env)
        assert env["calls"]["n"] == 0

        new_rows = (TableRow(values=("000003.SZ", "中国平安", "20260923")),)
        env["vm"]._set_state(table_rows=new_rows)
        self._rerender(env, state=env["vm"].state)
        assert env["calls"]["n"] == 1, "table_rows 真变应重算"

        # 再次同 state 重渲染命中新 memo
        self._rerender(env, state=env["vm"].state)
        assert env["calls"]["n"] == 1

    def test_locale_change_does_not_invalidate(self, rows_memo_env) -> None:
        """locale 不在 deps 中 (行格式化纯值) → locale 切换不触发 rows_data 重算.

        与 screener 三分区 (格式化含 I18n.get) 形成对照: data_view 列名翻译由
        未 memo 的 columns_spec 全量构建覆盖, 行格式化与 locale 解耦。
        """
        env = rows_memo_env
        self._rerender(env)
        assert env["calls"]["n"] == 0

        env["mod"].get_observable_state().locale = "en_US"
        self._rerender(env)
        assert env["calls"]["n"] == 0, "locale 切换不应重算 rows_data (格式化与 locale 解耦)"


# ============================================================================
# 组件体测试: SQLConsoleTab
# ============================================================================


class TestSQLConsoleTabComponentBody:
    """SQLConsoleTab 组件体测试: 渲染结构 + VM 生命周期。"""

    def test_mount_returns_column(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """挂载 SQLConsoleTab 返回 ft.Column。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        assert isinstance(result, ft.Column)

    def test_mount_does_not_subscribe_vm(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """D13: SQLConsoleTab 不再 use_viewmodel(vm=) 自订阅 — 挂载后无 VM 订阅注册."""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        _mount(component)

        assert len(vm._subscribers) == 0

    def test_shows_empty_state_when_no_data(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """无 SQL 结果时显示 empty_state (Terminal icon)。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        icons = _find_by_type(result, ft.Icon)
        assert any(getattr(i, "icon", None) == ft.Icons.TERMINAL for i in icons)

    def test_shows_result_table_when_has_data(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """有 SQL 结果时显示 result_table (PaginatedTable), 不显示 empty_state。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        # 声明式: 直接设置 state (mount-time 渲染从 state 读取, 非 dual-track property)
        vm._set_state(
            sql_success=True,
            sql_result_columns=("col1",),
            sql_result_rows=(SqlResultRow(values=(1,)), SqlResultRow(values=(2,))),
            sql_error=None,
        )
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        # empty_state should not be visible
        containers = _find_by_type(result, ft.Container)
        empty_state = next(
            (c for c in containers if getattr(c, "visible", True) is False and _has_terminal_icon(c)),
            None,
        )
        assert isinstance(empty_state, ft.Container) and empty_state.visible is False

    def test_result_table_has_bounded_height_ancestor(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """核心 ``ft.DataTable(scroll=...)`` 必须有界高度：结果表不得挂在滚动 Column 内。

        E2E 实证（PR #3028 core-b）：结果表位于 ``Column(scroll=AUTO)`` 内时高度无界，
        Flutter 用 "DataTable with scroll needs a bounded height." 错误占位替换整表，
        查询成功（返回 2 行）但行内容不渲染。滚动职责应收敛到 DataTable 自身。
        """
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        vm._set_state(
            sql_success=True,
            sql_result_columns=("col1",),
            sql_result_rows=(SqlResultRow(values=(1,)), SqlResultRow(values=(2,))),
            sql_error=None,
        )
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        table_hosts = [
            c for c in _find_by_type(result, ft.Container) if type(getattr(c, "content", None)).__name__ == "Component"
        ]
        assert len(table_hosts) == 1, "SQL 结果表应唯一挂载于一个 Container 内"
        table_host = table_hosts[0]
        assert table_host.expand is True, "结果表容器必须 expand（父级有界高度来源）"

        scrolling_ancestors = [
            col for col in _find_by_type(result, ft.Column) if col.scroll is not None and table_host in col.controls
        ]
        assert not scrolling_ancestors, (
            "结果表不得直接挂在滚动 Column 内：核心 ft.DataTable(scroll=...) 需要高度有界，"
            "否则 Flutter 渲染 'DataTable with scroll needs a bounded height.' 错误占位"
        )

    def test_sql_editor_present(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """SQL 编辑器 CodeEditor 存在。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        code_editors = _find_by_type(result, fce.CodeEditor)
        assert len(code_editors) == 1
        assert code_editors[0].language == fce.CodeLanguage.SQL

    def test_template_buttons_present(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """SQL 模板按钮 (OutlinedButton) 存在。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        assert len(outlined_btns) >= 2

    def test_unmount_does_not_dispose_vm(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        _mount(component)

        run_unmount_effects(component)

        assert vm.dispose_called is False


# ============================================================================
# 结果表稳定性: SQLConsoleTab 编辑不清空表格 (P1-02)
# ============================================================================


class TestSQLConsoleTabResultMemo:
    """P1-02: SQL 文本编辑触发重渲染时，结果表行/列对象身份必须保持稳定。

    ``DataTable2`` 的 key 为 ``f"dt2_{修订号}"``（`_next_rows_token` 按行集合对象身份单调自增）；
    行 list 每次重渲染重建会让 Flutter 端整表卸载重建（翻页/滚动位置归零 + 打字卡顿）。``on_change`` 只改
    sql_text，不应影响结果表 key。
    """

    @staticmethod
    def _probe_paginated_table(captured: list[dict[str, Any]]) -> Any:
        """记录 PaginatedTable 实参的替身 (返回占位控件)。"""

        def _probe(**kwargs: Any) -> ft.Control:
            captured.append(kwargs)
            return ft.Container()

        return _probe

    @staticmethod
    def _mount_with_sql_result() -> tuple[Any, list[dict[str, Any]]]:
        """挂载带查询结果的 SQLConsoleTab, 返回 (component, PaginatedTable 实参记录)。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        vm._set_state(
            sql_success=True,
            sql_result_columns=("col1",),
            sql_result_rows=(SqlResultRow(values=(1,)), SqlResultRow(values=(2,))),
            sql_error=None,
        )
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        captured: list[dict[str, Any]] = []

        with patch("ui.views.data_view.PaginatedTable", TestSQLConsoleTabResultMemo._probe_paginated_table(captured)):
            _mount(component)
        return component, captured

    @staticmethod
    def _data_table_key(rows: Any, columns: Any) -> Any:
        """用真实 DataTable2Table 渲染, 返回 DataTable2.key (与生产同一构建路径)。"""
        from ui.components.datatable2_table import DataTable2Table

        component = make_component(DataTable2Table, rows=rows, columns=columns)
        run_mount_effects(component)
        return render_once(component).key

    def test_editor_change_keeps_data_table_key(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """on_change 触发重渲染后, 结果行/列仍是同一对象, DataTable2.key 不变。"""
        component, captured = self._mount_with_sql_result()
        key_before = self._data_table_key(captured[-1]["rows"], captured[-1]["columns"])
        rows_before = captured[-1]["rows"]
        cols_before = captured[-1]["columns"]

        with patch("ui.views.data_view.PaginatedTable", TestSQLConsoleTabResultMemo._probe_paginated_table(captured)):
            result = render_once(component)
            editor = _find_by_type(result, fce.CodeEditor)[0]
            editor.on_change(MagicMock(data="SELECT 1"))
            render_once(component)

        assert captured[-1]["rows"] is rows_before, "按键编辑不得重建结果行 list"
        assert captured[-1]["columns"] is cols_before, "按键编辑不得重建结果列 list"
        key_after = self._data_table_key(captured[-1]["rows"], captured[-1]["columns"])
        assert key_after == key_before, "DataTable2.key 必须保持稳定, 否则整表卸载重建"

    def test_locale_change_rebuilds_columns_only(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """locale 变化需重建列 (列名翻译), 但行数据与 locale 无关应命中缓存。"""
        from core.i18n import I18n

        component, captured = self._mount_with_sql_result()
        rows_before = captured[-1]["rows"]
        cols_before = captured[-1]["columns"]

        I18n.set_locale("en_US")
        with patch("ui.views.data_view.PaginatedTable", TestSQLConsoleTabResultMemo._probe_paginated_table(captured)):
            render_once(component)

        assert captured[-1]["rows"] is rows_before, "locale 变化不应重建行数据"
        assert captured[-1]["columns"] is not cols_before, "locale 变化必须重建列名翻译"


# ============================================================================
# 文案一致性: SQL 执行按钮快捷键声明 (ADD-UI-005)
# ============================================================================


class TestSQLExecuteShortcutCopyConsistency:
    """ADD-UI-005: 执行按钮文案不得宣称未接线的快捷键。

    SQL 执行回调只接到按钮 ``on_click``；Flet 1.1.0 的 ``Page.on_keyboard_event``
    不携带焦点目标，``flet_code_editor.CodeEditor`` 也没有 ``on_submit``/按键事件，
    无法实现「编辑器聚焦时 Ctrl+Enter 执行」的焦点守卫分派。文案宣称快捷键即属
    未兑现承诺，两 locale 必须与按钮实际接线保持一致。
    """

    _LOCALES_DIR = Path(__file__).resolve().parents[3] / "locales"
    _SHORTCUT_CLAIM = re.compile(r"(?:Ctrl|Cmd|⌘)\s*\+\s*([A-Za-z0-9]+)")

    @pytest.mark.parametrize("locale", ("zh_CN", "en_US"))
    def test_execute_copy_has_no_unwired_shortcut_claim(self, locale: str):
        """zh/en 的 data_sql_execute 不得出现未接线的组合键声明。"""
        with open(self._LOCALES_DIR / locale / "strings.json", encoding="utf-8") as f:
            copy = json.load(f)["data_sql_execute"]
        claims = self._SHORTCUT_CLAIM.findall(copy)
        assert not claims, (
            f"{locale} data_sql_execute 声明了快捷键 {claims}，但 SQLConsoleTab 只把执行接到按钮点击，"
            "不存在焦点守卫的键盘分派路径；须先接线再声明，或删除声明"
        )

    def test_execute_button_label_uses_same_copy(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """渲染出的按钮标签与 locale 文案同源，且同样不含快捷键声明。"""
        from core.i18n import I18n
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        btn_run = _find_by_type(result, ft.Button)[0]
        assert btn_run.content == I18n.get("data_sql_execute")
        assert not self._SHORTCUT_CLAIM.search(btn_run.content)


# ============================================================================
# 组件体测试: DataExplorerView
# ============================================================================


class TestDataExplorerViewComponentBody:
    """DataExplorerView 组件体测试: 渲染结构 + VM 生命周期 + PubSub。"""

    def test_mount_returns_container(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """挂载 DataExplorerView 返回 ft.Container。"""
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView)
        result, _ = _mount(component)

        assert isinstance(result, ft.Container)

    def test_mount_triggers_vm_subscribe_and_dispose_on_unmount(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """内部 VM 模式: 挂载 subscribe, 卸载 dispose。"""
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView)
        _mount(component)

        assert len(fake_vm._subscribers) > 0
        assert fake_vm.dispose_called is False

        run_unmount_effects(component)

        assert fake_vm.dispose_called is True, "内部 VM 模式卸载应 dispose"

    def test_mount_uses_observable_not_pubsub_subscribe(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """UIX-01: 挂载后不再调用 pubsub.subscribe_topic (CACHE_CLEARED 脱离 pubsub)."""
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView)
        page = _make_fake_page()
        _mount(component, page=page)

        page.pubsub.subscribe_topic.assert_not_called()

    def test_unmount_no_pubsub_unsubscribe(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """UIX-01: 卸载后不再调用 pubsub.unsubscribe_topic (无 pubsub 中介)."""
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView)
        page = _make_fake_page()
        _mount(component, page=page)

        run_unmount_effects(component)

        page.pubsub.unsubscribe_topic.assert_not_called()

    def test_tab_change_updates_selected_index(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """_on_tab_changed: 切换 Tab 更新 selected_index。"""
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView)
        result, _ = _mount(component)

        tabs = _find_by_type(result, ft.Tabs)
        assert len(tabs) >= 1
        assert tabs[0].on_change is not None

        # Trigger tab change
        e = MagicMock()
        e.control = MagicMock()
        e.control.selected_index = 1
        tabs[0].on_change(e)

        # Re-render to verify selected_index updated
        result = render_once(component)
        tabs = _find_by_type(result, ft.Tabs)
        assert tabs[0].selected_index == 1


# ============================================================================
# 事件 handler 测试: TableViewerTab
# ============================================================================


class TestTableViewerTabEventHandlers:
    """TableViewerTab 事件 handler 测试: 触发 _on_* → page.run_task → _do_* 路径。"""

    def test_on_table_changed_triggers_set_table_and_load(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_table_changed → _do_table_change → vm.set_table + reset_table_state + load_schema_and_data。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        # Find table_selector Dropdown and trigger on_select
        dropdowns = _find_by_type(result, ft.Dropdown)
        table_selector = dropdowns[0]
        table_selector.on_select(_make_event(value="daily_quotes"))

        # Verify VM method calls
        calls = [c[0] for c in vm.method_calls]
        assert "set_table" in calls
        assert "reset_table_state" in calls
        assert "load_table_schema" in calls
        assert "query_data" in calls

        # M-UI-16 复核: 加载的必须是新表 — 仅断言方法名无法发现「schema 仍取旧表」
        # 的闭包回归; _load_schema_and_data 须从 vm.state 重读快照而不是渲染闭包。
        schema_calls = [kwargs for name, kwargs in vm.method_calls if name == "load_table_schema"]
        assert schema_calls[-1]["table_name"] == "daily_quotes"
        # 挂载时首次加载发生在 set_table 之前, 故比较「最后一次」schema 调用
        schema_idxs = [i for i, name in enumerate(calls) if name == "load_table_schema"]
        assert schema_idxs[-1] > calls.index("set_table"), "latest load_table_schema must follow set_table"

    def test_on_query_click_triggers_set_filter_and_query(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_query_click → _do_query → vm.commit_filter + vm.query_data(page=1)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        btn_query = _find_icon_button(result, ft.Icons.SEARCH)
        assert btn_query is not None
        btn_query.on_click(MagicMock())

        calls = [c[0] for c in vm.method_calls]
        assert "commit_filter" in calls  # D4: 草稿提交由 VM.commit_filter 内聚, 不再调 set_filter
        assert "query_data" in calls
        # PR-478: mount 的 _load_initial_table 也会调 query_data() (无 page 参数),
        # 需过滤出 click handler 触发的带 page 参数的调用
        query_call = next(c for c in vm.method_calls if c[0] == "query_data" and "page" in c[1])
        assert query_call[1].get("page") == 1

    def test_on_refresh_click_triggers_query(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_refresh_click → _do_refresh → vm.query_data()。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        btn_refresh = _find_icon_button(result, ft.Icons.REFRESH)
        assert btn_refresh is not None
        btn_refresh.on_click(MagicMock())

        calls = [c[0] for c in vm.method_calls]
        assert "query_data" in calls

    def test_on_sort_triggers_set_sort_and_clear_error(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_sort → vm.set_sort + vm.clear_error + vm.query_data。"""
        from ui.views.data_view import TableViewerTab

        # Task 8.5: total_rows>0 才渲染 PaginatedTable (total_rows=0 显示空态)
        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(table_columns=("ts_code", "name"), tables_loaded=True, total_rows=1)
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()

        # Capture on_sort callback via mock PaginatedTable
        captured_on_sort: list = []

        def _mock_paginated_table(**kwargs):
            captured_on_sort.append(kwargs.get("on_sort"))
            return ft.Column([])

        with patch("ui.views.data_view.PaginatedTable", _mock_paginated_table):
            _mount(component, page=page)

        assert len(captured_on_sort) > 0
        on_sort = captured_on_sort[-1]
        assert on_sort is not None

        # Trigger sort on "ts_code" (index 0)
        on_sort("ts_code", False)

        calls = [c[0] for c in vm.method_calls]
        assert "set_sort" in calls
        assert "clear_error" in calls
        assert "query_data" in calls

        sort_call = next(c for c in vm.method_calls if c[0] == "set_sort")
        assert sort_call[1] == {"col_index": 0, "ascending": False}

    def test_on_sort_invalid_col_returns_early(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_sort: 无效 col_id 直接 return (不调 vm.set_sort)。"""
        from ui.views.data_view import TableViewerTab

        # Task 8.5: total_rows>0 才渲染 PaginatedTable (total_rows=0 显示空态)
        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(table_columns=("ts_code", "name"), tables_loaded=True, total_rows=1)
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()

        captured_on_sort: list = []

        def _mock_paginated_table(**kwargs):
            captured_on_sort.append(kwargs.get("on_sort"))
            return ft.Column([])

        with patch("ui.views.data_view.PaginatedTable", _mock_paginated_table):
            _mount(component, page=page)

        on_sort = captured_on_sort[-1]
        on_sort("nonexistent_col", True)

        calls = [c[0] for c in vm.method_calls]
        assert "set_sort" not in calls

    def test_on_prev_page_triggers_query(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_prev_page → _do_prev_page → vm.query_data(page=current-1)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(
                table_columns=("ts_code",),
                tables_loaded=True,
                current_page=3,
                total_rows=150,
            )
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        btn_prev = _find_icon_button(result, ft.Icons.CHEVRON_LEFT)
        assert btn_prev is not None
        btn_prev.on_click(MagicMock())

        # PR-478: 过滤出 click handler 触发的带 page 参数的 query_data 调用
        query_call = next(c for c in vm.method_calls if c[0] == "query_data" and "page" in c[1])
        assert query_call[1].get("page") == 2

    def test_on_prev_page_disabled_on_page_1(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_prev_page: current_page=1 时不触发 query_data。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True, current_page=1)
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        btn_prev = _find_icon_button(result, ft.Icons.CHEVRON_LEFT)
        btn_prev.on_click(MagicMock())

        # PR-478: mount 的 _load_initial_table 会调 query_data() (无 page 参数),
        # 点击 disabled 按钮不应产生带 page 参数的 query_data 调用
        query_calls_with_page = [c for c in vm.method_calls if c[0] == "query_data" and "page" in c[1]]
        assert not query_calls_with_page

    def test_on_next_page_triggers_query(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_next_page → _do_next_page → vm.query_data(page=current+1)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(
                table_columns=("ts_code",),
                tables_loaded=True,
                current_page=1,
                total_rows=150,
            )
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        btn_next = _find_icon_button(result, ft.Icons.CHEVRON_RIGHT)
        assert btn_next is not None
        btn_next.on_click(MagicMock())

        # PR-478: 过滤出 click handler 触发的带 page 参数的 query_data 调用
        query_call = next(c for c in vm.method_calls if c[0] == "query_data" and "page" in c[1])
        assert query_call[1].get("page") == 2

    def test_on_next_page_disabled_on_last_page(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_next_page: 已在最后一页时不触发 query_data。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(
                table_columns=("ts_code",),
                tables_loaded=True,
                current_page=3,
                total_rows=150,
                page_size=50,
            )
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        btn_next = _find_icon_button(result, ft.Icons.CHEVRON_RIGHT)
        btn_next.on_click(MagicMock())

        # PR-478: mount 的 _load_initial_table 会调 query_data() (无 page 参数),
        # 点击 disabled 按钮不应产生带 page 参数的 query_data 调用
        query_calls_with_page = [c for c in vm.method_calls if c[0] == "query_data" and "page" in c[1]]
        assert not query_calls_with_page

    def test_on_export_current_triggers_export(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_export_current → _export_csv(True) → vm.export_data(current_page_only=True)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        popup_menus[0].items[0].on_click(MagicMock())

        export_call = next(c for c in vm.method_calls if c[0] == "export_data")
        assert export_call[1] == {"current_page_only": True}

    def test_on_export_all_triggers_export(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_on_export_all → _export_csv(False) → vm.export_data(current_page_only=False)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        popup_menus[0].items[1].on_click(MagicMock())

        export_call = next(c for c in vm.method_calls if c[0] == "export_data")
        assert export_call[1] == {"current_page_only": False}

    def test_on_export_excel_triggers_export_excel(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        tmp_path,
    ):
        """_on_export_excel → _export_data("excel") → vm.export_data + vm.write_excel (xlsx)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        vm._current_data = pd.DataFrame({"ts_code": ["000001"], "name": ["测试"]})
        vm.write_excel = AsyncMock(return_value=None)
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        # Mock FilePicker.save_file 返回 xlsx 路径
        filepath = str(tmp_path / "test.xlsx")
        for svc in page.services:
            if isinstance(svc, ft.FilePicker):

                async def _fake_save_file(**kwargs: Any) -> str:
                    return filepath

                svc.save_file = _fake_save_file  # type: ignore[method-assign]
                break

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        # items[2] 是"导出 Excel"菜单项
        popup_menus[0].items[2].on_click(MagicMock())

        # 验证 export_data 被调用 (默认 current_page_only=True)
        export_call = next(c for c in vm.method_calls if c[0] == "export_data")
        assert export_call[1] == {"current_page_only": True}
        # 验证 write_excel 被调用 (而非 write_csv) 且 filepath 正确
        vm.write_excel.assert_called_once_with(ANY, filepath)
        # 验证成功 toast
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "success"

    def test_export_excel_save_file_uses_xlsx_extension(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        tmp_path,
    ):
        """_export_data("excel"): save_file 的 allowed_extensions 为 ["xlsx"]。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        vm._current_data = pd.DataFrame({"ts_code": ["000001"]})
        vm.write_excel = AsyncMock(return_value=None)
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        captured_kwargs: dict[str, Any] = {}
        filepath = str(tmp_path / "test.xlsx")
        for svc in page.services:
            if isinstance(svc, ft.FilePicker):

                async def _fake_save_file(**kwargs: Any) -> str:
                    captured_kwargs.update(kwargs)
                    return filepath

                svc.save_file = _fake_save_file  # type: ignore[method-assign]
                break

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        popup_menus[0].items[2].on_click(MagicMock())

        # 验证 allowed_extensions 为 ["xlsx"]
        assert captured_kwargs.get("allowed_extensions") == ["xlsx"]
        # 验证 default_filename 后缀为 .xlsx
        file_name = captured_kwargs.get("file_name", "")
        assert file_name.endswith(".xlsx")

    def test_export_empty_data_shows_toast(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_export_csv: 空 DataFrame 时 show_toast 被调用 (data_export_no_data)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        vm._current_data = pd.DataFrame()  # empty
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        popup_menus[0].items[0].on_click(MagicMock())

        # 验证空数据导出 error toast (data_export_no_data)
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "error"

    def test_export_with_data_writes_csv(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        tmp_path,
    ):
        """_export_csv: 非空 DataFrame + save_file 返回路径 → 写 CSV + show_toast(success)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        vm._current_data = pd.DataFrame({"ts_code": ["000001"], "name": ["测试"]})
        vm.write_csv = AsyncMock(return_value=None)
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        # Mock FilePicker.save_file to return a filepath
        filepath = str(tmp_path / "test.csv")
        for svc in page.services:
            if isinstance(svc, ft.FilePicker):

                async def _fake_save_file(**kwargs):
                    return filepath

                svc.save_file = _fake_save_file
                break

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        popup_menus[0].items[0].on_click(MagicMock())

        # Verify success toast
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "success"

    def _prepare_web_export(self, page: FakePage) -> dict[str, Any]:
        """启用 Web 模式并捕获 FilePicker.save_file kwargs。"""
        page.web = True
        captured: dict[str, Any] = {}
        for svc in page.services:
            if isinstance(svc, ft.FilePicker):

                async def _fake_save_file(**kwargs: Any) -> str:
                    captured.update(kwargs)
                    # 浏览器返回值不得被当成本机路径使用
                    return "/browser/download/OTHER-NAME.csv"

                svc.save_file = _fake_save_file  # type: ignore[method-assign]
                break
        return captured

    def test_export_web_csv_passes_src_bytes(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """ADD-UI-001: Web 模式 CSV → vm.export_data_bytes + save_file(src_bytes=...), 免写盘."""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        vm._current_data = pd.DataFrame({"ts_code": ["000001"], "name": ["测试"]})
        vm.export_data_bytes = AsyncMock(return_value=b"csv-bytes")
        vm.write_csv = AsyncMock(return_value=None)
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)
        captured = self._prepare_web_export(page)

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        popup_menus[0].items[0].on_click(MagicMock())

        # 序列化在 VM 完成, 且传入本次已取得的 df / csv 格式
        assert vm.export_data_bytes.await_args.args[0] is vm._current_data
        assert vm.export_data_bytes.await_args.args[1] == "csv"
        # Web 不写本机路径
        vm.write_csv.assert_not_called()
        # save_file 必须携带 src_bytes, 且不再使用浏览器返回值
        assert captured["src_bytes"] == b"csv-bytes"
        assert captured["file_name"].endswith(".csv")
        # 成功 toast 使用默认文件名, 不提供"打开文件夹"
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "success"
        assert captured["file_name"] in toast_args[0][0]
        assert toast_args.kwargs == {"action_text": None, "on_action": None}

    def test_export_web_excel_passes_src_bytes(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """ADD-UI-001: Web 模式 Excel → src_bytes + xlsx 扩展名, 免写盘."""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        vm._current_data = pd.DataFrame({"ts_code": ["000001"]})
        vm.export_data_bytes = AsyncMock(return_value=b"xlsx-bytes")
        vm.write_excel = AsyncMock(return_value=None)
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)
        captured = self._prepare_web_export(page)

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        popup_menus[0].items[2].on_click(MagicMock())

        assert vm.export_data_bytes.await_args.args[1] == "excel"
        vm.write_excel.assert_not_called()
        assert captured["src_bytes"] == b"xlsx-bytes"
        assert captured["allowed_extensions"] == ["xlsx"]
        assert captured["file_name"].endswith(".xlsx")
        assert page.toast.show.call_args[0][1] == "success"

    def test_export_web_serialization_failure_shows_error(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """ADD-UI-001: 序列化失败 → 仅失败 toast, 不误报成功、不调用 save_file."""
        from ui.i18n import I18n
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        vm._current_data = pd.DataFrame({"ts_code": ["000001"]})
        vm.export_data_bytes = AsyncMock(side_effect=RuntimeError("serialize boom"))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)
        captured = self._prepare_web_export(page)

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        popup_menus[0].items[0].on_click(MagicMock())

        page.toast.show.assert_called_once_with(I18n.get("data_export_fail"), "error", action_text=None, on_action=None)
        assert captured == {}  # save_file 未被调用

    def test_export_web_all_scope_shows_truncation_warning(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """ADD-UI-001: Web 全部导出达到上限时保留截断提示."""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        vm._current_data = pd.DataFrame({"ts_code": ["000001"] * MAX_EXPORT_ROWS})
        vm.export_data_bytes = AsyncMock(return_value=b"csv-bytes")
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)
        self._prepare_web_export(page)

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        popup_menus[0].items[1].on_click(MagicMock())

        toast_types = [call[0][1] for call in page.toast.show.call_args_list]
        assert toast_types == ["success", "warning"]

    def test_init_tables_triggers_when_not_loaded(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """tables_loaded=False 时 _init_tables 调用 vm.init_tables。

        PR-478: effect 拆分后 _init_tables 只调 init_tables 并设 tables_loaded=True,
        _load_initial_table 消费 tables_loaded=True 调 load_table_schema/query_data.
        测试需 run_render_effects 模拟 tables_loaded 变化后的重渲染.
        """
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(tables_loaded=False))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        _mount(component, page=page)
        # D13: 子组件纯 props — 模拟父组件以最新 VM state 重渲染 (取代原订阅回调注入) :
        # init_tables 已将 VM state 推进到 tables_loaded=True, 更新 props 后 re-render
        # 触发 _load_initial_table → load_table_schema/query_data
        component.kwargs["state"] = vm.state
        run_render_effects(component)

        calls = [c[0] for c in vm.method_calls]
        assert "init_tables" in calls
        assert "load_table_schema" in calls
        assert "query_data" in calls

    def test_load_schema_and_data_skips_when_loading(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_load_schema_and_data: is_loading=True 时直接 return。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(is_loading=True, tables_loaded=False))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        _mount(component, page=page)

        # _init_tables runs but _load_schema_and_data returns early (is_loading=True)
        calls = [c[0] for c in vm.method_calls]
        assert "init_tables" in calls
        # load_table_schema should NOT be called (is_loading guard)
        assert "load_table_schema" not in calls


# ============================================================================
# 事件 handler 测试: SQLConsoleTab
# ============================================================================


class TestSQLConsoleTabEventHandlers:
    """SQLConsoleTab 事件 handler 测试: 触发 _run_query / _set_sql 路径。"""

    def test_run_query_with_empty_sql_returns_early(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_run_query: 空 SQL 直接 return (不调 vm.execute_sql)。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        # Find btn_run (ft.Button with on_click)
        buttons = _find_by_type(result, ft.Button)
        btn_run = buttons[0] if buttons else None
        assert btn_run is not None

        # sql_text is "" on first render, so _run_query should return early
        coro = btn_run.on_click(MagicMock())
        _run_async_coro(coro)

        calls = [c[0] for c in vm.method_calls]
        assert "execute_sql" not in calls

    def test_run_query_with_sql_triggers_execute(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_run_query: 非空 SQL → vm.execute_sql(sql)。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        vm._sql_result = {"success": True, "data": pd.DataFrame({"col1": [1]}), "error": None}
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        # Find template button to set SQL text
        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        # Click template button to set sql_text
        outlined_btns[0].on_click(MagicMock())

        # Re-render to get new btn_run with updated sql_text closure
        result = render_once(component)
        buttons = _find_by_type(result, ft.Button)
        btn_run = buttons[0]

        coro = btn_run.on_click(MagicMock())
        _run_async_coro(coro)

        calls = [c[0] for c in vm.method_calls]
        assert "execute_sql" in calls

    def test_run_query_with_error_sets_error_status(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_run_query: execute_sql 抛异常 → 设置错误状态 (不崩溃)。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()

        async def _raise_sql(sql):
            raise RuntimeError("DB error")

        vm.execute_sql = _raise_sql  # type: ignore[method-assign]
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        # Set SQL text via template button
        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        outlined_btns[0].on_click(MagicMock())

        # Re-render + trigger
        result = render_once(component)
        buttons = _find_by_type(result, ft.Button)
        btn_run = buttons[0]

        coro = btn_run.on_click(MagicMock())
        _run_async_coro(coro)  # should not raise

    def test_template_button_sets_sql_text(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """模板按钮 → _set_sql → set_sql_text (不抛异常)。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        assert len(outlined_btns) >= 2

        # Click both template buttons (should not raise)
        outlined_btns[0].on_click(MagicMock())
        outlined_btns[1].on_click(MagicMock())

    def test_run_query_success_with_data(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_run_query: execute_sql 返回 success=True + 非空 data → 正常流程。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        vm._sql_result = {"success": True, "data": pd.DataFrame({"col1": [1, 2, 3]}), "error": None}
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        # Set SQL text
        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        outlined_btns[0].on_click(MagicMock())

        # Re-render + trigger
        result = render_once(component)
        buttons = _find_by_type(result, ft.Button)
        coro = buttons[0].on_click(MagicMock())
        _run_async_coro(coro)

    def test_run_query_success_with_large_result_truncates(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_run_query: 结果 >100 行 → 截断提示路径。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        vm._sql_result = {"success": True, "data": pd.DataFrame({"col1": list(range(200))}), "error": None}
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        # Set SQL text
        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        outlined_btns[0].on_click(MagicMock())

        # Re-render + trigger
        result = render_once(component)
        buttons = _find_by_type(result, ft.Button)
        coro = buttons[0].on_click(MagicMock())
        _run_async_coro(coro)  # should not raise

    def test_run_query_failure_sets_error_status(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_run_query: execute_sql 返回 success=False → 错误状态路径。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        vm._sql_result = {"success": False, "data": None, "error": "syntax error"}
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        # Set SQL text
        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        outlined_btns[0].on_click(MagicMock())

        # Re-render + trigger
        result = render_once(component)
        buttons = _find_by_type(result, ft.Button)
        coro = buttons[0].on_click(MagicMock())
        _run_async_coro(coro)  # should not raise

    def test_run_query_failure_shows_detail_expansion(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """D6: sql_error.raw_detail 存在 → ExpansionTile 折叠展示脱敏错误原文。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        vm._sql_result = {"success": False, "data": None, "error": "syntax error near FROM"}
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        # Set SQL text
        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        outlined_btns[0].on_click(MagicMock())

        # Re-render + trigger
        result = render_once(component)
        buttons = _find_by_type(result, ft.Button)
        coro = buttons[0].on_click(MagicMock())
        _run_async_coro(coro)
        # 触发 handler 更新组件 state 后重新渲染, 反映 detail 折叠
        result = render_once(component)

        # stub execute_sql 将 "syntax error near FROM" 包为 SqlErrorInfo(_raw_msg_, raw_detail)
        # → SQLConsoleTab 渲染可见 ExpansionTile, 内含错误原文
        tiles = _find_by_type(result, ft.ExpansionTile)
        detail_tiles = [t for t in tiles if getattr(t, "visible", True) is True]
        assert detail_tiles, "包含 raw_detail 时应渲染可见的 ExpansionTile"
        texts = " ".join(
            getattr(c, "value", "") or "" for c in _collect_controls(detail_tiles[0]) if isinstance(c, ft.Text)
        )
        assert "syntax error near FROM" in texts


# ============================================================================
# 事件 handler 测试: DataExplorerView PubSub
# ============================================================================


class TestDataExplorerViewCacheClearedObserver:
    """DataExplorerView CacheCleared Observable 订阅 测试 (UIX-01: pubsub → Observable 转发)."""

    def test_cache_cleared_notify_triggers_mark_tables_stale(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """notify_cache_cleared() 递增 seq → active 视图执行 vm.mark_tables_stale。"""
        from ui.cache_cleared_state import notify_cache_cleared
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView)
        page = _make_fake_page()
        _mount(component, page=page)

        notify_cache_cleared()
        run_render_effects(component)

        calls = [c[0] for c in fake_vm.method_calls]
        assert "mark_tables_stale" in calls

    def test_cache_cleared_seq_unchanged_does_not_mark_stale(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """seq 未变化 (re-render) → 不触发 mark_tables_stale。"""
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView)
        page = _make_fake_page()
        _mount(component, page=page)

        run_render_effects(component)

        calls = [c[0] for c in fake_vm.method_calls]
        assert "mark_tables_stale" not in calls

    def test_inactive_cache_clear_invalidates_on_activation(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """M35-02: inactive 期间收到的重置信号延迟到激活时失效一次。

        回归缺陷: 旧实现失活时先推进 last_seq 再跳过 mark_tables_stale,
        重激活后 seq 相等早退, 通知永久丢失且 tables_loaded 仍为 True。
        """
        from ui.cache_cleared_state import notify_cache_cleared
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView, active=False)
        page = _make_fake_page()
        _mount(component, page=page)

        notify_cache_cleared()
        run_render_effects(component)
        assert _method_call_count(fake_vm, "mark_tables_stale") == 0, "inactive 时不得失效"

        component.kwargs["active"] = True
        run_render_effects(component)

        assert _method_call_count(fake_vm, "mark_tables_stale") == 1, "激活后应失效且仅一次"

    def test_multiple_inactive_notifications_coalesce_into_single_invalidation(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """M35-02: inactive 期间多次通知合并为激活后的单次失效。"""
        from ui.cache_cleared_state import notify_cache_cleared
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView, active=False)
        page = _make_fake_page()
        _mount(component, page=page)

        for _ in range(3):
            notify_cache_cleared()
            run_render_effects(component)
        assert _method_call_count(fake_vm, "mark_tables_stale") == 0

        component.kwargs["active"] = True
        run_render_effects(component)

        assert _method_call_count(fake_vm, "mark_tables_stale") == 1, "多次通知应合并为一次失效"

    def test_activation_without_new_signal_does_not_invalidate(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """M35-02: 无新信号时 active False→True 不误失效。"""
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView, active=False)
        page = _make_fake_page()
        _mount(component, page=page)

        component.kwargs["active"] = True
        run_render_effects(component)

        assert _method_call_count(fake_vm, "mark_tables_stale") == 0

    def test_mount_after_signal_does_not_invalidate(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """M35-02: 挂载前已发生的信号不属于本次挂载, 初 mount 不误失效。"""
        from ui.cache_cleared_state import notify_cache_cleared
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        notify_cache_cleared()
        notify_cache_cleared()

        component = make_component(DataExplorerView)
        page = _make_fake_page()
        _mount(component, page=page)
        run_render_effects(component)

        assert _method_call_count(fake_vm, "mark_tables_stale") == 0

    def test_reactivation_invalidates_only_for_unconsumed_signal(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """M35-02: 反复切换 active 时仅对未消费信号失效, 已消费信号不重放。"""
        from ui.cache_cleared_state import notify_cache_cleared
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView, active=True)
        page = _make_fake_page()
        _mount(component, page=page)

        notify_cache_cleared()
        run_render_effects(component)
        assert _method_call_count(fake_vm, "mark_tables_stale") == 1

        component.kwargs["active"] = False
        run_render_effects(component)
        component.kwargs["active"] = True
        run_render_effects(component)
        assert _method_call_count(fake_vm, "mark_tables_stale") == 1, "已消费信号不得随切换重放"

        component.kwargs["active"] = False
        run_render_effects(component)
        notify_cache_cleared()
        run_render_effects(component)
        component.kwargs["active"] = True
        run_render_effects(component)
        assert _method_call_count(fake_vm, "mark_tables_stale") == 2, "新信号应在重激活后失效一次"

    def test_cache_cleared_uses_observable_not_pubsub(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """UIX-01: DataExplorerView 不再使用 CACHE_CLEARED_TOPIC pubsub 订阅。"""
        from ui.views.data_view import DataExplorerView

        fake_vm = _FakeDataExplorerViewModel()
        monkeypatch.setattr("ui.views.data_view.DataExplorerViewModel", lambda: fake_vm)

        component = make_component(DataExplorerView)
        page = _make_fake_page()
        _mount(component, page=page)

        page.pubsub.subscribe_topic.assert_not_called()
        page.pubsub.unsubscribe_topic.assert_not_called()
        source = Path(__file__).parent.parent.parent.parent / "ui" / "views" / "data_view.py"
        content = source.read_text(encoding="utf-8")
        assert "CACHE_CLEARED_TOPIC" not in content


# ============================================================================
# 异常路径测试: TableViewerTab async methods (R2: CancelledError 传播 + Exception 兜底)
# ============================================================================


class TestTableViewerTabAsyncErrorPaths:
    """TableViewerTab 异步方法异常路径: Exception 兜底 + CancelledError 传播 (R2)。"""

    def test_load_schema_and_data_handles_exception(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_load_schema_and_data: vm.load_table_schema 抛 Exception → show_toast。

        PR-478: effect 拆分后异常处理在 _load_initial_table, 需 run_render_effects
        模拟 tables_loaded 变化后的重渲染才能触发 _load_schema_and_data.
        """
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(tables_loaded=False))

        async def _raising_schema(table_name: str) -> list:
            raise RuntimeError("schema error")

        vm.load_table_schema = _raising_schema  # type: ignore[method-assign]
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        _mount(component, page=page)
        # D13: 纯 props — 模拟父组件以最新 VM state 重渲染后触发 _load_initial_table
        # → _load_schema_and_data → load_table_schema 抛异常 → show_toast
        component.kwargs["state"] = vm.state
        run_render_effects(component)

        # 验证 error toast (用户可见反馈)
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "error"

    def test_init_tables_handles_exception(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_init_tables: vm.init_tables 抛 Exception → show_toast。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(tables_loaded=False))

        async def _raising_init() -> list[str]:
            raise RuntimeError("init error")

        vm.init_tables = _raising_init  # type: ignore[method-assign]
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        _mount(component, page=page)

        # 验证 error toast (用户可见反馈)
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "error"

    def test_do_query_handles_exception(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_do_query: vm.query_data 抛 Exception → 兜底捕获 + 显式 toast (data_err_fetch)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))

        async def _raising_query(**kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("query error")

        vm.query_data = _raising_query  # type: ignore[method-assign]
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        btn_query = _find_icon_button(result, ft.Icons.SEARCH)
        page.toast.show.reset_mock()  # 隔离 mount 期加载路径已产生的 toast
        btn_query.on_click(MagicMock())  # 不抛异常
        # 验证 error toast (用户可见反馈)
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "error"

    def test_do_refresh_handles_exception(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_do_refresh: vm.query_data 抛 Exception → 兜底捕获 + 显式 toast。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))

        async def _raising_query(**kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("refresh error")

        vm.query_data = _raising_query  # type: ignore[method-assign]
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        btn_refresh = _find_icon_button(result, ft.Icons.REFRESH)
        page.toast.show.reset_mock()  # 隔离 mount 期加载路径已产生的 toast
        btn_refresh.on_click(MagicMock())
        # 验证 error toast (用户可见反馈)
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "error"

    def test_do_sort_query_handles_exception(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_do_sort_query: vm.query_data 抛 Exception → 兜底捕获 + 显式 toast。"""
        from ui.views.data_view import TableViewerTab

        # Task 8.5: total_rows>0 才渲染 PaginatedTable (total_rows=0 显示空态)
        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(table_columns=("ts_code", "name"), tables_loaded=True, total_rows=1)
        )

        async def _raising_query(**kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("sort error")

        vm.query_data = _raising_query  # type: ignore[method-assign]
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()

        captured_on_sort: list = []

        def _mock_paginated_table(**kwargs: Any) -> ft.Column:
            captured_on_sort.append(kwargs.get("on_sort"))
            return ft.Column([])

        with patch("ui.views.data_view.PaginatedTable", _mock_paginated_table):
            _mount(component, page=page)

        on_sort = captured_on_sort[-1]
        page.toast.show.reset_mock()  # 隔离 mount 期加载路径已产生的 toast
        on_sort("ts_code", False)  # 不抛异常
        # 验证 error toast (用户可见反馈)
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "error"

    def test_do_prev_page_handles_exception(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_do_prev_page: vm.query_data 抛 Exception → 兜底捕获 + 显式 toast。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True, current_page=3, total_rows=150)
        )

        async def _raising_query(**kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("prev error")

        vm.query_data = _raising_query  # type: ignore[method-assign]
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        btn_prev = _find_icon_button(result, ft.Icons.CHEVRON_LEFT)
        page.toast.show.reset_mock()  # 隔离 mount 期加载路径已产生的 toast
        btn_prev.on_click(MagicMock())
        # 验证 error toast (用户可见反馈)
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "error"

    def test_do_next_page_handles_exception(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_do_next_page: vm.query_data 抛 Exception → 兜底捕获 + 显式 toast。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True, current_page=1, total_rows=150)
        )

        async def _raising_query(**kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("next error")

        vm.query_data = _raising_query  # type: ignore[method-assign]
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        btn_next = _find_icon_button(result, ft.Icons.CHEVRON_RIGHT)
        page.toast.show.reset_mock()  # 隔离 mount 期加载路径已产生的 toast
        btn_next.on_click(MagicMock())
        # 验证 error toast (用户可见反馈)
        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "error"

    def test_export_csv_write_failure_shows_error_toast(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        tmp_path,
    ):
        """_export_csv: 文件写入失败 → show_toast(error) (data_export_fail)。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        vm._current_data = pd.DataFrame({"ts_code": ["000001"]})
        vm.write_csv = AsyncMock(side_effect=RuntimeError("disk full"))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        filepath = str(tmp_path / "test.csv")
        for svc in page.services:
            if isinstance(svc, ft.FilePicker):

                async def _fake_save_file(**kwargs: Any) -> str:
                    return filepath

                svc.save_file = _fake_save_file  # type: ignore[method-assign]
                break

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        popup_menus[0].items[0].on_click(MagicMock())

        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "error"

    def test_export_query_failure_shows_fail_toast_and_writes_no_file(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        tmp_path,
    ):
        """UIR-F13-002: vm.export_data 失败 → 「导出失败」toast, 不提示「无可导出数据」, 不写文件。"""
        from ui.views.data_view import TableViewerTab

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(table_columns=("ts_code",), tables_loaded=True))
        vm.export_data = AsyncMock(side_effect=RuntimeError("db connection lost"))  # type: ignore[method-assign]
        vm.write_csv = AsyncMock(return_value=None)
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        filepath = str(tmp_path / "should_not_exist.csv")
        save_file = AsyncMock(return_value=filepath)
        for svc in page.services:
            if isinstance(svc, ft.FilePicker):
                svc.save_file = save_file  # type: ignore[method-assign]
                break

        popup_menus = _find_by_type(result, ft.PopupMenuButton)
        page.toast.show.reset_mock()  # 隔离 mount 期加载路径已产生的 toast
        popup_menus[0].items[0].on_click(MagicMock())

        toast_args = page.toast.show.call_args
        assert toast_args[0][1] == "error", "导出失败应提示错误"
        # 失败不得落到「无可导出数据」分支, 也不得进入保存/写入流程
        save_file.assert_not_called()
        vm.write_csv.assert_not_called()
        assert not os.path.exists(filepath), "导出失败不得写出文件"


# ============================================================================
# 异常路径测试: SQLConsoleTab _run_query (R2 + 空结果)
# ============================================================================


class TestSQLConsoleTabAsyncErrorPaths:
    """SQLConsoleTab _run_query 异常路径: 空成功结果 + CancelledError 传播 (R2)。"""

    def test_run_query_success_with_empty_df_sets_success_empty_status(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_run_query: success=True 但 0 行 → 成功空态 (data_sql_success_empty + SUCCESS 色), 非错误态。"""
        from ui.i18n import I18n
        from ui.theme import AppColors
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        vm._sql_result = {"success": True, "data": pd.DataFrame(), "error": None}
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        outlined_btns[0].on_click(MagicMock())

        result = render_once(component)
        buttons = _find_by_type(result, ft.Button)
        btn_run = buttons[0]

        coro = btn_run.on_click(MagicMock())
        _run_async_coro(coro)
        result = render_once(component)

        calls = [c[0] for c in vm.method_calls]
        assert "execute_sql" in calls

        # data_sql_success_empty 文案前缀 (去掉 {time} 占位符, 与实际耗时无关)
        empty_success_prefix = I18n.get("data_sql_success_empty").split("{time")[0]
        status_texts = [
            c
            for c in _find_by_type(result, ft.Text)
            if (getattr(c, "value", "") or "").startswith(empty_success_prefix)
        ]
        assert len(status_texts) == 1, "成功零行应渲染 data_sql_success_empty 状态文案"
        assert status_texts[0].color == AppColors.SUCCESS, "成功零行应以 SUCCESS 色呈现, 不得复用错误色"
        assert not [
            c for c in _find_by_type(result, ft.Text) if (getattr(c, "value", "") or "") == I18n.get("data_sql_error")
        ]

    def test_run_query_success_empty_after_failure_clears_previous_detail(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """连续查询: 上次失败详情 → 本次成功 0 行, 状态切成功空态且错误详情隐藏。"""
        from ui.i18n import I18n
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        vm._sql_result = {"success": False, "data": None, "error": "syntax error near FROM"}
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        outlined_btns[0].on_click(MagicMock())

        result = render_once(component)
        _run_async_coro(_find_by_type(result, ft.Button)[0].on_click(MagicMock()))
        result = render_once(component)
        # 前置条件: 失败查询后承载错误详情的容器可见
        detail_containers = [
            c for c in _find_by_type(result, ft.Container) if isinstance(getattr(c, "content", None), ft.ExpansionTile)
        ]
        assert len(detail_containers) == 1 and detail_containers[0].visible is True, (
            "前置条件: 失败查询应展示错误详情容器"
        )

        vm._sql_result = {"success": True, "data": pd.DataFrame(), "error": None}
        _run_async_coro(_find_by_type(result, ft.Button)[0].on_click(MagicMock()))
        result = render_once(component)

        # 本次成功零行 → 上次失败的错误详情不得残留
        detail_containers = [
            c for c in _find_by_type(result, ft.Container) if isinstance(getattr(c, "content", None), ft.ExpansionTile)
        ]
        assert len(detail_containers) == 1 and detail_containers[0].visible is False, (
            "本次成功零行后不得沿用上次失败的错误详情"
        )
        empty_success_prefix = I18n.get("data_sql_success_empty").split("{time")[0]
        assert [
            c
            for c in _find_by_type(result, ft.Text)
            if (getattr(c, "value", "") or "").startswith(empty_success_prefix)
        ], "本次成功零行应渲染 data_sql_success_empty 状态文案"

    def test_run_query_propagates_cancelled_error(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """_run_query: vm.execute_sql 抛 CancelledError → 传播 (R2 红线)。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()

        async def _cancelling_sql(sql: str) -> dict:
            raise asyncio.CancelledError()

        vm.execute_sql = _cancelling_sql  # type: ignore[method-assign]
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        page = _make_fake_page()
        result, page = _mount(component, page=page)

        outlined_btns = _find_by_type(result, ft.OutlinedButton)
        outlined_btns[0].on_click(MagicMock())

        result = render_once(component)
        buttons = _find_by_type(result, ft.Button)
        btn_run = buttons[0]

        coro = btn_run.on_click(MagicMock())
        with pytest.raises(asyncio.CancelledError):
            _run_async_coro(coro)


# ============================================================================
# 状态响应性测试: SQLConsoleTab status message / color (M35-04)
# ============================================================================


class TestSQLConsoleTabStatusReactivity:
    """M35-04: 状态文案/颜色不得在组件 state 中固化 locale 与主题快照。

    status 应保存 locale 无关的 ``Message(key, params)`` 与颜色语义名，
    渲染时按当前 locale / AppColors token 解析，切语言或主题后无需重新挂载。
    """

    @staticmethod
    def _mount_with_sql() -> tuple[Any, Any]:
        """挂载 SQLConsoleTab 并通过模板按钮写入非空 SQL。"""
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        result, _ = _mount(component)
        _find_by_type(result, ft.OutlinedButton)[0].on_click(MagicMock())
        return component, vm

    @staticmethod
    def _execute(component: Any) -> Any:
        """点击执行按钮并渲染 handler 更新后的状态。"""
        result = render_once(component)
        _run_async_coro(_find_by_type(result, ft.Button)[0].on_click(MagicMock()))
        return render_once(component)

    @staticmethod
    def _texts_equal(result: Any, value: str) -> list[ft.Text]:
        return [c for c in _find_by_type(result, ft.Text) if (getattr(c, "value", "") or "") == value]

    @staticmethod
    def _texts_starting(result: Any, prefix: str) -> list[ft.Text]:
        return [c for c in _find_by_type(result, ft.Text) if (getattr(c, "value", "") or "").startswith(prefix)]

    def test_ready_status_translates_after_locale_switch(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """初始就绪状态在切 locale 后重新翻译，而非沿用 mount 时的字符串。"""
        from core.i18n import I18n
        from ui.theme import AppColors
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        result, _ = _mount(component)

        initial_ready = I18n.get("data_sql_ready")
        ready_texts = self._texts_equal(result, initial_ready)
        assert len(ready_texts) == 1, "初始状态应渲染 data_sql_ready 文案"
        assert ready_texts[0].color == AppColors.TEXT_SECONDARY

        I18n.set_locale("en_US")
        result = render_once(component)
        english_ready = I18n.get("data_sql_ready")
        assert english_ready != initial_ready
        assert self._texts_equal(result, english_ready), "切 locale 后就绪状态应重新翻译"

    def test_status_color_resolves_token_after_theme_change(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """状态颜色在渲染时读取 AppColors token，而非保存主题快照。"""
        from core.i18n import I18n
        from ui.theme import AppColors
        from ui.views.data_view import SQLConsoleTab

        vm = _FakeDataExplorerViewModel()
        component = make_component(SQLConsoleTab, state=vm.state, vm=vm)
        _mount(component)

        monkeypatch.setattr(AppColors, "TEXT_SECONDARY", "#010203")
        result = render_once(component)

        ready_texts = self._texts_equal(result, I18n.get("data_sql_ready"))
        assert len(ready_texts) == 1
        assert ready_texts[0].color == "#010203", "状态颜色应在渲染时按当前 AppColors token 解析"

    @pytest.mark.parametrize(
        ("sql_result", "status_key", "zh_contains", "en_contains"),
        [
            (
                {"success": True, "data": pd.DataFrame({"col": [1, 2, 3]}), "error": None},
                "data_sql_success",
                "共返回 3 行",
                "Returned 3 rows.",
            ),
            (
                {"success": True, "data": pd.DataFrame(), "error": None},
                "data_sql_success_empty",
                "无匹配结果",
                "No matching rows.",
            ),
            (
                {"success": True, "data": pd.DataFrame({"col": list(range(600))}), "error": None},
                "data_sql_success_truncated",
                "显示前 500 行",
                "Showing first 500 rows (Total 600).",
            ),
            (
                {"success": False, "data": None, "error": None},
                "data_sql_error",
                "执行错误",
                "Execution Error",
            ),
        ],
    )
    def test_query_status_translates_after_locale_switch(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        sql_result: dict,
        status_key: str,
        zh_contains: str,
        en_contains: str,
    ):
        """执行结果状态（成功/空/截断/无 err 失败）切 locale 后均重新翻译且保留参数。"""
        from core.i18n import I18n

        component, vm = self._mount_with_sql()
        vm._sql_result = sql_result
        result = self._execute(component)

        zh_prefix = I18n.get(status_key).split("{")[0]
        zh_texts = self._texts_starting(result, zh_prefix)
        assert zh_texts, f"{status_key} 应在当前 locale 渲染"
        assert zh_contains in (zh_texts[0].value or ""), f"{status_key} 应保留 format 参数"
        assert "{" not in (zh_texts[0].value or ""), f"{status_key} 不应残留未格式化占位符"

        # 状态更新后用户 SQL 草稿不得丢失
        assert _find_by_type(result, fce.CodeEditor)[0].value == "SELECT * FROM stock_basic LIMIT 10"

        I18n.set_locale("en_US")
        result = render_once(component)
        en_prefix = I18n.get(status_key).split("{")[0]
        en_texts = self._texts_starting(result, en_prefix)
        assert en_texts, f"{status_key} 切 locale 后应重新翻译"
        assert en_contains in (en_texts[0].value or ""), f"{status_key} 切 locale 后应保留 format 参数"

    def test_query_error_status_keeps_raw_message_across_locale(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """失败且 VM 提供 SqlErrorInfo 时，状态渲染其 i18n key/default 参数。"""
        from core.i18n import I18n

        component, vm = self._mount_with_sql()
        vm._sql_result = {"success": False, "data": None, "error": "syntax error near FROM"}
        result = self._execute(component)
        assert self._texts_equal(result, "syntax error near FROM"), "失败状态应渲染 SqlErrorInfo 的 default 参数"

        I18n.set_locale("en_US")
        result = render_once(component)
        assert self._texts_equal(result, "syntax error near FROM"), "切 locale 后错误原文参数不得丢失"

    def test_executing_status_translates_after_locale_switch(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
    ):
        """执行中状态在 CancelledError 传播后保留，并能随 locale 重新翻译 (R2)。"""
        from core.i18n import I18n

        async def _cancelling_sql(sql: str) -> dict:
            raise asyncio.CancelledError()

        component, vm = self._mount_with_sql()
        vm.execute_sql = _cancelling_sql  # type: ignore[method-assign]
        result = render_once(component)
        with pytest.raises(asyncio.CancelledError):
            _run_async_coro(_find_by_type(result, ft.Button)[0].on_click(MagicMock()))

        result = render_once(component)
        zh_prefix = I18n.get("data_status_executing").split("{")[0]
        assert self._texts_starting(result, zh_prefix), "执行中状态应渲染 data_status_executing"

        I18n.set_locale("en_US")
        result = render_once(component)
        en_prefix = I18n.get("data_status_executing").split("{")[0]
        assert self._texts_starting(result, en_prefix), "切 locale 后执行中状态应重新翻译"


# ============================================================================
# 辅助
# ============================================================================


def _has_terminal_icon(container: Any) -> bool:
    """检查 Container 是否包含 TERMINAL icon (用于识别 empty_state)。"""
    for ctrl in _collect_controls(container):
        if isinstance(ctrl, ft.Icon) and getattr(ctrl, "icon", None) == ft.Icons.TERMINAL:
            return True
    return False


# ============================================================================
# UX-07 (P2-02): 数据筛选清除路径 — 清除按钮 + 空态一键清除 CTA
# ============================================================================


class TestTableViewerTabClearFilter:
    """UX-07: 清除筛选按钮显隐 / 点击清除 + 重查询 / 空态 CTA (零参契约)。"""

    def test_clear_filter_declarative_no_use_state(self) -> None:
        """契约守护: 清除按钮为声明式常驻构造 (visible 驱动), 非 use_state 双源 (UX-05 同型)."""
        from pathlib import Path

        from ui.views import data_view as mod

        source = Path(mod.__file__).read_text(encoding="utf-8")
        assert "has_filter_draft" in source, "清除按钮显隐应从草稿状态派生"
        assert "btn_clear_filter" in source and "visible=has_filter_draft" in source, (
            "清除按钮应为声明式 visible 驱动 (无双源 use_state)"
        )

    @staticmethod
    def _mount_with_draft(**draft: Any) -> tuple[Any, Any, Any]:
        """挂载 TableViewerTab (默认草稿非空), 返回 (result, vm, component)。"""
        from ui.views.data_view import TableViewerTab

        state = _FakeDataExplorerState(**draft)
        vm = _FakeDataExplorerViewModel(state=state)
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        result, _ = _mount(component)
        return result, vm, component

    def test_clear_button_hidden_when_no_draft(self) -> None:
        """默认草稿 (全部默认) → 清除按钮不可见。"""
        result, _, _ = self._mount_with_draft()
        btn = _find_icon_button(result, ft.Icons.FILTER_ALT_OFF)
        assert btn is None or btn.visible is False, "无草稿时清除按钮应隐藏"

    @pytest.mark.parametrize(
        "draft",
        [
            {"filter_val_draft": "abc"},
            {"filter_op_draft": ">"},
            {"filter_col_draft": "close"},
        ],
    )
    def test_clear_button_visible_with_any_draft(self, draft: dict) -> None:
        """任一草稿非默认 (val/op/col) → 清除按钮可见。"""
        result, _, _ = self._mount_with_draft(**draft)
        btn = _find_icon_button(result, ft.Icons.FILTER_ALT_OFF)
        assert btn is not None and btn.visible is True, f"草稿 {draft} 应显示清除按钮"

    def test_clear_button_click_clears_and_queries(self) -> None:
        """点击清除按钮 → vm.clear_filter + query_data(page=1) (side_effect 执行型)."""
        result, vm, _ = self._mount_with_draft(filter_val_draft="abc")
        btn = _find_icon_button(result, ft.Icons.FILTER_ALT_OFF)
        assert btn is not None
        btn.on_click(MagicMock())
        calls = [name for name, _ in vm.method_calls]
        assert "clear_filter" in calls, "点击清除应调 vm.clear_filter"
        assert ("query_data", {"page": 1}) in vm.method_calls, "清除后应回到第 1 页重查询"

    def test_clear_button_click_query_error_logs_not_propagates(self, monkeypatch) -> None:
        """清除后重查询抛非取消异常 → 记录 error 日志且不向外传播 (异常分支覆盖)."""
        from ui.views import data_view as mod

        result, vm, _ = self._mount_with_draft(filter_val_draft="abc")

        async def _boom_query_data(**kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("clear filter boom")

        monkeypatch.setattr(vm, "query_data", _boom_query_data)

        btn = _find_icon_button(result, ft.Icons.FILTER_ALT_OFF)
        assert btn is not None and callable(btn.on_click), "应能找到清除按钮"
        with patch.object(mod.logger, "error") as mock_err:
            btn.on_click(MagicMock())  # 异常被内部捕获, 不应向外抛出
        assert mock_err.call_count == 1, "应记录一次 error 日志"
        assert "clear filter error" in mock_err.call_args[0][0]

    def test_clear_button_click_query_cancelled_propagates(self, monkeypatch) -> None:
        """清除后重查询抛 asyncio.CancelledError → R2: 必须重新抛出传播."""
        result, vm, _ = self._mount_with_draft(filter_val_draft="abc")

        async def _cancel_query_data(**kwargs: Any) -> pd.DataFrame:
            raise asyncio.CancelledError

        monkeypatch.setattr(vm, "query_data", _cancel_query_data)

        btn = _find_icon_button(result, ft.Icons.FILTER_ALT_OFF)
        assert btn is not None and callable(btn.on_click), "应能找到清除按钮"
        with pytest.raises(asyncio.CancelledError):
            btn.on_click(MagicMock())

    def test_empty_state_has_clear_cta(self, monkeypatch) -> None:
        """筛选无结果空态 → EmptyState 收到清除筛选 CTA props (on_cta/cta_text/cta_icon).

        遵循既有 Task 8.5 空态断言范式: 子组件在测试渲染中不被展开,
        用 mock 捕获 EmptyState 调用参数验证契约.
        """
        from ui.views import data_view as mod
        from ui.views.data_view import TableViewerTab

        captured_calls: list[dict] = []

        def _fake_empty_state(**kwargs: Any) -> Any:
            captured_calls.append(kwargs)
            return MagicMock(name="EmptyState")

        monkeypatch.setattr(mod, "EmptyState", _fake_empty_state)

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(
                table_columns=("ts_code", "name"),
                total_rows=0,
                filter_col="ts_code",
                filter_val="600000",
                tables_loaded=True,
            )
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        _mount(component)

        assert len(captured_calls) >= 1, "应至少调用 EmptyState 1 次"
        cta_calls = [c for c in captured_calls if c.get("on_cta") is not None]
        assert cta_calls, "筛选无结果空态应传递 on_cta (一键清除 CTA)"
        assert all(c.get("cta_text") for c in cta_calls), "CTA 文案应为 data_filter_clear 翻译"
        assert all(c["cta_icon"] == ft.Icons.CLEAR for c in cta_calls), "CTA 图标应为 CLEAR (清除语义)"

    def test_empty_state_cta_zero_arg_no_typeerror(self, monkeypatch) -> None:
        """空态 CTA on_cta 为零参调用 (EmptyState 契约) — 调用不抛 TypeError 且走清除路径。"""
        from ui.views import data_view as mod
        from ui.views.data_view import TableViewerTab

        captured_calls: list[dict] = []

        def _fake_empty_state(**kwargs: Any) -> Any:
            captured_calls.append(kwargs)
            return MagicMock(name="EmptyState")

        monkeypatch.setattr(mod, "EmptyState", _fake_empty_state)

        vm = _FakeDataExplorerViewModel(
            state=_FakeDataExplorerState(
                table_columns=("ts_code", "name"),
                total_rows=0,
                filter_col="ts_code",
                filter_val="600000",
                tables_loaded=True,
            )
        )
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        _mount(component)

        on_cta = captured_calls[-1]["on_cta"]
        assert on_cta is not None, "空态应提供 on_cta"
        # 零参调用 (EmptyState 内部以 on_cta() 调用) — 不应抛 TypeError
        on_cta()
        calls = [name for name, _ in vm.method_calls]
        assert "clear_filter" in calls, "空态 CTA 应触发清除路径 (零参契约无 TypeError)"
        assert ("query_data", {"page": 1}) in vm.method_calls, "清除后应回到第 1 页重查询"


class TestTableViewerTabRetryLoad:
    """M-UI-16: ErrorState retry 完整重载链 (_do_retry_load) 两类错误场景。

    retry 触发链: on_retry() → _on_retry_load → page.run_task(_do_retry_load)
    (FakePage.run_task side_effect 同步执行协程) → clear_error + _init_tables + _load_initial_table。
    """

    @staticmethod
    def _mount_with_error(monkeypatch: Any, **state_kwargs: Any) -> tuple[list[dict], Any]:
        """挂载带 error_message 的 TableViewerTab, 返回 (captured, vm)。

        遵循既有空态 CTA 断言范式: @ft.component 子组件在测试渲染中不被展开,
        用 mock 捕获 ErrorState 调用参数以提取 on_retry 回调。
        """
        from ui.views import data_view as mod
        from ui.views.data_view import TableViewerTab

        captured: list[dict] = []

        def _fake_error_state(**kwargs: Any) -> Any:
            captured.append(kwargs)
            return MagicMock(name="ErrorState")

        monkeypatch.setattr(mod, "ErrorState", _fake_error_state)

        vm = _FakeDataExplorerViewModel(state=_FakeDataExplorerState(**state_kwargs))
        component = make_component(TableViewerTab, state=vm.state, vm=vm)
        _mount(component)
        return captured, vm

    @staticmethod
    def _trigger_retry(captured: list[dict]) -> None:
        """提取 ErrorState 的 on_retry 回调并触发 (零参契约)。"""
        on_retry = next((c["on_retry"] for c in reversed(captured) if c.get("on_retry") is not None), None)
        assert on_retry is not None, "error 态应渲染 ErrorState 并携带 on_retry 回调"
        on_retry()

    def test_retry_clears_error_and_reloads_tables(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """tables_loaded=False (init_tables 失败) 场景: retry → clear_error + init_tables 重载。

        _load_initial_table 闭包捕获的渲染期快照 tables_loaded=False → effect 守卫 return,
        schema/data 重载依赖 tables_loaded=True 后的 effect 重调度 (View docstring 语义),
        故 load_table_schema 不应被调用。
        """
        captured, vm = self._mount_with_error(
            monkeypatch,
            tables_loaded=False,
            error_message=Message("data_err_load_schema", {}),
        )
        init_before = sum(1 for name, _ in vm.method_calls if name == "init_tables")
        assert init_before >= 1, "mount effect (_init_tables) 应已触发 init_tables"

        self._trigger_retry(captured)

        calls = [name for name, _ in vm.method_calls]
        assert "clear_error" in calls, "retry 应先清除错误 (vm.clear_error)"
        assert sum(1 for name, _ in vm.method_calls if name == "init_tables") == init_before + 1, (
            "retry 应重载表列表 (_do_retry_load → _init_tables)"
        )
        assert "load_table_schema" not in calls, "tables_loaded 渲染期快照为 False 时 _load_initial_table 守卫 return"

    def test_retry_reloads_schema_and_data_when_tables_loaded(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_metadata,
        monkeypatch,
    ):
        """tables_loaded=True (schema/data 加载失败) 场景: retry → clear_error + schema/data 重载。"""
        captured, vm = self._mount_with_error(
            monkeypatch,
            tables_loaded=True,
            error_message=Message("data_err_load_schema", {}),
        )
        schema_before = sum(1 for name, _ in vm.method_calls if name == "load_table_schema")
        query_before = sum(1 for name, _ in vm.method_calls if name == "query_data")
        fresh_before = sum(1 for name, _ in vm.method_calls if name == "load_data_freshness")
        assert schema_before >= 1, "mount effect (_load_initial_table) 应已加载 schema"

        self._trigger_retry(captured)

        calls = [name for name, _ in vm.method_calls]
        assert "clear_error" in calls, "retry 应先清除错误 (vm.clear_error)"
        assert "init_tables" not in calls, "tables_loaded=True 时 _init_tables 守卫 return"
        assert sum(1 for name, _ in vm.method_calls if name == "load_table_schema") == schema_before + 1, (
            "retry 应重载当前表 schema"
        )
        assert sum(1 for name, _ in vm.method_calls if name == "query_data") == query_before + 1, "retry 应重查询数据"
        assert sum(1 for name, _ in vm.method_calls if name == "load_data_freshness") == fresh_before + 1, (
            "retry 应刷新数据新鲜度 (Phase 6.4)"
        )
