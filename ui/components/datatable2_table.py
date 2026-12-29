"""datatable2_table — ``flet-datatable2`` 虚拟化表格适配层.

用途: 保持已删除的 ``virtual_table.py::PaginatedTable`` 的**公开参数契约**不变,
内部渲染改为核心 ``ft.DataTable(scroll=ft.ScrollMode.AUTO)`` (原生行/列虚拟化 +
sticky header + 水平滚动). 调用点以 ``DataTable2Table as PaginatedTable`` 别名迁移,
调用参数不变. 文件名与导出名保持 ``datatable2_table`` / ``DataTable2Table`` 仅为
兼容既有调用点与覆盖率基线键 (Flet 1.2 起 ``flet-datatable2`` 已弃用并移除依赖).

行为等价迁移 (自 ``virtual_table.py``):
- 单元格渲染语义: trend 涨跌色与 +/- 前缀、代码列 TextSpan 拆分、数值列等宽字体、
  超宽 ELLIPSIS + tooltip (``exclude_from_semantics=True``)、按列对齐、奇偶行底色
- 表头渲染语义: 排序指示图标 + ``Text.semantics_label`` 三态文案、列宽 6px 拖拽把手
- 列宽拖拽契约 (R13): ``on_horizontal_drag_*`` + ``primary_delta`` + ``_ColWidthsCache``
  镜像累加 + Python 级节流
- 列宽持久化: ``col_widths_key`` + ``on_load_col_widths`` / ``on_persist_col_widths``

核心 ``ft.DataTable`` 滚动模式硬约束 (1.2 起滚动引擎并入核心控件):
1. 开启 ``scroll`` 后表格必须处于有界高度容器 (本层用 ``expand=True``), 否则行不构建;
2. 列宽拖拽用 ``use_ref`` 镜像累加, ``set_state`` 只做展示同步;
3. 拖拽回调中禁止调用 ``page.update()`` (会取消手势, 后续 update/end 丢失);
4. 列宽渲染有滞后, 不得依赖拖拽 update 后立刻读到新宽度.

行 anchor 差异: ``ft.DataRow`` 无整行 Control 包裹, 行 anchor 落在**首列 DataCell 内容**上
(bbox = 首列文本节点, 点击仍命中行 ``on_tap``, PoC G1 实测).
"""

# NOTE(lazy): 表格无键盘栅格遍历(方向键在行列间移动). ceiling: Flet 无表格 focus/grid
# 原语, DataTable 无 on_key, KeyboardListener 无 focus 遍历, 键盘用户只能逐控件 Tab.
# upgrade: Flet 提供表格 focus/grid 能力, 或 KeyboardListener 组合方案经 E2E 验证可行
# (与 docs/flet/accessibility-baseline.md §4 例外登记一致).

import logging
import time
from collections.abc import Callable
from typing import Any

import flet as ft

from ui.components.flet_type_helpers import safe_controls
from ui.i18n import I18n, get_observable_state
from ui.testing.anchor import anchored
from ui.testing.e2e_ids import Eid
from ui.theme import AppColors, AppStyles
from utils.app_env import is_e2e_mode
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

# 行高 30→32 — WCAG 2.2 24px 最低目标之上, 缓解高频点击与系统缩放
ROW_HEIGHT = 32
HEADER_HEIGHT = 35
MIN_TABLE_WIDTH = 800
MIN_COL_WIDTH = 60
MAX_COL_WIDTH = 600
DRAG_INTERVAL = 16
_TREND_COLS = frozenset({"pct_chg", "change", "chg"})
_CODE_COLS = frozenset({"ts_code", "symbol"})

# 详情入口动作列: 追加到列尾, 单元格渲染可聚焦 TextButton, 提供键盘可达的
# 详情入口 (行级 on_row_click 仅鼠标/触屏可达)。
DETAIL_COL_ID = "__detail__"
DETAIL_COL_WIDTH = 72
_DETAIL_ACTION = "detail"

# 缺失值标记: 与消费方 (screener_view._format_cell_value) 的 "-" 约定一致。
_MISSING_MARKERS = frozenset({"", "-"})


# --- 纯函数 (排序逻辑, 供单元测试覆盖) ---


def next_sort_state(
    sort_col: str | None,
    sort_asc: bool,
    clicked_col: str,
) -> tuple[str | None, bool]:
    """点击列头后的排序状态转移。

    点击当前排序列 → 翻转方向; 点击新列 → 默认升序。
    """
    if sort_col == clicked_col:
        return sort_col, not sort_asc
    return clicked_col, True


def _col_width(
    col_widths: dict[str, int] | None,
    col: dict[str, Any],
) -> int:
    """取单列有效宽度: 优先 col_widths 拖拽值, 回退列定义默认值 (缺省 100)。"""
    if col_widths:
        col_id = str(col.get("id"))
        if col_id in col_widths:
            return int(col_widths[col_id])
    return int(col.get("width", 100))


