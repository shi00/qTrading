"""DataTable2Table 适配层契约测试。

覆盖:
- 公开参数签名与 PaginatedTable 一致 (14 个参数, 默认值不变)
- 纯函数: next_sort_state / _clamp_width / _column_alignments / _total_width
- 最小渲染结构: ft.DataTable 关键属性 (expand / 列宽 / sticky header / 行高 / hover 状态色)
- 动作列与行 anchor (首列 DataCell 内容) 的迁移契约

有状态 @ft.component 通过 ``tests.unit.ui.component_renderer`` 驱动渲染,
不在组件外直接调用。
"""

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock

import flet as ft
import pytest

from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects
from ui.components.datatable2_table import DataTable2Table as MemoizedDataTable2Table
from ui.components.datatable2_table import (
    DETAIL_COL_ID,
    DETAIL_COL_WIDTH,
    HEADER_HEIGHT,
    MAX_COL_WIDTH,
    MIN_COL_WIDTH,
    MIN_TABLE_WIDTH,
    ROW_HEIGHT,
    _DataTable2Table as DataTable2Table,
    _assert_table_positive_size,
    _clamp_width,
    _column_alignments,
    _next_rows_token,
    _total_width,
    next_sort_state,
)
from ui.i18n import I18n
from ui.testing.e2e_ids import AnchorKind
from ui.theme import AppColors, AppStyles

pytestmark = pytest.mark.unit


def _make_columns() -> list[dict]:
    """构造覆盖各分支的列定义 (代码/文本/趋势/数值)。"""
    return [
        {"id": "ts_code", "label": "Code", "width": 120},
        {"id": "name", "label": "Name", "width": 200},
        {"id": "pct_chg", "label": "Change", "width": 100},
        {"id": "price", "label": "Price", "width": 100},
    ]


def _make_row() -> dict:
    return {"ts_code": "600000.SH", "name": "Test Stock", "pct_chg": "1.5%", "price": "10.50"}


def _render_raw(**kwargs) -> ft.Control:
    """驱动挂载 effects + 渲染一次, 返回原始控件 (空列时降级为 Container)。"""
    component = make_component(DataTable2Table, **kwargs)
    run_mount_effects(component)
    return render_once(component)


def _render(**kwargs) -> ft.DataTable:
    """驱动挂载 effects + 渲染一次, 返回 ft.DataTable 控件。"""
    result = _render_raw(**kwargs)
    assert isinstance(result, ft.DataTable)
    return result


def _header_text(result: ft.DataTable, index: int) -> ft.Text:
    """取第 index 列表头的排序语义 Text。

    结构: ``ft.DataColumn.label`` Container → Row[排序区 Container(expand), 拖拽把手]
    → 排序区 content (on_sort 非空时为 GestureDetector) → Container → Text
    (排序时外层再包 Row[Text, Icon])。
    """
    label = result.columns[index].label
    assert isinstance(label, ft.Container)
    row = label.content
    assert isinstance(row, ft.Row)
    sort_area = row.controls[0]
    assert isinstance(sort_area, ft.Container)
    content = sort_area.content
    if isinstance(content, ft.GestureDetector):
        content = content.content
    assert isinstance(content, ft.Container)
    text = content.content
    if isinstance(text, ft.Row):
        text = text.controls[0]
    assert isinstance(text, ft.Text)
    return text


def _header_handle(result: ft.DataTable, index: int) -> ft.GestureDetector:
    """取第 index 列表头的 6px 列宽拖拽把手。"""
    label = result.columns[index].label
    assert isinstance(label, ft.Container)
    row = label.content
    assert isinstance(row, ft.Row)
    handle = row.controls[1]
    assert isinstance(handle, ft.GestureDetector)
    return handle


def _trigger_callback(cb, event) -> None:
    """触发 Flet 可选回调 (stub 声明为 0 参, 运行时传事件)。"""
    assert cb is not None
    cb(event)


# --- 1. 参数签名契约 ---


