"""watchlist_view 单元测试 (FR-UX-004, Task 4.2).

测试策略（参考 test_home_view.py / test_task_center_view.py 范式）：
- 纯函数：``_get_page`` / ``_show_toast`` / ``_build_watchlist_row`` 直接单测
- 组件运行时：``make_component`` + ``run_mount_effects`` + ``render_once`` 驱动声明式组件
- FakeViewModel：满足 ``use_viewmodel`` 契约（state/subscribe/dispose），不依赖真实 CacheManager
- R2 红线：CancelledError 必须 raise（不吞没）
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import replace
from types import MappingProxyType
from typing import Any
from unittest.mock import MagicMock

import flet as ft
import pytest
from flet.components.component import Component

from ui.components.stock_detail_dialog import _build_title
from ui.viewmodels import Message
from ui.viewmodels.news_insight_types import NewsInsightState
from ui.viewmodels.sentiment_index_types import SentimentIndexState
from ui.viewmodels.watchlist_view_model import (
    DetailOpenResult,
    WatchlistMutationResult,
    WatchlistRow,
    WatchlistState,
)
from ui.views.watchlist_view import (
    GITHUB_ISSUES_URL,
    WatchlistView,
    _build_watchlist_row,
    _get_page,
    _show_toast,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# FakeViewModel
# ---------------------------------------------------------------------------


class _FakeWatchlistViewModel:
    """满足 use_viewmodel 契约的 fake VM。"""

    def __init__(self, state: WatchlistState | None = None) -> None:
        self._state: WatchlistState = state or WatchlistState()
        self._subscribers: list[Any] = []
        self.dispose_called: bool = False
        self.subscribe_called: bool = False
        self.method_calls: list[tuple[str, dict[str, Any]]] = []
        # F01 结果契约：默认写操作成功且刷新成功（applied）；测试可按需覆盖。
        self.load_result: bool = True
        self.add_result: WatchlistMutationResult = WatchlistMutationResult("applied")
        self.remove_result: WatchlistMutationResult = WatchlistMutationResult("applied")
        # View 渲染详情对话框时读取 vm.detail_service 作为 data_processor（duck-typed）。
        self.detail_service: Any = MagicMock(name="StockDetailService")
        # UIR-F10-002: 可覆盖详情请求返回结果（None=按行推导 opened/failed）。
        self.detail_open_result: DetailOpenResult | None = None

    @property
    def state(self) -> WatchlistState:
        return self._state

    def subscribe(self, callback: Any) -> Any:
        self.subscribe_called = True
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe

    def _notify(self) -> None:
        for cb in self._subscribers:
            cb(self._state)

    def _set_state(self, **changes: Any) -> None:
        self._state = replace(self._state, **changes)
        self._notify()

    def dispose(self) -> None:
        self.dispose_called = True
        self._subscribers.clear()

    async def load_watchlist(self) -> bool:
        self.method_calls.append(("load_watchlist", {}))
        return self.load_result

    def invalidate_load(self) -> None:
        self.method_calls.append(("invalidate_load", {}))

    async def remove_from_watchlist(self, ts_code: str) -> WatchlistMutationResult:
        self.method_calls.append(("remove_from_watchlist", {"ts_code": ts_code}))
        return self.remove_result

    async def add_to_watchlist(self, ts_code: str, stock_name: str, note: str | None = None) -> WatchlistMutationResult:
        self.method_calls.append(("add_to_watchlist", {"ts_code": ts_code, "stock_name": stock_name, "note": note}))
        return self.add_result

    async def add_to_watchlist_checked(
        self,
        ts_code: str,
        stock_name: str,
        note: str | None,
        *,
        expected_note: str,
    ) -> WatchlistMutationResult:
        """R2-I13: CAS 写路径；记录与 add_to_watchlist 同口径供现有断言复用。"""
        self.method_calls.append(("add_to_watchlist", {"ts_code": ts_code, "stock_name": stock_name, "note": note}))
        return self.add_result

    async def search_stocks(self, keyword: str) -> None:
        self.method_calls.append(("search_stocks", {"keyword": keyword}))

    async def load_existing_note(self, ts_code: str) -> None:
        """R2-I13：按 ts_code 读取已有备注（对话框打开期间的影响告知）。"""
        self.method_calls.append(("load_existing_note", {"ts_code": ts_code}))

    async def clear_search(self) -> None:
        self.method_calls.append(("clear_search", {}))

    async def open_stock_detail(self, ts_code: str) -> DetailOpenResult:
        """UX-09 MAJOR-04: 模拟按代码取数成功并写入详情快照（name 回退行内股票名）。

        UIR-F10-002: 返回三态结果；``detail_open_result`` 可覆盖以模拟 ``superseded``。
        """
        self.method_calls.append(("open_stock_detail", {"ts_code": ts_code}))
        if self.detail_open_result is not None:
            return self.detail_open_result
        row = next((r for r in self._state.watchlist_rows if r.ts_code == ts_code), None)
        if row is None or not ts_code:
            return "failed"
        self._set_state(
            detail_stock_data=MappingProxyType({"ts_code": ts_code, "name": row.stock_name or ts_code, "close": 12.34})
        )
        return "opened"

    def close_stock_detail(self) -> None:
        self.method_calls.append(("close_stock_detail", {}))
        self._set_state(detail_stock_data=None)


class _FakeSentimentViewModel:
    """满足 ``use_viewmodel`` 契约的 fake 情绪 VM（UIR-F10-003，不加载真实服务）。"""

    def __init__(self) -> None:
        self._state: SentimentIndexState = SentimentIndexState()
        self._subscribers: list[Any] = []
        self.dispose_called: bool = False
        self.select_stock_calls: list[tuple[str | None, str | None]] = []
        self.select_day_calls: list[Any] = []
        self.cancel_calls: int = 0

    @property
    def state(self) -> SentimentIndexState:
        return self._state

    def subscribe(self, callback: Any) -> Any:
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe

    def select_stock(self, ts_code: str | None, stock_name: str | None = None) -> None:
        self.select_stock_calls.append((ts_code, stock_name))

    def select_day(self, day: Any) -> None:
        self.select_day_calls.append(day)

    def cancel(self) -> None:
        self.cancel_calls += 1

    def dispose(self) -> None:
        self.dispose_called = True
        self._subscribers.clear()


class _FakeNewsInsightViewModel:
    """满足 ``use_viewmodel`` 契约的 fake 新闻风险 VM（D5-01，不加载真实服务）。"""

    def __init__(self) -> None:
        self._state: NewsInsightState = NewsInsightState()
        self._subscribers: list[Any] = []
        self.dispose_called: bool = False
        self.select_stock_calls: list[tuple[str | None, str | None]] = []
        self.generate_calls: int = 0
        self.retry_calls: int = 0
        self.cancel_calls: int = 0

    @property
    def state(self) -> NewsInsightState:
        return self._state

    def subscribe(self, callback: Any) -> Any:
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe

    def select_stock(self, ts_code: str | None, stock_name: str | None = None) -> None:
        self.select_stock_calls.append((ts_code, stock_name))

    def generate(self) -> None:
        self.generate_calls += 1

    def retry(self) -> None:
        self.retry_calls += 1

    def cancel(self) -> None:
        self.cancel_calls += 1

    def dispose(self) -> None:
        self.dispose_called = True
        self._subscribers.clear()


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------


def _make_row(
    ts_code: str = "000001.SZ",
    stock_name: str = "平安银行",
    added_at: str = "2026-07-29",
    note: str = "",
    latest_close: float | None = None,
    pct_chg: float | None = None,
    ai_score: float | None = None,
) -> WatchlistRow:
    return WatchlistRow(
        ts_code=ts_code,
        stock_name=stock_name,
        added_at=added_at,
        note=note,
        latest_close=latest_close,
        pct_chg=pct_chg,
        ai_score=ai_score,
    )


def _collect_all_controls(root: ft.Control | None) -> list[ft.Control]:
    """深度优先遍历控件树（参考 test_task_center_view._collect_all_controls）。"""
    from flet.components.component import Component

    if root is None or not isinstance(root, (ft.Control, Component)):
        return []
    result: list[ft.Control] = [root]

    if isinstance(root, Component):
        try:
            from tests.unit.ui.component_renderer import render_once

            root._state.mounted = True
            rendered = render_once(root)
            result.extend(_collect_all_controls(rendered))
        except Exception:
            pass
    for attr in ("controls", "items", "tabs"):
        children = getattr(root, attr, None)
        if isinstance(children, list):
            for child in children:
                if child is not None:
                    result.extend(_collect_all_controls(child))
    content = getattr(root, "content", None)
    if isinstance(content, ft.Control):
        result.extend(_collect_all_controls(content))
    return result


def _find_component_by_fn_name(root: Any, fn_name: str) -> Component | None:
    """在渲染树中按 fn.__name__ 查找 Component (子组件未展开时的定位)."""
    visited: set[int] = set()

    def _walk(c: Any) -> Component | None:
        if c is None or id(c) in visited:
            return None
        visited.add(id(c))
        if isinstance(c, Component):
            if getattr(c.fn, "__name__", "") == fn_name:
                return c
            for v in list(c.args) + list(c.kwargs.values()):
                result = _walk(v)
                if result is not None:
                    return result
        elif isinstance(c, list):
            for x in c:
                result = _walk(x)
                if result is not None:
                    return result
        elif isinstance(c, ft.Control):
            for attr in ("controls", "items", "tabs", "content"):
                children = getattr(c, attr, None)
                if isinstance(children, list):
                    for x in children:
                        result = _walk(x)
                        if result is not None:
                            return result
                elif children is not None:
                    result = _walk(children)
                    if result is not None:
                        return result
        return None

    return _walk(root)


def _click_icon_button(button: ft.IconButton) -> None:
    """触发 IconButton.on_click 回调（on_click 类型为 Optional[Callable]，需 None-guard 满足 pyright）。"""
    assert button.on_click is not None
    button.on_click(MagicMock())  # type: ignore[call-issue]  # [reason: Flet on_click Union 含 0 参分支，pyright 推断为 0 参，运行时接收 ControlEvent]


def _rerender(component: Any) -> Any:
    """重新渲染组件 (声明式范式下 set_state 后需手动 render_once 让闭包捕获新 state)。

    参考 tests/unit/ui/views/settings_tabs/test_ai_brain_tab.py:_rerender。
    """
    from tests.unit.ui.component_renderer import render_once

    return render_once(component)


# ---------------------------------------------------------------------------
# 纯函数测试
# ---------------------------------------------------------------------------


class TestGetPage:
    def test_returns_none_outside_render_context(self) -> None:
        result = _get_page()
        assert result is None

    def test_returns_page_in_render_context(self) -> None:
        from flet.controls.context import _context_page
        from tests.unit.ui.component_renderer import FakePage

        fake_page = FakePage()
        token = _context_page.set(fake_page)
        try:
            result = _get_page()
            assert result is fake_page
        finally:
            _context_page.reset(token)


class TestShowToast:
    def test_calls_toast_show(self) -> None:
        page = MagicMock()
        _show_toast(page, "test message", "success")
        page.toast.show.assert_called_once_with("test message", "success")

    def test_default_msg_type_is_info(self) -> None:
        page = MagicMock()
        _show_toast(page, "msg")
        page.toast.show.assert_called_once_with("msg", "info")


class TestBuildWatchlistRow:
    def test_row_has_stable_business_key(self) -> None:
        """P2-03: 行使用 ts_code 作为稳定 key，列表 diff 不因位置变化重建。"""
        row = _make_row(ts_code="600519.SH")
        container = _build_watchlist_row(row, MagicMock())
        assert container.key == "wl_600519.SH"

    def test_with_note(self) -> None:
        row = _make_row(note="重点关注")
        on_remove = MagicMock()
        container = _build_watchlist_row(row, on_remove)
        assert isinstance(container, ft.Container)
        # 验证回调绑定
        row_content = container.content
        assert isinstance(row_content, ft.Row)
        # 找到 IconButton 并触发回调
        icon_buttons = [c for c in row_content.controls if isinstance(c, ft.IconButton)]
        assert len(icon_buttons) == 1
        _click_icon_button(icon_buttons[0])
        on_remove.assert_called_once_with("000001.SZ")

    def test_without_note(self) -> None:
        row = _make_row(note="")
        on_remove = MagicMock()
        container = _build_watchlist_row(row, on_remove)
        # 验证不渲染备注 Text（只有名称 + 子标题 2 个 Text）
        texts = _collect_all_controls(container)
        text_values = [getattr(t, "value", "") for t in texts if isinstance(t, ft.Text)]
        assert "重点关注" not in text_values

    def test_empty_stock_name_uses_ts_code(self) -> None:
        row = _make_row(stock_name="")
        on_remove = MagicMock()
        container = _build_watchlist_row(row, on_remove)
        texts = _collect_all_controls(container)
        text_values = [getattr(t, "value", "") for t in texts if isinstance(t, ft.Text)]
        # stock_name 为空时 name = row.ts_code
        assert "000001.SZ" in text_values

    def test_with_added_at(self) -> None:
        row = _make_row(added_at="2026-01-15")
        on_remove = MagicMock()
        container = _build_watchlist_row(row, on_remove)
        texts = _collect_all_controls(container)
        text_values = [getattr(t, "value", "") for t in texts if isinstance(t, ft.Text)]
        # 子标题包含 ts_code + added_at
        assert any("000001.SZ" in v and "2026-01-15" in v for v in text_values)

    def test_without_added_at(self) -> None:
        row = _make_row(added_at="")
        on_remove = MagicMock()
        container = _build_watchlist_row(row, on_remove)
        texts = _collect_all_controls(container)
        text_values = [getattr(t, "value", "") for t in texts if isinstance(t, ft.Text)]
        # 子标题只有 ts_code
        sub_texts = [v for v in text_values if "000001.SZ" in v]
        assert any(v.strip() == "000001.SZ" for v in sub_texts)

    def test_watchlist_row_renders_view_button(self) -> None:
        """UX-04: on_view 传入时渲染 SEARCH_OUTLINED 查看按钮 (删除按钮前), 回调绑定 ts_code + 展示名."""
        row = _make_row()
        on_remove = MagicMock()
        on_view = MagicMock()
        container = _build_watchlist_row(row, on_remove, on_view)
        row_content = container.content
        assert isinstance(row_content, ft.Row)
        icon_buttons = [c for c in row_content.controls if isinstance(c, ft.IconButton)]
        assert len(icon_buttons) == 2, "应含查看和删除两个按钮"
        view_button = icon_buttons[0]
        assert view_button.icon == ft.Icons.SEARCH_OUTLINED
        _click_icon_button(view_button)
        # UIR-F10-003: 回调携带 (ts_code, 展示名) 以驱动情绪 VM
        on_view.assert_called_once_with("000001.SZ", "平安银行")

    def test_build_row_without_on_view_no_button(self) -> None:
        """UX-04: on_view=None (默认) → 无查看按钮, 仅删除按钮 (位置参数兼容守护)."""
        row = _make_row()
        on_remove = MagicMock()
        container = _build_watchlist_row(row, on_remove)
        row_content = container.content
        icon_buttons = [c for c in row_content.controls if isinstance(c, ft.IconButton)]
        assert len(icon_buttons) == 1
        assert icon_buttons[0].icon == ft.Icons.DELETE_OUTLINE
        assert not any(b.icon == ft.Icons.SEARCH_OUTLINED for b in icon_buttons)

    def test_row_renders_quote_columns(self) -> None:
        """UX-09 MAJOR-04: 行内渲染最新价 / 涨跌幅 / AI 评分三列."""
        row = _make_row(latest_close=12.34, pct_chg=1.5, ai_score=85.0)
        container = _build_watchlist_row(row, MagicMock())
        texts = _collect_all_controls(container)
        text_values = [getattr(t, "value", "") for t in texts if isinstance(t, ft.Text)]
        assert "12.34" in text_values
        assert "+1.50%" in text_values
        assert "85" in text_values

    def test_row_missing_quotes_show_dash_placeholder(self) -> None:
        """DoD: 自选行行情列缺失值显示「—」（R21：不得用 0 / 0.00% 伪装缺失）."""
        row = _make_row(latest_close=None, pct_chg=None, ai_score=None)
        container = _build_watchlist_row(row, MagicMock())
        texts = _collect_all_controls(container)
        text_values = [getattr(t, "value", "") for t in texts if isinstance(t, ft.Text)]
        assert text_values.count("—") == 3
        assert "0.00" not in text_values
        assert "0.00%" not in text_values

    def test_row_negative_pct_has_no_plus_sign(self) -> None:
        """涨跌幅为负时不带正号（与详情框口径一致）."""
        row = _make_row(pct_chg=-2.0)
        container = _build_watchlist_row(row, MagicMock())
        texts = _collect_all_controls(container)
        text_values = [getattr(t, "value", "") for t in texts if isinstance(t, ft.Text)]
        assert "-2.00%" in text_values


# ---------------------------------------------------------------------------
# 组件运行时测试
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_watchlist_vm(monkeypatch):
    """注入 FakeWatchlistViewModel 替代真实 VM, 并 Mock ConfirmDialog 捕获 on_confirm/on_cancel 回调。

    Mock ConfirmDialog 模式参考 test_ai_brain_tab.py (P1-4 批次 2):
    open_state=True 时捕获 on_confirm/on_cancel, 供测试手动触发确认/取消流程。
    """
    import ui.views.watchlist_view as watchlist_view_module

    fake_vm = _FakeWatchlistViewModel()
    monkeypatch.setattr(watchlist_view_module, "WatchlistViewModel", lambda: fake_vm)

    # Mock ConfirmDialog: 捕获 on_confirm/on_cancel 回调 (open_state=True 时)
    captured_callbacks: dict[str, Any] = {}

    def _fake_confirm_dialog(**kwargs: Any) -> Any:
        if kwargs.get("open_state"):
            captured_callbacks["on_confirm"] = kwargs.get("on_confirm")
            captured_callbacks["on_cancel"] = kwargs.get("on_cancel")
        return MagicMock(name="ConfirmDialog")

    monkeypatch.setattr(watchlist_view_module, "ConfirmDialog", _fake_confirm_dialog)
    fake_vm.captured_callbacks = captured_callbacks  # type: ignore[attr-defined]  # [reason: 测试桩动态挂载捕获 dict, 非 VM 契约属性]

    # Mock WatchlistAddDialog: 捕获 on_add/on_search/on_close 回调 (open_state=True 时)
    captured_add_callbacks: dict[str, Any] = {}
    add_dialog_calls: list[dict[str, Any]] = []

    def _fake_add_dialog(**kwargs: Any) -> Any:
        # 记录每次渲染的 kwargs（供 F01 断言 open_state / is_submitting）
        add_dialog_calls.append(dict(kwargs))
        if kwargs.get("open_state"):
            captured_add_callbacks["on_add"] = kwargs.get("on_add")
            captured_add_callbacks["on_search"] = kwargs.get("on_search")
            captured_add_callbacks["on_close"] = kwargs.get("on_close")
            captured_add_callbacks["on_load_existing_note"] = kwargs.get("on_load_existing_note")
        return MagicMock(name="WatchlistAddDialog")

    monkeypatch.setattr(watchlist_view_module, "WatchlistAddDialog", _fake_add_dialog)
    fake_vm.captured_add_callbacks = captured_add_callbacks  # type: ignore[attr-defined]  # [reason: 测试桩动态挂载捕获 dict, 非 VM 契约属性]
    fake_vm.add_dialog_calls = add_dialog_calls  # type: ignore[attr-defined]  # [reason: 测试桩动态挂载捕获 list, 非 VM 契约属性]

    # Mock StockDetailDialog: 捕获 stock_data/open_state 等 kwargs (UX-09 MAJOR-04)
    captured_detail_kwargs: dict[str, Any] = {}

    def _fake_detail_dialog(**kwargs: Any) -> Any:
        captured_detail_kwargs.clear()
        captured_detail_kwargs.update(kwargs)
        return MagicMock(name="StockDetailDialog")

    monkeypatch.setattr(watchlist_view_module, "StockDetailDialog", _fake_detail_dialog)
    fake_vm.captured_detail_kwargs = captured_detail_kwargs  # type: ignore[attr-defined]  # [reason: 测试桩动态挂载捕获 dict, 非 VM 契约属性]

    # UIR-F10-003: 注入 fake 情绪 VM，替代真实 SentimentIndexViewModel（避免触发真实取数服务）。
    fake_sent_vm = _FakeSentimentViewModel()
    monkeypatch.setattr(watchlist_view_module, "SentimentIndexViewModel", lambda: fake_sent_vm)
    fake_vm.fake_sent_vm = fake_sent_vm  # type: ignore[attr-defined]  # [reason: 测试桩动态挂载 fake 情绪 VM, 非 VM 契约属性]

    # D5-01: 注入 fake 新闻风险 VM，替代真实 NewsInsightViewModel（避免触发真实取数服务）。
    fake_news_vm = _FakeNewsInsightViewModel()
    monkeypatch.setattr(watchlist_view_module, "NewsInsightViewModel", lambda: fake_news_vm)
    fake_vm.fake_news_vm = fake_news_vm  # type: ignore[attr-defined]  # [reason: 测试桩动态挂载 fake 新闻 VM, 非 VM 契约属性]

    return fake_vm


@pytest.fixture
def mock_i18n_for_view(monkeypatch):
    """Mock I18n.get 返回 key 本身（不依赖 locale 文件）。"""
    mock_i18n = MagicMock()
    mock_i18n.get.side_effect = lambda key, *a, **kw: key
    monkeypatch.setattr("ui.views.watchlist_view.I18n", mock_i18n)
    return mock_i18n


class TestWatchlistViewRendering:
    """测试 WatchlistView 渲染分支（loading/empty/list/error）。"""

    def test_renders_loading_state(self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state):
        from tests.unit.ui.component_renderer import make_component, render_once

        mock_watchlist_vm._state = WatchlistState(is_loading=True)
        component = make_component(WatchlistView, active=True)
        # run_mount_effects 会触发 _load_effect（调用 vm.load_watchlist）
        # 但 loading state 已预设，load_watchlist 是 no-op
        from tests.unit.ui.component_renderer import run_mount_effects

        run_mount_effects(component)
        result = render_once(component)

        controls = _collect_all_controls(result)
        assert any(isinstance(c, ft.ProgressRing) for c in controls)

    def test_renders_empty_state(self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state):
        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        mock_watchlist_vm._state = WatchlistState(
            watchlist_rows=(),
            is_loading=False,
            load_error=None,
        )
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        result = render_once(component)

        controls = _collect_all_controls(result)
        # EmptyState 被 Renderer 作为子组件渲染（日志可见 _render_component 调用）
        # 验证不渲染 loading（ProgressRing）和 list（STAR_OUTLINED）状态
        assert not any(isinstance(c, ft.ProgressRing) for c in controls)
        assert not any(isinstance(c, ft.Icon) and getattr(c, "icon", None) == ft.Icons.STAR_OUTLINED for c in controls)

    def test_renders_list_with_rows(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        result = render_once(component)

        controls = _collect_all_controls(result)
        # 列表渲染时应含 STAR_OUTLINED icon（非 STAR_BORDER empty state）
        assert any(isinstance(c, ft.Icon) and getattr(c, "icon", None) == ft.Icons.STAR_OUTLINED for c in controls)
        # 不应渲染 empty state icon
        assert not any(isinstance(c, ft.Icon) and getattr(c, "icon", None) == ft.Icons.STAR_BORDER for c in controls)

    def test_renders_error_state_on_complete_failure(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """Task 11.2: 完全失败 (rows 空 + load_error 非空) → ErrorState 替换 body."""
        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        from ui.viewmodels import Message

        mock_watchlist_vm._state = WatchlistState(
            load_error=Message("watchlist_load_failed", {}),
            load_error_detail="sanitized error detail",
            is_loading=False,
            watchlist_rows=(),
        )
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        result = render_once(component)

        # ErrorState 作为子组件渲染 (Component 未展开, 通过 fn name 定位)
        error_state = _find_component_by_fn_name(result, "ErrorState")
        assert error_state is not None
        # 验证 detail 参数传递
        assert error_state.kwargs.get("detail") == "sanitized error detail"
        # UX-03 (P2-09): 反馈问题 CTA 图标语义匹配 (不再固定 SETTINGS 误导)
        assert error_state.kwargs.get("cta_icon") == ft.Icons.FEEDBACK
        # 不渲染 EmptyState (无 EmptyState Component)
        empty_state = _find_component_by_fn_name(result, "EmptyState")
        assert empty_state is None

    def test_renders_error_banner_on_partial_failure(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """Task 11.2: 部分失败 (rows 非空 + load_error 非空) → 保留 error_banner + 列表."""
        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        from ui.viewmodels import Message

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(
            load_error=Message("watchlist_load_failed", {}),
            is_loading=False,
            watchlist_rows=rows,
        )
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        result = render_once(component)

        controls = _collect_all_controls(result)
        # 保留 error_banner (含 error key 的 Text)
        texts = [c for c in controls if isinstance(c, ft.Text)]
        assert any(getattr(t, "value", "") == "watchlist_load_failed" for t in texts)
        # 保留列表 (STAR_OUTLINED icon)
        assert any(isinstance(c, ft.Icon) and getattr(c, "icon", None) == ft.Icons.STAR_OUTLINED for c in controls)
        # 不渲染 ErrorState (无 ErrorState Component)
        error_state = _find_component_by_fn_name(result, "ErrorState")
        assert error_state is None


class TestWatchlistViewErrorStateCallbacks:
    """Task 11.2: ErrorState on_retry / on_cta 回调测试."""

    def test_on_retry_calls_vm_load_watchlist(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """on_retry 回调通过 page.run_task 调度 vm.load_watchlist."""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        from ui.viewmodels import Message

        mock_watchlist_vm._state = WatchlistState(
            load_error=Message("watchlist_load_failed", {}),
            is_loading=False,
            watchlist_rows=(),
        )
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = MagicMock(return_value=MagicMock())  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        # 定位 ErrorState Component, 提取 on_retry 回调
        error_state = _find_component_by_fn_name(result, "ErrorState")
        assert error_state is not None
        on_retry = error_state.kwargs.get("on_retry")
        assert on_retry is not None

        # 重置 mock (过滤 mount 时 load_watchlist 的调用)
        mock_watchlist_vm.method_calls.clear()
        page.run_task.reset_mock()

        # 触发 on_retry
        on_retry()

        # page.run_task 被调用, 传入 vm.load_watchlist
        assert page.run_task.call_args.args[0] == mock_watchlist_vm.load_watchlist

    def test_error_state_cta_uses_openurl_client_action(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """反馈到 GitHub Issues 的 CTA 采用 Flet 1.0.x 声明式客户端动作.

        旧实现经 async wrapper + page.run_task 调度 page.launch_url; 1.0.x 改用
        ``action=ft.OpenUrl`` 在客户端手势内直接打开 URL (见 state_views.ErrorState),
        测试改为验证 ErrorState 收到 ``cta_url`` (OpenUrl) 而非 ``on_cta`` 回调。
        """
        from tests.unit.ui.component_renderer import (
            make_component,
            render_once,
            run_mount_effects,
        )

        from ui.viewmodels import Message

        mock_watchlist_vm._state = WatchlistState(
            load_error=Message("watchlist_load_failed", {}),
            is_loading=False,
            watchlist_rows=(),
        )
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        result = render_once(component)

        # 定位 ErrorState Component, 提取 CTA 参数
        error_state = _find_component_by_fn_name(result, "ErrorState")
        assert error_state is not None
        assert error_state.kwargs.get("cta_url") == GITHUB_ISSUES_URL
        assert error_state.kwargs.get("on_cta") is None

    def test_on_retry_no_page_does_not_crash(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """page 为 None 时 on_retry 不应 crash (_get_page 返回 None 保护)."""
        from flet.controls.context import _context_page

        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        from ui.viewmodels import Message

        mock_watchlist_vm._state = WatchlistState(
            load_error=Message("watchlist_load_failed", {}),
            is_loading=False,
            watchlist_rows=(),
        )
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        _context_page.set(None)
        result = render_once(component)

        error_state = _find_component_by_fn_name(result, "ErrorState")
        assert error_state is not None  # noqa: weak-assertion no-crash 测试无显式终态断言, 此为 on_retry() 调用前置 sanity check
        on_retry = error_state.kwargs.get("on_retry")
        assert on_retry is not None  # noqa: weak-assertion no-crash 测试无显式终态断言, 此为 on_retry() 调用前置 sanity check
        # 触发 on_retry 不应抛异常 (page 为 None)
        on_retry()


class TestWatchlistViewViewStock:
    """UX-09 MAJOR-04: 行「查看」按 ts_code 直接打开个股详情（不依赖选股结果集）."""

    def test_view_button_opens_detail_dialog_for_stock(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """DoD: 未运行任何策略时点「查看」→ 详情对话框打开且标题为该股名称.

        旧实现发 ``screener:{ts_code}`` 到选股页过滤**当前选股结果**，未运行策略时
        必然落空；新实现经 VM 按 ts_code 取数并由 ``StockDetailDialog`` 渲染。
        """
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        assert len(view_buttons) == 1, "列表行应渲染查看按钮"
        # tooltip 为 i18n key (mock_i18n_for_view 返回 key 本身)
        assert view_buttons[0].tooltip == "watchlist_view_stock"

        _click_icon_button(view_buttons[0])

        # 按 ts_code 取数（与选股结果集无关）
        assert ("open_stock_detail", {"ts_code": "000001.SZ"}) in mock_watchlist_vm.method_calls
        # 重渲染 → 详情对话框以 open_state=True 渲染
        _rerender(component)
        kwargs = mock_watchlist_vm.captured_detail_kwargs
        assert kwargs.get("open_state") is True
        stock_data = kwargs.get("stock_data")
        assert stock_data is not None
        # 对话框标题即该股名称（_build_title 为对话框标题唯一正本）
        title = _build_title(dict(stock_data))
        assert title.controls[0].value == "平安银行"
        assert kwargs.get("context_note") is None, "普通打开不得标注「当前资料」"

    def test_artifact_deep_link_opens_current_stock_with_note(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """成果卡深链 ``("000001.sz", 1)`` → 按大写代码取数 + 详情标注「当前资料」，且不写关注。"""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True, stock_detail_request=("000001.sz", 1))
        page = FakePage()
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        render_once(component)

        assert ("open_stock_detail", {"ts_code": "000001.SZ"}) in mock_watchlist_vm.method_calls
        assert [call for call in mock_watchlist_vm.method_calls if call[0] == "add_to_watchlist"] == [], (
            "深链只展示当前资料，不得自动关注或写存储"
        )
        _rerender(component)
        kwargs = mock_watchlist_vm.captured_detail_kwargs
        assert kwargs.get("open_state") is True
        assert kwargs.get("context_note") == "agent_research_artifact_view_current_stock_note"

    def test_artifact_deep_link_same_seq_does_not_reopen(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """同一 request 序号在重渲染时不得重复打开详情（consumed seq 幂等）。"""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True, stock_detail_request=("000001.SZ", 3))
        page = FakePage()
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        _rerender(component)
        _rerender(component)

        opened = [call for call in mock_watchlist_vm.method_calls if call[0] == "open_stock_detail"]
        assert opened == [("open_stock_detail", {"ts_code": "000001.SZ"})]

    def test_artifact_deep_link_empty_code_does_not_open(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """空代码深链不得打开详情、不得写关注。"""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        mock_watchlist_vm._state = WatchlistState(watchlist_rows=(), is_loading=False)
        component = make_component(WatchlistView, active=True, stock_detail_request=("", 1))
        page = FakePage()
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        render_once(component)

        assert [call for call in mock_watchlist_vm.method_calls if call[0] == "open_stock_detail"] == []
        assert [call for call in mock_watchlist_vm.method_calls if call[0] == "add_to_watchlist"] == []

    def test_view_button_empty_code_shows_failure_toast(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """ts_code 为空 → VM.open_stock_detail 返回 False → 失败 toast（不打开对话框）."""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code=""),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        toast_calls: list[tuple[str, str]] = []
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        assert len(view_buttons) == 1

        _click_icon_button(view_buttons[0])

        assert any("watchlist_detail_failed" in msg for msg, _ in toast_calls)
        _rerender(component)
        assert mock_watchlist_vm.captured_detail_kwargs.get("open_state") is None  # 未渲染详情对话框

    def test_superseded_result_does_not_show_failure_toast(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """UIR-F10-002: VM 返回 superseded（请求已被取代）时不弹失败 toast、不渲染弹窗。"""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        mock_watchlist_vm.detail_open_result = "superseded"
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        toast_calls: list[tuple[str, str]] = []
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        assert len(view_buttons) == 1

        _click_icon_button(view_buttons[0])

        # 过期请求不得触发失败 toast
        assert not any("watchlist_detail_failed" in msg for msg, _ in toast_calls)
        _rerender(component)
        assert mock_watchlist_vm.captured_detail_kwargs.get("open_state") is None  # 未渲染详情对话框

    def test_view_button_no_page_does_not_crash(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """page 为 None 时 _on_view_stock 提前返回（不 crash）."""
        from flet.controls.context import _context_page

        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        rows = (_make_row(ts_code="000001.SZ"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        _context_page.set(None)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        _click_icon_button(view_buttons[0])
        assert not any(call[0] == "open_stock_detail" for call in mock_watchlist_vm.method_calls)

    def test_detail_dialog_close_clears_state(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """对话框 on_close 绑定 vm.close_stock_detail（清空 detail_stock_data）."""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        _click_icon_button(view_buttons[0])
        _rerender(component)

        on_close = mock_watchlist_vm.captured_detail_kwargs["on_close"]
        assert callable(on_close)
        on_close()
        assert mock_watchlist_vm.state.detail_stock_data is None

    def test_view_stock_selects_sentiment_with_code_and_name(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """UIR-F10-003 / FR-UX-007: 自选打开详情时情绪 VM 收到 (ts_code, 名称)。

        GWT: Given 不运行任何策略、自选 A(000001.SZ/平安银行)；When 查看 A；
        Then 情绪 VM 收到 A/名称，弹窗含对应 state 与 select_day/cancel 命令。
        """
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        _click_icon_button(view_buttons[0])

        sent_vm = mock_watchlist_vm.fake_sent_vm
        assert sent_vm.select_stock_calls == [("000001.SZ", "平安银行")]

        _rerender(component)
        kwargs = mock_watchlist_vm.captured_detail_kwargs
        # 情绪 state 与命令已接线（弹窗条件渲染 SentimentBar 依赖 sentiment_state 非 None）
        assert kwargs.get("sentiment_state") is sent_vm.state
        assert kwargs.get("sentiment_on_select_day") == sent_vm.select_day
        assert kwargs.get("sentiment_on_cancel") == sent_vm.cancel

    def test_view_stock_failed_does_not_select_sentiment(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """UIR-F10-003: 详情取数失败（failed）不发情绪请求（不渲染弹窗）。"""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        mock_watchlist_vm.detail_open_result = "failed"
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        _click_icon_button(view_buttons[0])

        assert mock_watchlist_vm.fake_sent_vm.select_stock_calls == []
        _rerender(component)
        assert mock_watchlist_vm.captured_detail_kwargs.get("open_state") is None

    def test_view_stock_superseded_does_not_select_sentiment(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """UIR-F10-003 + F10-002: 过期请求（superseded）既不发情绪请求也不渲染弹窗。"""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        mock_watchlist_vm.detail_open_result = "superseded"
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        _click_icon_button(view_buttons[0])

        assert mock_watchlist_vm.fake_sent_vm.select_stock_calls == []
        _rerender(component)
        assert mock_watchlist_vm.captured_detail_kwargs.get("open_state") is None


class TestWatchlistViewNewsWiring:
    """D5-01: 自选详情接入新闻风险洞察（与 screener_view 同源接线）。"""

    def test_view_stock_selects_news_with_code_and_wires_props(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        _click_icon_button(view_buttons[0])

        news_vm = mock_watchlist_vm.fake_news_vm
        assert news_vm.select_stock_calls == [("000001.SZ", None)]

        _rerender(component)
        kwargs = mock_watchlist_vm.captured_detail_kwargs
        assert kwargs.get("news_state") is news_vm.state
        assert kwargs.get("news_on_generate") == news_vm.generate
        assert kwargs.get("news_on_retry") == news_vm.retry
        assert kwargs.get("news_on_cancel") == news_vm.cancel

    def test_view_stock_failed_does_not_select_news(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        mock_watchlist_vm.detail_open_result = "failed"
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        _click_icon_button(view_buttons[0])

        assert mock_watchlist_vm.fake_news_vm.select_stock_calls == []

    def test_close_detail_cancels_news(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ", stock_name="平安银行"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        run_mount_effects(component, page=page)
        result = render_once(component)

        view_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.SEARCH_OUTLINED
        ]
        _click_icon_button(view_buttons[0])
        _rerender(component)

        on_close = mock_watchlist_vm.captured_detail_kwargs["on_close"]
        on_close()
        assert mock_watchlist_vm.fake_news_vm.cancel_calls >= 1
        assert mock_watchlist_vm.state.detail_stock_data is None


class TestWatchlistViewLoadEffect:
    """测试 _load_effect 行为。"""

    def test_load_called_when_active(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        from tests.unit.ui.component_renderer import make_component, run_mount_effects

        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)

        assert ("load_watchlist", {}) in mock_watchlist_vm.method_calls

    def test_load_not_called_when_inactive(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        from tests.unit.ui.component_renderer import make_component, run_mount_effects

        component = make_component(WatchlistView, active=False)
        run_mount_effects(component)

        assert ("load_watchlist", {}) not in mock_watchlist_vm.method_calls

    def test_invalidate_load_called_when_inactive(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """UIR-F06-001：切页离开（active=False）显式失效在途列表请求。"""
        from tests.unit.ui.component_renderer import make_component, run_mount_effects

        component = make_component(WatchlistView, active=False)
        run_mount_effects(component)

        assert ("invalidate_load", {}) in mock_watchlist_vm.method_calls


class TestWatchlistViewRemoveCallback:
    """测试移除关注回调（含 R2 CancelledError 传播）。"""

    def test_on_remove_opens_confirm_dialog(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """点击删除按钮弹出 ConfirmDialog (不直接调 run_task 删除)."""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = MagicMock()
        run_mount_effects(component, page=page)
        result = render_once(component)

        # 找到 IconButton 并触发 on_click
        icon_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.DELETE_OUTLINE
        ]
        assert len(icon_buttons) == 1
        _click_icon_button(icon_buttons[0])
        # 点击删除按钮不应直接调 run_task (改为打开 ConfirmDialog)
        assert not page.run_task.called
        # 重渲染让 ConfirmDialog 以 open_state=True 渲染并捕获 on_confirm 回调
        _rerender(component)
        on_confirm = mock_watchlist_vm.captured_callbacks.get("on_confirm")
        assert on_confirm is not None  # noqa: weak-assertion 验证 ConfirmDialog 已打开, on_confirm 为后续测试的前置 guard

    def test_confirm_remove_triggers_do_remove(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """on_confirm 触发 _do_confirm_remove → page.run_task(_do_remove, ts_code)."""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = MagicMock()
        run_mount_effects(component, page=page)
        result = render_once(component)

        # 点击 IconButton → 打开 ConfirmDialog
        icon_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.DELETE_OUTLINE
        ]
        _click_icon_button(icon_buttons[0])
        _rerender(component)
        # 触发 on_confirm → _do_confirm_remove → page.run_task
        on_confirm = mock_watchlist_vm.captured_callbacks.get("on_confirm")
        assert on_confirm is not None
        on_confirm()
        # page.run_task 被调用, 第一个参数是 _do_remove 闭包, 第二个是 ts_code
        assert page.run_task.call_count == 1
        assert page.run_task.call_args is not None
        assert page.run_task.call_args.args[1] == "000001.SZ"

    def test_cancel_remove_does_not_trigger_do_remove(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """on_cancel 仅关闭对话框, 不调 page.run_task."""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = MagicMock()
        run_mount_effects(component, page=page)
        result = render_once(component)

        # 点击 IconButton → 打开 ConfirmDialog
        icon_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.DELETE_OUTLINE
        ]
        _click_icon_button(icon_buttons[0])
        _rerender(component)
        # 触发 on_cancel → _do_cancel_remove (不调 run_task)
        on_cancel = mock_watchlist_vm.captured_callbacks.get("on_cancel")
        assert on_cancel is not None
        on_cancel()
        assert not page.run_task.called

    def test_do_remove_success_calls_vm_and_toast(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        toast_calls: list[tuple[str, str]] = []
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        run_mount_effects(component, page=page)
        result = render_once(component)

        # 找到移除按钮并触发回调
        icon_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.DELETE_OUTLINE
        ]
        _click_icon_button(icon_buttons[0])
        _rerender(component)
        # page.run_task 同步执行 _do_remove
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        on_confirm = mock_watchlist_vm.captured_callbacks.get("on_confirm")
        assert on_confirm is not None
        on_confirm()

        assert ("remove_from_watchlist", {"ts_code": "000001.SZ"}) in mock_watchlist_vm.method_calls
        assert any("watchlist_removed" in msg for msg, _ in toast_calls)

    def test_do_remove_cancelled_error_propagates(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """R2 红线：CancelledError 必须 raise（不吞没）。"""

        async def _raise_cancelled(ts_code: str) -> None:
            raise asyncio.CancelledError()

        mock_watchlist_vm.remove_from_watchlist = _raise_cancelled  # type: ignore[assignment]

        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        run_mount_effects(component, page=page)
        result = render_once(component)

        icon_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.DELETE_OUTLINE
        ]
        _click_icon_button(icon_buttons[0])
        _rerender(component)
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        on_confirm = mock_watchlist_vm.captured_callbacks.get("on_confirm")
        assert on_confirm is not None  # noqa: weak-assertion R2 前置 guard: on_confirm 为后续 pytest.raises 块的调用对象
        # R2 红线：CancelledError 必须 raise（不吞没）；pytest.raises 即为断言
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 红线契约仅验证 CancelledError 类型传播即可，pytest.raises 本身即为强断言
            on_confirm()

    def test_do_remove_exception_shows_error_toast(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """普通异常应显示错误 toast（不吞没，但也不 crash）。"""

        async def _raise_exc(ts_code: str) -> None:
            raise RuntimeError("remove failed")

        mock_watchlist_vm.remove_from_watchlist = _raise_exc  # type: ignore[assignment]

        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )

        rows = (_make_row(ts_code="000001.SZ"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        toast_calls: list[tuple[str, str]] = []
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        run_mount_effects(component, page=page)
        result = render_once(component)

        icon_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.DELETE_OUTLINE
        ]
        _click_icon_button(icon_buttons[0])
        _rerender(component)
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        on_confirm = mock_watchlist_vm.captured_callbacks.get("on_confirm")
        assert on_confirm is not None
        # 不应抛异常
        on_confirm()
        assert any("watchlist_remove_failed" in msg for msg, _ in toast_calls)

    def test_on_remove_no_page_does_not_crash(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """page 为 None 时 _on_remove 提前返回 (不 crash).

        state setter 隐式依赖 page 上下文; page 不可用时 _on_remove 提前返回不调 setter,
        ConfirmDialog 不会打开. on_click 回调在真实 Flet 运行时总在 page 上下文中触发,
        本测试模拟极端场景验证健壮性 (参考 home_view._refresh_clicked 的 page guard).
        """
        from flet.controls.context import _context_page

        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        rows = (_make_row(ts_code="000001.SZ"),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        # 清除 ContextVar 模拟 page 不可用
        _context_page.set(None)
        result = render_once(component)

        icon_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.DELETE_OUTLINE
        ]
        # 触发 on_click 不应抛异常 (page=None 时 _on_remove 提前返回, 不调 state setter)
        _click_icon_button(icon_buttons[0])


class TestWatchlistViewAddCallback:
    """issue #433: 「添加关注」按钮 → WatchlistAddDialog → on_add 回调流程测试."""

    def _render_with_add_dialog(
        self,
        mock_watchlist_vm,
        mock_i18n_for_view,
        mock_i18n_state,
        mock_app_colors_state,
        state: WatchlistState | None = None,
    ) -> tuple[Any, Any]:
        """渲染组件并点击「添加关注」按钮, 返回 (page, component)."""
        from tests.unit.ui.component_renderer import FakePage, make_component, render_once, run_mount_effects

        mock_watchlist_vm._state = state or WatchlistState(watchlist_rows=(), is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.run_task = MagicMock()
        run_mount_effects(component, page=page)
        result = render_once(component)

        # 定位标题栏「添加关注」OutlinedButton 并触发 on_click
        add_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.OutlinedButton) and getattr(c, "icon", None) == ft.Icons.ADD
        ]
        assert len(add_buttons) == 1, "标题栏应渲染「添加关注」按钮"
        assert callable(add_buttons[0].on_click)
        add_buttons[0].on_click(MagicMock())  # type: ignore[call-issue]  # [reason: 同 _click_icon_button, Flet on_click Union 含 0 参分支]

        # 重渲染让 WatchlistAddDialog 以 open_state=True 渲染并捕获回调
        _rerender(component)
        return page, component

    def test_add_button_opens_dialog_and_captures_callbacks(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """点击「添加关注」按钮 → 对话框以 open_state=True 渲染, 捕获 on_add/on_search/on_close."""
        page, _ = self._render_with_add_dialog(
            mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
        )
        add_callbacks = mock_watchlist_vm.captured_add_callbacks
        assert "on_add" in add_callbacks
        assert "on_search" in add_callbacks
        assert "on_close" in add_callbacks
        # 打开对话框本身不触发 run_task (搜索/添加由用户后续操作触发)
        assert not page.run_task.called

    def test_on_search_schedules_vm_search_stocks(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """on_search(keyword) → page.run_task(vm.search_stocks, keyword)."""
        page, _ = self._render_with_add_dialog(
            mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
        )
        callbacks = mock_watchlist_vm.captured_add_callbacks
        assert "on_search" in callbacks
        on_search = callbacks["on_search"]
        on_search("平安")
        assert page.run_task.call_args is not None
        assert page.run_task.call_args.args[0] == mock_watchlist_vm.search_stocks
        assert page.run_task.call_args.args[1] == "平安"

    def test_on_load_existing_note_schedules_vm_command(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """R2-I13: on_load_existing_note(ts_code) → page.run_task(vm.load_existing_note, ts_code)."""
        page, _ = self._render_with_add_dialog(
            mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
        )
        callbacks = mock_watchlist_vm.captured_add_callbacks
        assert "on_load_existing_note" in callbacks
        callbacks["on_load_existing_note"]("000001.SZ")
        assert page.run_task.call_args is not None
        assert page.run_task.call_args.args[0] == mock_watchlist_vm.load_existing_note
        assert page.run_task.call_args.args[1] == "000001.SZ"

    def test_add_dialog_receives_existing_note_state(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """R2-I13: 对话框的 existing_note prop 来自 VM state（单一事实源）。"""
        from ui.viewmodels.watchlist_view_model import ExistingNoteState

        existing = ExistingNoteState(ts_code="000001.SZ", status="loaded", note="旧备注")
        self._render_with_add_dialog(
            mock_watchlist_vm,
            mock_i18n_for_view,
            mock_i18n_state,
            mock_app_colors_state,
            state=WatchlistState(existing_note=existing),
        )
        last_call = mock_watchlist_vm.add_dialog_calls[-1]
        assert last_call["existing_note"] == existing

    def test_on_close_schedules_vm_clear_search(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """on_close → 关闭对话框 + page.run_task(vm.clear_search)."""
        page, _ = self._render_with_add_dialog(
            mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
        )
        callbacks = mock_watchlist_vm.captured_add_callbacks
        assert "on_close" in callbacks
        on_close = callbacks["on_close"]
        on_close()
        assert page.run_task.call_args is not None
        assert page.run_task.call_args.args[0] == mock_watchlist_vm.clear_search

    def test_on_add_schedules_do_add(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """on_add(ts_code, name, note) → 关闭对话框 + page.run_task(_do_add, ...)."""
        page, _ = self._render_with_add_dialog(
            mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
        )
        callbacks = mock_watchlist_vm.captured_add_callbacks
        assert "on_add" in callbacks
        on_add = callbacks["on_add"]
        on_add("000001.SZ", "平安银行", "重点")
        assert page.run_task.call_args is not None
        # 第一个参数是 _do_add 闭包 (async), 后续为 (ts_code, stock_name, note, expected_note)
        handler = page.run_task.call_args.args[0]
        assert handler.__name__ == "_do_add"
        assert page.run_task.call_args.args[1:] == ("000001.SZ", "平安银行", "重点", "")

    def test_do_add_success_calls_vm_and_toast(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """_do_add 成功 → vm.add_to_watchlist + 成功 toast."""
        page, _ = self._render_with_add_dialog(
            mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
        )
        toast_calls: list[tuple[str, str]] = []
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        callbacks = mock_watchlist_vm.captured_add_callbacks
        assert "on_add" in callbacks
        on_add = callbacks["on_add"]
        on_add("000001.SZ", "平安银行", "重点")
        assert ("add_to_watchlist", {"ts_code": "000001.SZ", "stock_name": "平安银行", "note": "重点"}) in (
            mock_watchlist_vm.method_calls
        )
        assert any("watchlist_added" in msg for msg, _ in toast_calls)

    def test_do_add_empty_note_passes_none(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """备注为空时 _do_add 传 note=None 给 VM (note or None).

        真实调用路径: dialog 侧 _on_confirm 已对 note.strip(), 空白备注以 "" 传入.
        """
        page, _ = self._render_with_add_dialog(
            mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
        )
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        callbacks = mock_watchlist_vm.captured_add_callbacks
        assert "on_add" in callbacks
        on_add = callbacks["on_add"]
        on_add("600000.SH", "浦发银行", "")
        assert ("add_to_watchlist", {"ts_code": "600000.SH", "stock_name": "浦发银行", "note": None}) in (
            mock_watchlist_vm.method_calls
        )

    def test_do_add_conflict_keeps_dialog_and_reloads_note(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """并发变化（conflict）：不关闭对话框、不清理搜索，重读最新原备注并告警。"""
        mock_watchlist_vm.add_result = WatchlistMutationResult("conflict", Message("watchlist_note_conflict", {}))
        page, _ = self._render_with_add_dialog(
            mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
        )
        toast_calls: list[tuple[str, str]] = []
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        callbacks = mock_watchlist_vm.captured_add_callbacks
        assert "on_add" in callbacks
        callbacks["on_add"]("000001.SZ", "平安银行", "重点", "旧备注")
        assert any("watchlist_note_conflict" in msg for msg, kind in toast_calls if kind == "warning")
        assert ("load_existing_note", {"ts_code": "000001.SZ"}) in mock_watchlist_vm.method_calls
        assert ("clear_search", {}) not in mock_watchlist_vm.method_calls
        assert any("watchlist_added" in msg for msg, _ in toast_calls) is False

    def test_do_add_cancelled_error_propagates(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """R2 红线：CancelledError 必须 raise（不吞没）。"""

        async def _raise_cancelled(
            ts_code: str, stock_name: str, note: str | None = None, *, expected_note: str = ""
        ) -> None:
            raise asyncio.CancelledError()

        mock_watchlist_vm.add_to_watchlist_checked = _raise_cancelled  # type: ignore[assignment]

        page, _ = self._render_with_add_dialog(
            mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
        )
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        on_add = mock_watchlist_vm.captured_add_callbacks.get("on_add")
        assert on_add is not None  # noqa: weak-assertion R2 前置 guard: on_add 为后续 pytest.raises 块的调用对象
        # R2 红线：CancelledError 必须 raise（不吞没）；pytest.raises 即为断言
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 红线契约仅验证 CancelledError 类型传播即可，pytest.raises 本身即为强断言
            on_add("000001.SZ", "平安银行", "重点")

    def test_do_add_exception_shows_error_toast(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """普通异常应显示错误 toast（不 crash）。"""

        async def _raise_exc(
            ts_code: str, stock_name: str, note: str | None = None, *, expected_note: str = ""
        ) -> None:
            raise RuntimeError("add failed")

        mock_watchlist_vm.add_to_watchlist_checked = _raise_exc  # type: ignore[assignment]

        page, _ = self._render_with_add_dialog(
            mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
        )
        toast_calls: list[tuple[str, str]] = []
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        callbacks = mock_watchlist_vm.captured_add_callbacks
        assert "on_add" in callbacks
        on_add = callbacks["on_add"]
        on_add("000001.SZ", "平安银行", "重点")
        assert any("watchlist_add_failed" in msg for msg, _ in toast_calls)

    def test_open_add_dialog_no_page_does_not_crash(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """page 为 None 时 _on_open_add_dialog 提前返回 (不 crash)."""
        from flet.controls.context import _context_page

        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        mock_watchlist_vm._state = WatchlistState(watchlist_rows=(), is_loading=False)
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        _context_page.set(None)
        result = render_once(component)

        add_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.OutlinedButton) and getattr(c, "icon", None) == ft.Icons.ADD
        ]
        assert callable(add_buttons[0].on_click)
        # page=None 时 _on_open_add_dialog 提前返回, 不调 state setter, 不 crash
        add_buttons[0].on_click(MagicMock())  # type: ignore[call-issue]  # [reason: 同 _click_icon_button, Flet on_click Union 含 0 参分支]
        # 对话框未打开 (无 open_state=True 渲染), 未捕获回调
        assert not mock_watchlist_vm.captured_add_callbacks.get("on_add")


class TestWatchlistViewMutationFeedback:
    """F01: 写操作结果驱动反馈（failed/applied/applied_refresh_failed）+ 提交中保护。"""

    def _open_add_dialog(self, vm: Any, page: Any) -> Component:
        """渲染视图并点击「添加关注」按钮打开对话框, 返回组件实例。"""
        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        vm._state = WatchlistState(watchlist_rows=(), is_loading=False)
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component, page=page)
        result = render_once(component)
        add_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.OutlinedButton) and getattr(c, "icon", None) == ft.Icons.ADD
        ]
        assert len(add_buttons) == 1, "标题栏应渲染「添加关注」按钮"
        assert callable(add_buttons[0].on_click)
        add_buttons[0].on_click(MagicMock())  # type: ignore[call-issue]  # [reason: 同 _click_icon_button, Flet on_click Union 含 0 参分支]
        _rerender(component)
        return component

    def _render_and_confirm_remove(self, vm: Any, page: Any) -> Component:
        """渲染含行视图 → 点删除 → 触发 on_confirm, 返回组件实例。"""
        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        rows = (_make_row(ts_code="000001.SZ"),)
        vm._state = WatchlistState(watchlist_rows=rows, is_loading=False)
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component, page=page)
        result = render_once(component)

        icon_buttons = [
            c
            for c in _collect_all_controls(result)
            if isinstance(c, ft.IconButton) and getattr(c, "icon", None) == ft.Icons.DELETE_OUTLINE
        ]
        _click_icon_button(icon_buttons[0])
        _rerender(component)
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        on_confirm = vm.captured_callbacks.get("on_confirm")
        assert on_confirm is not None
        on_confirm()
        return component

    def test_remove_failed_shows_error_not_success(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """写失败（非刷新失败）→ error toast, 且绝不提示成功。"""
        from tests.unit.ui.component_renderer import FakePage

        page = FakePage()
        toast_calls: list[tuple[str, str]] = []
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        page.run_task = MagicMock()
        mock_watchlist_vm.remove_result = WatchlistMutationResult("failed", Message("watchlist_remove_failed", {}))

        self._render_and_confirm_remove(mock_watchlist_vm, page)

        assert any(m == "watchlist_remove_failed" and t == "error" for m, t in toast_calls)
        assert not any(m == "watchlist_removed" for m, _ in toast_calls)

    def test_remove_refresh_failed_shows_warning(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """写入成功但刷新失败 → warning toast（不是成功，也不是错误）。"""
        from tests.unit.ui.component_renderer import FakePage

        page = FakePage()
        toast_calls: list[tuple[str, str]] = []
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        page.run_task = MagicMock()
        mock_watchlist_vm.remove_result = WatchlistMutationResult("applied_refresh_failed")

        self._render_and_confirm_remove(mock_watchlist_vm, page)

        assert any(m == "watchlist_refresh_failed" and t == "warning" for m, t in toast_calls)
        assert not any(m == "watchlist_removed" for m, _ in toast_calls)

    def test_add_failed_keeps_dialog_open_and_no_success(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """写失败 → error toast 且对话框保持打开（草稿可重试），不提示成功。"""
        from tests.unit.ui.component_renderer import FakePage

        page = FakePage()
        toast_calls: list[tuple[str, str]] = []
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        page.run_task = MagicMock()
        component = self._open_add_dialog(mock_watchlist_vm, page)

        mock_watchlist_vm.add_result = WatchlistMutationResult("failed", Message("watchlist_add_failed", {}))
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        on_add = mock_watchlist_vm.captured_add_callbacks.get("on_add")
        assert on_add is not None
        on_add("000001.SZ", "平安银行", "重点")

        assert any(m == "watchlist_add_failed" and t == "error" for m, t in toast_calls)
        assert not any(m == "watchlist_added" for m, _ in toast_calls)
        _rerender(component)
        assert mock_watchlist_vm.add_dialog_calls[-1]["open_state"] is True
        # 写失败不清理搜索状态（保持草稿/候选）
        assert ("clear_search", {}) not in mock_watchlist_vm.method_calls

    def test_add_refresh_failed_shows_warning_and_closes_dialog(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """写入成功但刷新失败 → warning toast 且关闭对话框（数据已落库）。"""
        from tests.unit.ui.component_renderer import FakePage

        page = FakePage()
        toast_calls: list[tuple[str, str]] = []
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        page.run_task = MagicMock()
        component = self._open_add_dialog(mock_watchlist_vm, page)

        mock_watchlist_vm.add_result = WatchlistMutationResult("applied_refresh_failed")
        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        on_add = mock_watchlist_vm.captured_add_callbacks.get("on_add")
        assert on_add is not None
        on_add("000001.SZ", "平安银行", "重点")

        assert any(m == "watchlist_refresh_failed" and t == "warning" for m, t in toast_calls)
        _rerender(component)
        assert mock_watchlist_vm.add_dialog_calls[-1]["open_state"] is False

    def test_add_success_closes_dialog_and_clears_search(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """写入成功 → success toast + 关闭对话框 + 清理搜索状态。"""
        from tests.unit.ui.component_renderer import FakePage

        page = FakePage()
        toast_calls: list[tuple[str, str]] = []
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.toast.show.side_effect = lambda msg, msg_type="info": toast_calls.append((msg, msg_type))
        page.run_task = MagicMock()
        component = self._open_add_dialog(mock_watchlist_vm, page)

        page.run_task = lambda func, *args, **kwargs: asyncio.run(func(*args, **kwargs))  # type: ignore[assignment]
        on_add = mock_watchlist_vm.captured_add_callbacks.get("on_add")
        assert on_add is not None
        on_add("000001.SZ", "平安银行", "重点")

        assert any(m == "watchlist_added" and t == "success" for m, t in toast_calls)
        assert ("clear_search", {}) in mock_watchlist_vm.method_calls
        _rerender(component)
        assert mock_watchlist_vm.add_dialog_calls[-1]["open_state"] is False

    def test_add_submitting_guard_prevents_duplicate_submit(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """提交中二次确认被保护拦截（不重复提交）。"""
        from tests.unit.ui.component_renderer import FakePage

        page = FakePage()
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.run_task = MagicMock()  # 不同步执行, add_submitting 保持 True
        component = self._open_add_dialog(mock_watchlist_vm, page)

        on_add = mock_watchlist_vm.captured_add_callbacks["on_add"]
        on_add("000001.SZ", "平安银行", "")
        assert page.run_task.call_count == 1

        # 重渲染使 add_submitting=True 生效并重新捕获 on_add
        _rerender(component)
        on_add_second = mock_watchlist_vm.captured_add_callbacks["on_add"]
        on_add_second("600000.SH", "浦发银行", "")
        assert page.run_task.call_count == 1  # 提交中被拦截

    def test_add_in_flight_dialog_is_submitting_and_open(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """提交中对话框保持打开且 is_submitting=True（禁用输入/重复提交）。"""
        from tests.unit.ui.component_renderer import FakePage

        page = FakePage()
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        page.run_task = MagicMock()  # 不同步执行, 保持提交中
        component = self._open_add_dialog(mock_watchlist_vm, page)

        on_add = mock_watchlist_vm.captured_add_callbacks.get("on_add")
        assert on_add is not None
        on_add("000001.SZ", "平安银行", "")
        _rerender(component)

        last = mock_watchlist_vm.add_dialog_calls[-1]
        assert last["is_submitting"] is True
        assert last["open_state"] is True


class TestWatchlistViewReloadButton:
    """FUP-013: 标题栏「刷新列表」只重读已同步的本地关注数据（不重跑选股）。"""

    @staticmethod
    def _find_reload_button(root: Any) -> ft.OutlinedButton | None:
        return next(
            (
                c
                for c in _collect_all_controls(root)
                if isinstance(c, ft.OutlinedButton) and c.content == "watchlist_reload"
            ),
            None,
        )

    def test_renders_reload_button(self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state):
        """标题栏渲染刷新按钮，加载中以外可用，tooltip 说明刷新语义。"""
        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        mock_watchlist_vm._state = WatchlistState(watchlist_rows=(), is_loading=False)
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        result = render_once(component)

        button = self._find_reload_button(result)
        assert button is not None
        assert button.disabled is False
        assert button.tooltip == "watchlist_reload_tooltip"

    def test_click_dispatches_same_command_when_no_indicator(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """空列表无 indicator → 按钮调度手势同一命令，且不在点击路径重复调用 VM。"""
        from tests.unit.ui.component_renderer import FakePage, make_component, render_once, run_mount_effects

        mock_watchlist_vm._state = WatchlistState(watchlist_rows=(), is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = MagicMock()
        run_mount_effects(component, page=page)
        result = render_once(component)
        button = self._find_reload_button(result)
        assert button is not None

        mock_watchlist_vm.method_calls.clear()
        page.run_task.reset_mock()
        button.on_click(MagicMock())  # type: ignore[call-issue]  # [reason: Flet on_click Union 含 0 参分支]

        assert page.run_task.call_count == 1
        scheduled = page.run_task.call_args.args[0]
        assert inspect.iscoroutinefunction(scheduled)
        assert getattr(scheduled, "__name__", "") == "_on_refresh"
        # 按钮不另行调用 VM：仅由被调度的刷新命令负责一次 load_watchlist
        assert ("load_watchlist", {}) not in mock_watchlist_vm.method_calls

    def test_list_wrapped_by_refresh_indicator_and_button_calls_show(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """有数据时列表由 RefreshIndicator 包裹；按钮经 show() 复用同一刷新命令。"""
        from tests.unit.ui.component_renderer import FakePage, make_component, render_once, run_mount_effects

        mock_watchlist_vm._state = WatchlistState(watchlist_rows=(_make_row(),), is_loading=False)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = MagicMock()
        run_mount_effects(component, page=page)
        result = render_once(component)

        indicator = next((c for c in _collect_all_controls(result) if isinstance(c, ft.RefreshIndicator)), None)
        assert indicator is not None
        assert indicator.tooltip == "watchlist_reload_tooltip"
        assert inspect.iscoroutinefunction(indicator.on_refresh)
        # 手势内容必须可滚动，否则下拉手势无法触发
        assert isinstance(indicator.content, ft.Column)
        assert indicator.content.scroll == ft.ScrollMode.AUTO

        button = self._find_reload_button(result)
        assert button is not None
        page.run_task.reset_mock()
        button.on_click(MagicMock())  # type: ignore[call-issue]  # [reason: Flet on_click Union 含 0 参分支]

        assert page.run_task.call_count == 1
        scheduled = page.run_task.call_args.args[0]
        assert getattr(scheduled, "__self__", None) is indicator

    def test_disabled_and_guarded_while_loading(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """加载中按钮禁用，且回调守卫拒绝重复调度（避免并发覆盖同一代次）。"""
        from tests.unit.ui.component_renderer import FakePage, make_component, render_once, run_mount_effects

        rows = (_make_row(),)
        mock_watchlist_vm._state = WatchlistState(watchlist_rows=rows, is_loading=True)
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = MagicMock()
        run_mount_effects(component, page=page)
        result = render_once(component)
        button = self._find_reload_button(result)
        assert button is not None
        assert button.disabled is True

        page.run_task.reset_mock()
        button.on_click(MagicMock())  # type: ignore[call-issue]  # [reason: Flet on_click Union 含 0 参分支]
        assert not page.run_task.called

    def test_on_refresh_success_shows_local_reload_toast(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """成功返回 True 才反馈完成，文案限定「本地数据」（不承诺最新行情）。"""
        from tests.unit.ui.component_renderer import FakePage, make_component, render_once, run_mount_effects

        mock_watchlist_vm._state = WatchlistState(watchlist_rows=(_make_row(),), is_loading=False)
        mock_watchlist_vm.load_result = True
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = MagicMock()
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        run_mount_effects(component, page=page)
        result = render_once(component)
        indicator = next(c for c in _collect_all_controls(result) if isinstance(c, ft.RefreshIndicator))

        mock_watchlist_vm.method_calls.clear()
        asyncio.run(indicator.on_refresh())  # type: ignore[call-issue]  # [reason: Flet on_refresh 事件回调类型为可选]

        assert mock_watchlist_vm.method_calls.count(("load_watchlist", {})) == 1
        page.toast.show.assert_called_once_with("watchlist_reload_done", "success")

    def test_on_refresh_false_result_no_success_toast(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """False（已分类失败或旧代次被取代）不得统一报成功。"""
        from tests.unit.ui.component_renderer import FakePage, make_component, render_once, run_mount_effects

        mock_watchlist_vm._state = WatchlistState(watchlist_rows=(_make_row(),), is_loading=False)
        mock_watchlist_vm.load_result = False
        component = make_component(WatchlistView, active=True)
        page = FakePage()
        page.run_task = MagicMock()
        page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
        run_mount_effects(component, page=page)
        result = render_once(component)
        indicator = next(c for c in _collect_all_controls(result) if isinstance(c, ft.RefreshIndicator))

        asyncio.run(indicator.on_refresh())  # type: ignore[call-issue]  # [reason: Flet on_refresh 事件回调类型为可选]

        page.toast.show.assert_not_called()

    def test_no_page_does_not_crash(
        self, mock_watchlist_vm, mock_i18n_for_view, mock_i18n_state, mock_app_colors_state
    ):
        """page 不可用时不崩溃、不调度加载。"""
        from flet.controls.context import _context_page

        from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

        mock_watchlist_vm._state = WatchlistState(watchlist_rows=(), is_loading=False)
        component = make_component(WatchlistView, active=True)
        run_mount_effects(component)
        _context_page.set(None)
        result = render_once(component)
        button = self._find_reload_button(result)
        assert button is not None
        assert button.icon == ft.Icons.REFRESH
        assert button.tooltip == "watchlist_reload_tooltip"

        mock_watchlist_vm.method_calls.clear()
        button.on_click(MagicMock())  # type: ignore[call-issue]  # [reason: Flet on_click Union 含 0 参分支]
        assert ("load_watchlist", {}) not in mock_watchlist_vm.method_calls
