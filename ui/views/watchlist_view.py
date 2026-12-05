"""watchlist_view — 关注列表视图 (FR-UX-004, Task 4.2).

声明式组件，展示用户关注的股票列表，支持添加、移除、查看个股。
- UX-09 MAJOR-04：行内展示最新价 / 涨跌幅 / AI 评分（缺失显示「—」，R21）；
  「查看」按 ts_code **直接打开个股详情对话框**（``StockDetailDialog``），
  不再依赖当前选股结果集（原实现发 ``screener:{ts_code}`` 事件到选股页过滤
  当前结果，未运行策略时必然落到空表）。
- UIR-F10-003：详情接入 FR-UX-007 情绪柱——本页经 ``use_viewmodel`` 持有
  ``SentimentIndexViewModel``，成功打开详情后以当前 ts_code/名称发 ``select_stock``，
  并向 ``StockDetailDialog`` 传 state / 选日 / 取消三组 sentiment props（复用现有
  ``SentimentBar``，不复制算法/服务）。
- VM 通过 ``use_viewmodel(factory=lambda: WatchlistViewModel())`` 内部模式消费
- i18n/theme 通过 ``ft.use_state(*.get_observable_state)`` 自动重渲染
- 异步操作通过 ``page.run_task`` 调度 (R16); CancelledError 必须 raise (R2)
"""

import asyncio
import datetime
import logging
import math
import typing
from collections.abc import Mapping

import flet as ft
from flet.controls.material.refresh_indicator import RefreshIndicator

from ui.components.confirm_dialog import ConfirmDialog
from ui.components.flet_type_helpers import safe_on_click
from ui.components.state_views import GITHUB_ISSUES_URL, EmptyState, ErrorState, LoadingState
from ui.components.stock_detail_dialog import StockDetailDialog
from ui.components.watchlist_add_dialog import WatchlistAddDialog
from ui.hooks import use_viewmodel
from ui.i18n import I18n, get_observable_state
from ui.testing.anchor import anchored
from ui.testing.e2e_ids import EIDS
from ui.theme import AppColors, AppStyles
from ui.viewmodels.business_research_view_model import OBJECT_KIND_STOCK, BusinessResearchRequest
from ui.viewmodels.news_insight_view_model import NewsInsightViewModel
from ui.viewmodels.sentiment_index_view_model import SentimentIndexViewModel
from ui.viewmodels.watchlist_view_model import WatchlistMutationResult, WatchlistRow, WatchlistViewModel
from utils.app_env import is_e2e_mode
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

# 缺失值统一占位（R21：不得用 0 / 0.00% 等业务上合法的具体值伪装缺失）。
_MISSING_VALUE = "—"


def _get_page() -> ft.Page | None:
    """安全获取 ``ft.context.page``, 未在渲染上下文时返回 None。"""
    try:
        return ft.context.page
    except RuntimeError:
        return None


def _show_toast(page: ft.Page, msg: str, msg_type: str = "info") -> None:
    """显式调用页面统一 Toast 组件 (``page.toast`` 由 application.py 挂载)。"""
    page.toast.show(msg, msg_type)  # type: ignore[attr-defined]  # [reason: page.toast 由 application.py 动态挂载, ft.Page 存根未声明]


def _show_mutation_toast(
    page: ft.Page,
    result: WatchlistMutationResult | None,
    *,
    success_key: str,
    failure_key: str,
) -> None:
    """按写操作结果分支反馈（F01）：failed→失败；applied→成功；刷新失败→warning。

    ``result`` 为 None（VM 意外抛出普通异常）按写入失败处理，避免伪装成功。
    """
    if result is None or result.status == "failed":
        _show_toast(page, I18n.get(failure_key), "error")
    elif result.status == "applied":
        _show_toast(page, I18n.get(success_key), "success")
    else:  # applied_refresh_failed：已写入，但列表刷新失败，提示手动刷新
        _show_toast(page, I18n.get("watchlist_refresh_failed"), "warning")


def _format_quote_price(val: float | None) -> str:
    """最新价 → 2 位小数；缺失显示「—」（纯函数，R21）。"""
    if val is None:
        return _MISSING_VALUE
    return f"{val:.2f}"