class TestSignatureContract:
    def test_contract_params_frozen(self):
        """适配层参数集合固定为旧 PaginatedTable 的 14 个 + fixed_left_columns (15 个)。"""
        expected = {
            "rows",
            "columns",
            "sort_col",
            "sort_asc",
            "on_sort",
            "on_row_click",
            "col_anchor",
            "row_anchor",
            "on_row_detail",
            "detail_anchor",
            "on_row_research",
            "col_widths_key",
            "on_load_col_widths",
            "on_persist_col_widths",
            "fixed_left_columns",
        }
        assert set(inspect.signature(DataTable2Table).parameters) == expected

    def test_defaults_preserved(self):
        params = inspect.signature(DataTable2Table).parameters
        for name in (
            "rows",
            "columns",
            "sort_col",
            "on_sort",
            "on_row_click",
            "col_anchor",
            "row_anchor",
            "on_row_detail",
            "detail_anchor",
            "on_row_research",
            "col_widths_key",
            "on_load_col_widths",
            "on_persist_col_widths",
        ):
            assert params[name].default is None
        assert params["sort_asc"].default is True
        assert params["fixed_left_columns"].default == 0

    def test_exported_symbol_is_memoized(self):
        """外层导出必须是 ft.memo 包装: 调用生成 memoized=True 的组件节点。"""
        from flet.components.component import Component, Renderer

        component = make_component(DataTable2Table, rows=[_make_row()], columns=_make_columns())
        renderer = Renderer(component)
        with renderer.with_context(), renderer._Frame(renderer, component):
            node = MemoizedDataTable2Table(rows=[_make_row()], columns=_make_columns())
        assert isinstance(node, Component)
        assert node.memoized is True


# --- 2. 纯函数 ---


class TestClampWidth:
    def test_clamps_to_min(self):
        assert _clamp_width(10, MIN_COL_WIDTH, MAX_COL_WIDTH) == MIN_COL_WIDTH

    def test_keeps_in_range(self):
        assert _clamp_width(200, MIN_COL_WIDTH, MAX_COL_WIDTH) == 200

    def test_clamps_to_max(self):
        assert _clamp_width(2000, MIN_COL_WIDTH, MAX_COL_WIDTH) == MAX_COL_WIDTH


class TestNextSortState:
    def test_new_column_defaults_ascending(self):
        assert next_sort_state("A", False, "B") == ("B", True)

    def test_same_column_toggles_descending(self):
        assert next_sort_state("A", True, "A") == ("A", False)

    def test_same_column_toggles_ascending(self):
        assert next_sort_state("A", False, "A") == ("A", True)


class TestColumnAlignments:
    def test_numeric_column_right_aligned(self):
        cols = [{"id": "price"}]
        rows = [{"price": "10.5"}, {"price": "20.1"}]
        assert _column_alignments(cols, rows)["price"] == ft.Alignment.CENTER_RIGHT

    def test_text_column_left_aligned(self):
        cols = [{"id": "name"}]
        rows = [{"name": "A"}, {"name": "B"}]
        assert _column_alignments(cols, rows)["name"] == ft.Alignment.CENTER_LEFT

    def test_missing_dash_follows_numeric_column(self):
        cols = [{"id": "price"}]
        rows = [{"price": "10.5"}, {"price": "-"}, {"price": "20.1"}]
        assert _column_alignments(cols, rows)["price"] == ft.Alignment.CENTER_RIGHT

    def test_action_column_centered(self):
        cols = [{"id": DETAIL_COL_ID, "action": "detail"}]
        assert _column_alignments(cols, [{"name": "A"}])[DETAIL_COL_ID] == ft.Alignment.CENTER

    def test_explicit_numeric_column_with_unit_suffix_right_aligned(self):
        """D3-13: 带「亿/万手/B」单位后缀无法 float() 解析，显式 numeric 仍右对齐。"""
        cols = [{"id": "total_mv", "numeric": True}]
        rows = [{"total_mv": "3.5亿"}, {"total_mv": "2.1亿"}]
        assert _column_alignments(cols, rows)["total_mv"] == ft.Alignment.CENTER_RIGHT

    def test_explicit_numeric_overrides_text_inference(self):
        """D3-13: 显式 numeric 优先于逐行推断（同列含非解析值也不退化为左对齐）。"""
        cols = [{"id": "vol", "numeric": True}]
        rows = [{"vol": "2.1万手"}, {"vol": "-"}]
        assert _column_alignments(cols, rows)["vol"] == ft.Alignment.CENTER_RIGHT


class TestTotalWidth:
    def test_sum_of_column_widths(self):
        cols = [{"id": "a", "width": 500}, {"id": "b", "width": 400}]
        assert _total_width(cols) == 900

    def test_clamped_to_min_table_width(self):
        cols = [{"id": "a", "width": 100}]
        assert _total_width(cols) == MIN_TABLE_WIDTH

    def test_empty_columns_returns_min(self):
        assert _total_width([]) == MIN_TABLE_WIDTH


