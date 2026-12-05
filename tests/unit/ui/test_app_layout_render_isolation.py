"""P1-01 渲染防火墙 + 壳层状态源下沉守护测试。

覆盖检视问题 P1-01 的验收点：

1. 7 个常驻视图经 ``ft.memo`` 包裹后，壳层局部状态（外发计数 / 导航角标 /
   研究面板打字）变化触发的父级重渲染不会级联重渲染任何主视图；
2. 切换 ``current_tab`` 时只有新旧激活页重渲染，其余 5 个视图保持增量 0；
3. 状态源确实下沉：``AppLayout`` 本体不再订阅 egress / nav badge / research 状态，
   ``start_research`` 经 ``ft.use_callback`` 保持引用稳定。

测试用 ``Component.before_update`` 驱动 Flet 真实 memo 判定（``memoized`` +
``is_dirty`` + ``shallow_compare_args_and_kwargs``），并通过 ``_migrate_state``
模拟父组件重渲染时的子组件状态迁移，与 Flet 控件 diff 语义一致。
"""

from __future__ import annotations

import inspect
from collections.abc import Iterator
from typing import Any, cast

import flet as ft
import pytest

from tests.unit.ui.component_renderer import FakePage, attach_fake_page, make_component, render_once
from ui import app_layout as mod

pytestmark = pytest.mark.unit

VIEW_NAMES = (
    "HomeView",
    "ScreenerView",
    "BacktestView",
    "DataExplorerView",
    "TaskCenterView",
    "SettingsView",
    "WatchlistView",
)


def _make_counter_view(name: str, counts: dict[str, int]) -> Any:
    """构造可计数的视图组件替身（渲染一次 +1）。"""

    def _impl(**kwargs: Any) -> ft.Control:  # noqa: ARG001 - props 仅用于 memo 比较
        counts[name] += 1
        return ft.Container()

    _impl.__name__ = name
    return ft.component(_impl)


@pytest.fixture
def counts(monkeypatch: Any) -> dict[str, int]:
    """把 7 个视图替换为计数组件，返回渲染计数表。"""
    counters = {name: 0 for name in VIEW_NAMES}
    for name in VIEW_NAMES:
        monkeypatch.setattr(mod, name, _make_counter_view(name, counters))
    return counters


@pytest.fixture(autouse=True)
def _reset_shared_sources() -> Iterator[None]:
    """隔离跨测试的共享状态源（R7）。"""
    from ui.egress_status_state import _reset_state_for_test
    from ui.viewmodels.research_observer_view_model import reset_shared_research_observer

    reset_shared_research_observer()
    _reset_state_for_test()
    yield
    reset_shared_research_observer()
    _reset_state_for_test()


def _render_stack(
    *,
    current_tab: int = 0,
    settings_subtab: tuple[str, int] | None = None,
    screener_stock: tuple[str, int] | None = None,
    backtest_prefill: int | None = None,
    watchlist_stock: tuple[str, int] | None = None,
) -> tuple[Any, ft.Stack]:
    """渲染页面栈，返回父组件与 7 个子视图 Component 列表（按页序）。"""
    component = make_component(
        mod._build_pages_stack,
        current_tab,
        settings_subtab,
        screener_stock,
        backtest_prefill,
        _start_research_stub,
        None,
        None,
        "local-desktop",
        watchlist_stock_request=watchlist_stock,
        roles_catalog=None,
    )
    stack = render_once(component)
    assert isinstance(stack, ft.Stack)
    children: list[Any] = []
    for page in stack.controls:
        content = cast(Any, page).content
        assert type(content).__name__ == "Component", "每个页面必须常驻挂载子组件"
        assert content.memoized is True, "7 个常驻视图必须经 ft.memo 包裹"
        children.append(content)
    assert len(children) == 7
    return component, stack


def _start_research_stub(_request: Any, _reader: Any | None = None) -> None:
    """稳定的注入回调替身（与 AppLayout 的 use_callback 引用稳定语义一致）。"""


