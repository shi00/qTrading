"""ScreenerView spike 测试 — 验证 attach_fake_page 模式对复杂组件的可行性。

目标：验证 ``make_component(ScreenerView) + run_mount_effects(component)``
不抛异常，返回 ft.Container。若 spike 成功，则 Phase 2-4 方案可行。

mock 策略：
- ``ScreenerViewModel`` → ``FakeScreenerViewModel``（满足 VM 契约）
- ``get_observable_state`` / ``AppColors.get_observable_state`` → conftest fixture
- ``_get_page()`` → ``attach_fake_page`` 注入 FakePage
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any
from unittest.mock import MagicMock

import flet as ft
import pytest

from tests.unit.ui.component_renderer import (
    make_component,
    run_mount_effects,
    run_unmount_effects,
)
from ui.viewmodels import Message
from ui.viewmodels.screener_view_model import HistoryTreeState

pytestmark = pytest.mark.unit


# ============================================================================
# FakeScreenerViewModel（满足 VM 契约 + ScreenerView 调用的所有方法）
# ============================================================================


@dataclass(frozen=True)
class FakeScreenerState:
    """模拟 ScreenerState 的最小字段集。"""

    page_no: int = 1
    page_size: int = 50
    total_pages: int = 0
    total_items: int = 0
    sort_column: str | None = None
    sort_ascending: bool = True
    loading: bool = False
    # D3-11: 运行生命周期独立于 loading（停止按钮/进度由 is_screening 驱动）
    is_screening: bool = False
    status_message: Message | None = None
    status_color: str = ""
    logs: tuple = ()
    stream_cards: tuple = ()
    stream_cards_truncated: bool = False
    selected_strategy: str | None = None
    tier_hint: str | None = None
    mode: str = "REALTIME"
    task_unlocked: bool = False
    strategies_loaded: bool = False
    strategies_with_dep: dict = field(default_factory=dict)
    strategy_desc: Message | None = None
    strategy_desc_color: str = "default"
    # D3: 策略参数草稿 (镜像 ScreenerState)
    strategy_params: dict = field(default_factory=dict)
    history_tree: HistoryTreeState = field(default_factory=HistoryTreeState)
    status_action_key: str | None = None
    is_retrying: bool = False
    # P-SCREENER-01: 导出连点守卫标志 (镜像 ScreenerState.is_exporting, View 渲染期只读禁用导出按钮)
    is_exporting: bool = False
    # UX-03: 空结果时可操作原因横幅 Message (镜像 ScreenerState.empty_message)
    empty_message: Message | None = None
    stock_filter: str = ""
    # DS-02/SC-01: 排除风险警示股 (ST/*ST) 开关，默认开启 (镜像 ScreenerState.exclude_st, View 过滤栏渲染期只读)
    exclude_st: bool = True
    # C2b: 当前页 locale-neutral 原始行 (View 只读 state 快照)
    current_page_rows: tuple = ()
    # D7-3: 当前页切片按 ai_status 拆分的三分区 (镜像 ScreenerState, View 渲染期只读)
    ai_recommended_rows: tuple = ()
    ai_excluded_rows: tuple = ()
    ai_failed_rows: tuple = ()
    # D3-4: 策略执行期业务警告 (镜像 ScreenerState.warnings)
    warnings: tuple = ()
    # AI-03: 本次选股 LLM 调用消耗 (镜像 ScreenerState.ai_usage_summary)
    ai_usage_summary: tuple[int, int, float, int, int] | None = None
    # UX-05: 复盘聚合统计 (镜像 ScreenerState.strategy_stats, 默认空)
    strategy_stats: tuple = ()
    # BIZ-04: AI 结论快照回放归因统计 (镜像 ScreenerState.ai_attribution, 默认空)
    ai_attribution: tuple = ()
    # SEC-01 gap3: 运行时 AI 外发确认对话框内容 (镜像 ScreenerState.pending_egress_ack_*)
    pending_egress_ack_preview: str = ""
    pending_egress_ack_provider: str = ""
    # AI-01: 运行时「本月存在不可计价调用」确认框待决标记 (镜像 ScreenerState.pending_unpriced_ack)
    pending_unpriced_ack: bool = False


class FakeScreenerViewModel:
    """模拟 ScreenerViewModel，记录所有方法调用。

    未显式定义的方法/属性通过 ``__getattr__`` 返回 MagicMock，
    使组件渲染不因缺少 VM 方法而抛 AttributeError。
    """

    def __init__(self) -> None:
        self._state: FakeScreenerState = FakeScreenerState()
        self._subscribers: list[Any] = []
        self.dispose_called: bool = False
        self.method_calls: list[str] = []

    @property
    def state(self) -> FakeScreenerState:
        return self._state

    def subscribe(self, callback: Any) -> Any:
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe

    def _notify(self) -> None:
        snapshot = self._state
        for cb in self._subscribers:
            cb(snapshot)

    def dispose(self) -> None:
        self.dispose_called = True
        self._subscribers.clear()

    # --- ScreenerView 调用的 VM 方法 ---

    def load_strategies(self) -> None:
        self.method_calls.append("load_strategies")
        self._state = replace(self._state, strategies_loaded=True)

    def select_strategy(self, key: str | None) -> None:
        self.method_calls.append(f"select_strategy:{key}")
        self._state = replace(self._state, selected_strategy=key)

    def subscribe_task_manager(self) -> None:
        self.method_calls.append("subscribe_task_manager")

    def unsubscribe_task_manager(self) -> None:
        self.method_calls.append("unsubscribe_task_manager")

    def get_strategy_params(self, key: str | None) -> list:
        return []

    def get_export_data(self) -> Any:
        import pandas as pd

        return pd.DataFrame()

    async def load_history_tree(self, append: bool = False) -> None:
        self.method_calls.append(f"load_history_tree:{append}")

    async def load_history_data(self, *args: Any, **kwargs: Any) -> tuple:
        return (None, "")

    async def export_results(self, filepath: str) -> tuple:
        return (filepath, None)

    async def run_strategy(self, key: str | None, params: dict | None = None) -> None:
        self.method_calls.append("run_strategy")

    async def sort_data(self, col: str, ascending: bool) -> None:
        self.method_calls.append("sort_data")

    def update_strategy_desc(self, key: str | None, params: dict | None = None) -> None:
        pass

    def change_page_size(self, size: int) -> None:
        pass

    def change_page(self, delta: int) -> None:
        pass

    def switch_to_history(self) -> None:
        pass

    def switch_to_realtime(self) -> None:
        pass

    def set_history_viewing_status(self, display: str, label: str | None = None) -> None:
        pass

    def __getattr__(self, name: str) -> Any:
        """未显式定义的属性/方法返回 MagicMock，避免 AttributeError。"""
        if name.startswith("_"):
            raise AttributeError(name)
        return MagicMock()


# ============================================================================
# Spike 测试
# ============================================================================


@pytest.fixture
def mock_screener_vm(monkeypatch):
    """注入 FakeScreenerViewModel 替换 ScreenerViewModel。"""
    fake_vm = FakeScreenerViewModel()

    def _factory() -> FakeScreenerViewModel:
        return fake_vm

    # monkeypatch ScreenerViewModel 类，使 factory lambda 返回 fake_vm
    monkeypatch.setattr("ui.views.screener_view.ScreenerViewModel", lambda: fake_vm)
    return fake_vm


class TestScreenerViewSpike:
    """Spike：验证 attach_fake_page 能驱动 ScreenerView 渲染。"""

    def test_mount_produces_container(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_screener_vm,
    ) -> None:
        """挂载 ScreenerView 不抛异常，返回 ft.Container。"""
        from ui.views.screener_view import ScreenerView

        component = make_component(ScreenerView)
        run_mount_effects(component)

        # 验证返回值是 ft.Control 子类
        from tests.unit.ui.component_renderer import render_once

        result = render_once(component)
        assert isinstance(result, ft.Control)

    def test_mount_triggers_vm_subscribe_and_load_strategies(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_screener_vm,
    ) -> None:
        """挂载后 VM.subscribe 被调用 + load_strategies 被调用。"""
        from ui.views.screener_view import ScreenerView

        component = make_component(ScreenerView)
        run_mount_effects(component)

        # VM subscribe 被调用（use_viewmodel hook 注册）
        assert len(mock_screener_vm._subscribers) > 0
        # load_strategies 被调用（mount effect）
        assert "load_strategies" in mock_screener_vm.method_calls

    def test_mount_triggers_task_manager_subscribe(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_screener_vm,
    ) -> None:
        """挂载后 subscribe_task_manager 被调用。"""
        from ui.views.screener_view import ScreenerView

        component = make_component(ScreenerView)
        run_mount_effects(component)

        assert "subscribe_task_manager" in mock_screener_vm.method_calls

    def test_unmount_triggers_dispose_and_unsubscribe(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_screener_vm,
    ) -> None:
        """卸载后 dispose + unsubscribe_task_manager 被调用。"""
        from ui.views.screener_view import ScreenerView

        component = make_component(ScreenerView)
        run_mount_effects(component)

        assert mock_screener_vm.dispose_called is False

        run_unmount_effects(component)

        assert mock_screener_vm.dispose_called is True
        assert "unsubscribe_task_manager" in mock_screener_vm.method_calls