# --- 3. 最小渲染结构 ---


class TestRenderStructure:
    def test_returns_expand_datatable2(self, mock_i18n_state, mock_app_colors_state):
        """有界高度硬约束: ft.DataTable 必须 expand=True, 否则滚动模式下不构建行。"""
        result = _render(rows=[_make_row()], columns=_make_columns())
        assert result.expand is True

    def test_table_level_properties(self, mock_i18n_state, mock_app_colors_state):
        result = _render(rows=[_make_row()], columns=_make_columns())
        assert result.fixed_top_rows == 1
        # 列宽全部由 DataColumn(width=) 固定 → 内容宽度恒等于列宽和, min_content_width 无效,
        # 不得再传 (只对 DataColumn.size 分宽的列起作用)
        assert result.min_content_width is None
        assert result.data_row_min_height == ROW_HEIGHT
        assert result.data_row_max_height == ROW_HEIGHT
        assert result.heading_row_height == HEADER_HEIGHT
        # 核心 ft.DataTable 用 scroll 开关承载横向滚动 (取代 visible_horizontal_scroll_bar)
        assert result.scroll == ft.ScrollMode.AUTO
        assert result.heading_row_color == AppColors.TABLE_HEADER_BG
        assert result.data_row_color == {ft.ControlState.HOVERED: AppColors.TABLE_ROW_HOVER}

    def test_empty_columns_degrades_to_container(self, mock_i18n_state, mock_app_colors_state):
        """无列定义时不得渲染 ft.DataTable (空列表格会让视图挂载失败, E2E 实证)。"""
        result = _render_raw(rows=[], columns=[])
        assert isinstance(result, ft.Container)
        assert result.expand is True

    def test_columns_and_rows_rendered(self, mock_i18n_state, mock_app_colors_state):
        result = _render(rows=[_make_row()], columns=_make_columns())
        assert len(result.columns) == 4
        assert len(result.rows) == 1
        assert [c.width for c in result.columns] == [120, 200, 100, 100]
        assert len(result.rows[0].cells) == 4
        assert result.rows[0].color == {
            ft.ControlState.DEFAULT: AppStyles.data_table_row(0),
            ft.ControlState.HOVERED: AppStyles.data_table_row(0, is_hovered=True),
        }

    def test_header_label_structure_with_drag_handle(self, mock_i18n_state, mock_app_colors_state):
        """表头 label = Container(height=HEADER_HEIGHT) > Row[排序区(expand), 6px 把手]。"""
        result = _render(rows=[_make_row()], columns=_make_columns())
        label = result.columns[0].label
        assert isinstance(label, ft.Container)
        assert label.height == HEADER_HEIGHT
        row = label.content
        assert isinstance(row, ft.Row)
        assert len(row.controls) == 2
        sort_area, handle = row.controls
        assert isinstance(sort_area, ft.Container)
        assert sort_area.expand is True
        assert isinstance(handle, ft.GestureDetector)
        assert handle.exclude_from_semantics is True
        assert handle.mouse_cursor == ft.MouseCursor.RESIZE_LEFT_RIGHT
        assert handle.drag_interval == 16

    def test_numeric_cell_alignment_and_trend_color(self, mock_i18n_state, mock_app_colors_state):
        result = _render(rows=[_make_row()], columns=_make_columns())
        cells = result.rows[0].cells
        price_cell = cells[3].content
        assert isinstance(price_cell, ft.Container)
        assert price_cell.alignment == ft.Alignment.CENTER_RIGHT
        trend_cell = cells[2].content
        assert isinstance(trend_cell, ft.Container)
        assert trend_cell.content.value == "+1.5%"
        assert trend_cell.content.color == AppColors.UP_RED

    def test_cell_tooltip_excluded_from_semantics(self, mock_i18n_state, mock_app_colors_state):
        """超宽 tooltip 展示完整值且不进入语义树 (E2E 行 anchor 契约)。"""
        result = _render(rows=[_make_row()], columns=_make_columns())
        tooltip = result.rows[0].cells[1].content.tooltip
        assert isinstance(tooltip, ft.Tooltip)
        assert tooltip.message == "Test Stock"
        assert tooltip.exclude_from_semantics is True

    def test_explicit_numeric_unit_cell_style(self, mock_i18n_state, mock_app_colors_state):
        """D3-13: 单位后缀值在 numeric 列下仍右对齐 + 等宽 + 数值色。"""
        columns = [
            {"id": "name", "label": "Name", "width": 200},
            {"id": "total_mv", "label": "MV", "width": 100, "numeric": True},
            {"id": "vol", "label": "Vol", "width": 100},
        ]
        result = _render(
            rows=[{"name": "A", "total_mv": "3.5亿", "vol": "2.1万手"}],
            columns=columns,
        )
        mv_cell = result.rows[0].cells[1].content
        assert isinstance(mv_cell, ft.Container)
        assert mv_cell.alignment == ft.Alignment.CENTER_RIGHT
        assert isinstance(mv_cell.content, ft.Text)
        assert mv_cell.content.font_family == "Roboto Mono, monospace"
        assert mv_cell.content.color == AppColors.TABLE_CELL_NUMERIC
        # 未标注 numeric 的同类单位值维持原有文本列推断（左对齐）
        vol_cell = result.rows[0].cells[2].content
        assert isinstance(vol_cell, ft.Container)
        assert vol_cell.alignment == ft.Alignment.CENTER_LEFT

    def test_explicit_numeric_header_alignment(self, mock_i18n_state, mock_app_colors_state):
        """D3-13: 数值列表头右对齐，文本列维持左对齐。"""
        columns = [
            {"id": "name", "label": "Name", "width": 200},
            {"id": "total_mv", "label": "MV", "width": 100, "numeric": True},
        ]
        result = _render(rows=[{"name": "A", "total_mv": "3.5亿"}], columns=columns)
        # 表头结构: 外层 Container(height) → Row[排序区 Container, 拖拽把手]
        #          → 排序区 content Container(alignment, padding) → 文本
        mv_label = result.columns[1].label
        assert isinstance(mv_label, ft.Container)
        mv_row = mv_label.content
        assert isinstance(mv_row, ft.Row)
        mv_inner = mv_row.controls[0].content
        assert isinstance(mv_inner, ft.Container)
        assert mv_inner.alignment == ft.Alignment.CENTER_RIGHT
        name_label = result.columns[0].label
        assert isinstance(name_label, ft.Container)
        name_row = name_label.content
        assert isinstance(name_row, ft.Row)
        name_inner = name_row.controls[0].content
        assert isinstance(name_inner, ft.Container)
        assert name_inner.alignment == ft.Alignment.CENTER_LEFT