def _total_width(
    columns: list[dict[str, Any]],
    col_widths: dict[str, int] | None = None,
) -> int:
    return max(sum(_col_width(col_widths, col) for col in columns), MIN_TABLE_WIDTH)


def _clamp_width(width: float, min_width: int, max_width: int) -> int:
    """将宽度 clamp 到 ``[min_width, max_width]``。"""
    return max(min_width, min(max_width, int(width)))


def _is_missing_value(val: str) -> bool:
    """缺失值判定: ""/"-" 视为缺失, 不参与列数值性推断。"""
    return val.strip() in _MISSING_MARKERS


def _next_rows_token(state: Any, rows_list: list[Any]) -> int:
    """行集合修订号 (表格 key 令牌): 只在 ``rows_list`` 对象身份变化时 +1。

    为何不用 ``id(rows_list)``: ``id()`` 是对象地址, CPython 会复用已释放对象的地址——
    上一页 list 被回收后, 新一页 list 可能拿到同一地址, 令牌不变 → Flutter 不重建表格 →
    翻页后沿用上一页滚动位置。修订号单调递增, 与地址无关; ``state`` 持有上一份 list
    引用使身份比较始终有效, 同时保证「同一行对象 (主题/locale/列宽变化) → 同令牌」,
    不会因无关重渲染而重置滚动。
    """
    prev_rows, prev_rev = state.current
    if prev_rows is not rows_list:
        state.current = (rows_list, prev_rev + 1)
    return state.current[1]


def _column_alignments(
    columns: list[dict[str, Any]],
    rows: list[dict[str, Any]],
) -> dict[str, ft.Alignment]:
    """按列推断对齐: 同一列所有单元格对齐一致。

    判定列是否「数值列」: 该列存在数值单元格且不存在非数值单元格 (缺失值 "-"/"" 跳过)。
    数值列右对齐, 其余左对齐; 动作列居中。缺失值随列对齐, 从而 "-" 与同列数字对齐一致。
    列定义显式 ``numeric=True`` 时直接右对齐, 不再逐行推断 —— 覆盖带中文/英文单位后缀
    （``亿`` / ``万手`` / ``B``）无法 ``float()`` 解析的数值列 (D3-13)。
    """
    alignments: dict[str, ft.Alignment] = {}
    for col in columns:
        col_id = str(col["id"])
        if col.get("action") == _DETAIL_ACTION:
            alignments[col_id] = ft.Alignment.CENTER
            continue
        if col.get("numeric") is True:
            alignments[col_id] = ft.Alignment.CENTER_RIGHT
            continue
        saw_numeric = False
        saw_text = False
        for row in rows:
            raw = str(row.get(col_id, ""))
            if _is_missing_value(raw):
                continue
            try:
                float(raw.replace("%", "").replace(",", ""))
            except ValueError:
                saw_text = True
                break
            saw_numeric = True
        alignments[col_id] = ft.Alignment.CENTER_RIGHT if (saw_numeric and not saw_text) else ft.Alignment.CENTER_LEFT
    return alignments


def _assert_table_positive_size(total_w: int, header_h: int, row_h: int) -> None:
    """表格结构尺寸完整性校验 (对齐旧 PaginatedTable 的 UIX-13 C5)。

    锁定结构层不变量 — total_w 不得低于 MIN_TABLE_WIDTH，表头高与行高必须为正，
    防止列宽计算退化或参数非法配置导致表格无法正常排版。

    :raises ValueError: 任一结构尺寸违反不变量 (显式抛出异常而非 assert，
        避免 -O 优化跳过校验).
    """
    if total_w < MIN_TABLE_WIDTH:
        raise ValueError(f"DataTable2Table 结构宽度非法: total_w={total_w} < MIN_TABLE_WIDTH={MIN_TABLE_WIDTH}")
    if header_h <= 0 or row_h <= 0:
        raise ValueError(f"DataTable2Table 结构高度非法: header_h={header_h}, row_h={row_h}")


class _ColWidthsCache:
    """列宽拖拽状态缓存 (use_ref 承载, 避免 use_state 触发全表 re-render)。

    与 resizable_splitter.py 的 _DragCache 结构对齐 (R13 契约):
    - 拖拽中的即时宽度记录在 widths[col_id]
    - active_col 记录当前拖拽列
    - last_time 用于 Python 级节流兜底
    """

    __slots__ = ("active_col", "last_time", "widths")

    def __init__(self) -> None:
        self.widths: dict[str, int] = {}
        self.active_col: str | None = None
        self.last_time: float = 0.0


# --- 事件 handler 工厂 (避免闭包晚绑定 + 收窄非 None 回调) ---