def _prime(children: list[Any], page: FakePage) -> None:
    """首次渲染每个子组件，建立 memo 基线（last_b / last_args）。"""
    for child in children:
        attach_fake_page(child, page)
        child._state.mounted = True
        child.before_update()


def _update(old_children: list[Any], new_children: list[Any], page: FakePage) -> None:
    """模拟父组件重渲染：迁移子组件 state 后触发真实 memo 判定。"""
    assert len(old_children) == len(new_children)
    for old, new in zip(old_children, new_children, strict=True):
        assert new.fn is old.fn, "视图函数身份必须稳定（memo 状态迁移前提）"
        new._migrate_state(old)
        attach_fake_page(new, page)
        new.before_update()


def _children(stack: ft.Stack) -> list[Any]:
    return [cast(Any, page).content for page in stack.controls]


def test_shell_state_updates_do_not_rerender_any_view(counts: dict[str, int]) -> None:
    """外发计数 / 导航角标 / 研究面板打字均不得级联重渲染 7 个主视图。"""
    from ui.egress_status_state import notify_egress_count
    from ui.viewmodels.nav_badge_view_model import NavBadgeViewModel
    from ui.viewmodels.research_observer_view_model import shared_research_observer

    page = FakePage()
    _, stack = _render_stack()
    children = _children(stack)
    _prime(children, page)
    assert counts == {name: 1 for name in VIEW_NAMES}

    nav_vm = NavBadgeViewModel()
    research_vm = shared_research_observer(None, unavailable_reason_key="agent_research_unavailable")
    try:
        for update in (
            lambda: notify_egress_count(3),
            lambda: nav_vm.set_pending_decisions(2),
            lambda: research_vm.set_composer_text("a"),
        ):
            update()
            _, next_stack = _render_stack()
            _update(children, _children(next_stack), page)
            children = _children(next_stack)
            assert counts == {name: 1 for name in VIEW_NAMES}, "壳层局部状态变化不得重渲染主视图"
    finally:
        nav_vm.dispose()


def test_tab_switch_only_rerenders_outgoing_and_incoming(counts: dict[str, int]) -> None:
    """切 tab 时仅新旧激活页增量非零，其余 5 页保持增量 0。"""
    page = FakePage()
    _, stack = _render_stack(current_tab=int(mod.NavTabs.MARKET))
    children = _children(stack)
    _prime(children, page)

    _, next_stack = _render_stack(current_tab=int(mod.NavTabs.SCREENER))
    _update(children, _children(next_stack), page)

    assert counts["HomeView"] == 2, "旧激活页（行情）应重渲染一次"
    assert counts["ScreenerView"] == 2, "新激活页（选股）应重渲染一次"
    for name in VIEW_NAMES:
        if name in {"HomeView", "ScreenerView"}:
            continue
        assert counts[name] == 1, f"非激活页 {name} 不得因切 tab 重渲染"


def test_app_layout_no_longer_subscribes_moved_shell_state() -> None:
    """状态源下沉守护：AppLayout 本体不再订阅 egress / nav badge / research 状态。"""
    source = inspect.getsource(mod.AppLayout)
    for forbidden in (
        "get_egress_status_state",
        "NavBadgeViewModel",
        "shared_research_observer",
        "research_state",
        "nav_badge_state",
    ):
        assert forbidden not in source, f"壳层状态源应由子组件独占，AppLayout 不得出现 {forbidden}"
    assert "ft.use_callback(" in source, "start_research 必须经 use_callback 稳定引用"


def test_shell_subcomponents_are_declarative_components() -> None:
    """壳层拆分点存在且为声明式组件（状态局部消化）。"""
    for name in ("NavRailShell", "StatusBarShell", "AgentDrawersHost"):
        component = getattr(mod, name, None)
        assert hasattr(component, "__wrapped__"), f"缺少壳层子组件 {name} 或未使用 @ft.component 装饰"