# --- 3b. P2-02: memo / 冻结列 / 按需构建 ---


class TestMemoAndFixedColumns:
    def test_fixed_left_columns_passthrough_and_colors(self, mock_i18n_state, mock_app_colors_state):
        result = _render(rows=[_make_row()], columns=_make_columns(), fixed_left_columns=2)
        assert result.fixed_left_columns == 2
        # 冻结列/角底色必须走主题 token (Layer-1 SURFACE + 表头业务色)
        assert result.fixed_columns_color == AppColors.SURFACE
        assert result.fixed_corner_color == AppColors.TABLE_HEADER_BG

    def test_fixed_left_columns_defaults_to_zero(self, mock_i18n_state, mock_app_colors_state):
        result = _render(rows=[_make_row()], columns=_make_columns())
        assert result.fixed_left_columns == 0

    @pytest.mark.parametrize(("e2e", "expected"), [(False, True), (True, False)])
    def test_build_rows_on_demand_follows_e2e_mode(
        self, monkeypatch, mock_i18n_state, mock_app_colors_state, e2e: bool, expected: bool
    ):
        """非 E2E 按视口构建; E2E 显式全量构建以保证语义树确定性。"""
        monkeypatch.setattr("ui.components.datatable2_table.is_e2e_mode", lambda: e2e)
        result = _render(rows=[_make_row()], columns=_make_columns())
        assert result.build_rows_on_demand is expected

    def test_width_drag_rebuilds_columns_but_reuses_data_rows(self, mock_i18n_state, mock_app_colors_state):
        """拖拽列宽只改 col_widths: data_columns 重建, data_rows 复用同一对象。"""
        component = make_component(DataTable2Table, rows=[_make_row()], columns=_make_columns())
        run_mount_effects(component)
        first = render_once(component)
        assert isinstance(first, ft.DataTable)
        rows_before = first.rows

        handle = _header_handle(first, 0)  # ts_code 默认 120
        _trigger_callback(handle.on_horizontal_drag_start, MagicMock())
        e = MagicMock()
        e.primary_delta = 40
        _trigger_callback(handle.on_horizontal_drag_update, e)
        _trigger_callback(handle.on_horizontal_drag_end, MagicMock())

        second = render_once(component)
        assert isinstance(second, ft.DataTable)
        assert second.rows is rows_before
        assert second.columns[0].width == 160

    def test_theme_change_rebuilds_data_rows(self, mock_i18n_state, mock_app_colors_state):
        """theme_name 是 data_rows 的 memo 依赖: 切主题必须重建行 (行底色随主题)。"""
        component = make_component(DataTable2Table, rows=[_make_row()], columns=_make_columns())
        run_mount_effects(component)
        first = render_once(component)
        assert isinstance(first, ft.DataTable)
        rows_before = first.rows

        mock_app_colors_state.theme_name = "light"
        second = render_once(component)
        assert isinstance(second, ft.DataTable)
        assert second.rows is not rows_before