def _make_sort_handler(
    sort_col: str | None,
    sort_asc: bool,
    col_id: str,
    on_sort: Callable[[str, bool], None],
) -> Callable[..., None]:
    """构建列头点击 handler: 计算新排序状态并回调消费方。"""

    # e 不标注类型: Flet 事件 handler 槽位为协变 ControlEventHandler[T], 无类型 e 兼容
    def _on_click(e) -> None:
        _, new_asc = next_sort_state(sort_col, sort_asc, col_id)
        on_sort(col_id, new_asc)

    return _on_click


def _make_row_click_handler(
    on_row_click: Callable[[dict[str, Any]], None],
    row_data: dict[str, Any],
) -> Callable[..., None]:
    """构建行点击 handler (捕获非 None 回调 + 行数据)。"""

    # e 不标注类型: Flet 事件 handler 槽位为协变 ControlEventHandler[T], 无类型 e 兼容
    def _on_click(e) -> None:
        on_row_click(row_data)

    return _on_click


def _make_detail_click_handler(
    on_row_detail: Callable[[dict[str, Any]], None],
    row_data: dict[str, Any],
) -> Callable[..., None]:
    """构建「详情」/「发起研究」按钮点击 handler (捕获非 None 回调 + 行数据)。"""

    # e 不标注类型: Flet 事件 handler 槽位为协变 ControlEventHandler[T], 无类型 e 兼容
    def _on_click(e) -> None:
        on_row_detail(row_data)

    return _on_click


# --- 渲染 helper (theme-dependent, 随 Observable 重渲染) ---


def _build_drag_handle(
    on_start: Callable[..., None],
    on_update: Callable[..., None],
    on_end: Callable[..., None],
) -> ft.GestureDetector:
    """构建列宽拖拽把手 (R13 契约: on_horizontal_drag_* + RESIZE_LEFT_RIGHT + drag_interval=16).

    exclude_from_semantics=True 强制: 防止拖拽把手生成额外 semantic node 污染 E2E selector。
    """
    return ft.GestureDetector(
        content=ft.Container(width=6, height=HEADER_HEIGHT),
        mouse_cursor=ft.MouseCursor.RESIZE_LEFT_RIGHT,
        on_horizontal_drag_start=on_start,
        on_horizontal_drag_update=on_update,
        on_horizontal_drag_end=on_end,
        drag_interval=DRAG_INTERVAL,
        exclude_from_semantics=True,
    )