def _format_quote_pct(val: float | None) -> str:
    """涨跌幅 → 2 位小数百分号（正数带 +）；缺失显示「—」（纯函数，R21）。"""
    if val is None:
        return _MISSING_VALUE
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.2f}%"


def _format_quote_ai_score(val: float | None) -> str:
    """AI 评分 → 整数；缺失显示「—」（纯函数，R21）。"""
    if val is None:
        return _MISSING_VALUE
    return f"{val:.0f}"


def _quote_color(val: float | None) -> str | None:
    """涨跌配色（A 股口径：涨红跌绿）；缺失/零值用中性色（None → 主文本色）。"""
    if val is None or val == 0:
        return None
    return AppColors.UP_RED if val > 0 else AppColors.DOWN_GREEN


def _quote_cell(label: str, value: str, color: str | None = None) -> ft.Column:
    """构建单个紧凑行情单元格（caption 标签 + 数值）。"""
    return ft.Column(
        [
            ft.Text(label, size=AppStyles.FONT_SIZE_CAPTION, color=AppColors.TEXT_SECONDARY),
            ft.Text(
                value,
                size=AppStyles.FONT_SIZE_BODY_SM,
                weight=ft.FontWeight.W_500,
                color=color or AppColors.TEXT_PRIMARY,
            ),
        ],
        spacing=0,
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _build_watchlist_row(
    row: WatchlistRow,
    on_remove: typing.Callable[[str], None],
    on_view: typing.Callable[[str, str], None] | None = None,
) -> ft.Container:
    """构建单行关注列表项 (股票名 + 代码 + 加入日期 + 备注 + 行情列 + 查看/移除按钮).

    UX-09 MAJOR-04: 渲染最新价 / 涨跌幅 / AI 评分三列（缺失显示「—」，R21）；
    ``on_view`` 传入时在删除按钮前渲染「查看个股」按钮 (SEARCH_OUTLINED,
    描边风格对齐 DELETE_OUTLINE), 回调接收 (``ts_code``, 展示名)；None 时不渲染
    (位置参数兼容). 展示名与标题口径一致 (stock_name 优先, 空则 ts_code)。
    """
    name = row.stock_name or row.ts_code
    sub_parts = [row.ts_code]
    if row.added_at:
        sub_parts.append(row.added_at)
    sub_text = " · ".join(sub_parts)

    quote_row = ft.Row(
        [
            _quote_cell(I18n.get("watchlist_col_price"), _format_quote_price(row.latest_close)),
            _quote_cell(
                I18n.get("watchlist_col_pct_chg"),
                _format_quote_pct(row.pct_chg),
                _quote_color(row.pct_chg),
            ),
            _quote_cell(I18n.get("watchlist_col_ai_score"), _format_quote_ai_score(row.ai_score)),
        ],
        spacing=16,
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )

    return ft.Container(
        key=f"wl_{row.ts_code}",
        content=ft.Row(
            [
                ft.Icon(ft.Icons.STAR_OUTLINED, color=AppColors.PRIMARY, size=AppStyles.FONT_SIZE_LG),
                ft.Column(
                    [
                        ft.Text(
                            name,
                            size=AppStyles.FONT_SIZE_LG,
                            weight=ft.FontWeight.W_500,
                            color=AppColors.TEXT_PRIMARY,
                        ),
                        ft.Text(
                            sub_text,
                            size=AppStyles.FONT_SIZE_BODY_SM,
                            color=AppColors.TEXT_SECONDARY,
                        ),
                        *(
                            [ft.Text(row.note, size=AppStyles.FONT_SIZE_BODY_SM, color=AppColors.TEXT_SECONDARY)]
                            if row.note
                            else []
                        ),
                    ],
                    spacing=2,
                    expand=True,
                ),
                quote_row,
                *(
                    [
                        ft.IconButton(
                            icon=ft.Icons.SEARCH_OUTLINED,
                            icon_color=AppColors.TEXT_SECONDARY,
                            tooltip=I18n.get("watchlist_view_stock"),
                            on_click=lambda _e: on_view(row.ts_code, name),
                        )
                    ]
                    if on_view is not None
                    else []
                ),
                ft.IconButton(
                    icon=ft.Icons.DELETE_OUTLINE,
                    icon_color=AppColors.TEXT_SECONDARY,
                    tooltip=I18n.get("watchlist_remove"),
                    on_click=lambda _e: on_remove(row.ts_code),
                ),
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
        padding=ft.Padding.symmetric(horizontal=12, vertical=8),
        border_radius=8,
    )


@ft.component
def WatchlistView(
    active: bool = True,
    on_start_research: typing.Callable[[BusinessResearchRequest], None] | None = None,
    stock_detail_request: tuple[str, int] | None = None,
) -> ft.Container:
    """关注列表视图 (声明式).

    Args:
        active: 是否为当前激活视图 (控制是否加载数据)
        on_start_research: 个股详情 → 准备研究草稿（只准备不发送；未接线时不传）
        stock_detail_request: 成果卡「查看当前个股」深链请求 ``(code, seq)``；
            仅在序号变化时按代码打开当前资料（不自动加入关注、不写存储）。
    """
    state, vm = use_viewmodel(factory=lambda: WatchlistViewModel())
    # UIR-F10-003：本页情绪 VM（N5-3/FR-UX-007）。经 use_viewmodel 持有，命令与 state
    # 与选股页同源（不复制算法/服务）；卸载时 hook 自动 dispose（取消在途任务）。
    sent_state, sent_vm = use_viewmodel(factory=lambda: SentimentIndexViewModel())
    # D5-01：本页新闻风险洞察 VM（与 screener_view 同源接线）。经 use_viewmodel
    # 持有，卸载时 hook 自动 dispose（取消在途任务）。
    nis_state, news_vm = use_viewmodel(factory=lambda: NewsInsightViewModel())

    # i18n / theme 订阅
    ft.use_state(get_observable_state)
    ft.use_state(AppColors.get_observable_state)

    # 删除确认对话框 state (复用 ConfirmDialog 组件, 消费方驱动 open_state, 防误删)
    confirm_open, set_confirm_open = ft.use_state(False)
    pending_remove_ts_code, set_pending_remove_ts_code = ft.use_state("")

    # 「添加关注」对话框 state (issue #433)
    add_dialog_open, set_add_dialog_open = ft.use_state(False)
    # F01: 添加提交中状态 (禁用重复确认/输入变更; 失败保持对话框与草稿)
    add_submitting, set_add_submitting = ft.use_state(False)

    # FUP-013: 当前渲染的 RefreshIndicator 引用（跨渲染持有，桌面端鼠标拖拽
    # 不触发下拉手势，工具栏按钮经 show() 复用同一刷新命令）。
    indicator_holder: typing.Any = ft.use_ref(None)

    # 成果卡深链：详情来自「查看当前个股」时标注「当前资料」（与研究冻结依据不同）；
    # consumed seq 防同一请求在重渲染/重挂载后重复打开。
    detail_from_origin, set_detail_from_origin = ft.use_state(False)
    consumed_detail_request_seq: typing.Any = ft.use_ref(0)

    # --- 加载关注列表 (active 时) ---
    async def _load_effect() -> None:
        if not active:
            # UIR-F06-001：切页离开时显式失效在途列表请求，避免返回后旧快照回填
            vm.invalidate_load()
            return
        await vm.load_watchlist()

    ft.use_effect(_load_effect, dependencies=[active])

    # --- 移除关注 ---
    async def _do_remove(ts_code: str) -> None:
        try:
            result = await vm.remove_from_watchlist(ts_code)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            logger.error("[WatchlistView] Remove failed: %s", DataSanitizer.sanitize_error(ex), exc_info=True)
            result = None
        page = _get_page()
        if page is not None:
            _show_mutation_toast(page, result, success_key="watchlist_removed", failure_key="watchlist_remove_failed")

    # --- 添加关注 (issue #433) ---
    async def _do_add(ts_code: str, stock_name: str, note: str, expected_note: str = "") -> None:
        try:
            result = await vm.add_to_watchlist_checked(ts_code, stock_name, note or None, expected_note=expected_note)
        except asyncio.CancelledError:
            set_add_submitting(False)
            raise
        except Exception as ex:
            logger.error("[WatchlistView] Add failed: %s", DataSanitizer.sanitize_error(ex), exc_info=True)
            result = None
        set_add_submitting(False)
        page = _get_page()
        if page is None:
            return
        # 并发变化（原备注已被改写）：本次未写入，保持对话框并重读最新原备注，不提示成功。
        if result is not None and result.status == "conflict":
            if result.message is not None:
                _show_toast(page, I18n.get(result.message.key, **result.message.params), "warning")
            await vm.load_existing_note(ts_code)
            return
        # 写入成功（含刷新失败都已在库中）才关闭对话框并清理搜索；写失败保持对话框与草稿。
        if result is not None and result.status != "failed":
            set_add_dialog_open(False)
            await vm.clear_search()
        _show_mutation_toast(page, result, success_key="watchlist_added", failure_key="watchlist_add_failed")

    def _on_add(ts_code: str, stock_name: str, note: str, expected_note: str = "") -> None:
        """WatchlistAddDialog on_add: 调度 _do_add 执行添加（结果驱动关闭/反馈）。

        F01: 不在提交前关闭对话框；提交中禁止重复确认。写失败由 _do_add 保持对话框，成功才关闭。
        R2-I13: ``expected_note`` 为用户确认时看到的原备注，写路径以 CAS 复核并发覆盖。
        """
        if add_submitting:
            return
        page = _get_page()
        if page is None:
            return
        set_add_submitting(True)
        page.run_task(_do_add, ts_code, stock_name, note, expected_note)

    def _on_add_search(keyword: str) -> None:
        """WatchlistAddDialog on_search: run_task 调度 VM.search_stocks (R16)。"""
        page = _get_page()
        if page is not None:
            page.run_task(vm.search_stocks, keyword)

    def _on_load_existing_note(ts_code: str) -> None:
        """WatchlistAddDialog on_load_existing_note: 调度 VM 按 ts_code 读取旧备注 (R16)。

        R2-I13：重复关注/改备注前必须已知原备注，读取结果经 state 回传对话框展示。
        """
        page = _get_page()
        if page is not None:
            page.run_task(vm.load_existing_note, ts_code)

    def _on_add_dialog_close() -> None:
        """WatchlistAddDialog on_close: 关闭对话框并清空搜索状态。

        F01: 写入执行中禁止手工关闭（避免已提交但未知结果被当成未写入）。
        """
        if add_submitting:
            return
        set_add_dialog_open(False)
        page = _get_page()
        if page is not None:
            page.run_task(vm.clear_search)

    def _on_open_add_dialog() -> None:
        """点击「添加关注」按钮：打开对话框。

        state setter 隐式依赖 page 上下文；page 不可用时提前返回 (参考 _on_remove).
        """
        if _get_page() is None:
            return
        set_add_dialog_open(True)

    def _on_remove(ts_code: str) -> None:
        # 弹出 ConfirmDialog 二次确认 (防误删); 实际删除在 _do_confirm_remove
        # state setter 隐式依赖 page 上下文 (内部访问 context.page);
        # page 不可用时提前返回, 避免 RuntimeError (参考 home_view._refresh_clicked 的 page guard)
        if _get_page() is None:
            return
        set_pending_remove_ts_code(ts_code)
        set_confirm_open(True)

    async def _do_open_detail(ts_code: str, stock_name: str) -> None:
        """按 ts_code 拉取详情并按需提示失败 (R2: CancelledError 必须 raise)。

        UIR-F10-002：VM 返回 ``superseded``（请求已被更新的打开动作/关闭/dispose 取代）
        时不得提示失败——仅 ``failed``（当前请求取数失败）才 toast，避免旧请求的迟到
        结果误触发当前请求的失败提示。

        UIR-F10-003：仅当详情**有效打开**（``opened``）后，才以当前 ts_code/名称向本页
        情绪 VM 发 ``select_stock``（切股时 VM 自行取消旧任务）；``failed``/``superseded``
        不发请求，避免为未展示的股票加载情绪。
        """
        try:
            result = await vm.open_stock_detail(ts_code)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            logger.error("[WatchlistView] Open detail failed: %s", DataSanitizer.sanitize_error(ex), exc_info=True)
            result = "failed"
        if result == "opened":
            sent_vm.select_stock(ts_code, stock_name)
            # D5-01：详情有效打开后加载新闻风险证据（切股时 VM 自行取消旧任务）。
            news_vm.select_stock(ts_code)
        elif result == "failed":
            page = _get_page()
            if page is not None:
                _show_toast(page, I18n.get("watchlist_detail_failed"), "error")

    def _on_view_stock(ts_code: str, stock_name: str) -> None:
        """UX-09 MAJOR-04: 行「查看」— 按 ts_code 直接打开个股详情对话框.

        不再发 ``screener:{ts_code}`` 事件到选股页过滤当前结果集（未运行策略时
        必然落到空表），改为经 VM 按代码取数后由 ``StockDetailDialog`` 渲染。
        ``stock_name`` 用于详情成功打开后驱动情绪 VM 的展示名。
        """
        page = _get_page()
        if page is None:
            return
        set_detail_from_origin(False)
        page.run_task(_do_open_detail, ts_code, stock_name)

    def _on_close_detail() -> None:
        """关闭详情：复位「来自成果定位」标注，取消新闻在途任务，再交由 VM 清空详情快照。"""
        set_detail_from_origin(False)
        news_vm.cancel()
        vm.close_stock_detail()

    def _apply_detail_request() -> None:
        """消费成果卡深链请求：序号变化才按代码打开当前资料（不关注、不写存储）。

        深链代码经 ``_parse_navigate_message`` 归一为小写，消费端 ``upper()`` 复原；
        打开失败沿用既有失败 toast（不伪装打开成功）。
        """
        if stock_detail_request is None:
            return
        code, seq = stock_detail_request
        if consumed_detail_request_seq.current == seq:
            return
        consumed_detail_request_seq.current = seq
        if not code:
            return
        page = _get_page()
        if page is None:
            return
        set_detail_from_origin(True)
        page.run_task(_do_open_detail, code.upper(), "")

    ft.use_effect(_apply_detail_request, dependencies=[stock_detail_request])

    def _do_confirm_remove() -> None:
        """ConfirmDialog on_confirm: 执行删除并关闭对话框。"""
        ts_code = pending_remove_ts_code
        set_confirm_open(False)
        set_pending_remove_ts_code("")
        page = _get_page()
        if page is not None:
            page.run_task(_do_remove, ts_code)

    def _do_cancel_remove() -> None:
        """ConfirmDialog on_cancel: 仅关闭对话框, 不执行删除。"""
        set_confirm_open(False)
        set_pending_remove_ts_code("")

    # --- ErrorState 回调 (Task 11.2) ---
    def _on_retry() -> None:
        """ErrorState on_retry: 重新加载关注列表 (R16: page.run_task 调度 async)."""
        page = _get_page()
        if page is not None:
            page.run_task(vm.load_watchlist)

    async def _on_refresh() -> None:
        """手动手势/工具栏按钮共用的刷新命令（FUP-013）。

        只重读已同步的本地关注数据（``load_watchlist`` 查询列表与 ``daily_quotes``），
        不触发选股重跑、不获取实时行情。``False`` 表示已分类失败或旧代次被取代，
        不统一报成功；``CancelledError`` 由 VM 继续向上传播。
        """
        if state.is_loading:
            return
        ok = await vm.load_watchlist()
        if not ok:
            return
        page = _get_page()
        if page is not None:
            _show_toast(page, I18n.get("watchlist_reload_done"), "success")

    def _on_reload() -> None:
        """工具栏「刷新列表」: 桌面端经已挂载 indicator 的 show() 复用刷新命令。

        桌面/Web 的鼠标拖拽不会触发 RefreshIndicator 下拉（1.1.0 说明），按钮需
        显式调用 ``show()``；列表为空时 indicator 未挂载，退回直接执行同一命令。
        加载中禁止重复触发，避免并发请求互相覆盖同一代次结果。
        """
        if state.is_loading:
            return
        page = _get_page()
        if page is None:
            return
        indicator = indicator_holder.current
        if indicator is not None:
            page.run_task(indicator.show)
        else:
            page.run_task(_on_refresh)

    # --- 渲染 ---
    # Task 11.2: 完全失败 (rows 空 + load_error 非空) → ErrorState 替换 body;
    # 部分失败 (rows 非空 + load_error 非空) → 保留 error_banner (不丢失已加载列表)
    has_complete_failure = state.load_error is not None and not state.watchlist_rows

    # 每次渲染重建 indicator；非列表态（加载/失败/空）置空，按钮退回直接执行命令。
    indicator_holder.current = None

    if state.is_loading:
        body = LoadingState()
    elif has_complete_failure:
        body = ErrorState(
            icon=ft.Icons.ERROR_OUTLINE,
            title=I18n.get("error_state_load_failed_title"),
            message=I18n.get("error_state_load_failed_message"),
            detail=state.load_error_detail,
            on_retry=_on_retry,
            retry_text=I18n.get("common_retry"),
            cta_url=GITHUB_ISSUES_URL,  # Flet 1.0.x 客户端动作 OpenUrl (见 state_views.ErrorState)
            cta_text=I18n.get("error_state_contact_support"),
            cta_icon=ft.Icons.FEEDBACK,  # UX-03 (P2-09): 反馈问题语义匹配
        )
    elif not state.watchlist_rows:
        body = EmptyState(
            icon=ft.Icons.STAR_BORDER,
            title=I18n.get("watchlist_empty_title"),
            message=I18n.get("watchlist_empty_message"),
        )
    else:
        # FUP-013: 下拉手势仅在触屏生效；桌面/Web 由工具栏按钮经 show() 触发同一命令。
        watch_rows: list[ft.Control] = [
            _build_watchlist_row(row, _on_remove, _on_view_stock) for row in state.watchlist_rows
        ]
        # 超过 50 行时切换为按需构建的 ListView（虚拟化），避免一次性构建全部行；
        # 行高随备注行数变化，故不设固定 item_extent（设置错误固定高度会裁切内容）。
        rows_control: ft.Control = (
            ft.ListView(
                controls=watch_rows,
                expand=True,
                spacing=4,
                build_controls_on_demand=not is_e2e_mode(),
            )
            if len(watch_rows) > 50
            else ft.Column(
                watch_rows,
                scroll=ft.ScrollMode.AUTO,
                expand=True,
                spacing=4,
            )
        )
        refresh_indicator = RefreshIndicator(
            content=rows_control,
            on_refresh=_on_refresh,
            tooltip=I18n.get("watchlist_reload_tooltip"),
            expand=True,
        )
        indicator_holder.current = refresh_indicator
        body = refresh_indicator

    # 部分失败时保留 error_banner (rows 非空 + load_error 非空)
    error_banner = None
    if state.load_error is not None and state.watchlist_rows:
        error_banner = ft.Container(
            content=ft.Text(
                I18n.get(state.load_error.key, **state.load_error.params),
                color=AppColors.ERROR,
                size=AppStyles.FONT_SIZE_BODY_SM,
            ),
            padding=ft.Padding.all(8),
            bgcolor=AppColors.SURFACE_VARIANT,
            border_radius=8,
        )

    content_controls: list[ft.Control] = []
    if error_banner is not None:
        content_controls.append(error_banner)
    content_controls.append(body)

    # pending 行的显示名 (stock_name 优先, 空则用 ts_code, 与 _build_watchlist_row 一致)
    pending_name = pending_remove_ts_code
    for _r in state.watchlist_rows:
        if _r.ts_code == pending_remove_ts_code:
            pending_name = _r.stock_name or _r.ts_code
            break

    # UX-09 MAJOR-04: 详情数据就绪时才渲染 StockDetailDialog。关闭时 VM 清空
    # detail_stock_data → 组件从控件树移除；再次打开为全新实例（open_ 初值正确），
    # 与 ScreenerView 的 `detail_dialog_data is None → 返回 None` 既有范式一致。
    def _on_detail_research(stock_data: dict) -> None:
        """关注个股 → 准备研究草稿（只准备不发送；无 ts_code 时不发起）。"""

        if on_start_research is None:
            return
        raw = stock_data.get("_raw") if isinstance(stock_data, Mapping) else None
        source = raw if isinstance(raw, Mapping) else stock_data
        ts_code = source.get("ts_code")
        if not isinstance(ts_code, str) or not ts_code:
            return
        name = source.get("name") or source.get("stock_name")
        display = f"{name} ({ts_code})" if isinstance(name, str) and name else ts_code
        summary: list[tuple[str, str]] = [("ts_code", ts_code)]
        if isinstance(name, str) and name:
            summary.append(("name", name))
        for key in ("price", "pct_chg", "ai_score", "trade_date"):
            value = source.get(key)
            if value is None or str(value) == "" or (isinstance(value, float) and math.isnan(value)):
                continue
            summary.append((key, str(value)))
        # 可得时点取用户看到该详情时的抓取时刻（保守：不声称更早可得，R24）。
        captured_at = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        on_start_research(
            BusinessResearchRequest(
                source_module="watchlist",
                object_kind=OBJECT_KIND_STOCK,
                object_id=ts_code,
                display_name=display,
                summary=tuple(summary),
                available_at=captured_at,
            )
        )

    detail_dialog: ft.Control | None = None
    if state.detail_stock_data is not None:
        detail_dialog = StockDetailDialog(
            stock_data=dict(state.detail_stock_data),
            data_processor=vm.detail_service,
            page=_get_page(),
            open_state=True,
            on_close=_on_close_detail,
            # 深链打开时标注「当前资料」（与研究冻结的历史依据不同）；普通打开不传。
            context_note=(I18n.get("agent_research_artifact_view_current_stock_note") if detail_from_origin else None),
            # UIR-F10-003：FR-UX-007 情绪柱——与选股宿主同源接线（state + 选日 + 取消）。
            # 关闭时 StockDetailDialog._close 调 sentiment_on_cancel 取消在途任务。
            sentiment_state=sent_state,
            sentiment_on_select_day=sent_vm.select_day,
            sentiment_on_cancel=sent_vm.cancel,
            # D5-01：新闻风险洞察区（与 screener_view 同源接线）。
            news_state=nis_state,
            news_on_generate=news_vm.generate,
            news_on_retry=news_vm.retry,
            news_on_cancel=news_vm.cancel,
            on_start_research=_on_detail_research if on_start_research is not None else None,
        )

    return ft.Container(
        content=ft.Column(
            [
                ft.Row(
                    [
                        ft.Text(
                            I18n.get("watchlist_title"),
                            size=AppStyles.FONT_SIZE_XL,
                            weight=ft.FontWeight.BOLD,
                            color=AppColors.TEXT_PRIMARY,
                        ),
                        ft.Container(expand=True),
                        anchored(
                            EIDS.WATCHLIST.RELOAD_BUTTON,
                            ft.OutlinedButton(
                                content=I18n.get("watchlist_reload"),
                                icon=ft.Icons.REFRESH,
                                disabled=state.is_loading,
                                tooltip=I18n.get("watchlist_reload_tooltip"),
                                on_click=safe_on_click(lambda _e: _on_reload()),
                                style=AppStyles.outline_button(),
                            ),
                        ),
                        ft.OutlinedButton(
                            content=I18n.get("watchlist_add"),
                            icon=ft.Icons.ADD,
                            on_click=safe_on_click(lambda _e: _on_open_add_dialog()),
                            style=AppStyles.outline_button(),
                        ),
                    ],
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                ft.Divider(height=1, color=AppColors.DIVIDER),
                ft.Container(content=ft.Column(content_controls, expand=True, spacing=8), expand=True),
                ConfirmDialog(
                    open_state=confirm_open,
                    title=I18n.get("watchlist_confirm_remove_title"),
                    body=I18n.get("watchlist_confirm_remove_body", name=pending_name),
                    on_confirm=_do_confirm_remove,
                    on_cancel=_do_cancel_remove,
                    confirm_text=I18n.get("common_confirm"),
                    cancel_text=I18n.get("common_cancel"),
                    # 移除自选为不可逆删除操作 → 危险色 (MINOR-05)
                    destructive=True,
                ),
                WatchlistAddDialog(
                    open_state=add_dialog_open,
                    search_results=state.search_results,
                    is_searching=state.is_searching,
                    search_error=state.search_error,
                    is_submitting=add_submitting,
                    existing_note=state.existing_note,
                    on_search=_on_add_search,
                    on_load_existing_note=_on_load_existing_note,
                    on_add=_on_add,
                    on_close=_on_add_dialog_close,
                ),
                *([detail_dialog] if detail_dialog is not None else []),
            ],
            expand=True,
            spacing=12,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        ),
        **AppStyles.dashboard_card(padding=AppStyles.SPACING_LG),
        expand=True,
    )