# --- 4. 动作列 ---


class TestActionColumn:
    def test_appends_action_column_with_callback(self, mock_i18n_state, mock_app_colors_state):
        result = _render(rows=[_make_row()], columns=_make_columns(), on_row_detail=MagicMock())
        assert len(result.columns) == 5
        assert result.columns[-1].width == DETAIL_COL_WIDTH
        assert len(result.rows[0].cells) == 5
        assert isinstance(result.rows[0].cells[-1].content.content, ft.TextButton)

    def test_action_column_has_no_drag_handle(self, mock_i18n_state, mock_app_colors_state):
        result = _render(rows=[_make_row()], columns=_make_columns(), on_row_detail=MagicMock())
        label = result.columns[-1].label
        assert isinstance(label, ft.Container)
        assert len(label.content.controls) == 1

    def test_research_widens_action_column(self, mock_i18n_state, mock_app_colors_state):
        """on_row_research 非空时动作列宽度加倍 (两个键盘可达入口)。"""
        result = _render(
            rows=[_make_row()],
            columns=_make_columns(),
            on_row_detail=MagicMock(),
            on_row_research=MagicMock(),
        )
        assert result.columns[-1].width == DETAIL_COL_WIDTH * 2


# --- 5. 行 anchor 落在首列 DataCell 内容 ---


class TestRowAnchor:
    def test_row_anchor_wraps_first_cell_content(self, mock_i18n_state, mock_app_colors_state, monkeypatch):
        """ft.DataRow 无整行 Control 包裹, 行 anchor 包裹首列 DataCell 内容。"""
        eid = ("e2e.screener.result_row.600000.SH", AnchorKind.COMPLEX)

        def _fake_anchored(_eid, control):
            return ft.Semantics(container=True, label=_eid[0], content=control)

        monkeypatch.setattr("ui.components.datatable2_table.anchored", _fake_anchored)
        result = _render(
            rows=[_make_row()],
            columns=_make_columns(),
            row_anchor=lambda row: eid,
            on_row_click=MagicMock(),
        )
        first_cell = result.rows[0].cells[0].content
        assert isinstance(first_cell, ft.Semantics)
        assert first_cell.label == eid[0]
        assert not isinstance(result.rows[0].cells[1].content, ft.Semantics)

    def test_no_row_anchor_without_row_click(self, mock_i18n_state, mock_app_colors_state):
        """与旧 _build_row 一致: 无 on_row_click 时不挂行 anchor (不产生死锚点)。"""
        result = _render(rows=[_make_row()], columns=_make_columns(), row_anchor=lambda row: ("x", AnchorKind.COMPLEX))
        assert not isinstance(result.rows[0].cells[0].content, ft.Semantics)

    def test_row_tap_invokes_callback_with_row_data(self, mock_i18n_state, mock_app_colors_state):
        on_row_click = MagicMock()
        data = _make_row()
        result = _render(rows=[data], columns=_make_columns(), on_row_click=on_row_click)
        assert callable(result.rows[0].on_tap)
        result.rows[0].on_tap(MagicMock())  # type: ignore[reportCallIssue, reason: Flet stub declares on_tap as 0-arg, but runtime passes event]
        on_row_click.assert_called_once_with(data)


# --- 6. 排序表头读屏语义 (UIA-007) ---