def _build_header_label(
    col: dict[str, Any],
    sort_col: str | None,
    sort_asc: bool,
    on_sort: Callable[[str, bool], None] | None,
    col_anchor: Callable[[str], Eid] | None = None,
    drag_handlers: dict[str, tuple[Callable[..., None], Callable[..., None], Callable[..., None]]] | None = None,
) -> ft.Container:
    """构建表头 ``DataColumn2.label`` (theme-dependent)。

    结构: ``Container(height=HEADER_HEIGHT, content=Row([排序区(expand), 6px 拖拽把手]))``。
    排序区: ``GestureDetector(on_tap)`` 包裹 ``Container(Text, padding 左右 8)``; 非空
    ``col_anchor`` 时用 ``anchored()`` 包裹。排序指示用 ``ft.Icon`` 替代文本箭头, 读屏
    语义挂 ``Text.semantics_label`` 三态文案 (table_sort_asc / table_sort_desc /
    table_sort_action / table_sort_sep)。

    动作列不参与排序与拖拽, 因此不生成排序手势与拖拽把手。
    """
    col_id = str(col["id"])
    is_action = col.get("action") == _DETAIL_ACTION
    base_label = str(col.get("label", col_id))
    if on_sort is not None and not is_action:
        # 排序表头读屏语义三态标注 — 升序 / 降序 / 可排序.
        if sort_col == col_id and sort_asc:
            state_desc = I18n.get("table_sort_asc")
        elif sort_col == col_id:
            state_desc = I18n.get("table_sort_desc")
        else:
            state_desc = I18n.get("table_sort_action")
    text = ft.Text(
        base_label,
        weight=ft.FontWeight.BOLD,
        size=AppStyles.FONT_SIZE_BODY_SM,
        color=AppColors.TABLE_HEADER_TEXT,
        no_wrap=True,
    )
    if sort_col == col_id:
        # 排序指示用 ft.Icon 替代文本 " ↑"/" ↓": 不依赖字体字形, 读屏语义由
        # Text.semantics_label 的文字文案承载.
        glyph = ft.Icons.ARROW_UPWARD if sort_asc else ft.Icons.ARROW_DOWNWARD
        header_content: ft.Control = ft.Row(
            [
                text,
                ft.Icon(glyph, size=AppStyles.FONT_SIZE_BODY_SM, color=AppColors.TABLE_HEADER_TEXT),
            ],
            spacing=2,
            tight=True,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
    else:
        header_content = text
    content = ft.Container(
        content=header_content,
        # D3-13: 数值列表头与单元格同向右对齐；文本列维持左对齐
        alignment=ft.Alignment.CENTER_RIGHT if col.get("numeric") is True else ft.Alignment.CENTER_LEFT,
        padding=ft.Padding.only(left=8, right=8),
    )
    if on_sort is not None and not is_action:
        # 语义挂 Text.semantics_label 而非嵌套 ft.Semantics: 避免新增语义边界节点,
        # 破坏 anchored() 锚点的 textContent/role 契约 (旧实现 CI E2E 实证)。
        # 分隔符随 locale (zh 全角 / en 半角), 语义串只用文字 (列名 + 排序状态文案)。
        sep = I18n.get("table_sort_sep")
        text.semantics_label = f"{base_label}{sep}{state_desc}"
        gesture = ft.GestureDetector(
            content=content,
            on_tap=_make_sort_handler(sort_col, sort_asc, col_id, on_sort),
        )
        if col_anchor is not None:
            gesture = anchored(col_anchor(col_id), gesture)
        sort_area: ft.Control = ft.Container(content=gesture, expand=True)
    else:
        sort_area = ft.Container(content=content, expand=True)

    row_controls: list[ft.Control] = [sort_area]
    if drag_handlers is not None and not is_action:
        start, update, end = drag_handlers[col_id]
        row_controls.append(_build_drag_handle(start, update, end))
    return ft.Container(
        height=HEADER_HEIGHT,
        content=ft.Row(row_controls, spacing=0),
    )


def _build_cell_content(
    row_data: dict[str, Any],
    col: dict[str, Any],
    alignments: dict[str, ft.Alignment] | None = None,
) -> ft.Control:
    """构建单个数据单元格内容 (theme-dependent), 放入 ``ft.DataCell``。

    迁移自旧 ``_build_cells`` 的渲染语义: trend 涨跌色与 +/- 前缀、代码列 TextSpan 拆分、
    数值列等宽字体、超宽 ELLIPSIS + tooltip (exclude_from_semantics=True)、按列对齐。
    单元格不再自带宽度 — 列宽由 ``DataColumn2.fixed_width`` 控制。

    alignments: 按列对齐映射, 同一列所有单元格 (含缺失值 "-") 对齐一致;
        None 时回退逐格数值性推断 (向后兼容直接调用)。
    """
    col_id = str(col["id"])
    val = str(row_data.get(col_id, ""))

    numeric_val: float | None = None
    is_numeric = False
    try:
        numeric_val = float(val.replace("%", "").replace(",", ""))
        is_numeric = True
    except ValueError:
        pass
    # D3-13: 显式 numeric 列即使值带单位后缀（亿/万手/B）无法解析，也按数值列渲染
    if col.get("numeric") is True:
        is_numeric = True

    text_color = AppColors.TABLE_CELL_NUMERIC if is_numeric else AppColors.TABLE_CELL_TEXT
    if alignments is not None and col_id in alignments:
        alignment = alignments[col_id]
    else:
        alignment = ft.Alignment.CENTER_RIGHT if is_numeric else ft.Alignment.CENTER_LEFT

    is_trend = col_id in _TREND_COLS
    if is_trend and numeric_val is not None:
        # P3-15 色盲友好: 涨跌前置 +/- 符号 (U+002D 普通连字符), 不依赖颜色区分
        if numeric_val > 0:
            text_color = AppColors.UP_RED
            if not val.startswith("+"):
                val = "+" + val
        elif numeric_val < 0:
            text_color = AppColors.DOWN_GREEN
            # 统一为 U+002D 普通连字符 (避免 U+2212 在某些字体下渲染异常)
            val = val.replace("−", "-")
            if not val.startswith("-"):
                val = "-" + val

    if col_id in _CODE_COLS and "." in val:
        parts = val.split(".", maxsplit=1)
        text = ft.Text(
            spans=[
                ft.TextSpan(parts[0], ft.TextStyle(weight=ft.FontWeight.BOLD, color=text_color)),
                ft.TextSpan(
                    "." + parts[1],
                    ft.TextStyle(
                        size=AppStyles.FONT_SIZE_CAPTION,
                        color=AppColors.TEXT_HINT,
                    ),
                ),
            ],
            size=AppStyles.FONT_SIZE_BODY_SM,
            no_wrap=True,
            overflow=ft.TextOverflow.ELLIPSIS,
        )
    else:
        text = ft.Text(
            val,
            size=AppStyles.FONT_SIZE_BODY_SM,
            no_wrap=True,
            overflow=ft.TextOverflow.ELLIPSIS,
            weight=ft.FontWeight.BOLD if is_trend else None,
            color=text_color,
            font_family="Roboto Mono, monospace" if is_numeric else None,
        )

    return ft.Container(
        content=text,
        alignment=alignment,
        padding=ft.Padding.only(left=8, right=8),
        # 超宽省略号 + tooltip 展示完整值 (Text 本身无 tooltip, 挂外层 Container)。
        # exclude_from_semantics=True 强制 (E2E 契约): tooltip 文案若进入语义树, 会被
        # Flutter 合并进行 anchor 节点的无障碍名并排在 label (EID) 之前, 破坏行 anchor
        # 的 textContent 前缀契约, 同时单元格文本退化为 aria-label 形态。
        tooltip=ft.Tooltip(message=val, exclude_from_semantics=True) if val else None,
    )


def _build_detail_cell_content(
    row_data: dict[str, Any],
    col: dict[str, Any],
    on_row_detail: Callable[[dict[str, Any]], None] | None,
    detail_anchor: Callable[[dict[str, Any]], Eid | None] | None = None,
    on_row_research: Callable[[dict[str, Any]], None] | None = None,
) -> ft.Control:
    """构建动作列单元格内容 (可聚焦 TextButton 承载键盘可达入口)。

    两个回调都为 None 时渲染空占位 (理论上动作列仅在至少一个回调非空时追加)。
    ``on_row_research`` 非空时在「详情」旁并列「发起研究」入口 (列宽由调用方加倍)。
    ``detail_anchor`` 非空且返回 Eid 时用 ``anchored()`` 包裹 TextButton。
    单元格宽度由 ``DataColumn2.fixed_width`` 控制, 此处仅居中。
    """
    if on_row_detail is None and on_row_research is None:
        return ft.Container()
    detail_button: ft.Control | None = None
    if on_row_detail is not None:
        detail_button = ft.TextButton(
            content=ft.Text(I18n.get("col_details"), size=AppStyles.FONT_SIZE_CAPTION),
            on_click=_make_detail_click_handler(on_row_detail, row_data),
        )
        if detail_anchor is not None:
            eid = detail_anchor(row_data)
            if eid is not None:
                detail_button = anchored(eid, detail_button)
    if on_row_research is None:
        return ft.Container(content=detail_button, alignment=ft.Alignment.CENTER)
    research_button = ft.TextButton(
        content=ft.Text(I18n.get("agent_research_start"), size=AppStyles.FONT_SIZE_CAPTION),
        on_click=_make_detail_click_handler(on_row_research, row_data),
    )
    return ft.Container(
        content=ft.Row(
            safe_controls([detail_button, research_button]), spacing=0, alignment=ft.MainAxisAlignment.CENTER
        ),
        alignment=ft.Alignment.CENTER,
    )


def _split_action_columns(
    columns: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按列定义拆分 (数据列, 动作列): 动作列渲染为独立 DataCell (不在行 anchor 子树内)。"""
    data_cols = [col for col in columns if col.get("action") != _DETAIL_ACTION]
    action_cols = [col for col in columns if col.get("action") == _DETAIL_ACTION]
    return data_cols, action_cols


def _build_row_cells(
    row_data: dict[str, Any],
    data_cols: list[dict[str, Any]],
    action_cols: list[dict[str, Any]],
    alignments: dict[str, ft.Alignment] | None,
    row_anchor: Callable[[dict[str, Any]], Eid | None] | None,
    on_row_detail: Callable[[dict[str, Any]], None] | None,
    detail_anchor: Callable[[dict[str, Any]], Eid | None] | None,
    on_row_research: Callable[[dict[str, Any]], None] | None,
    has_row_click: bool = True,
) -> list[ft.DataCell]:
    """构建单行的 ``DataCell`` 列表 (数据列 + 动作列)。

    行 anchor 规则: ``row_anchor`` 非空时用 ``anchored()`` 包裹**首列 DataCell 内容**
    (DataRow2 无整行 Control 包裹; PoC 实测点击首列 anchor bbox 中心仍触发行 on_tap)。
    动作列单元格是独立 DataCell, 不在行 anchor 子树内 — 避免嵌套交互控件破坏
    anchored() 的 role=button 合并。
    """
    cells: list[ft.DataCell] = []
    for index, col in enumerate(data_cols):
        content = _build_cell_content(row_data, col, alignments)
        # 与旧 _build_row 一致: 仅在有行点击 handler 时挂行 anchor (无点击时不产生死锚点)。
        if row_anchor is not None and has_row_click and index == 0:
            eid = row_anchor(row_data)
            if eid is not None:
                content = anchored(eid, content)
        cells.append(ft.DataCell(content))
    cells.extend(
        ft.DataCell(_build_detail_cell_content(row_data, col, on_row_detail, detail_anchor, on_row_research))
        for col in action_cols
    )
    return cells


@ft.component
def _DataTable2Table(
    rows: list[dict[str, Any]] | None = None,
    columns: list[dict[str, Any]] | None = None,
    sort_col: str | None = None,
    sort_asc: bool = True,
    on_sort: Callable[[str, bool], None] | None = None,
    on_row_click: Callable[[dict[str, Any]], None] | None = None,
    col_anchor: Callable[[str], Eid] | None = None,
    row_anchor: Callable[[dict[str, Any]], Eid | None] | None = None,
    on_row_detail: Callable[[dict[str, Any]], None] | None = None,
    detail_anchor: Callable[[dict[str, Any]], Eid | None] | None = None,
    on_row_research: Callable[[dict[str, Any]], None] | None = None,
    col_widths_key: str | None = None,
    on_load_col_widths: Callable[[], dict[str, int] | None] | None = None,
    on_persist_col_widths: Callable[[dict[str, int]], None] | None = None,
    fixed_left_columns: int = 0,
) -> ft.Control:
    """DataTable2 适配层表格 — 参数与 ``PaginatedTable`` 一致 (新增 ``fixed_left_columns``)。

    Args:
        rows: 当页行数据 (dict 列表); ``DataTable2`` 原生按需构建可见行。
        columns: 列定义 (id/label/width)。
        sort_col: 当前排序列 id; 表头显示方向图标。
        sort_asc: 当前排序方向 (True=升序)。
        on_sort: 列头点击回调 (col_id, new_asc); 由消费方更新 sort_col/sort_asc props。
        on_row_click: 行点击回调 (row_data)。
        col_anchor: 列头 EID 工厂 (col_id → Eid); 非空时用 anchored() 包裹排序手势。
        row_anchor: 行 EID 工厂 (row_data → Eid | None); 非空时包裹首列 DataCell 内容。
        on_row_detail: 非空时追加列尾「详情」动作列 (可聚焦 TextButton)。
        detail_anchor: 「详情」按钮独立 EID 工厂 (row_data → Eid | None)。
        on_row_research: 非空时动作列并列「发起研究」入口 (列宽加倍)。
        col_widths_key: 列宽持久化键; 变化时经 use_effect 重新加载。
        on_load_col_widths: 列宽读取回调 (返回 {col_id: width} 或 None); 父 VM 同步返回。
        on_persist_col_widths: 列宽写入回调 (drag end 时上抛); 父 VM 异步写盘 (R16 合规)。
        fixed_left_columns: 左侧冻结列数 (DataTable2 原生 sticky columns); 宽表用于冻结
            代码/名称等首列, 0 表示不冻结。

    Returns:
        ``DataTable2`` (``expand=True`` — PoC 硬约束 1, 否则行完全不构建)。
    """
    # theme / i18n 订阅: 表格业务色 (Layer-2) 与表头/动作列文案随主题、locale 自动重渲染。
    # 二者同时作为 use_memo 依赖 (theme_name / locale), 避免切主题/语言后命中旧缓存。
    theme_state, _ = ft.use_state(AppColors.get_observable_state)
    i18n_state, _ = ft.use_state(get_observable_state)
    theme_name = theme_state.theme_name
    locale = i18n_state.locale

    rows_list = rows or []
    cols_list = columns or []

    # 无列定义时不渲染 DataTable2: 空列的表在 Flutter 端不构成合法控件树 (DataView 首次
    # 挂载时 result_cols 为空), 会让整个视图挂载失败、页面停留在上一视图 (E2E 实证:
    # 数据页一直显示市场概览)。旧 PaginatedTable 空列渲染为空 Column, 此处等价降级。
    if not cols_list:
        return ft.Container(expand=True)

    # 列宽真源 (渲染/持久化) + 拖拽镜像 (use_ref 承载, 不触发 re-render)
    col_widths, set_col_widths = ft.use_state(dict[str, int]())
    col_cache = ft.use_ref(_ColWidthsCache)
    cache = col_cache.current
    assert cache is not None

    def _persist_widths(widths: dict[str, int]) -> None:
        """经回调上抛列宽持久化请求 (组件不直接 import ConfigHandler)。"""
        if on_persist_col_widths is None:
            return
        try:
            on_persist_col_widths(dict(widths))
        except Exception as e:
            logger.debug("[DataTable2Table] on_persist_col_widths failed: %s", DataSanitizer.sanitize_error(e))

    def _load_widths_effect() -> None:
        """按 col_widths_key 加载持久化列宽。

        加载结果同时写入 state.col_widths (真源) 与拖拽镜像 cache.widths — 二者脱节时,
        drag-update/end 会用「仅含当前列」的镜像整体覆盖真源, 清空其他列已保存宽度。
        缺失/异常时静默回退列定义默认宽度, 不阻断渲染。
        """
        if on_load_col_widths is None:
            return
        try:
            loaded = on_load_col_widths()
        except Exception as e:
            logger.debug(
                "[DataTable2Table] on_load_col_widths failed, use column defaults: %s",
                DataSanitizer.sanitize_error(e),
            )
            cache.widths = dict(col_widths)
            return
        if not loaded:
            cache.widths = dict(col_widths)
            return
        try:
            widths = {str(k): int(v) for k, v in loaded.items()}
        except (TypeError, ValueError) as e:
            logger.debug("[DataTable2Table] invalid persisted col widths ignored: %s", DataSanitizer.sanitize_error(e))
            cache.widths = dict(col_widths)
            return
        set_col_widths(widths)
        cache.widths = dict(widths)

    ft.use_effect(_load_widths_effect, dependencies=[col_widths_key])

    # 动作列: on_row_detail / on_row_research 非空时追加到列尾, 参与宽度/对齐计算。
    # 同时有「详情」与「发起研究」时列宽加倍, 保证两个键盘可达入口不互相挤压。
    has_detail = on_row_detail is not None
    has_research = on_row_research is not None

    def _compute_effective_cols() -> list[dict[str, Any]]:
        if not has_detail and not has_research:
            return cols_list
        return [
            *cols_list,
            {
                "id": DETAIL_COL_ID,
                "label": I18n.get("col_actions" if has_research else "col_details"),
                "width": DETAIL_COL_WIDTH * (2 if has_research else 1),
                "action": _DETAIL_ACTION,
            },
        ]

    # 列集只在列定义/动作列开关/locale (动作列 label) 变化时重建。
    effective_cols = ft.use_memo(
        _compute_effective_cols,
        dependencies=[columns, has_detail, has_research, locale],
    )
    data_cols, action_cols = _split_action_columns(effective_cols)
    # 对齐推断只依赖列集与行数据; 与主题/locale/列宽无关, 拖拽列宽不重算。
    col_alignments = ft.use_memo(
        lambda: _column_alignments(effective_cols, rows_list),
        dependencies=[effective_cols, rows],
    )
    # 与旧表 list_view_key 等价: 行集合对象变化即重建, 避免翻页后沿用上一页的滚动偏移。
    # 令牌取单调修订号而非 id(rows_list)——见 _next_rows_token 的缺陷说明。
    rows_token = _next_rows_token(ft.use_ref((None, 0)), rows_list)

    # --- 列宽拖拽 handler 工厂 (R13 契约) ---
    def _make_drag_start_handler(col_id: str, current_width: int) -> Callable[..., None]:
        def _on_drag_start(e) -> None:
            # 镜像以 state.col_widths (真源) 为基底重建, 保证后续 update/end 写回的是
            # 包含全部列的完整映射; 镜像中已有的更新值优先保留, 避免宽度回退
            cache.widths = {**col_widths, **cache.widths}
            cache.widths.setdefault(col_id, current_width)
            cache.active_col = col_id

        return _on_drag_start

    def _make_drag_update_handler(col_id: str) -> Callable[..., None]:
        def _on_drag_update(e) -> None:
            active_col = cache.active_col
            if active_col is None:
                return
            # V1 DragUpdateEvent 用 primary_delta (水平拖拽 x 增量)
            delta_x = e.primary_delta if e.primary_delta is not None else 0.0
            current = cache.widths[active_col]
            new_w = _clamp_width(current + delta_x, MIN_COL_WIDTH, MAX_COL_WIDTH)
            if new_w == current:
                return
            cache.widths[active_col] = new_w

            # Python 级节流兜底: 仅节流 set_col_widths, 防止 reconcile 过频。
            # 拖拽回调中禁止 page.update() (PoC 硬约束 3)。
            current_time = time.time()
            if current_time - cache.last_time < (DRAG_INTERVAL / 1000.0):
                return
            cache.last_time = current_time
            set_col_widths(dict(cache.widths))

        return _on_drag_update

    def _make_drag_end_handler(col_id: str) -> Callable[..., None]:
        def _on_drag_end(e) -> None:
            if cache.active_col is None:
                return
            set_col_widths(dict(cache.widths))
            _persist_widths(cache.widths)
            cache.active_col = None

        return _on_drag_end

    # per-column 拖拽 handler (避免闭包晚绑定); 动作列不参与拖拽, 不生成 handle
    drag_handlers: dict[str, tuple[Callable[..., None], Callable[..., None], Callable[..., None]]] = {}
    for col in effective_cols:
        if col.get("action") == _DETAIL_ACTION:
            continue
        col_id = str(col["id"])
        w = _col_width(col_widths, col)
        drag_handlers[col_id] = (
            _make_drag_start_handler(col_id, w),
            _make_drag_update_handler(col_id),
            _make_drag_end_handler(col_id),
        )

    total_w = _total_width(effective_cols, col_widths)

    # 表格结构尺寸校验 (防列宽计算退化/非法尺寸参数)
    _assert_table_positive_size(total_w, HEADER_HEIGHT, ROW_HEIGHT)

    data_columns = [
        ft.DataColumn(
            label=_build_header_label(col, sort_col, sort_asc, on_sort, col_anchor, drag_handlers),
            width=_col_width(col_widths, col),
        )
        for col in effective_cols
    ]

    def _build_data_rows() -> list[ft.DataRow]:
        has_row_click = on_row_click is not None
        return [
            ft.DataRow(
                cells=_build_row_cells(
                    row_data,
                    data_cols,
                    action_cols,
                    col_alignments,
                    row_anchor,
                    on_row_detail,
                    detail_anchor,
                    on_row_research,
                    has_row_click=has_row_click,
                ),
                on_tap=_make_row_click_handler(on_row_click, row_data) if on_row_click is not None else None,
                # 行级 color 会覆盖表级 data_row_color (datatable2 取 row.color ?? data_row_color),
                # 故 hover 态必须同时在行级声明, 否则斑马底色会让 hover 高亮失效 (审查 Important-1)。
                color={
                    ft.ControlState.DEFAULT: AppStyles.data_table_row(abs_idx),
                    ft.ControlState.HOVERED: AppStyles.data_table_row(abs_idx, is_hovered=True),
                },
            )
            for abs_idx, row_data in enumerate(rows_list)
        ]

    # 行控件只在行数据/列集/对齐/主题/locale/回调变化时重建; 拖拽列宽只改 col_widths,
    # 不入依赖 → 仅重建轻量 data_columns, 跳过全部 DataRow2/DataCell/Container 重建。
    data_rows = ft.use_memo(
        _build_data_rows,
        dependencies=[
            rows,
            effective_cols,
            col_alignments,
            theme_name,
            locale,
            on_row_click,
            row_anchor,
            on_row_detail,
            detail_anchor,
            on_row_research,
        ],
    )

    return ft.DataTable(
        columns=data_columns,
        rows=data_rows,
        # 行集合变化时以 key 重建, 复刻旧表 list_view_key 语义 (翻页后滚动位置归零)
        key=f"dt2_{rows_token}",
        # 滚动表格引擎要求有界高度: expand=True 时行按视口构建
        expand=True,
        # 核心 ft.DataTable 的滚动模式 (横纵双轴, 溢出轴才显示滚动条) —
        # 取代旧 flet-datatable2 的默认滚动与 visible_horizontal_scroll_bar
        scroll=ft.ScrollMode.AUTO,
        fixed_top_rows=1,
        # 宽表水平滚动时冻结首列 (配合 fixed_columns_color: 冻结列底色与表体一致)
        fixed_left_columns=fixed_left_columns,
        fixed_columns_color=AppColors.SURFACE,
        fixed_corner_color=AppColors.TABLE_HEADER_BG,
        # 视口按需构建 (行数≥100 且等高且 fixed_top_rows>=1); E2E 下显式关闭,
        # 保证语义树中所有行控件确定存在、选择器可稳定定位。
        build_rows_on_demand=not is_e2e_mode(),
        # 不传 min_content_width：全部列已用 DataColumn(width=) 固定宽度，内容宽度恒等于
        # 各列宽之和（= total_w），该参数只对 DataColumn.size 分宽的列起作用，此处属无效约束。
        # 另注意切勿改用 LayoutControl.min_width，那约束的是表格外框而非内容
        # 列宽语义对齐旧表: 列宽已含单元格 padding, 关闭主题默认的列间距/水平外边距,
        # 否则每列实际可用宽度比旧表少约 20px (持久化列宽会显得变窄、更早省略)
        column_spacing=0,
        horizontal_margin=0,
        # 主题 data_table_theme 给所有单元格设了等宽字体; 旧表仅数值列用等宽,
        # 此处显式置空让单元格 Text 自身的字体/颜色生效, 避免文本列被等宽化
        data_text_style=ft.TextStyle(),
        data_row_min_height=ROW_HEIGHT,
        data_row_max_height=ROW_HEIGHT,
        heading_row_height=HEADER_HEIGHT,
        # 行 hover 用状态色 (核心 DataTable 无行级 on_hover 回调, 可接受降级)
        data_row_color={ft.ControlState.HOVERED: AppColors.TABLE_ROW_HOVER},
        heading_row_color=AppColors.TABLE_HEADER_BG,
    )


# 外层 memo: props (rows/columns/回调等) 未变化且组件未被主题/locale/列宽状态置脏时跳过重渲染。
# 注意: ft.memo 包装器不保留函数签名, 单测以 ``_DataTable2Table`` 作为可渲染入口。
DataTable2Table = ft.memo(_DataTable2Table)