class TestHeaderSortSemantics:
    """UIA-007 守护: 排序语义必须用真实 i18n 文案校验 (翻译变化自动跟随)。"""

    def test_ascending_column_semantics_label_uses_i18n(self, mock_i18n_state, mock_app_colors_state):
        result = _render(
            rows=[_make_row()],
            columns=_make_columns(),
            sort_col="pct_chg",
            sort_asc=True,
            on_sort=MagicMock(),
        )
        label = _header_text(result, 2).semantics_label
        assert isinstance(label, str) and I18n.get("table_sort_asc") in label

    def test_descending_column_semantics_label_uses_i18n(self, mock_i18n_state, mock_app_colors_state):
        result = _render(
            rows=[_make_row()],
            columns=_make_columns(),
            sort_col="pct_chg",
            sort_asc=False,
            on_sort=MagicMock(),
        )
        label = _header_text(result, 2).semantics_label
        assert label is not None
        assert I18n.get("table_sort_desc") in label
        assert I18n.get("table_sort_asc") not in label

    def test_unsorted_sortable_column_semantics_label_uses_action(self, mock_i18n_state, mock_app_colors_state):
        result = _render(
            rows=[_make_row()],
            columns=_make_columns(),
            sort_col="pct_chg",
            sort_asc=True,
            on_sort=MagicMock(),
        )
        label = _header_text(result, 0).semantics_label
        assert label is not None
        assert I18n.get("table_sort_action") in label
        assert I18n.get("table_sort_asc") not in label
        assert I18n.get("table_sort_desc") not in label

    def test_no_sort_column_has_no_semantics_label(self, mock_i18n_state, mock_app_colors_state):
        """on_sort=None (只读表格) → 表头不挂排序语义。"""
        result = _render(rows=[_make_row()], columns=_make_columns())
        assert _header_text(result, 0).semantics_label is None


# --- 7. 列宽拖拽镜像 / clamp / 持久化契约 ---


class TestColumnWidthDrag:
    """拖拽镜像合并 (state+cache/setdefault)、增量累加 clamp、drag end 持久化。"""

    def test_drag_start_merges_state_and_keeps_other_columns(self, mock_i18n_state, mock_app_colors_state):
        """drag start 以 {**state, **cache} 重建并 setdefault: 拖单列不清空其他列持久宽度。"""
        on_persist = MagicMock()
        component = make_component(
            DataTable2Table,
            rows=[_make_row()],
            columns=_make_columns(),
            col_widths_key="vt_key",
            on_load_col_widths=lambda: {"ts_code": 250, "name": 180},
            on_persist_col_widths=on_persist,
        )
        run_mount_effects(component)
        result = render_once(component)
        assert isinstance(result, ft.DataTable)
        assert result.columns[0].width == 250

        handle = _header_handle(result, 1)  # name 列 (180)
        _trigger_callback(handle.on_horizontal_drag_start, MagicMock())
        e = MagicMock()
        e.primary_delta = 40
        _trigger_callback(handle.on_horizontal_drag_update, e)
        _trigger_callback(handle.on_horizontal_drag_end, MagicMock())

        on_persist.assert_called_once_with({"ts_code": 250, "name": 220})

        result2 = render_once(component)
        assert isinstance(result2, ft.DataTable)
        assert result2.columns[0].width == 250  # 未拖拽列宽度保留
        assert result2.columns[1].width == 220  # 拖拽列提交新宽度

    def test_drag_update_accumulates_deltas(self, mock_i18n_state, mock_app_colors_state):
        """多次 drag update 在同一镜像上累加 (120 + 50 + 30 = 200)。"""
        component = make_component(DataTable2Table, rows=[_make_row()], columns=_make_columns())
        run_mount_effects(component)
        result = render_once(component)
        assert isinstance(result, ft.DataTable)

        handle = _header_handle(result, 0)  # ts_code 默认 120
        _trigger_callback(handle.on_horizontal_drag_start, MagicMock())
        e1 = MagicMock()
        e1.primary_delta = 50
        _trigger_callback(handle.on_horizontal_drag_update, e1)
        e2 = MagicMock()
        e2.primary_delta = 30
        _trigger_callback(handle.on_horizontal_drag_update, e2)
        _trigger_callback(handle.on_horizontal_drag_end, MagicMock())

        result2 = render_once(component)
        assert isinstance(result2, ft.DataTable)
        assert result2.columns[0].width == 200

    def test_drag_update_clamps_to_max(self, mock_i18n_state, mock_app_colors_state):
        """累加后超出 MAX_COL_WIDTH → clamp 到 600。"""
        component = make_component(DataTable2Table, rows=[_make_row()], columns=_make_columns())
        run_mount_effects(component)
        result = render_once(component)
        assert isinstance(result, ft.DataTable)

        handle = _header_handle(result, 0)
        _trigger_callback(handle.on_horizontal_drag_start, MagicMock())
        e = MagicMock()
        e.primary_delta = 1000
        _trigger_callback(handle.on_horizontal_drag_update, e)
        _trigger_callback(handle.on_horizontal_drag_end, MagicMock())

        result2 = render_once(component)
        assert isinstance(result2, ft.DataTable)
        assert result2.columns[0].width == MAX_COL_WIDTH

    def test_drag_end_persists_final_widths(self, mock_i18n_state, mock_app_colors_state):
        """drag end 经 on_persist_col_widths 上抛最终列宽 (MagicMock 断言调用参数)。"""
        on_persist = MagicMock()
        component = make_component(
            DataTable2Table,
            rows=[_make_row()],
            columns=_make_columns(),
            on_persist_col_widths=on_persist,
        )
        run_mount_effects(component)
        result = render_once(component)
        assert isinstance(result, ft.DataTable)

        handle = _header_handle(result, 0)
        _trigger_callback(handle.on_horizontal_drag_start, MagicMock())
        e = MagicMock()
        e.primary_delta = 50
        _trigger_callback(handle.on_horizontal_drag_update, e)
        _trigger_callback(handle.on_horizontal_drag_end, MagicMock())

        on_persist.assert_called_once_with({"ts_code": 170})


# --- 8. 动作列与行 anchor 子树隔离 ---


class TestActionColumnIsolation:
    def test_action_cell_is_separate_from_row_anchor_subtree(self, mock_i18n_state, mock_app_colors_state, monkeypatch):
        """动作列 DataCell 不在行 anchor 子树内: 详情/发起研究按钮与行 anchor 互为兄弟。"""
        eid = ("e2e.screener.result_row.600000.SH", AnchorKind.COMPLEX)

        def _fake_anchored(_eid, control):
            return ft.Semantics(container=True, label=_eid[0], content=control)

        monkeypatch.setattr("ui.components.datatable2_table.anchored", _fake_anchored)
        result = _render(
            rows=[_make_row()],
            columns=_make_columns(),
            row_anchor=lambda row: eid,
            on_row_click=MagicMock(),
            on_row_detail=MagicMock(),
            on_row_research=MagicMock(),
        )
        cells = result.rows[0].cells
        assert isinstance(cells[0].content, ft.Semantics)

        action_cell = cells[-1]
        assert not isinstance(action_cell.content, ft.Semantics)
        buttons = action_cell.content.content
        assert isinstance(buttons, ft.Row)
        assert len(buttons.controls) == 2
        assert all(isinstance(button, ft.TextButton) for button in buttons.controls)


# --- 8. 表格级布局 / 单元格渲染 / 加载回退 (R19 覆盖补强) ---


class TestTableLevelLayout:
    """与主题默认值的隔离: 列间距/外边距/字体不被主题改变旧表宽度语义。"""

    def test_spacing_and_text_style_neutralized(self, mock_i18n_state, mock_app_colors_state):
        result = _render(rows=[_make_row()], columns=_make_columns())
        assert result.column_spacing == 0
        assert result.horizontal_margin == 0
        assert isinstance(result.data_text_style, ft.TextStyle)
        assert result.fixed_top_rows == 1
        # 行集合变化即重建 (旧表 list_view_key 语义)
        assert str(result.key).startswith("dt2_")


class TestRowsTokenMonotonic:
    """表格 key 令牌: 单调修订号, 不依赖 ``id()`` 对象地址 (翻页后滚动归零)。"""

    def test_same_rows_object_keeps_token(self):
        state = SimpleNamespace(current=(None, 0))
        rows = [_make_row()]
        assert _next_rows_token(state, rows) == 1
        assert _next_rows_token(state, rows) == 1, "同一行集合对象重渲染不得换令牌(否则滚动被无谓重置)"

    def test_new_rows_object_advances_token(self):
        state = SimpleNamespace(current=(None, 0))
        assert _next_rows_token(state, [_make_row()]) == 1
        assert _next_rows_token(state, [_make_row()]) == 2, "行集合换对象(翻页/排序)必须换令牌"

    def test_token_never_repeats_across_many_pages(self):
        state = SimpleNamespace(current=(None, 0))
        tokens = [_next_rows_token(state, [_make_row()]) for _ in range(200)]
        assert tokens == list(range(1, 201))
        assert len(set(tokens)) == 200, "200 次换页必须得到 200 个互异令牌"

    def test_token_advances_even_if_object_address_reused(self):
        """地址复用场景: 旧 list 释放后新 list 可能落在同一地址, 令牌仍须推进。"""

        state = SimpleNamespace(current=(None, 0))
        first = [_make_row()]
        assert _next_rows_token(state, first) == 1
        del first
        second = [_make_row()]
        assert _next_rows_token(state, second) == 2


class TestCellRendering:
    def _cell_text(self, cell: ft.DataCell) -> ft.Text:
        content = cell.content
        assert isinstance(content, ft.Container)
        text = content.content
        assert isinstance(text, ft.Text)
        return text

    def test_code_column_splits_market_suffix(self, mock_i18n_state, mock_app_colors_state):
        row = {"ts_code": "600000.SH", "name": "N", "pct_chg": "0", "price": "1"}
        result = _render(rows=[row], columns=_make_columns())
        text = self._cell_text(result.rows[0].cells[0])
        assert [span.text for span in text.spans or []] == ["600000", ".SH"]

    def test_negative_trend_prefix_and_down_color(self, mock_i18n_state, mock_app_colors_state):
        row = {"ts_code": "600000.SH", "name": "N", "pct_chg": "-1.50", "price": "1"}
        result = _render(rows=[row], columns=_make_columns())
        text = self._cell_text(result.rows[0].cells[2])
        assert text.value == "-1.50"
        assert text.color == AppColors.DOWN_GREEN
        assert text.weight == ft.FontWeight.BOLD

    def test_positive_trend_gets_plus_prefix(self, mock_i18n_state, mock_app_colors_state):
        row = {"ts_code": "600000.SH", "name": "N", "pct_chg": "1.50", "price": "1"}
        result = _render(rows=[row], columns=_make_columns())
        text = self._cell_text(result.rows[0].cells[2])
        assert text.value == "+1.50"
        assert text.color == AppColors.UP_RED

    def test_missing_value_stays_dash_not_zero(self, mock_i18n_state, mock_app_colors_state):
        """R21: 缺失趋势值保留 "-", 不得填充成 0 分/0%。"""
        row = {"ts_code": "600000.SH", "name": "N", "pct_chg": "-", "price": "1"}
        result = _render(rows=[row], columns=_make_columns())
        text = self._cell_text(result.rows[0].cells[2])
        assert text.value == "-"


class TestActionColumnCallbacks:
    def test_detail_button_click_invokes_row_callback(self, mock_i18n_state, mock_app_colors_state):
        on_row_detail = MagicMock()
        result = _render(rows=[_make_row()], columns=_make_columns(), on_row_detail=on_row_detail)
        container = result.rows[0].cells[-1].content
        assert isinstance(container, ft.Container)
        button = container.content
        assert isinstance(button, ft.TextButton)
        assert button.on_click is not None
        button.on_click(None)  # type: ignore[reportCallIssue]  # Flet on_click Union 含 0 参分支, None 为 ControlEvent 占位
        on_row_detail.assert_called_once_with(_make_row())


class TestLoadWidthFallback:
    def test_invalid_persisted_widths_ignored(self, mock_i18n_state, mock_app_colors_state):
        result = _render(
            rows=[_make_row()],
            columns=_make_columns(),
            col_widths_key="k",
            on_load_col_widths=lambda: {"ts_code": "not-a-number"},
        )
        assert result.columns[0].width == 120

    def test_loader_exception_falls_back_to_defaults(self, mock_i18n_state, mock_app_colors_state):
        def _boom() -> dict[str, int] | None:
            raise RuntimeError("column store unavailable")

        result = _render(rows=[_make_row()], columns=_make_columns(), col_widths_key="k", on_load_col_widths=_boom)
        assert result.columns[0].width == 120


class TestSizeInvariants:
    def test_too_narrow_raises(self):
        with pytest.raises(ValueError, match="MIN_TABLE_WIDTH"):
            _assert_table_positive_size(MIN_TABLE_WIDTH - 1, HEADER_HEIGHT, ROW_HEIGHT)

    def test_non_positive_height_raises(self):
        with pytest.raises(ValueError, match="结构高度非法"):
            _assert_table_positive_size(MIN_TABLE_WIDTH, 0, ROW_HEIGHT)
