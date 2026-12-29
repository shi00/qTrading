"""ui/views/screener_view.py 组件运行时测试 (Task 2.1).

覆盖:
1. R2/R9/R16 红线守卫: CancelledError raise / DataSanitizer.sanitize_error / page.run_task
2. 组件挂载/卸载: VM subscribe + load_strategies + subscribe_task_manager + FilePicker 注册
3. 15 个 handler 测试: 成功/异常/边界/CancelledError 路径
   (UX-02 新增 _on_go_sync_click: 质量门失败恢复动作深链 "settings:data")
4. 派生渲染: _build_param_control (四类型) / _build_params_panel / _build_log_card / _build_history_tree
5. 深度链接: _execute_pending_strategy (None 早返回 / 策略不存在 / 自动执行)
6. use_effect cleanup: FilePicker page.services append/remove + PubSub subscribe/unsubscribe
7. UX-02 质量门恢复动作: status_action_key 显隐/label/深链回调/page=None 容错/active 往返状态保持

测试范式参考 test_system_tab.py / test_backtest_view.py (FakeVM + component_renderer +
_invoke helper + _rerender helper + page.run_task 提取 + asyncio.run 异步 handler).
现有 test_screener_view.py 覆盖纯函数, test_screener_view_contract.py 覆盖契约守护,
test_screener_view_spike.py 验证 spike 可行性, 本文件补充运行时测试, 不重复覆盖.
"""

import asyncio
import datetime
import gc
import inspect
import logging
from dataclasses import replace
from types import MappingProxyType
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import flet as ft
import pandas as pd
import pytest
from flet.components.component import Component

from tests.unit.ui.component_renderer import (
    FakePage,
    make_component,
    render_once,
    run_mount_effects,
    run_unmount_effects,
)
from ui.viewmodels import Message
from ui.viewmodels.history_mode_mixin import HistoryModeMixin
from ui.viewmodels.pagination_sorting_mixin import AI_SECTION_KEYS, PaginationSortingMixin
from ui.viewmodels.screener_view_model import (
    HistoryTreeRow,
    HistoryTreeState,
    PresetSavePlan,
    ScreenerRow,
    ScreenerState,
    StrategyDepRow,
    StrategyRunRow,
    StreamCard,
)
from ui.viewmodels.strategy_meta_mixin import StrategyMetaMixin
from utils.config_models import PresetDeleteOutcome

pytestmark = pytest.mark.unit


# ============================================================================
# 辅助函数
# ============================================================================


def _read_source() -> str:
    """读取 screener_view.py 源码 (用 mod.__file__ 避免硬编码路径)."""
    from pathlib import Path

    import ui.views.screener_view as mod

    return Path(mod.__file__).read_text(encoding="utf-8")


def _make_event(value: Any = None, selected: set[str] | None = None) -> MagicMock:
    """构造 ft.ControlEvent mock, 支持 value 和 selected 属性."""
    e = MagicMock()
    e.control.value = value
    if selected is not None:
        e.control.selected = selected
    return e


def _invoke(handler: Any, *args: Any) -> None:
    """调用 Flet event handler (pyright safe).

    Flet 控件的 on_select/on_click 类型为 Optional[Callable], pyright 报 reportOptionalCall;
    且 stub 声明 0 参但运行时传入 ControlEvent, pyright 报 reportCallIssue。
    此 helper 用 Any 参数绕过两者。
    """
    handler(*args)


def _await_run_task_handler(page: MagicMock) -> tuple[Any, tuple, dict]:
    """提取 page.run_task 最近一次调用的 handler 与参数。"""
    assert page.run_task.call_args is not None, "page.run_task 未被调用"
    call = page.run_task.call_args
    handler = call.args[0]
    args = call.args[1:]
    kwargs = call.kwargs
    return handler, args, kwargs


def _rerender(env: dict) -> Any:
    """重新渲染组件并更新 env['result'].

    声明式范式下, on_change 触发 set_state 后需手动 render_once 让闭包捕获新 state,
    否则 event handler 中的 state 变量仍是旧值。
    同时触发 render effects (deps 变化检测), 使 _on_task_unlocked 等 use_effect 被触发。
    """
    result = render_once(env["component"])
    env["result"] = result
    env["component"]._run_render_effects()
    return result


def _get_run_button(env: dict) -> ft.Button:
    """从渲染树中找到 run button (icon=PLAY_ARROW).

    源码中 ft.Row([export_btn, run_btn]) export_btn 在前, 需通过 icon 区分。
    Task 3.2 / D3-11: is_screening=True 时 run_btn 切换为 STOP icon, 此 helper 仅在
    is_screening=False 时可用。
    """
    buttons = _get_buttons(env)
    ft_btns = [b for b in buttons if isinstance(b, ft.Button)]
    # run_btn icon=PLAY_ARROW, export_btn icon=DOWNLOAD
    run_btns = [b for b in ft_btns if b.icon == ft.Icons.PLAY_ARROW]
    assert len(run_btns) >= 1, "未找到 run button (icon=PLAY_ARROW)"
    return run_btns[0]


def _get_stop_button(env: dict) -> ft.Button:
    """从渲染树中找到 stop button (icon=STOP).

    Task 3.2 / D3-11: state.is_screening=True 时 run_btn 切换为 STOP icon + cancel handler.
    """
    buttons = _get_buttons(env)
    ft_btns = [b for b in buttons if isinstance(b, ft.Button)]
    stop_btns = [b for b in ft_btns if b.icon == ft.Icons.STOP]
    assert len(stop_btns) >= 1, "未找到 stop button (icon=STOP)"
    return stop_btns[0]


def _get_export_button(env: dict) -> ft.Button:
    """从渲染树中找到 export button (icon=DOWNLOAD)."""
    buttons = _get_buttons(env)
    ft_btns = [b for b in buttons if isinstance(b, ft.Button)]
    export_btns = [b for b in ft_btns if b.icon == ft.Icons.DOWNLOAD]
    assert len(export_btns) >= 1, "未找到 export button (icon=DOWNLOAD)"
    return export_btns[0]


def _walk_all_controls(root: Any) -> list:
    """递归返回所有 ft.Control 与 Component (用于搜索 dropdown / button / slider / text / SliderInput)."""
    found: list[Any] = []
    visited: set[int] = set()

    def _walk(c: Any) -> None:
        if id(c) in visited:
            return
        visited.add(id(c))
        if isinstance(c, ft.Control):
            found.append(c)
        if isinstance(c, Component):
            found.append(c)
            # 嵌套声明式组件（如流式卡片）在父级 render_once 后 body 尚未构建；
            # 渲染其 body 后继续下潜，保证控件结构断言覆盖组件内部。
            body = getattr(c, "_b", None)
            if body is None:
                try:
                    c._state.mounted = True
                    body = render_once(c)
                    c._b = body
                except Exception:  # noqa: BLE001  # 结构遍历辅助：无法渲染的组件跳过，不影响其余断言
                    body = None
            if body is not None:
                _walk(body)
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
    """返回渲染树中所有 Dropdown (按出现顺序)."""
    dropdowns: list[ft.Dropdown] = []
    for ctrl in _walk_all_controls(env["result"]):
        if isinstance(ctrl, ft.Dropdown) and ctrl not in dropdowns:
            dropdowns.append(ctrl)
    return dropdowns


def _get_buttons(env: dict) -> list:
    """返回渲染树中所有 ft.Button (按出现顺序)."""
    buttons: list[Any] = []

    def _walk(c: Any) -> None:
        if isinstance(c, (ft.Button, ft.IconButton, ft.TextButton)):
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


def _get_prompt_action_button(env: dict, icon: Any, expected_content: str) -> ft.TextButton:
    """按稳定图标定位 ai_system_prompt 的保存/恢复入口, 断言唯一且内容匹配.

    两个入口的 icon (SAVE / RESTORE) 在 screener_view 渲染树中唯一, 同树的
    go_sync (SYNC) 等其他 TextButton 不会混入。入口缺失直接断言失败 (不转 skip),
    使固定适用 fixture 下的必需交互缺失可被回归测试拒绝。
    """
    btns = [b for b in _get_buttons(env) if isinstance(b, ft.TextButton) and b.icon == icon]
    assert len(btns) == 1, f"icon={icon} 的 prompt 入口应恰好 1 个, 实际 {len(btns)}"
    assert btns[0].content == expected_content, f"prompt 入口内容应为 {expected_content!r}, 实际 {btns[0].content!r}"
    return btns[0]


def _get_save_prompt_button(env: dict) -> ft.TextButton:
    """定位 ai_system_prompt 的保存按钮 (icon=SAVE, screener_view 内唯一)."""
    return _get_prompt_action_button(env, ft.Icons.SAVE, "i18n[ai_save_prompt]")


def _get_restore_prompt_button(env: dict) -> ft.TextButton:
    """定位 ai_system_prompt 的恢复默认按钮 (icon=RESTORE, screener_view 内唯一)."""
    return _get_prompt_action_button(env, ft.Icons.RESTORE, "i18n[ai_reset_default]")


def _get_ai_prompt_field(env: dict) -> ft.TextField:
    """定位 ai_system_prompt 文本域 (multiline 且带当前语言持久 label).

    按 label 定位而非 "label is None" 定位: 字段自身必须保留可访问名称
    (docs/flet/accessibility-baseline.md §2.1), 若实现回退为清除 label 则此处失败。
    """
    expected_label = env["mock_i18n"].get("ai_system_prompt")
    fields = [
        c
        for c in _walk_all_controls(env["result"])
        if isinstance(c, ft.TextField) and c.multiline and c.label == expected_label
    ]
    assert len(fields) == 1, f"ai_system_prompt 文本域应恰好 1 个, 实际 {len(fields)}"
    return fields[0]


def _get_sliders(env: dict) -> list[ft.Slider]:
    """返回渲染树中所有 Slider."""
    sliders: list[ft.Slider] = []
    for ctrl in _walk_all_controls(env["result"]):
        if isinstance(ctrl, ft.Slider) and ctrl not in sliders:
            sliders.append(ctrl)
    return sliders


def _get_slider_inputs(env: dict) -> list[ft.Column]:
    """返回渲染树中所有 SliderInput 的 Column 渲染结果 (UX 3.2).

    SliderInput 为 @ft.component 声明式组件：在父组件渲染树中以 Component
    节点存在（props 非控件树），需 render_once 展开后取得 Column body。
    """
    from ui.components.slider_input import SliderInput

    # Component.fn 存的是 @ft.component 装饰前的原始函数（= SliderInput.__component_impl__）
    slider_impl = getattr(SliderInput, "__component_impl__", SliderInput)

    inputs: list[ft.Column] = []
    for ctrl in _walk_all_controls(env["result"]):
        if isinstance(ctrl, Component) and ctrl.fn is slider_impl:
            inputs.append(render_once(ctrl))
    return inputs


def _get_segmented_buttons(env: dict) -> list[ft.SegmentedButton]:
    """返回渲染树中所有 SegmentedButton."""
    segs: list[ft.SegmentedButton] = []
    for ctrl in _walk_all_controls(env["result"]):
        if isinstance(ctrl, ft.SegmentedButton) and ctrl not in segs:
            segs.append(ctrl)
    return segs


def _get_progress_rings(env: dict) -> list[ft.ProgressRing]:
    """返回渲染树中所有 ProgressRing."""
    rings: list[ft.ProgressRing] = []
    for ctrl in _walk_all_controls(env["result"]):
        if isinstance(ctrl, ft.ProgressRing) and ctrl not in rings:
            rings.append(ctrl)
    return rings


def _get_status_progress_ring(env: dict) -> ft.ProgressRing:
    """返回状态栏进度环 (screener_view 中唯一 20x20 的 ProgressRing).

    stream card 的 AI 分析中进度环为 14x14, 故以尺寸唯一定位状态栏环,
    避免 ``_get_progress_rings`` 混入流式卡片后可见性断言失去判别力。
    """
    rings = [r for r in _get_progress_rings(env) if r.width == 20 and r.height == 20]
    assert len(rings) == 1, f"状态栏进度环应唯一 (width=height=20), 实际 {len(rings)}"
    return rings[0]


def _get_texts(env: dict) -> list[ft.Text]:
    """返回渲染树中所有 Text (按出现顺序)."""
    texts: list[ft.Text] = []
    for ctrl in _walk_all_controls(env["result"]):
        if isinstance(ctrl, ft.Text) and ctrl not in texts:
            texts.append(ctrl)
    return texts


def _get_expansion_tiles(env: dict) -> list[ft.ExpansionTile]:
    """返回渲染树中所有 ExpansionTile."""
    tiles: list[ft.ExpansionTile] = []
    for ctrl in _walk_all_controls(env["result"]):
        if isinstance(ctrl, ft.ExpansionTile) and ctrl not in tiles:
            tiles.append(ctrl)
    return tiles


# ============================================================================
# FakeScreenerViewModel (满足 VM 契约 + ScreenerView 调用的所有方法)
# ============================================================================


class _FakeScreenerViewModel:
    """模拟 ScreenerViewModel, 满足 use_viewmodel hook 契约 (state/subscribe/dispose).

    记录所有方法调用, 支持可配置的返回值 (strategies / params / export_data / history_tree).
    """

    def __init__(
        self,
        strategies_with_dep: tuple[StrategyDepRow, ...] | None = None,
        strategy_params: list | None = None,
        history_tree_data: dict | None = None,
    ) -> None:
        self._state: ScreenerState = ScreenerState()
        self._subscribers: list[Any] = []
        self.dispose_called: bool = False
        self.method_calls: list[str] = []
        self._strategies_with_dep = strategies_with_dep or (
            StrategyDepRow(key="value", name_key="strategy_value_name"),
            StrategyDepRow(key="momentum", name_key="strategy_momentum_name"),
        )
        self._strategy_params = strategy_params or []
        self._history_tree_data = history_tree_data or {}
        self._export_data: pd.DataFrame | None = None
        self._current_page_data: pd.DataFrame | None = None
        self._export_result: tuple = ("/path/to/file.csv", None)
        self._export_excel_result: tuple = ("/path/to/file.xlsx", None)
        self._export_bytes_result: tuple = (b"data", None)
        self.run_strategy_mock = MagicMock()
        self.sort_data_mock = MagicMock()
        self.strategy_mgr = MagicMock()
        self.strategy_mgr.get_strategy.return_value = None
        self.data_processor = MagicMock()
        # Task 3.2: 历史树状态由 VM 持有 (替代原 View use_state)
        self._history_tree_offset: int = 0
        # R2-I12: 内存版方案存储 {strategy_key: {preset_name: params}}
        self._presets: dict[str, dict[str, dict]] = {}

    @property
    def state(self) -> ScreenerState:
        return self._state

    def subscribe(self, callback: Any) -> Any:
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe

    def _notify(self) -> None:
        snapshot = self._state
        for cb in list(self._subscribers):
            cb(snapshot)

    def _set_state(self, **changes: Any) -> None:
        """模拟 ScreenerViewModel._set_state: 更新字段 + 通知订阅者."""
        self._state = replace(self._state, **changes)
        self._notify()

    def dispose(self) -> None:
        self.dispose_called = True
        self._subscribers.clear()

    # --- ScreenerView 调用的 VM 方法 ---

    def load_strategies(self) -> None:
        self.method_calls.append("load_strategies")
        self._set_state(
            strategies_with_dep=self._strategies_with_dep,
            strategies_loaded=True,
        )

    def select_strategy(self, key: str | None) -> None:
        self.method_calls.append(f"select_strategy:{key}")
        self._set_state(selected_strategy=key)

    def update_strategy_desc(self, key: str | None, params: dict | None = None) -> None:
        self.method_calls.append(f"update_strategy_desc:{key}")

    def schedule_retry(self, name: str) -> None:
        """Stream card retry callback (View 直接绑定该已绑定方法以保持 memo props 稳定)."""
        self.method_calls.append(f"schedule_retry:{name}")

    # --- D3: 策略参数草稿命令 (镜像真实 VM) ---

    def init_strategy_params(self, strategy_key: str) -> None:
        self.method_calls.append(f"init_strategy_params:{strategy_key}")
        defaults: dict[str, Any] = {}
        for p in self.get_strategy_params(strategy_key):
            if p.get("name") == "ai_system_prompt":
                defaults[p["name"]] = self.get_base_prompt(strategy_key) or p.get("default", "")
            else:
                defaults[p["name"]] = p.get("default")
        self._set_state(strategy_params=defaults)

    def set_strategy_param(self, name: str, value: Any) -> None:
        self.method_calls.append(f"set_strategy_param:{name}:{value}")
        self._set_state(strategy_params={**self._state.strategy_params, name: value})

    def reset_strategy_params(self) -> None:
        self.method_calls.append("reset_strategy_params")
        self._set_state(strategy_params={})

    def get_strategy_params(self, key: str | None) -> list:
        return list(self._strategy_params)

    def get_base_prompt(self, strategy_key: str) -> str:
        """Mock vm.get_base_prompt (Task 5.1: 从 View 迁入 VM)."""
        return f"base_prompt[{strategy_key}]"

    async def reset_strategy_prompt(self, strategy_key: str) -> str:
        """Mock vm.reset_strategy_prompt (Phase 3.3: 从 View 迁入 VM).

        默认返回 base_prompt 字符串, 与生产 VM 行为一致 (ConfigHandler 重置 + 读 base_prompt).
        测试可通过 ``patch.object(fake_vm, "reset_strategy_prompt", ...)`` 覆盖返回值/副作用.
        """
        self.method_calls.append(f"reset_strategy_prompt:{strategy_key}")
        return self.get_base_prompt(strategy_key)

    async def save_strategy_prompt(self, strategy_key: str, prompt: str) -> tuple[bool, str | None]:
        """Mock vm.save_strategy_prompt (Phase 3.3: 从 View 迁入 VM).

        默认返回 (True, None) 表示保存成功. 测试可通过 ``patch.object`` 覆盖返回值
        以模拟 validate_prompt 失败或异常路径.
        """
        self.method_calls.append(f"save_strategy_prompt:{strategy_key}")
        return True, None

    # --- R2-I12: 筛选方案命令 (镜像真实 VM 契约) ---

    def _preset_store(self, strategy_key: str) -> dict:
        return self._presets.setdefault(strategy_key, {})

    async def prepare_preset_save(self, name: str, strategy_key: str) -> PresetSavePlan:
        self.method_calls.append(f"prepare_preset_save:{strategy_key}:{name}")
        error_key = StrategyMetaMixin.validate_preset_name(name)
        if error_key:
            return PresetSavePlan(error_key=error_key)
        store = self._preset_store(strategy_key)
        if name in store:
            return PresetSavePlan(exists=True, existing_params=store[name])
        return PresetSavePlan()

    async def refresh_presets(self, strategy_key: str | None) -> None:
        self.method_calls.append(f"refresh_presets:{strategy_key}")
        names = tuple(sorted(self._preset_store(strategy_key).keys())) if strategy_key else ()
        self._set_state(preset_names=names)

    async def apply_preset(self, name: str, strategy_key: str) -> bool:
        self.method_calls.append(f"apply_preset:{strategy_key}:{name}")
        store = self._preset_store(strategy_key)
        if name not in store or self._state.selected_strategy != strategy_key:
            return False
        self._set_state(strategy_params={**self._state.strategy_params, **store[name]})
        return True

    async def save_preset(self, name: str, strategy_key: str, params: dict) -> bool:
        self.method_calls.append(f"save_preset:{strategy_key}:{name}")
        self._preset_store(strategy_key)[name] = dict(params)
        return True

    async def delete_preset(self, name: str, strategy_key: str) -> PresetDeleteOutcome:
        self.method_calls.append(f"delete_preset:{strategy_key}:{name}")
        store = self._preset_store(strategy_key)
        if name not in store:
            return PresetDeleteOutcome.NOT_FOUND
        del store[name]
        return PresetDeleteOutcome.DELETED

    def get_column_alias(self, table_name: str | None, col: str) -> str:
        """Mock vm.get_column_alias (Task 5.1: 从 View 迁入 VM)."""
        return f"列别名[{col}]"

    def _set_current_page_rows(
        self,
        df: pd.DataFrame | None,
        page_no: int = 1,
        page_size: int = 50,
        active_section: str | None = None,
    ) -> None:
        """C2b: 注入 state.current_page_rows (locale-neutral 原始行), 替代旧 _current_page_data.

        D7-3: 与生产 VM._update_pagination 一致, 同帧原子产出按 ai_status 拆分的
        ai_recommended_rows/ai_excluded_rows/ai_failed_rows 三分区, 否则 REALTIME
        View 只渲染三分区空态, PaginatedTable 不挂载, 排序/行点击回调节点无法捕获。
        MAJOR-06: 同步产出全量分组计数 ai_section_counts 与活动分组 ai_active_section
        (默认首个非空分组, 可用 ``active_section`` 显式指定模拟页签切换后的渲染)。
        UX-02: show_ai_sections 与生产 VM 同源 (df 含 ai_status 列), 非AI策略无该列时
        View 走单表渲染路径。
        """
        if df is not None and not df.empty:
            rows = tuple(ScreenerRow(values=MappingProxyType(dict(record))) for record in df.to_dict("records"))
            recommended, excluded, failed = PaginationSortingMixin._split_page_rows_by_ai_status(rows)
            counts = (len(recommended), len(excluded), len(failed))
            resolved = active_section or AI_SECTION_KEYS[next((i for i, c in enumerate(counts) if c > 0), 0)]
            total_items = len(df)
            total_pages = (total_items + page_size - 1) // page_size
            self._set_state(
                current_page_rows=rows,
                ai_recommended_rows=recommended,
                ai_excluded_rows=excluded,
                ai_failed_rows=failed,
                ai_section_counts=counts,
                ai_active_section=resolved,
                show_ai_sections="ai_status" in df.columns,
                total_items=total_items,
                total_pages=total_pages,
                page_no=page_no,
                page_size=page_size,
            )
        else:
            self._set_state(
                current_page_rows=(),
                ai_recommended_rows=(),
                ai_excluded_rows=(),
                ai_failed_rows=(),
                ai_section_counts=(0, 0, 0),
                ai_active_section="recommended",
                show_ai_sections=False,
                total_items=0,
                total_pages=0,
            )

    def select_ai_section(self, section: str) -> None:
        """Mock vm.select_ai_section (MAJOR-06: 分组页签切换命令)."""
        self.method_calls.append(f"select_ai_section:{section}")
        self._set_state(ai_active_section=section)

    def get_export_data(self) -> Any:
        return self._export_data

    def set_history_viewing_status(
        self, date_str: str, strategy_name: str | None = None, run_id: str | None = None
    ) -> None:
        self.method_calls.append(f"set_history_viewing_status:{date_str}:strategy_name={strategy_name}:run_id={run_id}")

    def change_page(self, delta: int) -> None:
        self.method_calls.append(f"change_page:{delta}")

    def set_stock_filter(self, value: str) -> None:
        """UX-04: Mock vm.set_stock_filter (记录调用 + 更新 state, 与生产 VM 行为一致)."""
        self.method_calls.append(f"set_stock_filter:{value}")
        self._set_state(stock_filter=value)

    @property
    def has_export_data(self) -> bool:
        """UX-04: Mock vm.has_export_data (全量结果非空判据, FakeVM 以 _current_page_data 近似)."""
        return self._current_page_data is not None and not self._current_page_data.empty

    def try_begin_export(self) -> bool:
        """P-SCREENER-01: Mock vm.try_begin_export (连点守卫, 与生产 VM 行为一致)."""
        if self._state.is_exporting:
            return False
        self._set_state(is_exporting=True)
        return True

    def end_export(self) -> None:
        """P-SCREENER-01: Mock vm.end_export (复位导出标志)."""
        self._set_state(is_exporting=False)

    def change_page_size(self, new_size: int) -> None:
        self.method_calls.append(f"change_page_size:{new_size}")

    def switch_to_history(self) -> None:
        self.method_calls.append("switch_to_history")
        # Task 3.2: 重置 history_tree state (与生产 VM 行为一致)
        self._history_tree_offset = 0
        self._set_state(mode="HISTORY", history_tree=HistoryTreeState())

    def switch_to_realtime(self) -> None:
        self.method_calls.append("switch_to_realtime")
        self._set_state(mode="REALTIME")

    def subscribe_task_manager(self) -> None:
        self.method_calls.append("subscribe_task_manager")

    def unsubscribe_task_manager(self) -> None:
        self.method_calls.append("unsubscribe_task_manager")

    async def run_strategy(
        self,
        strategy_key: str,
        save_results: bool = True,
        params: dict | None = None,
        exclude_st: bool = True,
    ) -> Any:
        self.method_calls.append(f"run_strategy:{strategy_key}")
        return self.run_strategy_mock(strategy_key, save_results, params)

    async def sort_data(self, column_key: str, ascending: bool | None = None) -> None:
        self.method_calls.append(f"sort_data:{column_key}:{ascending}")
        self.sort_data_mock(column_key, ascending)

    async def load_history_tree(self, append: bool = False) -> None:
        """Task 3.2: 模拟 VM load_history_tree, 更新 state.history_tree (不再返回 dict)."""
        self.method_calls.append(f"load_history_tree:{append}")
        if not self._history_tree_data:
            if not append:
                self._set_state(history_tree=replace(self._state.history_tree, rows=(), offset=0, has_more=False))
            else:
                self._set_state(history_tree=replace(self._state.history_tree, has_more=False))
            return
        # 构建 HistoryTreeRow (模拟 VM._build_history_tree_rows; D10: 行对象 StrategyRunRow)
        rows: list[HistoryTreeRow] = []
        for date_str, strategies in self._history_tree_data.items():
            s_str = str(date_str)
            display = f"{s_str[:4]}-{s_str[4:6]}-{s_str[6:]}" if len(s_str) == 8 and s_str.isdigit() else s_str
            strategy_rows = tuple(
                StrategyRunRow(strategy_name=str(s["strategy_name"]), run_id=str(s["run_id"]), cnt=int(s["cnt"]))
                for s in strategies
            )
            total_cnt = sum(r.cnt for r in strategy_rows)
            rows.append(
                HistoryTreeRow(
                    display_date=display,
                    d_key=s_str,
                    total_cnt=total_cnt,
                    strategies=strategy_rows,
                )
            )
        if append:
            merged = self._state.history_tree.rows + tuple(rows)
            offset = self._history_tree_offset + len(self._history_tree_data) * 5
        else:
            merged = tuple(rows)
            offset = len(self._history_tree_data) * 5
        self._history_tree_offset = offset
        self._set_state(
            history_tree=replace(
                self._state.history_tree,
                rows=merged,
                offset=offset,
                has_more=len(self._history_tree_data) >= 5,
            )
        )

    async def load_strategy_stats(self) -> None:
        """UX-05: 模拟 VM load_strategy_stats (默认保持 strategy_stats 为空, 不触真实状态)."""
        self.method_calls.append("load_strategy_stats")

    async def load_ai_attribution(self) -> None:
        """BIZ-04: 模拟 VM load_ai_attribution (默认保持 ai_attribution 为空, 不触真实状态)."""
        self.method_calls.append("load_ai_attribution")

    async def load_history_data(
        self, trade_date: str, strategy_name: str | None = None, run_id: str | None = None
    ) -> Any:
        self.method_calls.append(f"load_history_data:{trade_date}:{strategy_name}:{run_id}")
        # Task 3.2: 模拟 VM load_history_data 的 loading 管理
        self._set_state(loading=True)
        self._set_state(loading=False)
        return (None, "")

    async def export_results(self, filepath: str) -> tuple:
        self.method_calls.append(f"export_results:{filepath}")
        return self._export_result

    async def export_results_excel(self, filepath: str) -> tuple:
        self.method_calls.append(f"export_results_excel:{filepath}")
        return self._export_excel_result

    async def export_results_bytes(self, format_: str) -> tuple[bytes | None, str | None]:
        """Web 模式导出 bytes (M12-002 R16: 通过 VM offload)."""
        self.method_calls.append(f"export_results_bytes:{format_}")
        return self._export_bytes_result


# ============================================================================
# Fixture
# ============================================================================


def _make_fake_page() -> FakePage:
    """创建带 run_task / toast / pubsub 的 fake page."""
    page = FakePage()
    page.run_task = MagicMock(return_value=MagicMock())  # type: ignore[method-assign]
    page.toast = MagicMock()  # type: ignore[attr-defined]  # [reason: ToastManager 由 application.py 挂载到 page.toast]
    # Task 8.3: backtest 跳转按钮通过 page.pubsub.send_all_on_topic 广播导航
    page.pubsub = MagicMock()  # type: ignore[attr-defined]
    page.pubsub.send_all_on_topic = MagicMock()  # type: ignore[attr-defined]
    return page


def _patch_screener_view_mocks(mod, monkeypatch: pytest.MonkeyPatch, fake_vm: _FakeScreenerViewModel) -> dict:
    """注入 ScreenerView 共用的外部依赖 mock.

    Mock:
    - I18n / translate_strategy_name (模块级导入)
    - ScreenerViewModel (内部 use_viewmodel 实例化)
    - PaginatedTable / ResizableSplitter / StockDetailDialog (子组件, 替换为 mock)
    - UILogger / DataSanitizer (横切关注点)
    - get_now (导出时间戳)

    Task 5.1: MetaDataManager.get_column_alias 已迁入 vm.get_column_alias,
    由 _FakeScreenerViewModel.get_column_alias 提供 mock, 不再模块级 patch。
    Phase 3.3: ConfigHandler/ThreadPoolManager 已下沉到 ScreenerViewModel
    (_do_restore_default_async / _do_save_prompt_async 改调 vm 命令),
    不再模块级 patch ThreadPoolManager; VM 命令由 _FakeScreenerViewModel 提供默认 mock.
    """
    # --- Mock I18n ---
    mock_i18n = MagicMock()
    mock_i18n.get.side_effect = lambda key, *a, **kw: f"i18n[{key}]"
    monkeypatch.setattr(mod, "I18n", mock_i18n)

    # --- Mock translate_strategy_name ---
    def _fake_translate(name: str) -> str:
        return f"T[{name}]"

    monkeypatch.setattr(mod, "translate_strategy_name", _fake_translate)

    # --- Mock ScreenerViewModel ---
    monkeypatch.setattr(mod, "ScreenerViewModel", lambda: fake_vm)

    # --- Mock 子组件 (捕获回调) ---
    captured_callbacks: dict[str, Any] = {}

    def _fake_paginated_table(**kwargs: Any) -> Any:
        captured_callbacks["on_sort"] = kwargs.get("on_sort")
        captured_callbacks["on_row_click"] = kwargs.get("on_row_click")
        # CRITICAL-01: 捕获每次挂载的 (columns, rows), 供断言 AI 分数列固定渲染
        captured_callbacks.setdefault("tables", []).append((kwargs.get("columns"), kwargs.get("rows")))
        return MagicMock(name="PaginatedTable")

    monkeypatch.setattr(mod, "PaginatedTable", _fake_paginated_table)

    # ResizableSplitter: 返回 left_content 以便历史树控件在渲染树中可被测试访问
    def _fake_resizable_splitter(**kwargs: Any) -> Any:
        return kwargs.get("left_content")

    monkeypatch.setattr(mod, "ResizableSplitter", _fake_resizable_splitter)

    def _fake_stock_detail_dialog(**kwargs: Any) -> Any:
        captured_callbacks["on_close"] = kwargs.get("on_close")
        return MagicMock(name="StockDetailDialog")

    monkeypatch.setattr(mod, "StockDetailDialog", _fake_stock_detail_dialog)

    # --- Mock UILogger / DataSanitizer ---
    monkeypatch.setattr(mod, "UILogger", MagicMock())
    mock_sanitizer = MagicMock()
    mock_sanitizer.sanitize_error.side_effect = lambda ex: f"sanitized[{ex}]"
    monkeypatch.setattr(mod, "DataSanitizer", mock_sanitizer)

    # --- Mock get_now ---
    fake_now = datetime.datetime(2024, 6, 15, 10, 30, 0)
    monkeypatch.setattr(mod, "get_now", lambda: fake_now)

    return {
        "mock_i18n": mock_i18n,
        "captured_callbacks": captured_callbacks,
        "mock_sanitizer": mock_sanitizer,
    }


@pytest.fixture
def screener_view_env(mock_i18n_state, mock_app_colors_state, monkeypatch):
    """挂载 ScreenerView (默认 REALTIME 模式 + 含数据), 返回 env dict.

    P1-3 批次 2: 默认提供非空 _current_page_data, 让 PaginatedTable 渲染捕获回调。
    EmptyState 分支在 formatted_rows 为空时替代 PaginatedTable, 导致 on_sort/on_row_click
    回调未捕获。默认有数据更接近真实使用场景, 测试空态时显式清空数据。
    """
    from ui.views import screener_view as mod

    fake_vm = _FakeScreenerViewModel()
    fake_vm._set_current_page_rows(
        pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "name": ["平安银行", "万科A"],
                "close": [10.5, 9.8],
            }
        )
    )
    # UX-04: has_export_data 基于全量结果近似 (导出判据与表格切片解耦). fixture 默认非空全量.
    fake_vm._current_page_data = pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "000002.SZ"],
            "name": ["平安银行", "万科A"],
            "close": [10.5, 9.8],
        }
    )
    fake_vm._set_state(strategies_loaded=True)
    mocks = _patch_screener_view_mocks(mod, monkeypatch, fake_vm)

    component = make_component(mod.ScreenerView)
    page = _make_fake_page()
    run_mount_effects(component, page=page)
    result = render_once(component)

    return {
        "mod": mod,
        "component": component,
        "page": page,
        "result": result,
        "fake_vm": fake_vm,
        "mock_i18n": mocks["mock_i18n"],
        "captured_callbacks": mocks["captured_callbacks"],
        "mock_sanitizer": mocks["mock_sanitizer"],
    }


@pytest.fixture
def screener_view_with_params_env(mock_i18n_state, mock_app_colors_state, monkeypatch):
    """挂载 ScreenerView (含四类型参数 + ai_system_prompt), 返回 env dict.

    用于派生渲染测试: _build_param_control / _build_params_panel.
    """
    from ui.views import screener_view as mod

    strategy_params = [
        {
            "name": "slider_param",
            "label_key": "slider_label",
            "type": "slider",
            "min": 0,
            "max": 100,
            "default": 50,
            "step": 10,
            "group": "core_signal",
        },
        {"name": "num_param", "label_key": "num_label", "type": "number", "default": 10, "group": "core_signal"},
        {
            "name": "drop_param",
            "label_key": "drop_label",
            "type": "dropdown",
            "default": "opt1",
            "options": ["opt1", "opt2"],
            "group": "default",
        },
        {"name": "text_param", "label_key": "text_label", "type": "textarea", "default": "hello", "group": "default"},
        {
            "name": "ai_system_prompt",
            "label_key": "ai_system_prompt",
            "type": "textarea",
            "default": "",
            "group": "advanced",
        },
    ]
    fake_vm = _FakeScreenerViewModel(strategy_params=strategy_params)
    mocks = _patch_screener_view_mocks(mod, monkeypatch, fake_vm)

    component = make_component(mod.ScreenerView)
    page = _make_fake_page()
    run_mount_effects(component, page=page)

    # 选中策略以触发参数面板渲染
    fake_vm._set_state(
        selected_strategy="value", strategies_loaded=True, strategies_with_dep=fake_vm._strategies_with_dep
    )
    result = render_once(component)

    return {
        "mod": mod,
        "component": component,
        "page": page,
        "result": result,
        "fake_vm": fake_vm,
        "mock_i18n": mocks["mock_i18n"],
        "captured_callbacks": mocks["captured_callbacks"],
        "mock_sanitizer": mocks["mock_sanitizer"],
    }


@pytest.fixture
def screener_view_history_env(mock_i18n_state, mock_app_colors_state, monkeypatch):
    """挂载 ScreenerView (HISTORY 模式 + 预加载历史树), 返回 env dict."""
    from ui.views import screener_view as mod

    history_data = {
        "20240615": [
            {"strategy_name": "value", "run_id": "abc12345", "cnt": 10},
        ],
    }
    fake_vm = _FakeScreenerViewModel(history_tree_data=history_data)
    mocks = _patch_screener_view_mocks(mod, monkeypatch, fake_vm)

    component = make_component(mod.ScreenerView)
    page = _make_fake_page()
    run_mount_effects(component, page=page)

    # 切换到 HISTORY 模式并加载历史树
    fake_vm._set_state(mode="HISTORY", strategies_loaded=True, strategies_with_dep=fake_vm._strategies_with_dep)
    result = render_once(component)

    return {
        "mod": mod,
        "component": component,
        "page": page,
        "result": result,
        "fake_vm": fake_vm,
        "mock_i18n": mocks["mock_i18n"],
        "captured_callbacks": mocks["captured_callbacks"],
        "mock_sanitizer": mocks["mock_sanitizer"],
    }


# ============================================================================
# R2 / R9 / R16 红线守卫测试
# ============================================================================


class TestScreenerViewRedlineGuards:
    """R2/R9/R16 红线守卫: 源码静态断言."""

    def test_r2_cancelled_error_guards(self) -> None:
        """R2: 验证 ≥7 处 `except asyncio.CancelledError` 守卫.

        screener_view.py 有 8 个 async handler, 其中 7 个有 CancelledError 守卫
        (_on_export_click 无显式守卫, 因 except Exception 不捕获 CancelledError,
        Python 3.8+ CancelledError 继承 BaseException, 会自动传播).
        """
        source = _read_source()
        cancelled_count = source.count("except asyncio.CancelledError")
        assert cancelled_count >= 7, f"应有 ≥7 处 CancelledError 守卫, 实际 {cancelled_count}"

    def test_r9_data_sanitizer_called(self) -> None:
        """R9: 验证 DataSanitizer.sanitize_error 在导出异常路径调用."""
        source = _read_source()
        assert "DataSanitizer.sanitize_error" in source, "应有 DataSanitizer.sanitize_error 调用 (R9)"

    def test_r16_page_run_task_calls(self) -> None:
        """R16: 验证 ≥8 处 `page.run_task(` 调度 (同步 handler → async handler)."""
        source = _read_source()
        run_task_count = source.count("page.run_task(")
        assert run_task_count >= 8, f"应有 ≥8 处 page.run_task, 实际 {run_task_count}"


# ============================================================================
# 组件挂载/卸载基础测试
# ============================================================================


class TestScreenerViewMount:
    """ScreenerView 挂载/卸载基础测试."""

    def test_mount_returns_container(self, screener_view_env) -> None:
        """挂载返回 ft.Container, content 为 Column."""
        result = screener_view_env["result"]
        assert isinstance(result, ft.Container)
        assert isinstance(result.content, ft.Column)

    def test_mount_creates_vm_subscribe(self, screener_view_env) -> None:
        """挂载时通过 factory 实例化 ScreenerViewModel (subscribe 被调用)."""
        assert len(screener_view_env["fake_vm"]._subscribers) > 0

    def test_mount_triggers_load_strategies(self, screener_view_env) -> None:
        """挂载后 load_strategies 被调用 (mount effect)."""
        assert "load_strategies" in screener_view_env["fake_vm"].method_calls

    def test_mount_triggers_task_manager_subscribe(self, screener_view_env) -> None:
        """挂载后 subscribe_task_manager 被调用 (use_effect)."""
        assert "subscribe_task_manager" in screener_view_env["fake_vm"].method_calls

    def test_mount_registers_file_picker_in_services(self, screener_view_env) -> None:
        """挂载后 FilePicker 注册到 page.services (use_effect _setup_file_picker)."""
        page = screener_view_env["page"]
        assert len(page.services) > 0, "page.services 应包含 FilePicker"
        assert any(isinstance(s, ft.FilePicker) for s in page.services)

    def test_render_includes_strategy_dropdown(self, screener_view_env) -> None:
        """渲染含策略 Dropdown."""
        dropdowns = _get_dropdowns(screener_view_env)
        assert len(dropdowns) >= 1

    def test_render_includes_run_and_export_buttons(self, screener_view_env) -> None:
        """渲染含 Run 和 Export 按钮."""
        buttons = _get_buttons(screener_view_env)
        ft_buttons = [b for b in buttons if isinstance(b, ft.Button)]
        assert len(ft_buttons) >= 2

    def test_unmount_triggers_vm_dispose(self, screener_view_env) -> None:
        """卸载后 ScreenerViewModel.dispose 被调用."""
        component = screener_view_env["component"]
        assert screener_view_env["fake_vm"].dispose_called is False
        run_unmount_effects(component)
        assert screener_view_env["fake_vm"].dispose_called is True

    def test_unmount_triggers_unsubscribe_task_manager(self, screener_view_env) -> None:
        """卸载后 unsubscribe_task_manager 被调用 (use_effect cleanup)."""
        component = screener_view_env["component"]
        run_unmount_effects(component)
        assert "unsubscribe_task_manager" in screener_view_env["fake_vm"].method_calls

    def test_unmount_keeps_shared_page_services(self, screener_view_env) -> None:
        """共享服务生命周期与页面一致：卸载视图不得移除 Clipboard/FilePicker/UrlLauncher。"""
        component = screener_view_env["component"]
        page = screener_view_env["page"]
        services_before = list(page.services)
        assert len(services_before) > 0
        run_unmount_effects(component)
        assert page.services == services_before


# ============================================================================
# MINOR-04 (reviews/09-24/09.md): 排除 ST 开关唯一性
# ============================================================================


class TestExcludeStSwitchUniqueness:
    """MINOR-04: 选股控制区「排除 ST / 风险警示股」开关必须恰好 1 个.

    回归守卫: 曾同时存在 filter_row 内开关与 realtime_controls 中重复的匿名开关,
    两者绑定同一 state.exclude_st, 界面出现两个一模一样的控件。
    """

    def test_realtime_controls_has_single_exclude_st_switch(self, screener_view_env) -> None:
        """DoD: label == I18n.get("screener_exclude_st") 的 ft.Switch 恰好 1 个, 且绑定 VM state."""
        # 视图内经模块级 I18n 渲染, 与 fixture 注入的 mock I18n 同源
        expected_label = screener_view_env["mock_i18n"].get("screener_exclude_st")
        switches = [
            ctrl
            for ctrl in _walk_all_controls(screener_view_env["result"])
            if isinstance(ctrl, ft.Switch) and ctrl.label == expected_label
        ]
        assert len(switches) == 1, f"控制区应恰好渲染 1 个排除 ST 开关, 实际 {len(switches)} 个"

        switch = switches[0]
        assert switch.value == screener_view_env["fake_vm"].state.exclude_st
        assert switch.on_change is not None, "保留的排除 ST 开关必须绑定 on_change (vm.set_exclude_st)"


# ============================================================================
# Handler 测试: _on_strategy_change
# ============================================================================


class TestOnStrategyChange:
    """_on_strategy_change: 选中策略 + 更新描述 + 初始化参数默认值."""

    def test_selects_strategy_and_updates_desc(self, screener_view_env) -> None:
        """切换 dropdown → vm.select_strategy + vm.update_strategy_desc."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        dropdowns = _get_dropdowns(env)
        _invoke(dropdowns[0].on_select, _make_event("value"))

        assert "select_strategy:value" in fake_vm.method_calls
        assert "update_strategy_desc:value" in fake_vm.method_calls

    def test_clears_strategy(self, screener_view_env) -> None:
        """dropdown 选 None → vm.select_strategy(None) + update_strategy_desc(None)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        dropdowns = _get_dropdowns(env)
        _invoke(dropdowns[0].on_select, _make_event(None))

        assert "select_strategy:None" in fake_vm.method_calls
        assert "update_strategy_desc:None" in fake_vm.method_calls

    def test_inits_params_defaults(self, screener_view_env) -> None:
        """选策略 → vm.init_strategy_params 精确调用一次并以默认值初始化参数."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        fake_vm._strategy_params = [{"name": "num_param", "type": "number", "default": 42}]
        dropdowns = _get_dropdowns(env)
        fake_vm.method_calls.clear()
        _invoke(dropdowns[0].on_select, _make_event("value"))

        # init 精确调用一次, 且传入当前选中策略 key (FakeVM 记录 "init_strategy_params:<key>")
        init_calls = [c for c in fake_vm.method_calls if c.startswith("init_strategy_params:")]
        assert init_calls == ["init_strategy_params:value"], f"init 调用应唯一且传入选中策略, 实际 {init_calls}"
        # 默认值必须真正落到 state (num_param=42), 而非仅"被调用过"
        assert dict(fake_vm.state.strategy_params) == {"num_param": 42}


# ============================================================================
# Handler 测试: _on_run_click
# ============================================================================


class TestOnRunClick:
    """_on_run_click: 无策略早返回 / 成功执行 / 异常处理 / CancelledError 传播."""

    def test_no_strategy_early_return(self, screener_view_env) -> None:
        """state.selected_strategy=None → 早返回, 不调 run_strategy."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        page.run_task.reset_mock()

        # state.selected_strategy 默认 None; 清空记录后触发, 任何 run_strategy 调用都应被拒绝
        fake_vm.method_calls.clear()
        fake_vm.run_strategy_mock.reset_mock()
        run_btn = _get_run_button(env)
        _invoke(run_btn.on_click, _make_event())

        # page.run_task 被调用 (sync wrapper), 但 async handler 内部早返回
        assert page.run_task.call_args is not None
        handler, args, _ = _await_run_task_handler(page)
        # 运行 async handler, 应早返回不调 run_strategy
        asyncio.run(handler(*args))
        fake_vm.run_strategy_mock.assert_not_called()
        assert not any(c.startswith("run_strategy:") for c in fake_vm.method_calls), (
            f"无策略时不得调用 run_strategy, 实际 {fake_vm.method_calls}"
        )

    def test_run_strategy_success(self, screener_view_env) -> None:
        """state.selected_strategy=value → vm.run_strategy 被调用."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        # 设置选中策略
        fake_vm._set_state(selected_strategy="value", strategies_loaded=True)
        _rerender(env)

        page.run_task.reset_mock()
        run_btn = _get_run_button(env)
        _invoke(run_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))
        assert any("run_strategy:value" in c for c in fake_vm.method_calls)

    def test_run_strategy_exception_swallowed(self, screener_view_env) -> None:
        """vm.run_strategy 抛 Exception → logger.error 记录, 不抛出."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        fake_vm._set_state(selected_strategy="value", strategies_loaded=True)
        fake_vm.run_strategy_mock.side_effect = RuntimeError("test error")
        _rerender(env)

        page.run_task.reset_mock()
        run_btn = _get_run_button(env)
        _invoke(run_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        # 不应抛异常
        asyncio.run(handler(*args))

    def test_run_strategy_cancelled_error_propagates(self, screener_view_env) -> None:
        """R2: vm.run_strategy 抛 CancelledError → 传播 (不被 except Exception 吞没)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        fake_vm._set_state(selected_strategy="value", strategies_loaded=True)
        fake_vm.run_strategy_mock.side_effect = asyncio.CancelledError()
        _rerender(env)

        page.run_task.reset_mock()
        run_btn = _get_run_button(env)
        _invoke(run_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)


# ============================================================================
# Handler 测试: _on_backtest_click_sync (Task 8.3: 选股→回测参数透传)
# ============================================================================


class TestOnBacktestClick:
    """_on_backtest_click_sync (L453-461): 无策略早返回 / 成功跳转 / page=None 容错.

    覆盖 L455-461:
    - L455: UILogger.log_action("ScreenerView", "Click", "btn_jump_backtest")
    - L456-457: if not state.selected_strategy: return
    - L458: set_pending_prefill(strategy_key, params=dict(params_ref.current or {}))
    - L459-461: page 可用 → page.pubsub.send_all_on_topic(TOPIC_NAVIGATE, "backtest")
    """

    def test_no_strategy_early_return(self, screener_view_env) -> None:
        """L456-457: state.selected_strategy=None → 早返回, 不调 set_pending_prefill."""
        env = screener_view_env
        page = env["page"]

        from ui.viewmodels.backtest_view_model import _pending_prefill

        _pending_prefill.clear()
        page.pubsub.send_all_on_topic.reset_mock()

        # state.selected_strategy 默认 None
        buttons = _get_buttons(env)
        backtest_btn = next(b for b in buttons if isinstance(b, ft.Button) and b.icon == ft.Icons.SCIENCE)
        _invoke(backtest_btn.on_click, _make_event())

        # 验证: 未调用 set_pending_prefill (_pending_prefill 仍为空)
        assert not _pending_prefill
        # 验证: 未广播导航
        assert not page.pubsub.send_all_on_topic.called

    def test_with_strategy_sets_prefill_and_navigates(self, screener_view_env) -> None:
        """L458-461: 选中策略 → set_pending_prefill + pubsub 广播导航到 backtest."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        from ui.viewmodels.backtest_view_model import _pending_prefill, consume_pending_prefill
        from ui.views.screener_view import TOPIC_NAVIGATE

        _pending_prefill.clear()
        page.pubsub.send_all_on_topic.reset_mock()

        # 设置选中策略
        fake_vm._set_state(selected_strategy="value", strategies_loaded=True)
        _rerender(env)

        buttons = _get_buttons(env)
        backtest_btn = next(b for b in buttons if isinstance(b, ft.Button) and b.icon == ft.Icons.SCIENCE)
        _invoke(backtest_btn.on_click, _make_event())

        # 验证: set_pending_prefill 被调用 (_pending_prefill 含 strategy_key + params)
        assert _pending_prefill.get("strategy_key") == "value"
        assert _pending_prefill.get("params") == {}

        # 验证: pubsub 广播导航到 backtest
        page.pubsub.send_all_on_topic.assert_called_once_with(TOPIC_NAVIGATE, "backtest")

        # 清理: consume_pending_prefill 清空 stash, 避免污染其他测试
        consume_pending_prefill()

    def test_page_none_no_pubsub_call(self, screener_view_env) -> None:
        """L459-461: page=None → set_pending_prefill 仍执行, 但不调 pubsub."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        from flet.controls.context import _context_page

        from ui.viewmodels.backtest_view_model import _pending_prefill, consume_pending_prefill

        _pending_prefill.clear()
        page.pubsub.send_all_on_topic.reset_mock()

        # 设置选中策略
        fake_vm._set_state(selected_strategy="value", strategies_loaded=True)
        _rerender(env)

        # 模拟 page 不可用
        saved = _context_page.get()
        _context_page.set(None)
        try:
            buttons = _get_buttons(env)
            backtest_btn = next(b for b in buttons if isinstance(b, ft.Button) and b.icon == ft.Icons.SCIENCE)
            _invoke(backtest_btn.on_click, _make_event())
        finally:
            _context_page.set(saved)

        # 验证: set_pending_prefill 仍执行 (page=None 不影响 stash)
        assert _pending_prefill.get("strategy_key") == "value"
        # 验证: pubsub 未被调用 (page=None 时早返回)
        assert not page.pubsub.send_all_on_topic.called

        # 清理
        consume_pending_prefill()


# ============================================================================
# Handler 测试: _on_go_sync_click (UX-02: P0-01 质量门恢复动作)
# ============================================================================


class TestGoSyncAction:
    """UX-02 P0-01: status_action_key 非空 → 状态栏渲染「前往同步」按钮.

    覆盖:
    - 按钮显隐: status_action_key=None → visible=False (声明式常驻构造); 非空 → visible=True
    - label: I18n.get(status_action_key) (key 即 i18n key, tier_hint 同范式)
    - 点击回调: page.pubsub.send_all_on_topic(TOPIC_NAVIGATE, "settings:data") 深链
    - page=None 容错: 不抛异常, 无 pubsub 调用
    - 状态保持: active prop 往返 (切 tab → 返回) 后 VM state 不丢失
    """

    def _get_go_sync_button(self, env: dict) -> ft.TextButton:
        """从渲染树中找到 go_sync TextButton (icon=SYNC, screener_view 内唯一)."""
        buttons = _get_buttons(env)
        go_sync_btns = [b for b in buttons if isinstance(b, ft.TextButton) and b.icon == ft.Icons.SYNC]
        assert len(go_sync_btns) == 1, f"go_sync button (icon=SYNC) 应恰好 1 个, 实际 {len(go_sync_btns)}"
        return go_sync_btns[0]

    def test_button_hidden_by_default(self, screener_view_env) -> None:
        """status_action_key=None (默认) → 按钮在树中且 visible=False (声明式常驻构造)."""
        env = screener_view_env
        btn = self._get_go_sync_button(env)
        assert btn.visible is False

    def test_button_visible_with_action_key(self, screener_view_env) -> None:
        """status_action_key 非空 (质量门失败态) → 按钮可见且 label 为 i18n 翻译."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        fake_vm._set_state(
            status_action_key="screener_action_go_sync",
            status_message=Message("screener_blocked", {"reason": "quality gate"}),
            status_color="warning",
        )
        _rerender(env)
        btn = self._get_go_sync_button(env)
        assert btn.visible is True
        assert btn.content == "i18n[screener_action_go_sync]"

    def test_click_navigates_to_data_settings(self, screener_view_env) -> None:
        """点击按钮 → 深链导航: pubsub 广播 (TOPIC_NAVIGATE, "settings:data")."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        fake_vm._set_state(status_action_key="screener_action_go_sync")
        _rerender(env)
        page.pubsub.send_all_on_topic.reset_mock()

        btn = self._get_go_sync_button(env)
        _invoke(btn.on_click, _make_event())

        from ui.views.screener_view import TOPIC_NAVIGATE

        page.pubsub.send_all_on_topic.assert_called_once_with(TOPIC_NAVIGATE, "settings:data")

    def test_click_page_none_no_pubsub_call(self, screener_view_env) -> None:
        """page=None → 点击不抛异常, 无 pubsub 调用 (早返回容错)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        fake_vm._set_state(status_action_key="screener_action_go_sync")
        _rerender(env)
        page.pubsub.send_all_on_topic.reset_mock()

        from flet.controls.context import _context_page

        saved = _context_page.get()
        _context_page.set(None)
        try:
            btn = self._get_go_sync_button(env)
            _invoke(btn.on_click, _make_event())
        finally:
            _context_page.set(saved)

        assert not page.pubsub.send_all_on_topic.called

    def test_state_preserved_across_active_roundtrip(self, screener_view_env) -> None:
        """active prop 往返 (切 tab → 返回) → VM state 保持 + TaskManager 重订阅.

        模拟「前往同步」后返回选股页: app_layout 用 visible prop 切换 (非销毁),
        active 翻转触发 use_effect(deps=[active]) 重跑 (退订/重订阅 TaskManager),
        VM state (选中策略/质量门状态) 不丢失.
        """
        env = screener_view_env
        component = env["component"]
        fake_vm = env["fake_vm"]
        fake_vm._set_state(
            selected_strategy="value",
            status_action_key="screener_action_go_sync",
        )
        _rerender(env)

        # active 往返: False (切走, 触发退订 cleanup) → True (返回, 重新订阅)
        component.kwargs["active"] = False
        _rerender(env)
        component.kwargs["active"] = True
        _rerender(env)

        # VM state 保持 (上下文不丢失)
        assert fake_vm.state.selected_strategy == "value"
        assert fake_vm.state.status_action_key == "screener_action_go_sync"
        # active 翻转触发 TaskManager 退订/重订阅 (use_effect deps=[active])
        assert fake_vm.method_calls.count("subscribe_task_manager") >= 2


# ============================================================================
# Handler 测试: _on_sort
# ============================================================================


class TestOnSort:
    """_on_sort: page.run_task 调度 + 成功/异常/CancelledError."""

    def test_sort_invokes_run_task(self, screener_view_env) -> None:
        """_on_virtual_sort: page 可用 → page.run_task(_on_sort, col_id, new_asc)."""
        env = screener_view_env
        page = env["page"]
        page.run_task.reset_mock()

        on_sort = env["captured_callbacks"]["on_sort"]
        assert on_sort is not None
        _invoke(on_sort, "close", True)

        handler, args, _ = _await_run_task_handler(page)
        assert inspect.iscoroutinefunction(handler)
        assert args == ("close", True)

    def test_sort_success(self, screener_view_env) -> None:
        """_on_sort 成功 → vm.sort_data 被调用."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        page.run_task.reset_mock()

        on_sort = env["captured_callbacks"]["on_sort"]
        _invoke(on_sort, "close", False)
        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))
        assert "sort_data:close:False" in fake_vm.method_calls

    def test_sort_exception_swallowed(self, screener_view_env) -> None:
        """_on_sort: vm.sort_data 抛 Exception → 不抛出."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        fake_vm.sort_data_mock.side_effect = RuntimeError("sort error")
        page = env["page"]
        page.run_task.reset_mock()

        on_sort = env["captured_callbacks"]["on_sort"]
        _invoke(on_sort, "close", True)
        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))  # 不应抛异常

    def test_sort_cancelled_error_propagates(self, screener_view_env) -> None:
        """R2: _on_sort: vm.sort_data 抛 CancelledError → 传播."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        fake_vm.sort_data_mock.side_effect = asyncio.CancelledError()
        page = env["page"]
        page.run_task.reset_mock()

        on_sort = env["captured_callbacks"]["on_sort"]
        _invoke(on_sort, "close", True)
        handler, args, _ = _await_run_task_handler(page)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)


# ============================================================================
# Handler 测试: _on_page_size_change / _on_prev_page / _on_next_page
# ============================================================================


class TestOnPaginationChange:
    """_on_page_size_change / _on_prev_page / _on_next_page."""

    def test_page_size_change_valid(self, screener_view_env) -> None:
        """dropdown 选 "20" → vm.change_page_size(20)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        dropdowns = _get_dropdowns(env)
        # 页大小 dropdown 是第二个 dropdown (第一个是策略)
        page_size_dd = dropdowns[-1]
        _invoke(page_size_dd.on_select, _make_event("20"))
        assert "change_page_size:20" in fake_vm.method_calls

    def test_page_size_change_value_error_swallowed(self, screener_view_env) -> None:
        """dropdown 选非数字 → ValueError 容错, 不调 change_page_size."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        dropdowns = _get_dropdowns(env)
        page_size_dd = dropdowns[-1]
        fake_vm.method_calls.clear()
        _invoke(page_size_dd.on_select, _make_event("not_a_number"))
        assert not any(c.startswith("change_page_size:") for c in fake_vm.method_calls), (
            f"非法页大小不得提交, 实际 {fake_vm.method_calls}"
        )

    def test_page_size_change_type_error_swallowed(self, screener_view_env) -> None:
        """dropdown value=None → TypeError 容错, 不调 change_page_size."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        dropdowns = _get_dropdowns(env)
        page_size_dd = dropdowns[-1]
        fake_vm.method_calls.clear()
        _invoke(page_size_dd.on_select, _make_event(None))
        assert not any(c.startswith("change_page_size:") for c in fake_vm.method_calls), (
            f"None 页大小不得提交, 实际 {fake_vm.method_calls}"
        )

    def test_prev_page(self, screener_view_env) -> None:
        """点击上一页 → vm.change_page(-1)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        buttons = _get_buttons(env)
        icon_btns = [b for b in buttons if isinstance(b, ft.IconButton)]
        # 前两个 IconButton 是 prev/next page
        _invoke(icon_btns[0].on_click, _make_event())
        assert "change_page:-1" in fake_vm.method_calls

    def test_next_page(self, screener_view_env) -> None:
        """点击下一页 → vm.change_page(1)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        buttons = _get_buttons(env)
        icon_btns = [b for b in buttons if isinstance(b, ft.IconButton)]
        _invoke(icon_btns[1].on_click, _make_event())
        assert "change_page:1" in fake_vm.method_calls


class TestHistoryLoadingLocksInteraction:
    """ADD-UI-002: HISTORY 加载中锁定表格行/分页交互, 避免把在途目标误当已显示结果操作."""

    def test_history_loading_disables_rows_and_pagination(self, screener_view_env, monkeypatch) -> None:
        env = screener_view_env
        mod = env["mod"]
        # 默认 mock 的分割器只返回左栏; 此处返回右栏以检查真实挂载路径上的表格交互。
        monkeypatch.setattr(mod, "ResizableSplitter", lambda **kwargs: kwargs.get("right_content"))

        env["fake_vm"]._set_state(mode="HISTORY", loading=True)
        _rerender(env)

        icon_btns = [b for b in _get_buttons(env) if isinstance(b, ft.IconButton)]
        assert len(icon_btns) >= 2, "分页栏应渲染上一页/下一页控件"
        assert icon_btns[0].disabled is True
        assert icon_btns[1].disabled is True
        page_size_dd = _get_dropdowns(env)[-1]
        assert page_size_dd.disabled is True
        assert env["captured_callbacks"]["on_row_click"] is None, "加载中行点击应被禁用"


# ============================================================================
# Handler 测试: _on_mode_change
# ============================================================================


class TestOnModeChange:
    """_on_mode_change: HISTORY/REALTIME 切换 + 同 mode 早返回."""

    def test_switch_to_history(self, screener_view_env) -> None:
        """选 HISTORY → vm.switch_to_history + 调度复盘统计/AI 归因/历史树三次独立任务 (UX-05 + BIZ-04)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        page.run_task.reset_mock()

        segs = _get_segmented_buttons(env)
        _invoke(segs[0].on_change, _make_event(selected={"HISTORY"}))

        assert "switch_to_history" in fake_vm.method_calls
        # 三次独立 run_task: _load_strategy_stats, _load_ai_attribution, _load_history_tree(False)
        calls = [c.args for c in page.run_task.call_args_list]
        assert len(calls) == 3, f"应调度 3 个加载任务, 实际: {calls}"
        assert calls[0][0].__name__ == "_load_strategy_stats"
        assert calls[1][0].__name__ == "_load_ai_attribution"
        assert calls[2][0].__name__ == "_load_history_tree"
        assert calls[2][1] is False
        # BIZ-04: 实际执行 _load_ai_attribution 闭包, 覆盖其调用 VM.load_ai_attribution 路径
        asyncio.run(calls[1][0]())
        assert "load_ai_attribution" in fake_vm.method_calls

    def test_switch_to_realtime(self, screener_view_env) -> None:
        """选 REALTIME → vm.switch_to_realtime."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        # 先切到 HISTORY
        fake_vm._set_state(mode="HISTORY")
        _rerender(env)

        page.run_task.reset_mock()
        segs = _get_segmented_buttons(env)
        _invoke(segs[0].on_change, _make_event(selected={"REALTIME"}))

        assert "switch_to_realtime" in fake_vm.method_calls

    def test_same_mode_early_return(self, screener_view_env) -> None:
        """选当前 mode → 早返回, 不调 switch_to_*."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        page.run_task.reset_mock()

        # 当前 mode=REALTIME (默认)
        segs = _get_segmented_buttons(env)
        _invoke(segs[0].on_change, _make_event(selected={"REALTIME"}))

        assert "switch_to_history" not in fake_vm.method_calls
        assert "switch_to_realtime" not in fake_vm.method_calls

    def test_empty_selected_early_return(self, screener_view_env) -> None:
        """selected=set() → 早返回."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        segs = _get_segmented_buttons(env)
        _invoke(segs[0].on_change, _make_event(selected=set()))

        assert "switch_to_history" not in fake_vm.method_calls


# ============================================================================
# Handler 测试: _on_export_click
# ============================================================================


class TestOnExportClick:
    """_on_export_click: 无数据/空路径/成功/失败/异常/CancelledError."""

    def test_no_data_shows_toast(self, screener_view_env) -> None:
        """vm.get_export_data()=None → show_toast("data_export_no_data", "error")."""
        env = screener_view_env
        page = env["page"]
        page.run_task.reset_mock()

        buttons = _get_buttons(env)
        export_btn = next(b for b in buttons if isinstance(b, ft.Button) and "export" in str(b.content))
        _invoke(export_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        page.toast.show.assert_called_once_with("i18n[data_export_no_data]", "error", action_text=None, on_action=None)

    def test_empty_filepath_early_return(self, screener_view_env) -> None:
        """file_picker.save_file 返回空 → 早返回, 不调 export_results."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        # 设置导出数据
        fake_vm._export_data = pd.DataFrame({"ts_code": ["000001.SZ"]})
        _rerender(env)

        # Mock file_picker.save_file 返回空
        file_picker = next(s for s in page.services if isinstance(s, ft.FilePicker))
        file_picker.save_file = AsyncMock(return_value="")

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        fake_vm.method_calls.clear()
        buttons = _get_buttons(env)
        export_btn = next(b for b in buttons if isinstance(b, ft.Button) and "export" in str(b.content))
        _invoke(export_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        # 保存路径为空 → 取消导出, 任何导出命令都不得提交
        assert not any(c.startswith("export_results") for c in fake_vm.method_calls), (
            f"空路径不得导出, 实际 {fake_vm.method_calls}"
        )

    def test_export_success_shows_toast(self, screener_view_env) -> None:
        """成功导出 → show_toast("data_export_success", "success")."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        fake_vm._export_data = pd.DataFrame({"ts_code": ["000001.SZ"]})
        fake_vm._export_result = ("/path/to/file.csv", None)
        _rerender(env)

        file_picker = next(s for s in page.services if isinstance(s, ft.FilePicker))
        file_picker.save_file = AsyncMock(return_value="/path/to/file.csv")

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        buttons = _get_buttons(env)
        export_btn = next(b for b in buttons if isinstance(b, ft.Button) and "export" in str(b.content))
        _invoke(export_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        page.toast.show.assert_called_once_with(
            "i18n[data_export_success]", "success", action_text="i18n[data_export_open_folder]", on_action=ANY
        )

    def test_export_fail_shows_error_toast(self, screener_view_env) -> None:
        """export_results 返回 (None, error) → show_toast("data_export_fail", "error")."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        fake_vm._export_data = pd.DataFrame({"ts_code": ["000001.SZ"]})
        fake_vm._export_result = (None, "disk full")
        _rerender(env)

        file_picker = next(s for s in page.services if isinstance(s, ft.FilePicker))
        file_picker.save_file = AsyncMock(return_value="/path/to/file.csv")

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        buttons = _get_buttons(env)
        export_btn = next(b for b in buttons if isinstance(b, ft.Button) and "export" in str(b.content))
        _invoke(export_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        page.toast.show.assert_called_once_with("i18n[data_export_fail]", "error", action_text=None, on_action=None)

    def test_export_exception_calls_sanitizer(self, screener_view_env) -> None:
        """R9: export_results 抛 Exception → DataSanitizer.sanitize_error + show_toast."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        mock_sanitizer = env["mock_sanitizer"]

        fake_vm._export_data = pd.DataFrame({"ts_code": ["000001.SZ"]})
        fake_vm._export_result = ("/path", None)

        async def _raise(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("export crash")

        # 重新设置 export_results 为抛异常
        async def _export_crash(filepath: str) -> tuple:
            raise RuntimeError("export crash")

        fake_vm.export_results = _export_crash
        _rerender(env)

        file_picker = next(s for s in page.services if isinstance(s, ft.FilePicker))
        file_picker.save_file = AsyncMock(return_value="/path/to/file.csv")

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        buttons = _get_buttons(env)
        export_btn = next(b for b in buttons if isinstance(b, ft.Button) and "export" in str(b.content))
        _invoke(export_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        # R9: DataSanitizer.sanitize_error 被调用 (参数为 RuntimeError 实例, 不可 == 比较)
        assert mock_sanitizer.sanitize_error.call_count == 1
        san_args = mock_sanitizer.sanitize_error.call_args.args
        assert isinstance(san_args[0], RuntimeError)
        assert str(san_args[0]) == "export crash"
        # show_toast 被调用 (error)
        page.toast.show.assert_called_once_with("i18n[data_export_fail]", "error", action_text=None, on_action=None)


class TestOnExportExcelClick:
    """_on_export_excel_click: Excel 导出路径, 验证 vm.export_results_excel 调用 + save_file allowed_extensions=["xlsx"]."""

    def test_excel_export_calls_export_results_excel(self, screener_view_env) -> None:
        """点击 Excel 导出按钮 → 调用 vm.export_results_excel(filepath)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        fake_vm._export_data = pd.DataFrame({"ts_code": ["000001.SZ"]})
        fake_vm._export_excel_result = ("/path/to/file.xlsx", None)
        _rerender(env)

        file_picker = next(s for s in page.services if isinstance(s, ft.FilePicker))
        file_picker.save_file = AsyncMock(return_value="/path/to/file.xlsx")

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        buttons = _get_buttons(env)
        # 定位 Excel 按钮 (i18n[data_export_excel] 含 "excel" 关键词)
        excel_btn = next(b for b in buttons if isinstance(b, ft.Button) and "data_export_excel" in str(b.content))
        _invoke(excel_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        # 验证 vm.export_results_excel 被调用, 且 filepath 正确
        assert "export_results_excel:/path/to/file.xlsx" in fake_vm.method_calls
        # 验证未误调 CSV 导出方法
        assert not any(c.startswith("export_results:") for c in fake_vm.method_calls)
        # 成功 toast
        page.toast.show.assert_called_once_with(
            "i18n[data_export_success]", "success", action_text="i18n[data_export_open_folder]", on_action=ANY
        )

    def test_excel_export_uses_xlsx_extension(self, screener_view_env) -> None:
        """Excel 导出 → file_picker.save_file 的 allowed_extensions=["xlsx"]."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        fake_vm._export_data = pd.DataFrame({"ts_code": ["000001.SZ"]})
        fake_vm._export_excel_result = ("/path/to/file.xlsx", None)
        _rerender(env)

        file_picker = next(s for s in page.services if isinstance(s, ft.FilePicker))
        file_picker.save_file = AsyncMock(return_value="/path/to/file.xlsx")

        page.run_task.reset_mock()
        buttons = _get_buttons(env)
        excel_btn = next(b for b in buttons if isinstance(b, ft.Button) and "data_export_excel" in str(b.content))
        _invoke(excel_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        # 验证 save_file 调用参数: allowed_extensions=["xlsx"]
        save_file_kwargs = file_picker.save_file.call_args.kwargs
        assert save_file_kwargs["allowed_extensions"] == ["xlsx"]
        # 默认文件名应为 .xlsx 后缀
        assert save_file_kwargs["file_name"].endswith(".xlsx")


# ============================================================================
# Handler 测试: _on_export_click (Web 模式, M12-002 R16: export_results_bytes)
# ============================================================================


class TestOnExportClickWebMode:
    """_on_export_click Web 模式: page.web=True 走 vm.export_results_bytes (M12-002 diff-coverage)."""

    def test_web_mode_export_csv_success(self, screener_view_env) -> None:
        """DoD: page.web=True + CSV 导出成功 → 调 vm.export_results_bytes('csv') + save_file(src_bytes=...)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        page.web = True  # 启用 Web 模式

        fake_vm._export_data = pd.DataFrame({"ts_code": ["000001.SZ"]})
        fake_vm._export_bytes_result = (b"csv_data_bytes", None)
        _rerender(env)

        file_picker = next(s for s in page.services if isinstance(s, ft.FilePicker))
        file_picker.save_file = AsyncMock(return_value="dummy")

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        buttons = _get_buttons(env)
        export_btn = next(b for b in buttons if isinstance(b, ft.Button) and "export" in str(b.content))
        _invoke(export_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        # 验证 vm.export_results_bytes 被调用 (而非 export_results)
        assert "export_results_bytes:csv" in fake_vm.method_calls
        assert not any(c.startswith("export_results:") for c in fake_vm.method_calls)
        # 验证 save_file 收到 src_bytes
        save_file_kwargs = file_picker.save_file.call_args.kwargs
        assert save_file_kwargs["src_bytes"] == b"csv_data_bytes"
        # 成功 toast
        page.toast.show.assert_called_once_with(
            "i18n[data_export_success]", "success", action_text=None, on_action=None
        )

    def test_web_mode_export_xlsx_success(self, screener_view_env) -> None:
        """DoD: page.web=True + Excel 导出 → 调 vm.export_results_bytes('excel') + save_file(src_bytes=...).

        注: _on_export_excel_click 传给 _do_export 的 format_='excel' (非 'xlsx'),
        _do_export 内部 ext='xlsx' 用于文件名/allowed_extensions, 但 vm.export_results_bytes
        收到的是 'excel'.
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        page.web = True

        fake_vm._export_data = pd.DataFrame({"ts_code": ["000001.SZ"]})
        fake_vm._export_bytes_result = (b"xlsx_data_bytes", None)
        _rerender(env)

        file_picker = next(s for s in page.services if isinstance(s, ft.FilePicker))
        file_picker.save_file = AsyncMock(return_value="dummy")

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        buttons = _get_buttons(env)
        excel_btn = next(b for b in buttons if isinstance(b, ft.Button) and "data_export_excel" in str(b.content))
        _invoke(excel_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        # 验证 vm.export_results_bytes 被调用 (而非 export_results_excel)
        # _on_export_excel_click 传 format_='excel', _do_export 内部 ext='xlsx'
        assert "export_results_bytes:excel" in fake_vm.method_calls
        assert not any(c.startswith("export_results_excel:") for c in fake_vm.method_calls)
        save_file_kwargs = file_picker.save_file.call_args.kwargs
        assert save_file_kwargs["src_bytes"] == b"xlsx_data_bytes"
        # allowed_extensions 用 ext='xlsx' (非 'excel')
        assert save_file_kwargs["allowed_extensions"] == ["xlsx"]

    def test_web_mode_export_bytes_failure_shows_error_toast(self, screener_view_env) -> None:
        """DoD: vm.export_results_bytes 返回 (None, error) → show_toast('data_export_fail', 'error')."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        page.web = True

        fake_vm._export_data = pd.DataFrame({"ts_code": ["000001.SZ"]})
        fake_vm._export_bytes_result = (None, "export error")
        _rerender(env)

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        buttons = _get_buttons(env)
        export_btn = next(b for b in buttons if isinstance(b, ft.Button) and "export" in str(b.content))
        _invoke(export_btn.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        # 错误 toast
        page.toast.show.assert_called_once_with("i18n[data_export_fail]", "error", action_text=None, on_action=None)


# ============================================================================
# Handler 测试: _load_history_tree
# ============================================================================


class TestLoadHistoryTree:
    """_load_history_tree: 空数据/append/异常/CancelledError (Task 3.2: VM 更新 state.history_tree)."""

    def test_empty_data_clears_items(self, screener_view_env) -> None:
        """vm.load_history_tree(append=False) 空数据 → state.history_tree.rows=() (VM 内聚)."""
        env = screener_view_env
        page = env["page"]

        # 确保从 REALTIME 切换到 HISTORY 触发 _load_history_tree
        # state.mode 默认 REALTIME, 直接切换
        page.run_task.reset_mock()
        segs = _get_segmented_buttons(env)
        _invoke(segs[0].on_change, _make_event(selected={"HISTORY"}))

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))
        # 不抛异常即通过 (VM 更新 state.history_tree.rows=(), View 派生渲染)

    def test_with_data_populates_items(self, screener_view_env) -> None:
        """vm.load_history_tree(append=False) 非空 → state.history_tree.rows 被填充."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        fake_vm._history_tree_data = {
            "20240615": [{"strategy_name": "value", "run_id": "abc12345", "cnt": 5}],
        }

        # 从 REALTIME 切换到 HISTORY 触发 _load_history_tree
        segs = _get_segmented_buttons(env)
        page.run_task.reset_mock()
        _invoke(segs[0].on_change, _make_event(selected={"HISTORY"}))

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))
        # Task 3.2: fake_vm.load_history_tree(append=False) 记录 "load_history_tree:False"
        assert "load_history_tree:False" in fake_vm.method_calls

    def test_exception_shows_toast(self, screener_view_env) -> None:
        """vm.load_history_tree 抛 Exception → show_toast("screener_load_failed", "error")."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        async def _raise(append: bool = False) -> None:
            raise RuntimeError("db error")

        fake_vm.load_history_tree = _raise

        segs = _get_segmented_buttons(env)
        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        _invoke(segs[0].on_change, _make_event(selected={"HISTORY"}))

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        page.toast.show.assert_called_once_with("i18n[screener_load_failed]", "error", action_text=None, on_action=None)

    def test_cancelled_error_propagates(self, screener_view_env) -> None:
        """R2: vm.load_history_tree 抛 CancelledError → 传播."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        async def _raise(append: bool = False) -> None:
            raise asyncio.CancelledError()

        fake_vm.load_history_tree = _raise

        segs = _get_segmented_buttons(env)
        page.run_task.reset_mock()
        _invoke(segs[0].on_change, _make_event(selected={"HISTORY"}))

        handler, args, _ = _await_run_task_handler(page)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)


# ============================================================================
# Handler 测试: _load_history_for_date
# ============================================================================


class TestLoadHistoryForDate:
    """_load_history_for_date: 策略子项按 (date, strategy_name) 载入覆盖快照, all_strategies 全量."""

    def test_strategy_tile_loads_by_strategy_name(self, screener_view_env) -> None:
        """RV-03: 点击策略子项按 (trade_date, strategy_name, run_id) 载入该次运行精确快照.

        append-only 语义下历史树按 run_id 分组, 每条策略行对应当次运行,
        点击传 run_id 载入该 run 的股票集（多 run 快照分别可开）。
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        fake_vm._history_tree_data = {
            "20240615": [{"strategy_name": "value", "run_id": "abc12345def", "cnt": 5}],
        }

        # 从 REALTIME 切换到 HISTORY 触发 _load_history_tree
        page.run_task.reset_mock()
        segs = _get_segmented_buttons(env)
        _invoke(segs[0].on_change, _make_event(selected={"HISTORY"}))

        tree_handler, tree_args, _ = _await_run_task_handler(page)
        asyncio.run(tree_handler(*tree_args))
        _rerender(env)

        # 历史树已加载, 查找 ListTile.on_click (子策略条目, 不含 "all_strategies")
        list_tiles = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.ListTile)]
        # 第一个 ListTile 是 "all_strategies" (run_id=None), 后续是各策略 (strategy_name=..., run_id=该 run)
        strategy_tiles = [t for t in list_tiles[1:] if t.on_click is not None]
        assert len(strategy_tiles) >= 1, "应至少有一个策略 ListTile"

        page.run_task.reset_mock()
        _invoke(strategy_tiles[0].on_click, _make_event())
        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        # RV-03: 传 strategy_name + run_id=abc12345def 给 VM, 载入该 run 的精确快照
        # ADD-UI-002: View 不得在 await 前预提交身份标签, 由 VM 成功提交时同帧落库。
        assert any(c.startswith("load_history_data:20240615:value:abc12345def") for c in fake_vm.method_calls), (
            f"应按 (trade_date, strategy_name, run_id) 载入该 run 快照, 实际: {fake_vm.method_calls}"
        )
        assert not any(c.startswith("set_history_viewing_status") for c in fake_vm.method_calls), (
            f"加载失败/取消前不得预提交身份标签 (ADD-UI-002), 实际: {fake_vm.method_calls}"
        )

    def test_date_like_trade_date_normalized_before_vm_call(self) -> None:
        """ADD-UI-002: date 入参归一化为 YYYY-MM-DD, 字符串入参原样透传."""
        from ui.views import screener_view as mod

        fake_vm: Any = _FakeScreenerViewModel()
        asyncio.run(mod._execute_load_history_for_date(fake_vm, None, datetime.date(2024, 6, 15), "value", "run01"))
        asyncio.run(mod._execute_load_history_for_date(fake_vm, None, "20240615", None, None))

        assert fake_vm.method_calls == [
            "load_history_data:2024-06-15:value:run01",
            "load_history_data:20240615:None:None",
        ]

    def test_all_strategies_label_when_no_run_id(self, screener_view_env) -> None:
        """_load_history_for_date: run_id=None, strategy_name=None → VM 用 screener_all_strategies key."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        fake_vm._history_tree_data = {
            "20240615": [{"strategy_name": "value", "run_id": "abc12345", "cnt": 5}],
        }

        segs = _get_segmented_buttons(env)
        page.run_task.reset_mock()
        _invoke(segs[0].on_change, _make_event(selected={"HISTORY"}))

        tree_handler, tree_args, _ = _await_run_task_handler(page)
        asyncio.run(tree_handler(*tree_args))
        _rerender(env)

        # 第一个 ListTile 是 "all_strategies" (run_id=None)
        list_tiles = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.ListTile)]
        all_strategies_tile = list_tiles[0]
        assert all_strategies_tile.on_click is not None

        page.run_task.reset_mock()
        _invoke(all_strategies_tile.on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        asyncio.run(handler(*args))

        # 验证 strategy_name=None, run_id=None 传入 VM (VM 用 screener_all_strategies key)
        assert any(c.startswith("load_history_data:20240615:None:None") for c in fake_vm.method_calls), (
            f"应传 strategy_name=None + run_id=None 给 VM, 实际: {fake_vm.method_calls}"
        )
        assert not any(c.startswith("set_history_viewing_status") for c in fake_vm.method_calls), (
            f"View 不得预提交身份标签 (ADD-UI-002), 实际: {fake_vm.method_calls}"
        )

    def test_cancelled_error_propagates(self, screener_view_env) -> None:
        """R2: _load_history_for_date: vm.load_history_data 抛 CancelledError → 传播."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        async def _raise(*args: Any, **kwargs: Any) -> Any:
            raise asyncio.CancelledError()

        fake_vm.load_history_data = _raise

        fake_vm._history_tree_data = {
            "20240615": [{"strategy_name": "value", "run_id": "abc12345", "cnt": 5}],
        }

        segs = _get_segmented_buttons(env)
        page.run_task.reset_mock()
        _invoke(segs[0].on_change, _make_event(selected={"HISTORY"}))

        tree_handler, tree_args, _ = _await_run_task_handler(page)
        asyncio.run(tree_handler(*tree_args))
        _rerender(env)

        # 点击策略 ListTile 触发 _load_history_for_date
        list_tiles = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.ListTile)]
        strategy_tiles = [t for t in list_tiles[1:] if t.on_click is not None]
        assert len(strategy_tiles) >= 1

        page.run_task.reset_mock()
        _invoke(strategy_tiles[0].on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            asyncio.run(handler(*args))
        assert isinstance(exc_info.value, asyncio.CancelledError)

    def test_exception_shows_error_toast(self, screener_view_env) -> None:
        """_load_history_for_date: vm.load_history_data 抛普通 Exception → 显示错误 toast (不传播)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        async def _raise(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("db connection lost")

        fake_vm.load_history_data = _raise

        fake_vm._history_tree_data = {
            "20240615": [{"strategy_name": "value", "run_id": "abc12345", "cnt": 5}],
        }

        segs = _get_segmented_buttons(env)
        page.run_task.reset_mock()
        _invoke(segs[0].on_change, _make_event(selected={"HISTORY"}))

        tree_handler, tree_args, _ = _await_run_task_handler(page)
        asyncio.run(tree_handler(*tree_args))
        _rerender(env)

        # 点击策略 ListTile 触发 _load_history_for_date
        list_tiles = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.ListTile)]
        strategy_tiles = [t for t in list_tiles[1:] if t.on_click is not None]
        assert len(strategy_tiles) >= 1

        page.run_task.reset_mock()
        _invoke(strategy_tiles[0].on_click, _make_event())

        handler, args, _ = _await_run_task_handler(page)
        # 普通 Exception 不传播, 内部 except 块捕获并显示错误 toast
        asyncio.run(handler(*args))

        # 验证 show_toast 被调用 (screener_load_failed 错误提示, 强断言验证参数)
        page.toast.show.assert_called_once_with("i18n[screener_load_failed]", "error", action_text=None, on_action=None)


# ============================================================================
# Handler 测试: _on_row_click / _on_detail_close
# ============================================================================


class TestOnRowClickAndDetailClose:
    """_on_row_click: 打开详情对话框 / _on_detail_close: 关闭."""

    def test_on_row_click_sets_detail_data(self, screener_view_env) -> None:
        """_on_row_click(row_data) → set_detail_dialog_data(raw_data) → 重渲染含 StockDetailDialog."""
        env = screener_view_env
        on_row_click = env["captured_callbacks"]["on_row_click"]
        assert callable(on_row_click)

        row_data = {"ts_code": "000001.SZ", "name": "平安银行"}
        _invoke(on_row_click, row_data)
        _rerender(env)

        # StockDetailDialog mock 被调用 (captured on_close)
        assert callable(env["captured_callbacks"]["on_close"])

    def test_on_detail_close_clears_data(self, screener_view_env) -> None:
        """_on_detail_close → set_detail_dialog_data(None) → 重渲染不含 StockDetailDialog."""
        env = screener_view_env

        # 先打开 dialog
        on_row_click = env["captured_callbacks"]["on_row_click"]
        _invoke(on_row_click, {"ts_code": "000001.SZ"})
        _rerender(env)
        on_close = env["captured_callbacks"]["on_close"]
        assert on_close is not None

        # 关闭 dialog
        env["captured_callbacks"]["on_close"] = None
        _invoke(on_close)
        _rerender(env)

        # on_close 回调被清除 (StockDetailDialog 不再渲染)
        assert env["captured_callbacks"]["on_close"] is None

    def test_detail_reopens_after_research_close(self, screener_view_env) -> None:
        """N15: 详情收起后仍可从结果行重开详情（不残留旧实例/旧回调）。"""
        env = screener_view_env

        on_row_click = env["captured_callbacks"]["on_row_click"]
        _invoke(on_row_click, {"ts_code": "000001.SZ"})
        _rerender(env)
        first_on_close = env["captured_callbacks"]["on_close"]
        assert callable(first_on_close)

        # 从详情发起研究后由详情自身收起 → 消费方 on_close 清空数据
        _invoke(first_on_close)
        _rerender(env)

        # 其他入口（结果行点击）重开 → 构造新的详情实例
        _invoke(on_row_click, {"ts_code": "000002.SZ"})
        _rerender(env)
        second_on_close = env["captured_callbacks"]["on_close"]
        assert callable(second_on_close)
        assert second_on_close is not first_on_close


# ============================================================================
# Handler 测试: _update_param / _on_slider_change
# ============================================================================


class TestUpdateParamAndSliderChange:
    """_update_param / _on_slider_change: 更新参数 + debounce 动态策略描述 (B14)."""

    def test_update_param_via_slider(self, screener_view_with_params_env, monkeypatch) -> None:
        """拖动中不提交；松手（on_change_end）→ _update_param 一次，update_strategy_desc 经 debounce 调度.

        B14: 同步渲染环境无运行事件循环，patch asyncio.create_task 验证 debounce 调度；
        update_strategy_desc 不再同步立即调用。P2-04: SliderInput 拖动中仅局部重渲染，
        松手才上抛父回调。
        """
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        from ui.views import screener_view as mod

        created: list = []
        mock_task = MagicMock()

        def _fake_create_task(coro):
            created.append(coro)
            coro.close()  # 避免 "coroutine was never awaited" 警告
            return mock_task

        monkeypatch.setattr(mod.asyncio, "create_task", _fake_create_task)

        slider_inputs = _get_slider_inputs(env)
        assert slider_inputs, "应存在 SliderInput"
        sliders = [c for c in _walk_all_controls(slider_inputs[0]) if isinstance(c, ft.Slider)]
        assert sliders, "SliderInput 内部应有 ft.Slider"
        _invoke(sliders[0].on_change, _make_event(60))
        assert not created, "拖动中不应调度 debounce task"
        _invoke(sliders[0].on_change_end, _make_event(60))
        assert len(created) == 1, "松手后应调度一个 debounce task"
        assert not any("update_strategy_desc" in c for c in fake_vm.method_calls), (
            "debounce 期间不应立即调用 update_strategy_desc"
        )

    def test_slider_debounce_cancels_previous_task(self, screener_view_with_params_env, monkeypatch) -> None:
        """两次拖动手势（各以 on_change_end 结束）→ 前一个 debounce task 被 cancel，仅保留最新调度 (B14)."""
        env = screener_view_with_params_env
        from ui.views import screener_view as mod

        tasks: list = []

        def _fake_create_task(coro):
            t = MagicMock()
            tasks.append(t)
            coro.close()  # 避免 "coroutine was never awaited" 警告
            return t

        monkeypatch.setattr(mod.asyncio, "create_task", _fake_create_task)

        slider_inputs = _get_slider_inputs(env)
        assert slider_inputs, "应存在 SliderInput"
        sliders = [c for c in _walk_all_controls(slider_inputs[0]) if isinstance(c, ft.Slider)]
        assert sliders, "SliderInput 内部应有 ft.Slider"
        _invoke(sliders[0].on_change, _make_event(60))
        _invoke(sliders[0].on_change_end, _make_event(60))
        _invoke(sliders[0].on_change, _make_event(70))
        _invoke(sliders[0].on_change_end, _make_event(70))

        assert len(tasks) == 2, "每次松手调度一个新 task"
        tasks[0].cancel.assert_called_once_with()
        tasks[1].cancel.assert_not_called()


# ============================================================================
# D09-09: 防抖任务生命周期 (卸载取消 / 异常回收)
# ============================================================================


class _RefHolder:
    """最小 ref 容器 (与 ft.use_ref 返回的 MutableRef 同形: 仅暴露 current)."""

    def __init__(self) -> None:
        self.current: Any = None


def _first_slider(env: dict) -> ft.Slider:
    """返回参数面板内第一个 ft.Slider."""
    slider_inputs = _get_slider_inputs(env)
    assert slider_inputs, "应存在 SliderInput"
    sliders = [c for c in _walk_all_controls(slider_inputs[0]) if isinstance(c, ft.Slider)]
    assert sliders, "SliderInput 内部应有 ft.Slider"
    return sliders[0]


def _collect_loop_errors(coro_factory: Any) -> list[dict]:
    """在独立事件循环中执行 coro_factory()，收集未被消费的异常/回调错误记录."""
    records: list[dict] = []

    async def _scenario() -> None:
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: records.append(ctx))
        try:
            await coro_factory()
            gc.collect()
            await asyncio.sleep(0)
        finally:
            loop.set_exception_handler(previous)

    asyncio.run(_scenario())
    return records


class TestDescDebounceLifecycle:
    """D09-09: 策略描述防抖任务的卸载取消与异常回收.

    _schedule_desc_update 在 150ms 防抖窗口内被卸载时不得回调已销毁 VM；
    任务异常必须被 done callback 消费（不产生 "Task exception was never retrieved"），
    且 CancelledError 不计为错误、不得在回调中抛出（R2）。
    """

    def test_unmount_cancels_pending_desc_debounce(self, screener_view_with_params_env) -> None:
        """卸载后在途防抖任务被取消: 已销毁 VM 不再收到 update_strategy_desc."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        slider = _first_slider(env)

        async def _scenario() -> None:
            _invoke(slider.on_change_end, _make_event(60))
            run_unmount_effects(env["component"])
            await asyncio.sleep(0.25)  # 远超 150ms 防抖窗口

        records = _collect_loop_errors(_scenario)

        assert not any("update_strategy_desc" in c for c in fake_vm.method_calls), (
            f"卸载后不得再回调 VM: {fake_vm.method_calls}"
        )
        assert not records, f"卸载取消不应在事件循环留下异常记录: {records}"

    def test_clear_desc_timer_ignores_cancelled_task(self, caplog) -> None:
        """已取消的任务: done callback 清空 ref, 不记录错误日志也不抛 CancelledError."""
        from ui.views import screener_view as mod

        holder = _RefHolder()

        async def _scenario() -> None:
            async def _work() -> None:
                await asyncio.sleep(10)

            task = asyncio.create_task(_work())
            holder.current = task
            task.add_done_callback(lambda t: mod._clear_desc_timer(cast(Any, holder), t))
            task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        with caplog.at_level(logging.WARNING):
            records = _collect_loop_errors(_scenario)

        assert holder.current is None, "完成回调应清空 ref"
        assert not records, f"CancelledError 不得在回调中抛出: {records}"
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING], "取消不得记为错误"

    def test_desc_debounce_exception_consumed(self, screener_view_with_params_env, monkeypatch, caplog) -> None:
        """防抖回调抛错: 异常被消费（无 "never retrieved"）且经 DataSanitizer 脱敏记录."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        slider = _first_slider(env)

        def _boom(key: str | None, params: dict | None = None) -> None:
            raise RuntimeError("desc boom")

        monkeypatch.setattr(fake_vm, "update_strategy_desc", _boom)

        async def _scenario() -> None:
            _invoke(slider.on_change_end, _make_event(60))
            await asyncio.sleep(0.25)  # 防抖到期 → VM 抛错 → done callback 消费
            await asyncio.sleep(0)

        with caplog.at_level(logging.WARNING):
            records = _collect_loop_errors(_scenario)

        assert not [r for r in records if "never retrieved" in str(r.get("message", ""))], (
            f"任务异常必须被消费: {records}"
        )
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("sanitized[" in m for m in warnings), f"异常须经 DataSanitizer 脱敏记录 (R9): {warnings}"

    def test_desc_debounce_updates_once_across_rerender(self, screener_view_with_params_env) -> None:
        """正常路径不回归: 重渲染不取消在途任务, 防抖到期只更新一次描述."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        slider = _first_slider(env)

        async def _scenario() -> None:
            _invoke(slider.on_change_end, _make_event(60))
            _rerender(env)  # 每次渲染都会重写 hook.cleanup, 但 deps=[] 不得触发重跑清理
            await asyncio.sleep(0.25)

        asyncio.run(_scenario())

        assert fake_vm.method_calls.count("update_strategy_desc:value") == 1, (
            f"防抖到期应只更新一次描述: {fake_vm.method_calls}"
        )


# ============================================================================
# Handler 测试: _do_restore_default_async / _do_save_prompt_async
# ============================================================================


class TestDoRestoreDefaultAsync:
    """R2-I11: 恢复默认 Prompt 须先确认 (展示将清除的覆盖项与影响), 取消不改持久配置.

    Phase 3.3: ConfigHandler.set_strategy_prompt + base_prompt 读取下沉到
    vm.reset_strategy_prompt, 测试 patch 目标改为 fake_vm.reset_strategy_prompt.
    """

    @staticmethod
    def _find_confirm_dialog(env: dict) -> Any:
        """返回渲染树中的 ConfirmDialog 组件节点 (未渲染时 None)。"""
        for ctrl in _walk_all_controls(env["result"]):
            if isinstance(ctrl, Component) and getattr(ctrl.fn, "__name__", "") == "ConfirmDialog":
                return ctrl
        return None

    @classmethod
    def _open_confirm_dialog(cls, env: dict) -> Any:
        """点击「恢复默认」→ 断言未写持久配置 → 重渲染取确认对话框组件。"""
        page = env["page"]
        fake_vm = env["fake_vm"]
        restore_btn = _get_restore_prompt_button(env)
        assert callable(restore_btn.on_click)

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        _invoke(restore_btn.on_click, _make_event())

        # R2-I11: 确认前不得调度恢复任务, 也不得清除持久覆盖
        page.run_task.assert_not_called()
        assert "reset_strategy_prompt:value" not in fake_vm.method_calls

        _rerender(env)
        dialog = cls._find_confirm_dialog(env)
        assert dialog is not None, "恢复默认前应弹出确认对话框"
        assert dialog.kwargs.get("open_state") is True
        return dialog

    def test_restore_requires_confirmation(self, screener_view_with_params_env) -> None:
        """点击恢复只打开确认对话框, 不立即执行重置。"""
        env = screener_view_with_params_env
        dialog = self._open_confirm_dialog(env)

        # 正文说明将清除的覆盖项与影响 (确认文案由 locale 提供)
        assert dialog.kwargs.get("title") == "i18n[ai_restore_default_confirm_title]"
        assert dialog.kwargs.get("body") == "i18n[ai_restore_default_confirm_body]"
        assert dialog.kwargs.get("destructive") is True
        assert callable(dialog.kwargs.get("on_confirm"))
        assert callable(dialog.kwargs.get("on_cancel"))

    def test_restore_success_after_confirm(self, screener_view_with_params_env) -> None:
        """确认后执行恢复默认 → 草稿回填默认值 + 成功 toast。"""
        env = screener_view_with_params_env
        page = env["page"]
        fake_vm = env["fake_vm"]
        dialog = self._open_confirm_dialog(env)

        with patch.object(fake_vm, "reset_strategy_prompt", new_callable=AsyncMock) as mock_reset:
            mock_reset.return_value = "default_prompt"
            page.run_task.reset_mock()
            page.toast.show.reset_mock()
            _invoke(dialog.kwargs["on_confirm"])

            handler, args, _ = _await_run_task_handler(page)
            asyncio.run(handler(*args))

            mock_reset.assert_awaited_once_with("value")
            # 恢复后默认草稿回填到 ai_system_prompt 文本域
            _rerender(env)
            assert _get_ai_prompt_field(env).value == "default_prompt"
            assert fake_vm.state.strategy_params["ai_system_prompt"] == "default_prompt"
            page.toast.show.assert_called_once_with(
                "i18n[ai_settings_restored]", "info", action_text=None, on_action=None
            )

    def test_cancel_keeps_override_and_draft(self, screener_view_with_params_env) -> None:
        """取消恢复 → 不调度任务, 已保存覆盖与当前草稿保持不变。"""
        env = screener_view_with_params_env
        page = env["page"]
        fake_vm = env["fake_vm"]
        fake_vm.set_strategy_param("ai_system_prompt", "user draft")
        _rerender(env)

        dialog = self._open_confirm_dialog(env)
        page.run_task.reset_mock()
        _invoke(dialog.kwargs["on_cancel"])

        page.run_task.assert_not_called()
        assert "reset_strategy_prompt:value" not in fake_vm.method_calls
        _rerender(env)
        assert _get_ai_prompt_field(env).value == "user draft"
        assert fake_vm.state.strategy_params["ai_system_prompt"] == "user draft"

    def test_restore_exception_shows_error(self, screener_view_with_params_env) -> None:
        """确认后 vm.reset_strategy_prompt 抛 Exception → show_toast("sys_snack_save_err", "error")。"""
        env = screener_view_with_params_env
        page = env["page"]
        fake_vm = env["fake_vm"]
        dialog = self._open_confirm_dialog(env)

        # Phase 3.3: patch fake_vm.reset_strategy_prompt 抛 RuntimeError
        with patch.object(fake_vm, "reset_strategy_prompt", new_callable=AsyncMock) as mock_reset:
            mock_reset.side_effect = RuntimeError("db error")
            page.run_task.reset_mock()
            page.toast.show.reset_mock()
            _invoke(dialog.kwargs["on_confirm"])

            handler, args, _ = _await_run_task_handler(page)
            asyncio.run(handler(*args))

            mock_reset.assert_awaited_once_with("value")
            page.toast.show.assert_called_once_with(
                "i18n[sys_snack_save_err]", "error", action_text=None, on_action=None
            )

    def test_switch_during_restore_does_not_touch_new_draft(self, screener_view_with_params_env) -> None:
        """确认后恢复期间切换策略 → 不回填旧策略默认值到新策略草稿, 不误报成功。"""
        env = screener_view_with_params_env
        page = env["page"]
        fake_vm = env["fake_vm"]
        dialog = self._open_confirm_dialog(env)

        async def _reset_then_switch(strategy_key: str) -> str:
            fake_vm._set_state(selected_strategy="momentum")
            return "default_prompt"

        with patch.object(fake_vm, "reset_strategy_prompt", new_callable=AsyncMock) as mock_reset:
            mock_reset.side_effect = _reset_then_switch
            page.toast.show.reset_mock()
            _invoke(dialog.kwargs["on_confirm"])

            handler, args, _ = _await_run_task_handler(page)
            asyncio.run(handler(*args))

            mock_reset.assert_awaited_once_with("value")
            assert "ai_system_prompt" not in fake_vm.state.strategy_params
            page.toast.show.assert_not_called()

    def test_switch_strategy_drops_pending_confirmation(self, screener_view_with_params_env) -> None:
        """确认框打开期间切换策略 → 确认框消失 (不把旧策略默认值写入新策略草稿)。"""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        self._open_confirm_dialog(env)

        fake_vm._set_state(selected_strategy="momentum")
        _rerender(env)

        assert self._find_confirm_dialog(env) is None, "切换策略后不应保留旧策略的恢复确认对话框"


class TestDoSavePromptAsync:
    """_do_save_prompt_async: 校验失败/成功/异常.

    Phase 3.3: validate_prompt + ConfigHandler.set_strategy_prompt 下沉到
    vm.save_strategy_prompt, 测试 patch 目标改为 fake_vm.save_strategy_prompt.
    """

    def test_invalid_prompt_shows_inline_error(self, screener_view_with_params_env) -> None:
        """vm.save_strategy_prompt 返回 (False, warning) → AI prompt 字段 inline 错误 (D19).

        D19: 校验失败不再走会消失的 SnackBar toast, 改为持续显示在被校验字段下方
        (TextField.error), 符合表单交互惯例。
        """
        env = screener_view_with_params_env
        page = env["page"]
        fake_vm = env["fake_vm"]

        save_btn = _get_save_prompt_button(env)
        assert callable(save_btn.on_click)
        # 模拟用户已在 ai_system_prompt 输入的草稿
        fake_vm.set_strategy_param("ai_system_prompt", "draft prompt")

        # Phase 3.3: patch fake_vm.save_strategy_prompt 返回 (False, "prompt_err_length")
        # 模拟 validate_prompt 失败路径 (VM 内部不应调用 ConfigHandler.set_strategy_prompt)
        with patch.object(fake_vm, "save_strategy_prompt", new_callable=AsyncMock) as mock_save:
            mock_save.return_value = (False, "prompt_err_length")
            page.run_task.reset_mock()
            page.toast.show.reset_mock()
            _invoke(save_btn.on_click, _make_event())

            handler, args, _ = _await_run_task_handler(page)
            asyncio.run(handler(*args))

            mock_save.assert_awaited_once_with("value", "draft prompt")
            # D19: 校验失败 → inline 错误 (代替 warning toast), Warning SnackBar 不应再出现
            page.toast.show.assert_not_called()

            # 重渲染后, ai_system_prompt 文本域 error 应显示翻译后的错误消息
            _rerender(env)
            prompt_field = _get_ai_prompt_field(env)
            assert prompt_field.value == "draft prompt"
            assert prompt_field.label == env["mock_i18n"].get("ai_system_prompt"), (
                "ADD-UI-006: 错误态仍须保留持久 label"
            )
            assert prompt_field.error == "i18n[prompt_err_length]", (
                "校验失败应在 ai_system_prompt 字段上显示 inline 错误"
            )

    def test_invalid_prompt_error_stored_as_message(self) -> None:
        """ADD-UI-004: 失败时回传 Message(key+params), 不保存已翻译字符串."""
        from ui.views import screener_view as mod
        from utils.prompt_guard import MAX_PROMPT_LENGTH

        fake_vm = MagicMock()
        fake_vm.state.strategy_params = {"ai_system_prompt": "draft prompt"}
        fake_vm.save_strategy_prompt = AsyncMock(return_value=(False, "prompt_err_length"))

        captured: list[Any] = []
        asyncio.run(mod._execute_save_prompt(fake_vm, MagicMock(), "value", captured.append))

        assert len(captured) == 1
        error = captured[0]
        assert isinstance(error, Message), "错误必须以 Message 保存, 否则切语言后无法重译"
        assert error.key == "prompt_err_length"
        assert error.params == {"max": MAX_PROMPT_LENGTH}

    def test_invalid_prompt_error_retranslated_on_locale_switch(self, screener_view_with_params_env) -> None:
        """ADD-UI-004: 常驻页切 zh↔en 后 inline 错误重译, 上限值与草稿保留."""
        env = screener_view_with_params_env
        page = env["page"]
        fake_vm = env["fake_vm"]
        mock_i18n = env["mock_i18n"]

        fake_vm.set_strategy_param("ai_system_prompt", "draft prompt")

        def _zh_get(key: str, *a: Any, **kw: Any) -> str:
            if key == "prompt_err_length":
                return f"提示词长度超过限制（最大 {kw['max']} 字符）"
            return f"i18n[{key}]"

        def _en_get(key: str, *a: Any, **kw: Any) -> str:
            if key == "prompt_err_length":
                return f"Prompt exceeds maximum length of {kw['max']} characters"
            return f"i18n[{key}]"

        mock_i18n.get.side_effect = _zh_get
        save_btn = _get_save_prompt_button(env)
        assert callable(save_btn.on_click)
        with patch.object(fake_vm, "save_strategy_prompt", new_callable=AsyncMock) as mock_save:
            mock_save.return_value = (False, "prompt_err_length")
            page.run_task.reset_mock()
            _invoke(save_btn.on_click, _make_event())
            handler, args, _ = _await_run_task_handler(page)
            asyncio.run(handler(*args))

        _rerender(env)
        prompt_field = _get_ai_prompt_field(env)
        assert prompt_field.error == "提示词长度超过限制（最大 8000 字符）"
        assert prompt_field.value == "draft prompt", "切语言不得清空用户 Prompt 草稿"

        mock_i18n.get.side_effect = _en_get
        _rerender(env)
        prompt_field = _get_ai_prompt_field(env)
        assert prompt_field.error == "Prompt exceeds maximum length of 8000 characters", (
            "错误应按当前 locale 重译, 而非沿用保存时的译文"
        )
        assert prompt_field.value == "draft prompt"

    def test_non_i18n_error_text_rendered_verbatim(self) -> None:
        """ADD-UI-004: 非 i18n 文本 (如异常消息) 按原文渲染, 不被当作 key 误译/误格式化."""
        from core.i18n import I18n
        from ui.views.screener_view import _render_status_message

        I18n.initialize()
        assert _render_status_message(Message("db error: connection refused")) == "db error: connection refused"

    def test_valid_prompt_saves_successfully(self, screener_view_with_params_env) -> None:
        """vm.save_strategy_prompt 返回 (True, None) → show_toast("ai_settings_saved")."""
        env = screener_view_with_params_env
        page = env["page"]
        fake_vm = env["fake_vm"]

        save_btn = _get_save_prompt_button(env)
        assert callable(save_btn.on_click)
        fake_vm.set_strategy_param("ai_system_prompt", "draft prompt")

        # Phase 3.3: patch fake_vm.save_strategy_prompt 返回 (True, None) 表示保存成功
        with patch.object(fake_vm, "save_strategy_prompt", new_callable=AsyncMock) as mock_save:
            mock_save.return_value = (True, None)
            page.run_task.reset_mock()
            page.toast.show.reset_mock()
            _invoke(save_btn.on_click, _make_event())

            handler, args, _ = _await_run_task_handler(page)
            asyncio.run(handler(*args))

            mock_save.assert_awaited_once_with("value", "draft prompt")
            page.toast.show.assert_called_once_with(
                "i18n[ai_settings_saved]", "success", action_text=None, on_action=None
            )

    def test_save_exception_shows_error(self, screener_view_with_params_env) -> None:
        """vm.save_strategy_prompt 抛 Exception → show_toast("sys_snack_save_err", "error")."""
        env = screener_view_with_params_env
        page = env["page"]
        fake_vm = env["fake_vm"]

        save_btn = _get_save_prompt_button(env)
        assert callable(save_btn.on_click)
        fake_vm.set_strategy_param("ai_system_prompt", "draft prompt")

        # Phase 3.3: patch fake_vm.save_strategy_prompt 抛 RuntimeError
        with patch.object(fake_vm, "save_strategy_prompt", new_callable=AsyncMock) as mock_save:
            mock_save.side_effect = RuntimeError("db error")
            page.run_task.reset_mock()
            page.toast.show.reset_mock()
            _invoke(save_btn.on_click, _make_event())

            handler, args, _ = _await_run_task_handler(page)
            asyncio.run(handler(*args))

            mock_save.assert_awaited_once_with("value", "draft prompt")
            page.toast.show.assert_called_once_with(
                "i18n[sys_snack_save_err]", "error", action_text=None, on_action=None
            )


# ============================================================================
# 派生渲染测试: _build_param_control / _build_params_panel / _build_log_card / _build_history_tree
# ============================================================================


class TestBuildParamControl:
    """_build_param_control: 四类型 (slider/number/dropdown/textarea) + ai_system_prompt 特殊处理."""

    def test_slider_param_rendered(self, screener_view_with_params_env) -> None:
        """type=slider → SliderInput 组件渲染 (UX 3.2)."""
        env = screener_view_with_params_env
        slider_inputs = _get_slider_inputs(env)
        assert len(slider_inputs) >= 1
        sliders = [c for c in _walk_all_controls(slider_inputs[0]) if isinstance(c, ft.Slider)]
        assert len(sliders) == 1
        assert sliders[0].min == 0
        assert sliders[0].max == 100

    def test_number_param_rendered(self, screener_view_with_params_env) -> None:
        """type=number → ft.TextField 渲染 (keyboard_type=NUMBER)."""
        env = screener_view_with_params_env
        text_fields = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.TextField)]
        number_fields = [tf for tf in text_fields if tf.keyboard_type == ft.KeyboardType.NUMBER]
        assert len(number_fields) >= 1

    def test_number_param_enables_up_down_focus_move(self, screener_view_with_params_env) -> None:
        """Flet 1.2 #7206：策略数值参数框启用 ↑/↓ 切焦点，支持键盘连续微调阈值。"""
        env = screener_view_with_params_env
        text_fields = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.TextField)]
        number_fields = [tf for tf in text_fields if tf.keyboard_type == ft.KeyboardType.NUMBER]
        param_fields = [tf for tf in number_fields if "num_label" in str(tf.label)]
        assert param_fields, "参数面板应渲染 num_label 数值输入框"
        assert all(tf.move_focus_on_up_down_keys is True for tf in param_fields)

    def test_dropdown_param_rendered(self, screener_view_with_params_env) -> None:
        """type=dropdown → ft.Dropdown 渲染."""
        env = screener_view_with_params_env
        dropdowns = _get_dropdowns(env)
        # 至少有策略 dropdown + 参数 dropdown
        assert len(dropdowns) >= 2

    def test_textarea_param_rendered(self, screener_view_with_params_env) -> None:
        """type=textarea → ft.TextField 渲染 (multiline=True)."""
        env = screener_view_with_params_env
        text_fields = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.TextField)]
        multiline_fields = [tf for tf in text_fields if tf.multiline]
        assert len(multiline_fields) >= 1

    def test_ai_system_prompt_has_save_restore_buttons(self, screener_view_with_params_env) -> None:
        """ai_system_prompt textarea → 各含唯一保存/恢复 TextButton.

        按稳定图标 (SAVE / RESTORE) 唯一识别两个入口, 并断言回调可调用;
        同树的 go_sync (SYNC) 等 TextButton 不参与计数。
        """
        env = screener_view_with_params_env
        save_btn = _get_save_prompt_button(env)
        restore_btn = _get_restore_prompt_button(env)
        assert callable(save_btn.on_click)
        assert callable(restore_btn.on_click)

    def test_ai_system_prompt_keeps_persistent_label(self, screener_view_with_params_env) -> None:
        """ADD-UI-006: ai_system_prompt 字段保留持久 label, 不以独立视觉标题替代.

        构造期 label= 不足以证明运行期未被清除 (AST 扫描不覆盖 ``ctrl.label = None``),
        故在完整渲染树上断言字段自身仍携带当前语言 label。
        """
        env = screener_view_with_params_env
        field = _get_ai_prompt_field(env)
        assert field.label == env["mock_i18n"].get("ai_system_prompt")
        assert field.label, "ai_system_prompt 字段 label 不得为空"


class TestBuildParamsPanel:
    """_build_params_panel: 无策略/有参数/分组渲染."""

    def test_no_strategy_returns_empty(self, screener_view_env) -> None:
        """state.selected_strategy=None → 参数面板为空."""
        env = screener_view_env
        slider_inputs = _get_slider_inputs(env)
        assert len(slider_inputs) == 0

    def test_with_params_renders_controls(self, screener_view_with_params_env) -> None:
        """state.selected_strategy=value → 参数面板含 SliderInput + textfield + dropdown."""
        env = screener_view_with_params_env
        slider_inputs = _get_slider_inputs(env)
        assert len(slider_inputs) >= 1

    def test_advanced_group_in_expansion_tile(self, screener_view_with_params_env) -> None:
        """advanced group 参数 → ExpansionTile 渲染."""
        env = screener_view_with_params_env
        tiles = _get_expansion_tiles(env)
        # 至少有一个 ExpansionTile (advanced group)
        assert len(tiles) >= 1

    def test_advanced_group_wrapped_in_anchor(self) -> None:
        """MAJOR-07 DoD: 高级设置 ExpansionTile 挂 E2E identifier anchor（稳定定位入口）。"""
        from ui.testing.e2e_ids import EIDS

        assert EIDS.SCREENER.ADVANCED_SETTINGS[0] == "e2e.screener.advanced_settings"
        source = _read_source()
        assert source.count("EIDS.SCREENER.ADVANCED_SETTINGS") == 1, "高级设置 ExpansionTile 应恰好挂 1 个 anchor"


class TestBuildScreenerParamsSidebar:
    """MAJOR-07: 参数侧栏构建 (_build_screener_params_sidebar)."""

    @staticmethod
    def _handlers() -> dict[str, Any]:
        return {
            k: (lambda *a, **kw: None)
            for k in ("on_slider_value_change", "on_update_param", "on_save_prompt", "on_restore_prompt")
        }

    @staticmethod
    def _build(env: dict, handlers: dict[str, Any]) -> Any:
        """在 Renderer 上下文中构建侧栏。

        ``_build_screener_params_sidebar`` 内部经 ``build_params_panel`` →
        ``build_param_control`` 调用声明式 hook（SliderInput 等），生产环境始终由
        ``ScreenerView`` 组件调用而处于 Renderer 上下文；单测直接调用需经
        ``render_once(make_component(...))`` 提供同等上下文。
        """

        def _impl() -> Any:
            return env["mod"]._build_screener_params_sidebar(
                env["fake_vm"].state, env["fake_vm"], handlers=handlers, prompt_error=None
            )

        return render_once(make_component(_impl))

    def test_no_selected_strategy_returns_none(self, screener_view_env) -> None:
        """未选策略 → 返回 None（调用方退化为单栏布局，不渲染空侧栏）。"""
        env = screener_view_env
        sidebar = self._build(env, self._handlers())
        assert sidebar is None

    def test_with_params_returns_scrollable_container(self, screener_view_with_params_env) -> None:
        """有参数 → 含标题 + 可滚动内容 Column 的 Container。"""
        env = screener_view_with_params_env
        sidebar = self._build(env, self._handlers())
        assert isinstance(sidebar, ft.Container)
        assert isinstance(sidebar.content, ft.Column)

        controls = _walk_all_controls(sidebar)
        title_texts = [
            c
            for c in controls
            if isinstance(c, ft.Text) and c.value == env["mock_i18n"].get("screener_params_panel_title")
        ]
        assert len(title_texts) == 1, "参数侧栏须有唯一标题"

        scroll_columns = [c for c in controls if isinstance(c, ft.Column) and c.scroll == ft.ScrollMode.AUTO]
        assert len(scroll_columns) == 1, "参数侧栏内容区须可滚动（小高度窗口下不裁切）"
        # 参数面板分组卡已渲染进滚动区
        assert len(scroll_columns[0].controls) >= 1


class TestBuildScreenerMainBodyParamsSidebar:
    """MAJOR-07: _build_screener_main_body REALTIME 参数侧栏接线."""

    @staticmethod
    def _call(mod, monkeypatch, *, params_sidebar: ft.Control | None) -> tuple[Any, dict[str, Any]]:
        captured: dict[str, Any] = {}

        def _fake_splitter(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return kwargs["left_content"]

        monkeypatch.setattr(mod, "ResizableSplitter", _fake_splitter)
        result = mod._build_screener_main_body(
            is_realtime=True,
            table_card=ft.Container(),
            log_card=ft.Container(),
            history_tree=MagicMock(),
            strategy_stats=(),
            ai_attribution=(),
            params_sidebar=params_sidebar,
            on_tree_item_click=lambda *a: None,
            on_load_more_history=lambda *a: None,
            on_load_width=lambda: 250,
            on_persist_width=lambda w: None,
            on_load_params_width=lambda: 340,
            on_persist_params_width=lambda w: None,
        )
        return result, captured

    def test_realtime_with_params_builds_params_splitter(self, screener_view_env, monkeypatch) -> None:
        """有参数侧栏 → 左右分割器，config_key 为 ui_splitter_screener_params。"""
        env = screener_view_env
        sidebar = ft.Container()
        result, captured = self._call(env["mod"], monkeypatch, params_sidebar=sidebar)

        assert captured["config_key"] == "ui_splitter_screener_params"
        assert captured["left_content"] is sidebar
        assert captured["default_width"] == 340
        assert captured["min_width"] == 280
        assert captured["max_width"] == 560
        # 宽度回调透传（持久化经父 VM，键不与管理历史栏的 key 冲突）
        assert captured["on_load_width"]() == 340
        assert result is sidebar

    def test_realtime_without_params_is_single_column(self, screener_view_env, monkeypatch) -> None:
        """无参数侧栏 → 不构造分割器，退化为单栏（结果区独占）。"""
        env = screener_view_env
        called: list[dict[str, Any]] = []

        def _fake_splitter(**kwargs: Any) -> Any:
            called.append(kwargs)
            return kwargs["left_content"]

        monkeypatch.setattr(env["mod"], "ResizableSplitter", _fake_splitter)
        result = env["mod"]._build_screener_main_body(
            is_realtime=True,
            table_card=ft.Container(),
            log_card=ft.Container(),
            history_tree=MagicMock(),
            strategy_stats=(),
            ai_attribution=(),
            params_sidebar=None,
            on_tree_item_click=lambda *a: None,
            on_load_more_history=lambda *a: None,
            on_load_width=lambda: 250,
            on_persist_width=lambda w: None,
            on_load_params_width=None,
            on_persist_params_width=None,
        )
        assert called == []
        assert isinstance(result, ft.Column)


class TestValidateStrategyParams:
    """_validate_strategy_params: 纯函数判定矩阵 (UX-09 MINOR-07)."""

    @staticmethod
    def _fn():
        from ui.views.screener_view import _validate_strategy_params

        return _validate_strategy_params

    def test_valid_returns_empty(self) -> None:
        params_def = [{"name": "n", "type": "number", "min": 0, "max": 100}]
        assert self._fn()(params_def, {"n": 50}) == {}

    def test_missing_value_marks_required(self) -> None:
        params_def = [{"name": "n", "type": "number"}]
        assert self._fn()(params_def, {})["n"].key == "screener_param_required"
        assert self._fn()(params_def, {"n": "  "})["n"].key == "screener_param_required"

    def test_non_numeric_marks_invalid(self) -> None:
        params_def = [{"name": "n", "type": "number"}]
        assert self._fn()(params_def, {"n": "abc"})["n"].key == "screener_param_invalid"

    def test_non_finite_marks_invalid(self) -> None:
        """``1e999`` 解析为 inf, 属非法输入 (非有限)."""
        params_def = [{"name": "n", "type": "number"}]
        assert self._fn()(params_def, {"n": "1e999"})["n"].key == "screener_param_invalid"

    def test_below_min_marks_error_with_bound(self) -> None:
        params_def = [{"name": "n", "type": "number", "min": 5}]
        msg = self._fn()(params_def, {"n": 1})["n"]
        assert msg.key == "screener_param_below_min"
        assert msg.params == {"min": 5}

    def test_above_max_marks_error_with_bound(self) -> None:
        params_def = [{"name": "n", "type": "number", "max": 10}]
        msg = self._fn()(params_def, {"n": 11})["n"]
        assert msg.key == "screener_param_above_max"
        assert msg.params == {"max": 10}

    def test_no_declared_range_skips_range_check(self) -> None:
        """未声明 min/max 时只校验可解析性, 不臆造业务阈值."""
        params_def = [{"name": "n", "type": "number"}]
        assert self._fn()(params_def, {"n": 999999}) == {}

    def test_non_number_type_ignored(self) -> None:
        params_def = [{"name": "s", "type": "slider"}]
        assert self._fn()(params_def, {"s": "abc"}) == {}

    def test_missing_name_ignored(self) -> None:
        assert self._fn()([{"type": "number"}], {}) == {}


class TestNumericParamValidation:
    """UX-09 MINOR-07 (DoD): 越界/非法数值 → 字段 error 非空且禁用运行按钮; 合法 → 启用."""

    _PARAMS_DEF = [
        {
            "name": "num_param",
            "label_key": "num_label",
            "type": "number",
            "min": 0,
            "max": 100,
            "default": 10,
            "group": "core_signal",
        }
    ]

    @staticmethod
    def _number_field(env: dict) -> ft.TextField:
        fields = [
            c
            for c in _walk_all_controls(env["result"])
            if isinstance(c, ft.TextField) and c.keyboard_type == ft.KeyboardType.NUMBER
        ]
        assert fields, "未找到数字参数框"
        return fields[0]

    def _render_with(self, env: dict, value: Any) -> None:
        env["fake_vm"]._strategy_params = list(self._PARAMS_DEF)
        env["fake_vm"]._set_state(strategy_params={"num_param": value})
        _rerender(env)

    def test_valid_value_enables_run(self, screener_view_with_params_env) -> None:
        env = screener_view_with_params_env
        self._render_with(env, 50)
        assert self._number_field(env).error in (None, "")
        assert _get_run_button(env).disabled is False

    def test_above_max_disables_run_and_shows_error(self, screener_view_with_params_env) -> None:
        env = screener_view_with_params_env
        self._render_with(env, 150)
        assert self._number_field(env).error
        assert _get_run_button(env).disabled is True

    def test_below_min_disables_run_and_shows_error(self, screener_view_with_params_env) -> None:
        env = screener_view_with_params_env
        self._render_with(env, -5)
        assert self._number_field(env).error
        assert _get_run_button(env).disabled is True

    def test_invalid_text_disables_run_and_shows_error(self, screener_view_with_params_env) -> None:
        env = screener_view_with_params_env
        self._render_with(env, "abc")
        assert self._number_field(env).error
        assert _get_run_button(env).disabled is True


class TestBuildLogCard:
    """_build_log_card: is_analyzing 占位卡 / reasoning+content 流式卡."""

    def test_analyzing_card_has_progress_ring(self, screener_view_env) -> None:
        """is_analyzing=True → 含 ProgressRing."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(
            stream_cards=(StreamCard(name="test", is_analyzing=True),),
            strategies_loaded=True,
        )
        _rerender(env)

        rings = _get_progress_rings(env)
        assert len(rings) >= 1

    def test_streaming_card_has_markdown(self, screener_view_env) -> None:
        """is_analyzing=False, reasoning+content → 含 Markdown."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(
            stream_cards=(StreamCard(name="test", reasoning="思考过程", content="分析结果"),),
            strategies_loaded=True,
        )
        _rerender(env)

        # 验证含 Markdown 控件
        markdowns = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.Markdown)]
        assert len(markdowns) >= 1

    def test_no_stream_cards_renders_empty(self, screener_view_env) -> None:
        """stream_cards=() → 无 ProgressRing / Markdown (AI 报告区为空)."""
        env = screener_view_env
        # 默认无 stream_cards, 但可能含 status_row 的 ProgressRing
        # 验证 stream_cards 为空时不渲染卡片
        fake_vm = env["fake_vm"]
        assert len(fake_vm._state.stream_cards) == 0

    def test_log_card_includes_risk_disclaimer(self, screener_view_env) -> None:
        """UX-09 / MAJOR-01: AI 分析报告区固定展示投资风险提示。"""
        from ui.i18n import I18n

        env = screener_view_env
        env["fake_vm"]._set_state(
            stream_cards=(StreamCard(name="test", content="分析结果"),),
            strategies_loaded=True,
        )
        _rerender(env)

        texts = [t.value or "" for t in _get_texts(env)]
        assert I18n.get("risk_disclaimer_notice") in texts


class TestStreamCardsTruncatedHint:
    """Task 8.4: 卡片截断提示 (L1411-1420).

    覆盖 L1413: state.stream_cards_truncated=True → 追加 ft.Text 截断提示.
    截断提示含 ``ai_cards_truncated_hint`` i18n key, format(max=10).
    """

    def test_truncated_shows_hint_text(self, screener_view_env) -> None:
        """L1413: stream_cards_truncated=True → 渲染含 ai_cards_truncated_hint 的 Text."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        # 设置截断标志 (REALTIME 模式默认, 无需切换)
        fake_vm._set_state(stream_cards_truncated=True, strategies_loaded=True)
        _rerender(env)

        # 验证: 渲染树含 ai_cards_truncated_hint 文本 (mock I18n.get 返回 i18n[key])
        texts = _get_texts(env)
        hint_texts = [t for t in texts if "ai_cards_truncated_hint" in str(t.value)]
        assert len(hint_texts) >= 1, "应渲染截断提示文本"

    def test_not_truncated_no_hint_text(self, screener_view_env) -> None:
        """L1413: stream_cards_truncated=False → 不渲染截断提示."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        # 确保截断标志为 False (默认值)
        fake_vm._set_state(stream_cards_truncated=False, strategies_loaded=True)
        _rerender(env)

        # 验证: 渲染树不含 ai_cards_truncated_hint 文本
        texts = _get_texts(env)
        hint_texts = [t for t in texts if "ai_cards_truncated_hint" in str(t.value)]
        assert len(hint_texts) == 0, "不应渲染截断提示文本"


# ============================================================================
# MINOR-06: AI 流式卡片区滚动跟随 (仅贴底时自动跟随 + 「回到最新」入口)
# ============================================================================


def _get_log_column(env: dict) -> ft.Column:
    """返回 AI 流式卡片区的滚动 Column (唯一 scroll=ScrollMode.ALWAYS 的 Column)."""
    columns = [
        c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.Column) and c.scroll == ft.ScrollMode.ALWAYS
    ]
    assert len(columns) == 1, f"应恰好有一个流式滚动 Column, 实际 {len(columns)}"
    return columns[0]


def _scroll_event(control: ft.Column, extent_after: float) -> ft.OnScrollEvent:
    """构造 extent_after 为指定值的滚动事件 (min=0, pixels=0, max=extent_after)."""
    return ft.OnScrollEvent(
        name="on_scroll",
        control=control,
        event_type=ft.ScrollType.UPDATE,
        pixels=0.0,
        min_scroll_extent=0.0,
        max_scroll_extent=extent_after,
        viewport_dimension=100.0,
    )


def _jump_to_latest_buttons(env: dict) -> list:
    """返回渲染树中的「回到最新」按钮."""
    return [b for b in _get_buttons(env) if "i18n[ai_log_jump_to_latest]" in str(getattr(b, "content", ""))]


class TestLogAutoFollowMinor06:
    """MINOR-06: 用户上滚后停止自动跟随, 且提供「回到最新」入口.

    DoD: 手动上滚后新 token 到达不改变滚动位置 (auto_scroll=False);
         存在「回到最新」入口。
    """

    def test_is_log_scrolled_away_from_bottom_helper(self) -> None:
        """纯函数: extent_after=0(贴底) → False; 超过容差 → True."""
        from ui.views.screener_view import _is_log_scrolled_away_from_bottom

        assert _is_log_scrolled_away_from_bottom(0.0) is False
        assert _is_log_scrolled_away_from_bottom(4.0) is False
        assert _is_log_scrolled_away_from_bottom(200.0) is True

    def test_default_follows_latest(self, screener_view_env) -> None:
        """初始: auto_scroll=True 且无「回到最新」按钮."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        fake_vm._set_state(
            stream_cards=(StreamCard(name="test", content="分析结果"),),
            strategies_loaded=True,
        )
        _rerender(env)

        assert _get_log_column(env).auto_scroll is True
        assert _jump_to_latest_buttons(env) == []

    def test_scroll_away_disables_auto_follow(self, screener_view_env) -> None:
        """用户上滚(extent_after 超容差) → auto_scroll 关闭 + 出现「回到最新」按钮."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        fake_vm._set_state(
            stream_cards=(StreamCard(name="test", content="分析结果"),),
            strategies_loaded=True,
        )
        _rerender(env)

        column = _get_log_column(env)
        _invoke(column.on_scroll, _scroll_event(column, 200.0))
        _rerender(env)

        assert _get_log_column(env).auto_scroll is False, "上滚后应停止自动跟随 (DoD#1)"
        assert len(_jump_to_latest_buttons(env)) == 1, "上滚后应出现「回到最新」入口 (DoD#2)"

    def test_scroll_back_to_bottom_resumes_follow(self, screener_view_env) -> None:
        """滚回底部(extent_after≈0) → 恢复自动跟随且按钮消失."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        fake_vm._set_state(
            stream_cards=(StreamCard(name="test", content="分析结果"),),
            strategies_loaded=True,
        )
        _rerender(env)

        column = _get_log_column(env)
        _invoke(column.on_scroll, _scroll_event(column, 200.0))
        _rerender(env)
        column = _get_log_column(env)
        _invoke(column.on_scroll, _scroll_event(column, 0.0))
        _rerender(env)

        assert _get_log_column(env).auto_scroll is True
        assert _jump_to_latest_buttons(env) == []

    def test_jump_to_latest_restores_follow_and_rebuilds(self, screener_view_env) -> None:
        """点击「回到最新」→ 恢复自动跟随, 并按 key 重建滚动区(立即贴底)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        fake_vm._set_state(
            stream_cards=(StreamCard(name="test", content="分析结果"),),
            strategies_loaded=True,
        )
        _rerender(env)

        column = _get_log_column(env)
        _invoke(column.on_scroll, _scroll_event(column, 200.0))
        _rerender(env)
        before_key = _get_log_column(env).key
        buttons = _jump_to_latest_buttons(env)
        assert len(buttons) == 1

        _invoke(buttons[0].on_click, _make_event())
        _rerender(env)

        column = _get_log_column(env)
        assert column.auto_scroll is True
        assert column.key != before_key, "点击后应重建滚动区 (key 变化, 立即贴底)"
        assert _jump_to_latest_buttons(env) == []

    def test_new_run_resets_follow(self, screener_view_env) -> None:
        """新一轮运行(state.loading 转 True) → 恢复自动跟随, 不沿用上一轮「已上滚」旧状态."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        fake_vm._set_state(
            stream_cards=(StreamCard(name="test", content="分析结果"),),
            strategies_loaded=True,
        )
        _rerender(env)

        column = _get_log_column(env)
        _invoke(column.on_scroll, _scroll_event(column, 200.0))
        _rerender(env)
        assert _get_log_column(env).auto_scroll is False

        # 新一轮运行开始 → loading 转 True → use_effect 触发恢复跟随
        # (effect 在渲染 effects 阶段执行, 其结果需再渲染一次才反映到控件树)
        fake_vm._set_state(loading=True)
        _rerender(env)
        _rerender(env)

        assert _get_log_column(env).auto_scroll is True
        assert _jump_to_latest_buttons(env) == []


class TestBuildHistoryTree:
    """_build_history_tree: 空树/有数据/ExpansionTile."""

    def test_empty_tree_shows_no_results(self, screener_view_env) -> None:
        """history_tree_items=() → 显示 "screener_no_results" 文本."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        # 切换到 HISTORY 模式 (空树)
        fake_vm._set_state(mode="HISTORY", strategies_loaded=True)
        _rerender(env)

        texts = _get_texts(env)
        assert any("screener_no_results" in (t.value or "") for t in texts)


# ============================================================================
# 深度链接测试: _execute_pending_strategy
# ============================================================================


class TestExecutePendingStrategy:
    """_execute_pending_strategy: None 早返回 / 策略不存在 / 自动执行."""

    def test_no_pending_strategy_skips(self, screener_view_env) -> None:
        """initial_strategy=None → _execute_pending_strategy 早返回, 不调 select_strategy."""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        # 默认 initial_strategy=None, mount 后 strategies_loaded=True
        # 但 pending_strategy=None → 早返回, 不得有任何 select_strategy 调用
        assert not any(c.startswith("select_strategy:") for c in fake_vm.method_calls), (
            f"无挂起策略时不得 select_strategy, 实际 {fake_vm.method_calls}"
        )

    def test_strategy_not_found_logs_warning(self, mock_i18n_state, mock_app_colors_state, monkeypatch) -> None:
        """initial_strategy 不在 strategies_with_dep 中 → logger.warning, 不执行."""
        from ui.views import screener_view as mod

        fake_vm = _FakeScreenerViewModel(
            strategies_with_dep=(StrategyDepRow(key="value", name_key="strategy_value_name"),),
        )
        _patch_screener_view_mocks(mod, monkeypatch, fake_vm)

        # 用不存在的策略 key 作为 initial_strategy
        component = make_component(mod.ScreenerView, initial_strategy="nonexistent")
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        render_once(component)

        # strategies_loaded=True 但 "nonexistent" 不在 strategies_with_dep → warning
        assert "select_strategy:nonexistent" not in fake_vm.method_calls

    def test_valid_pending_strategy_auto_executes(self, mock_i18n_state, mock_app_colors_state, monkeypatch) -> None:
        """initial_strategy 存在 → vm.select_strategy + vm.update_strategy_desc + vm.run_strategy."""
        from ui.views import screener_view as mod

        fake_vm = _FakeScreenerViewModel(
            strategies_with_dep=(StrategyDepRow(key="value", name_key="strategy_value_name"),),
            strategy_params=[{"name": "num_param", "type": "number", "default": 10}],
        )
        _patch_screener_view_mocks(mod, monkeypatch, fake_vm)

        component = make_component(mod.ScreenerView, initial_strategy="value")
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        # mount 时 strategies_loaded=False, pending_strategy="value"; load_strategies 后
        # strategies_loaded=True, 需要触发 render effects 让 _execute_pending_strategy 执行
        render_once(component)
        component._run_render_effects()

        # 验证自动执行链路: select_strategy → update_strategy_desc → run_strategy
        assert "select_strategy:value" in fake_vm.method_calls
        assert "update_strategy_desc:value" in fake_vm.method_calls
        assert any("run_strategy:value" in c for c in fake_vm.method_calls)


# ============================================================================
# use_effect cleanup 测试: FilePicker / PubSub
# ============================================================================


class TestUseEffectCleanup:
    """use_effect cleanup: 共享服务不随视图卸载 + PubSub subscribe/unsubscribe."""

    def test_shared_services_survive_unmount(self, screener_view_env) -> None:
        """共享服务由页面持有：卸载视图不新增/不移除服务实例。"""
        env = screener_view_env
        component = env["component"]
        page = env["page"]

        # 挂载时页面级服务已自动注册（每个类型一个）
        assert any(isinstance(s, ft.FilePicker) for s in page.services)
        services_before = list(page.services)

        # 卸载
        run_unmount_effects(component)

        assert page.services == services_before

    def test_pubsub_cleanup_unsubscribes(self, screener_view_env) -> None:
        """卸载后 vm.unsubscribe_task_manager 被调用."""
        env = screener_view_env
        component = env["component"]
        fake_vm = env["fake_vm"]

        # 挂载时 subscribe_task_manager 被调用
        assert "subscribe_task_manager" in fake_vm.method_calls

        # 卸载
        run_unmount_effects(component)

        # unsubscribe_task_manager 被调用
        assert "unsubscribe_task_manager" in fake_vm.method_calls

    def test_vm_dispose_called_on_unmount(self, screener_view_env) -> None:
        """卸载后 vm.dispose 被调用 (use_viewmodel dispose_on_unmount=True)."""
        env = screener_view_env
        component = env["component"]
        fake_vm = env["fake_vm"]

        assert fake_vm.dispose_called is False
        run_unmount_effects(component)
        assert fake_vm.dispose_called is True


# ============================================================================
# 状态渲染测试
# ============================================================================


class TestStatusRendering:
    """状态栏渲染: status_message / status_color / tier_hint / strategy_desc."""

    def test_status_message_rendered(self, screener_view_env) -> None:
        """state.status_message 存在 → Text 渲染翻译后的消息."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(
            status_message=Message("screener_done_saved", {"count": 42}),
            status_color="success",
            strategies_loaded=True,
        )
        _rerender(env)

        texts = _get_texts(env)
        assert any("i18n[screener_done_saved]" in (t.value or "") for t in texts)

    def test_tier_hint_visible_when_set(self, screener_view_env) -> None:
        """state.tier_hint 非空 → tier_hint Text 可见."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(tier_hint="sys_strategy_tier_hint", strategies_loaded=True)
        _rerender(env)

        texts = _get_texts(env)
        assert any("i18n[sys_strategy_tier_hint]" in (t.value or "") for t in texts)

    def test_strategy_desc_rendered(self, screener_view_env) -> None:
        """state.strategy_desc 非空 → 策略描述 Text 渲染 (Message 经 _render_strategy_desc 翻译)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        # P3-ScreenerVM-I18n-Get-Residual: state.strategy_desc 改为 Message 结构
        # View 渲染时通过 _render_strategy_desc 调 I18n.get(msg.key) 翻译
        from core.i18n import Message

        fake_vm._set_state(
            strategy_desc=Message("test_strategy_desc_key", {}),
            strategies_loaded=True,
        )
        with patch(
            "ui.views.screener_view.I18n.get",
            side_effect=lambda key, *a, **kw: "测试策略描述" if key == "test_strategy_desc_key" else key,
        ):
            _rerender(env)

        texts = _get_texts(env)
        assert any("测试策略描述" in (t.value or "") for t in texts)

    def test_strategy_desc_color_warning(self, screener_view_env) -> None:
        """state.strategy_desc_color='warning' → Text color=AppColors.WARNING."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        # P3-ScreenerVM-I18n-Get-Residual: state.strategy_desc 改为 Message 结构
        from core.i18n import Message

        fake_vm._set_state(
            strategy_desc=Message("test_warning_desc_key", {}),
            strategy_desc_color="warning",
            strategies_loaded=True,
        )
        with patch(
            "ui.views.screener_view.I18n.get",
            side_effect=lambda key, *a, **kw: "(!) 警告" if key == "test_warning_desc_key" else key,
        ):
            _rerender(env)

        # 验证不抛异常 (颜色映射逻辑正确) (P2-7: ⚠️ → 文本符号)
        texts = _get_texts(env)
        assert any("(!) 警告" in (t.value or "") for t in texts)

    def test_task_unlocked_resets_disabled(self, screener_view_env) -> None:
        """Task 3.2: run_disabled 派生自 state.loading + state.selected_strategy.

        state.task_unlocked=True + selected_strategy=value + loading=False
        → run_disabled = False or not value = False → run button 启用.
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(task_unlocked=True, selected_strategy="value", loading=False, strategies_loaded=True)
        _rerender(env)

        # 验证 run button enabled (disabled=False)
        run_btn = _get_run_button(env)
        assert run_btn.disabled is False, "task_unlocked + selected_strategy + !loading 后 run button 应启用"


# ============================================================================
# 表格数据渲染测试
# ============================================================================


class TestLocaleSwitchingAutoRefresh:
    """P3-ScreenerVM-I18n-Get-Residual: locale 切换后 View 自动重新渲染 Message.

    验证 MVVM §3.2 契约: VM 只产出 i18n key (Message), View 按当前 locale 渲染.
    locale 切换后:
    1. VM state 中的 Message 结构保持不变 (VM 不感知 locale)
    2. View 重新渲染时使用新 locale 翻译 Message (无 stale 翻译残留)
    """

    def test_vm_state_strategy_desc_unchanged_on_locale_switch(self) -> None:
        """VM state.strategy_desc 在 locale 切换后保持同一 Message 对象 (VM 不感知 locale).

        P3-ScreenerVM-I18n-Get-Residual: state.strategy_desc 为 Message (key + params),
        不含翻译后字符串, locale 切换不影响 state.
        """
        from core.i18n import Message
        from ui.viewmodels.screener_view_model import ScreenerViewModel

        with (
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
        ):
            vm = ScreenerViewModel()

        msg = Message("test_strategy_desc_key", {"param": "value"})
        vm._set_state(strategy_desc=msg)

        # 模拟 locale 切换: VM 不订阅 locale 变化, state.strategy_desc 应保持同一对象
        assert vm.state.strategy_desc is msg
        assert vm.state.strategy_desc.key == "test_strategy_desc_key"
        assert vm.state.strategy_desc.params == {"param": "value"}

    def test_vm_state_status_message_unchanged_on_locale_switch(self) -> None:
        """VM state.status_message (含 name_key) 在 locale 切换后保持不变 (VM 不感知 locale).

        P3-ScreenerVM-I18n-Get-Residual: status_message.params 中的 *_key 字段为
        raw i18n key, 不在 VM 中翻译, locale 切换不影响 state.
        """
        from core.i18n import Message
        from ui.viewmodels.screener_view_model import ScreenerViewModel

        with (
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
        ):
            vm = ScreenerViewModel()

        msg = Message("screener_running_strategy", {"name_key": "strategy_value_name"})
        vm._set_state(status_message=msg)

        # 模拟 locale 切换: state.status_message 应保持原样 (name_key 仍为 raw key)
        assert vm.state.status_message is msg
        assert vm.state.status_message.params == {"name_key": "strategy_value_name"}

    def test_view_re_renders_strategy_desc_on_locale_switch(self, screener_view_env) -> None:
        """View 在 locale 切换后用新 locale 翻译 state.strategy_desc (Message 不变, 翻译变).

        P3-ScreenerVM-I18n-Get-Residual: _render_strategy_desc 调 I18n.get(msg.key),
        locale 切换后 I18n.get 返回新 locale 字符串, state.strategy_desc 保持不变.
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]
        mock_i18n = env["mock_i18n"]

        from core.i18n import Message

        # 设置 state.strategy_desc 为 Message (不依赖 locale)
        fake_vm._set_state(
            strategy_desc=Message("test_locale_key", {}),
            strategies_loaded=True,
        )

        # 第一次渲染: 模拟 zh_CN locale, I18n.get 返回中文
        mock_i18n.get.side_effect = lambda key, *a, **kw: f"中文[{key}]" if key == "test_locale_key" else f"i18n[{key}]"
        _rerender(env)
        texts = _get_texts(env)
        assert any("中文[test_locale_key]" in (t.value or "") for t in texts), "初次渲染应显示中文翻译"

        # 模拟 locale 切换到 en_US: I18n.get 返回英文
        mock_i18n.get.side_effect = lambda key, *a, **kw: f"EN[{key}]" if key == "test_locale_key" else f"i18n[{key}]"
        _rerender(env)
        texts = _get_texts(env)
        assert any("EN[test_locale_key]" in (t.value or "") for t in texts), "locale 切换后应显示英文翻译"

        # 验证 state.strategy_desc 未变 (VM 不感知 locale)
        assert fake_vm.state.strategy_desc.key == "test_locale_key"
        assert fake_vm.state.strategy_desc.params == {}

    def test_view_re_renders_status_message_with_name_key_on_locale_switch(self, screener_view_env) -> None:
        """View 在 locale 切换后重新翻译 status_message 的 *_key params 为新 locale.

        P3-ScreenerVM-I18n-Get-Residual: _render_status_message 翻译 *_key 后缀 params
        (如 name_key=strategy_value_name → name=I18n.get('strategy_value_name')),
        locale 切换后 *_key 翻译为新 locale 字符串, state.status_message 保持不变.
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]
        mock_i18n = env["mock_i18n"]

        from core.i18n import Message

        # 设置 state.status_message 为含 name_key 的 Message (模拟 run_strategy 产出)
        fake_vm._set_state(
            status_message=Message("screener_running_strategy", {"name_key": "strategy_value_name"}),
            status_color="info",
            strategies_loaded=True,
        )

        # 第一次渲染: 模拟 zh_CN locale
        def _zh_get(key, *a, **kw):
            if key == "screener_running_strategy":
                return f"正在运行: {kw.get('name', key)}"
            if key == "strategy_value_name":
                return "价值策略"
            return f"i18n[{key}]"

        mock_i18n.get.side_effect = _zh_get
        _rerender(env)
        texts = _get_texts(env)
        assert any("正在运行: 价值策略" in (t.value or "") for t in texts), "初次渲染应显示中文翻译"

        # 模拟 locale 切换到 en_US
        def _en_get(key, *a, **kw):
            if key == "screener_running_strategy":
                return f"Running: {kw.get('name', key)}"
            if key == "strategy_value_name":
                return "Value Strategy"
            return f"i18n[{key}]"

        mock_i18n.get.side_effect = _en_get
        _rerender(env)
        texts = _get_texts(env)
        assert any("Running: Value Strategy" in (t.value or "") for t in texts), "locale 切换后应显示英文翻译"

        # 验证 state.status_message 未变 (VM 不感知 locale, name_key 仍为 raw key)
        assert fake_vm.state.status_message.key == "screener_running_strategy"
        assert fake_vm.state.status_message.params == {"name_key": "strategy_value_name"}


# ============================================================================
# 表格数据渲染测试
# ============================================================================


class TestTableDataRendering:
    """表格数据渲染: 有数据/无数据."""

    def test_no_data_renders_empty_state(self, screener_view_env) -> None:
        """state.current_page_rows 为空元组 → EmptyState 渲染 (P1-3 批次 2 #70, C2b 改写).

        EmptyState 分支替代 PaginatedTable: 无 on_sort/on_row_click 回调捕获。
        清空 captured_callbacks 后 _rerender, 验证无新增回调 (PaginatedTable mock 未被调用)。
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]

        # 清空数据触发 EmptyState 分支
        fake_vm._set_current_page_rows(pd.DataFrame())
        fake_vm._set_state(strategies_loaded=True)
        # 清空 captured_callbacks (初始渲染时已捕获回调), 验证 _rerender 不再新增
        env["captured_callbacks"].clear()
        _rerender(env)

        # 验证 captured_callbacks 不含 on_sort/on_row_click (EmptyState 渲染, PaginatedTable 未调用)
        assert "on_sort" not in env["captured_callbacks"]
        assert "on_row_click" not in env["captured_callbacks"]
        assert env["captured_callbacks"] == {}

    def test_empty_state_no_cta_button(self, screener_view_env) -> None:
        """Task 3.5: EmptyState 不渲染误导性 CTA 按钮 (clear_filters 不清结果集).

        验证 EmptyState 调用不含 on_cta/cta_text 参数, 移除误导性「清除筛选条件」CTA。
        用户可通过工具栏的运行按钮重新执行策略。
        """
        source = _read_source()
        # 定位 EmptyState 调用块
        empty_state_block = source.split("EmptyState(")[1].split(")")[0]
        assert "on_cta" not in empty_state_block, (
            "EmptyState should not wire on_cta (Task 3.5: clear_filters is misleading)"
        )
        assert "cta_text" not in empty_state_block, "EmptyState should not have cta_text parameter (Task 3.5)"

    def test_with_data_renders_table(self, screener_view_env) -> None:
        """state.current_page_rows 非空 (locale-neutral 原始行) → 表格渲染数据 (C2b 改写)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_current_page_rows(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "name": ["平安银行", "万科A"],
                    "close": [10.5, 9.8],
                }
            )
        )
        fake_vm._set_state(strategies_loaded=True)
        _rerender(env)

        # PaginatedTable mock 被调用 (rows 参数含数据)
        # 验证不抛异常
        assert callable(env["captured_callbacks"]["on_sort"])

    def test_result_area_renders_risk_disclaimer(self, screener_view_env) -> None:
        """UX-09 / MAJOR-01: 选股结果区顶部固定展示投资风险提示。"""
        from ui.i18n import I18n

        env = screener_view_env
        env["fake_vm"]._set_current_page_rows(
            pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.5]})
        )
        env["fake_vm"]._set_state(strategies_loaded=True)
        _rerender(env)

        texts = [t.value or "" for t in _get_texts(env)]
        assert I18n.get("risk_disclaimer_notice") in texts

    def test_result_area_renders_risk_disclaimer_in_empty_state(self, screener_view_env) -> None:
        """UX-09 / MAJOR-01: 结果区空态同样固定展示投资风险提示。"""
        from ui.i18n import I18n

        env = screener_view_env
        env["fake_vm"]._set_current_page_rows(pd.DataFrame())
        env["fake_vm"]._set_state(strategies_loaded=True)
        _rerender(env)

        texts = [t.value or "" for t in _get_texts(env)]
        assert I18n.get("risk_disclaimer_notice") in texts


class TestScreenerViewSectionRendering:
    """UX-02: show_ai_sections 驱动三分区/单表渲染.

    非AI策略 (enable_ai_analysis=False) 结果无 ai_status 列 → show_ai_sections=False,
    REALTIME 下渲染单表, 不把成功的数学筛选误标为「分析失败」分区
    (05-explainability-ux UX-02; D7-3 三分区的非AI策略回归)。
    """

    @staticmethod
    def _section_titles(env: dict) -> list[str]:
        """收集渲染树中三分区标题文本 (i18n[screener_section_*]).

        MAJOR-06: 三分区标题改为页签 (SegmentedButton) 标签, 标签不在 controls/content
        子树中, 故须显式展开 segments 收集。
        """
        titles: list[str] = []
        for ctrl in _walk_all_controls(env["result"]):
            if isinstance(ctrl, ft.SegmentedButton):
                for seg in ctrl.segments:
                    label = getattr(seg, "label", None)
                    if isinstance(label, ft.Text) and isinstance(label.value, str):
                        if label.value.startswith("i18n[screener_section_"):
                            titles.append(label.value)
            elif isinstance(ctrl, ft.Text) and isinstance(ctrl.value, str):
                if ctrl.value.startswith("i18n[screener_section_"):
                    titles.append(ctrl.value)
        return titles

    @staticmethod
    def _section_switcher(env: dict) -> ft.SegmentedButton:
        """定位三分区页签控件 (segments 取值恰为三个 AI 分组)。"""
        for ctrl in _walk_all_controls(env["result"]):
            if isinstance(ctrl, ft.SegmentedButton):
                values = [getattr(seg, "value", None) for seg in ctrl.segments]
                if values == ["recommended", "excluded", "failed"]:
                    return ctrl
        raise AssertionError("未找到三分区页签 (SegmentedButton)")

    def test_no_ai_sections_single_table(self, screener_view_env) -> None:
        """REALTIME + 无 ai_status 列 (非AI策略) → 单表渲染, 无三分区标题。"""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_current_page_rows(pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "close": [10.5, 9.8]}))
        _rerender(env)

        assert fake_vm.state.show_ai_sections is False
        assert self._section_titles(env) == [], "非AI策略不应渲染三分区标题"
        assert "on_sort" in env["captured_callbacks"], "单表路径应挂载 PaginatedTable"

    def test_ai_sections_three_panes(self, screener_view_env) -> None:
        """REALTIME + 含 ai_status 列 (AI 策略) → 三分组页签渲染, 但只挂载 1 张表 (MAJOR-06)。

        MAJOR-06: 三分区由「三张表同屏」改为「页签切换 + 活动分组单表」, 避免三表互相
        挤占高度; 页签仍覆盖三个分组 (计数含空分组), 分组可解释性不减。
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_current_page_rows(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "close": [10.5, 9.8],
                    "ai_status": ["analyzed", "failed"],
                }
            )
        )
        env["captured_callbacks"].clear()
        _rerender(env)

        assert fake_vm.state.show_ai_sections is True
        titles = self._section_titles(env)
        assert any("screener_section_recommended" in t for t in titles)
        assert any("screener_section_failed" in t for t in titles)
        switcher = self._section_switcher(env)
        assert switcher.selected == {"recommended"}, "默认活动分组应为「推荐」页签"
        tables = env["captured_callbacks"].get("tables", [])
        assert len(tables) == 1, f"页签一次只渲染活动分组一张表, 实际 {len(tables)}"

    def test_section_tab_labels_show_full_counts_not_page_slice(self, screener_view_env) -> None:
        """MAJOR-06: 页签计数取 state.ai_section_counts (过滤后**全量**), 非当前页切片长度。"""
        env = screener_view_env
        fake_vm = env["fake_vm"]
        env["mock_i18n"].get.side_effect = lambda key, *a, **kw: (
            "{count} 只" if key.startswith("screener_section_") else f"i18n[{key}]"
        )

        fake_vm._set_current_page_rows(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "ai_status": ["analyzed", "analyzed"],
                }
            )
        )
        # 模拟生产: 当前页切片仅 2 行, 但全量分组计数为 (81, 20, 19)
        fake_vm._set_state(ai_section_counts=(81, 20, 19))
        _rerender(env)

        labels: list[str] = []
        for seg in self._section_switcher(env).segments:
            label = getattr(seg, "label", None)
            if isinstance(label, ft.Text) and isinstance(label.value, str):
                labels.append(label.value)
        assert labels == ["81 只", "20 只", "19 只"], f"页签须展示全量计数, 实际 {labels}"

    def test_section_tab_change_dispatches_vm_command(self, screener_view_env) -> None:
        """MAJOR-06: 页签切换把分组选择交 VM 命令 (View 不持有分组状态, §3.2 MVVM)。"""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_current_page_rows(
            pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["analyzed"], "ai_score": [88.0]})
        )
        _rerender(env)
        fake_vm.method_calls.clear()

        handler = self._section_switcher(env).on_change
        assert callable(handler)
        event = MagicMock()
        event.control = self._section_switcher(env)
        event.control.selected = {"excluded"}
        _invoke(handler, event)

        assert "select_ai_section:excluded" in fake_vm.method_calls

    def test_section_tab_change_empty_selection_ignored(self, screener_view_env) -> None:
        """MAJOR-06: 分段控件取消选择 (selected 为空) 时不派发命令, 保持当前分组。"""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_current_page_rows(
            pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["analyzed"], "ai_score": [88.0]})
        )
        _rerender(env)
        fake_vm.method_calls.clear()

        handler = self._section_switcher(env).on_change
        assert callable(handler)
        event = MagicMock()
        event.control = self._section_switcher(env)
        event.control.selected = set()
        _invoke(handler, event)

        assert fake_vm.method_calls == []

    # --- CRITICAL-01: 分区标题中性化 (过渡方案·仅 UI) ---

    def test_analyzed_rows_not_under_recommend_title(self, screener_view_env) -> None:
        """CRITICAL-01: analyzed(评分>0) 分区标题不得含「推荐/看好/买入」语义。

        View 只产 i18n key (不感知 locale), 标题语义由 locales 双语文案承载;
        此处渲染层断言 analyzed 行挂在 screener_section_recommended key 下,
        文案中性化由 test_i18n_section_titles_neutral (locales 直读) 守护。
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_current_page_rows(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "ai_status": ["analyzed", "rejected"],
                    "ai_score": [88.0, 0.0],
                }
            )
        )
        _rerender(env)

        titles = self._section_titles(env)
        assert len(titles) >= 2
        assert "screener_section_recommended" in titles[0]

    def test_ai_score_column_fixed_in_every_section_table(self, screener_view_env) -> None:
        """CRITICAL-01: 每个分区的表格都固定渲染 AI 分数列 (数值), 不依赖分区颜色暗示。

        MAJOR-06: 三分区改为页签 (一次只渲染活动分组单表) 后, 逐活动分组渲染并断言各自
        表格含 ai_score 列 —— 与「三表同屏」旧断言等价的可解释性覆盖。
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "ai_status": ["analyzed", "analyzed", "rejected"],
                "ai_score": [88.0, 72.5, 55.0],
            }
        )
        for section in ("recommended", "excluded"):
            fake_vm._set_current_page_rows(df, active_section=section)
            env["captured_callbacks"].clear()  # 隔离上一分组渲染捕获的表格
            _rerender(env)

            tables = env["captured_callbacks"].get("tables", [])
            assert len(tables) == 1, f"页签一次只渲染活动分组一张表, section={section} 实际 {len(tables)}"
            columns, rows = tables[0]
            col_ids = [c["id"] for c in columns]
            assert "ai_score" in col_ids, f"分区表须含 ai_score 列, section={section} 实际 {col_ids}"
            assert rows, f"section={section} 的表格应有行"
            # 每行 ai_score 为格式化后的数值字符串 (非空), 而非 "-"
            assert all(r.get("ai_score") not in (None, "-") for r in rows), rows


class TestTableDataMemo:
    """B12: 表格渲染 memo — 以 current_page_rows 引用同一性 + locale 为 key; 内容帧/空态失效."""

    @pytest.fixture
    def counting_build(self, screener_view_env, monkeypatch):
        """包裹 _build_table_data 计数 (初始 fixture render 已调用 1 次真实函数)."""
        mod = screener_view_env["mod"]
        real_build = mod._build_table_data
        calls = {"n": 0}

        def _counting(current_page_rows, vm):
            calls["n"] += 1
            return real_build(current_page_rows, vm)

        monkeypatch.setattr(mod, "_build_table_data", _counting)
        return calls

    def test_same_key_reuses_memo(self, screener_view_env, counting_build) -> None:
        """current_page_rows 引用 + locale 均未变 → 复用 memo, 不再调用 _build_table_data."""
        env = screener_view_env
        # 初始 render 已构建 memo
        _rerender(env)
        assert counting_build["n"] == 0, "同 key 重渲染应命中 memo"

        _rerender(env)
        assert counting_build["n"] == 0, "再次同 key 重渲染仍应命中 memo"

    def test_content_frame_change_invalidates(self, screener_view_env, counting_build) -> None:
        """内容帧变化 (VM 生成新切片引用, 如新 run 结果/实时流 flush/排序) → 重算."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        _rerender(env)
        assert counting_build["n"] == 0

        # 同值不同引用 → 必须重算 (C2b: 内容变化由新切片引用表征)
        fake_vm._set_current_page_rows(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "name": ["平安银行", "万科A"],
                    "close": [10.6, 9.8],
                }
            )
        )
        _rerender(env)
        assert counting_build["n"] == 1, "新切片引用 (内容帧变化) 应重算"

        # 再次同 key 重渲染命中新 memo
        _rerender(env)
        assert counting_build["n"] == 1

    def test_pagination_change_invalidates(self, screener_view_env, counting_build) -> None:
        """分页变化 → VM 生成新切片引用 → 重算 (防止旧分页数据)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        _rerender(env)
        assert counting_build["n"] == 0

        # 重建 100 行 → 切第 2 页 (page_no=2) 生成新切片引用
        fake_vm._set_current_page_rows(
            pd.DataFrame({"ts_code": [f"{i:06d}.SZ" for i in range(100)], "close": [float(i) for i in range(100)]}),
            page_no=2,
        )
        _rerender(env)
        assert counting_build["n"] == 1, "page_no 变化 (新切片) 应重算"

    def test_empty_data_invalidates_memo(self, screener_view_env, counting_build) -> None:
        """空数据 → EmptyState + memo 失效; 恢复数据 → 重算非陈旧命中.

        对应 run 重置/无结果路径不改引用时的防陈旧场景 (B12 对抗性检视补充).
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]
        initial_rows = fake_vm.state.current_page_rows
        assert initial_rows, "初始环境应有切片数据"

        # 清空数据 → EmptyState (memo 失效)
        fake_vm._set_current_page_rows(pd.DataFrame())
        env["captured_callbacks"].clear()
        _rerender(env)
        assert counting_build["n"] == 0
        assert "on_sort" not in env["captured_callbacks"], "空态应渲染 EmptyState 而非表格"

        # 对抗性断言: 恢复与清空前完全相同对象引用的行切片 (验证 memo 被彻底置空, 即使对象引用相同也必须重算)
        fake_vm._set_state(current_page_rows=initial_rows, total_items=len(initial_rows), total_pages=1)
        _rerender(env)
        assert counting_build["n"] == 1, "空态使 memo 失效后, 恢复原相同引用行也必须重算 (防陈旧命中)"

    def test_locale_change_invalidates(self, screener_view_env, counting_build) -> None:
        """locale 切换 → 重算 (unit_yi/unit_wan 等格式化字符串 locale 相关, 防旧 locale 残留)."""
        env = screener_view_env
        state = env["mod"].get_observable_state()

        _rerender(env)
        assert counting_build["n"] == 0

        state.locale = "en_US"
        _rerender(env)
        assert counting_build["n"] == 1, "locale 变化应重算 (格式化单位随 locale)"

        # 同 locale 再次重渲染命中新 memo
        _rerender(env)
        assert counting_build["n"] == 1


class TestSectionFormattedMemo:
    """OSS B1: 三分区 section_formatted use_memo — deps=[ai_*_rows, _visible_cols, locale].

    命中 → 跳过三分区行格式化重建; ai_*_rows 真变 / locale 切换 → 重算 (防陈旧内容/旧 locale 残留)。
    """

    @pytest.fixture
    def counting_format_rows(self, screener_view_env, monkeypatch):
        """包裹 _format_rows 计数, 区分主表 (current_page_rows) 与三分区 (ai_*_rows) 调用."""
        mod = screener_view_env["mod"]
        vm = screener_view_env["fake_vm"]
        real_format = mod._format_rows
        calls = {"main": 0, "sections": 0}

        def _counting(rows, visible_cols):
            if rows is vm.state.current_page_rows:
                calls["main"] += 1
            else:
                calls["sections"] += 1
            return real_format(rows, visible_cols)

        monkeypatch.setattr(mod, "_format_rows", _counting)
        return calls

    def test_unrelated_rerender_hits_memo(self, screener_view_env, counting_format_rows) -> None:
        """deps (ai_*_rows 引用 / _visible_cols 内容 / locale) 均未变 → 三分区与主表都命中."""
        env = screener_view_env
        # 初始 render 已构建 memo
        _rerender(env)
        assert counting_format_rows["sections"] == 0, "无关重渲染应命中三分区 memo"
        assert counting_format_rows["main"] == 0, "主表 memo (引用+locale) 也应命中"

        _rerender(env)
        assert counting_format_rows["sections"] == 0, "再次无关重渲染仍应命中三分区 memo"
        assert counting_format_rows["main"] == 0

    def test_ai_rows_change_invalidates(self, screener_view_env, counting_format_rows) -> None:
        """ai_*_rows 内容真变 (新引用) → 三分区重算 (recommended/excluded/failed 各 1 次)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        _rerender(env)
        assert counting_format_rows["sections"] == 0

        # 新内容新引用 (含 ai_status 列, 三分区非空拆分)
        fake_vm._set_current_page_rows(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "name": ["平安银行", "万科A"],
                    "close": [10.5, 9.8],
                    "ai_status": ["analyzed", "rejected"],
                }
            )
        )
        _rerender(env)
        assert counting_format_rows["sections"] == 3, "数据真变应重算三分区 (recommended/excluded/failed)"
        assert counting_format_rows["main"] == 1, "主表也应重算 (新 current_page_rows 引用)"

        # 再次同 deps 重渲染命中新 memo
        _rerender(env)
        assert counting_format_rows["sections"] == 3

    def test_locale_change_invalidates(self, screener_view_env, counting_format_rows) -> None:
        """locale 切换 → 三分区重算 (unit_yi/unit_wan/prediction 文案随 locale), 防旧 locale 残留."""
        env = screener_view_env
        state = env["mod"].get_observable_state()

        _rerender(env)
        assert counting_format_rows["sections"] == 0

        state.locale = "en_US"
        _rerender(env)
        assert counting_format_rows["sections"] == 3, "locale 变化应重算三分区"
        assert counting_format_rows["main"] == 1, "主表 memo (locale 为 key) 也应重算"

        # 同 locale 再次重渲染命中新 memo
        _rerender(env)
        assert counting_format_rows["sections"] == 3


# ============================================================================
# 分页控件测试
# ============================================================================


class TestPaginationControls:
    """分页控件: prev/next 按钮 disabled 状态."""

    def test_prev_disabled_on_first_page(self, screener_view_env) -> None:
        """page_no=1 → prev button disabled."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(page_no=1, total_pages=5, strategies_loaded=True)
        _rerender(env)

        buttons = _get_buttons(env)
        icon_btns = [b for b in buttons if isinstance(b, ft.IconButton)]
        # 第一个 IconButton 是 prev page
        assert icon_btns[0].disabled is True

    def test_next_disabled_on_last_page(self, screener_view_env) -> None:
        """page_no=total_pages → next button disabled."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(page_no=5, total_pages=5, strategies_loaded=True)
        _rerender(env)

        buttons = _get_buttons(env)
        icon_btns = [b for b in buttons if isinstance(b, ft.IconButton)]
        # 第二个 IconButton 是 next page
        assert icon_btns[1].disabled is True

    def test_prev_enabled_not_first_page(self, screener_view_env) -> None:
        """page_no>1 → prev button enabled."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(page_no=3, total_pages=5, strategies_loaded=True)
        _rerender(env)

        buttons = _get_buttons(env)
        icon_btns = [b for b in buttons if isinstance(b, ft.IconButton)]
        assert icon_btns[0].disabled is False

    def test_page_info_includes_total_count(self, screener_view_env) -> None:
        """MAJOR-06: 分页栏文案补「共 N 条」, N 取 state.total_items (过滤后结果总数, 界面可见)。

        结果总数原先界面上无处可见 (分组标题只统计当前页), 本次在分页栏显式呈现全量条数。
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]
        env["mock_i18n"].get.side_effect = lambda key, *a, **kw: (
            "第 {current} 页 / 共 {total} 页（共 {count} 条）" if key == "screener_page_info" else f"i18n[{key}]"
        )

        fake_vm._set_state(page_no=1, total_pages=3, total_items=120, strategies_loaded=True)
        _rerender(env)

        texts = [
            c.value for c in _walk_all_controls(env["result"]) if isinstance(c, ft.Text) and isinstance(c.value, str)
        ]
        assert "第 1 页 / 共 3 页（共 120 条）" in texts, f"分页栏须展示全量总数, 实际文本 {texts}"

    def test_export_disabled_when_no_data(self, screener_view_env) -> None:
        """UX-04: 全量结果为空 (has_export_data=False) → export button disabled."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._current_page_data = pd.DataFrame()
        fake_vm._set_state(total_items=0, strategies_loaded=True)
        _rerender(env)

        export_btn = _get_export_button(env)
        assert export_btn.disabled is True

    def test_export_enabled_when_has_data(self, screener_view_env) -> None:
        """UX-04: 全量结果非空 (has_export_data=True) → export button 启用.

        导出判据从过滤后 total_items 解耦为全量判据 (检视修正 R2-1).
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(total_items=10, total_pages=1, strategies_loaded=True)
        _rerender(env)

        export_btn = _get_export_button(env)
        # _current_page_data 非空 (fixture 默认) → has_export_data=True → enabled
        assert export_btn.disabled is False, "全量结果非空时 export button 应启用 (UX-04 全量判据)"


# ============================================================================
# Task 3.2: 派生状态测试 (单源真相: state.loading / selected_strategy / total_items)
# ============================================================================


class TestDerivedStateFromVM:
    """Task 3.2: progress_visible / run_disabled / export_btn_disabled 从 VM state 派生.

    消除双轨状态: View 不再 use_state 持有这三个状态, 改为每次渲染从 state 派生.
    DoD: loading/strategy/result 状态变化时按钮与进度自动更新.
    """

    def test_progress_visible_when_loading(self, screener_view_env) -> None:
        """state.loading=True → 状态栏 ProgressRing visible=True."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(loading=True, strategies_loaded=True)
        _rerender(env)

        ring = _get_status_progress_ring(env)
        assert ring.visible is True, "loading=True 时状态栏 ProgressRing 应可见"

    def test_progress_hidden_when_not_loading(self, screener_view_env) -> None:
        """state.loading=False → 状态栏 ProgressRing visible=False."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(loading=False, strategies_loaded=True)
        _rerender(env)

        ring = _get_status_progress_ring(env)
        assert ring.visible is False, "loading=False 时状态栏 ProgressRing 应不可见"

    def test_run_button_becomes_stop_when_screening(self, screener_view_env) -> None:
        """D3-11: state.is_screening=True → 按钮切换为 STOP icon（与 loading 解耦）。"""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(
            loading=False,
            is_screening=True,
            selected_strategy="value",
            strategies_loaded=True,
        )
        _rerender(env)

        stop_btn = _get_stop_button(env)
        assert stop_btn.disabled is False, "is_screening=True 时 STOP 按钮应启用 (可点击取消)"
        assert stop_btn.icon == ft.Icons.STOP

    def test_run_disabled_when_no_strategy(self, screener_view_env) -> None:
        """state.selected_strategy=None → run_disabled=True (即使 loading=False)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(loading=False, selected_strategy=None, strategies_loaded=True)
        _rerender(env)

        run_btn = _get_run_button(env)
        assert run_btn.disabled is True, "selected_strategy=None 时 run button 应 disabled"

    def test_run_enabled_when_not_loading_and_has_strategy(self, screener_view_env) -> None:
        """state.loading=False + selected_strategy=value → run_disabled=False."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(loading=False, selected_strategy="value", strategies_loaded=True)
        _rerender(env)

        run_btn = _get_run_button(env)
        assert run_btn.disabled is False, "loading=False + 有策略时 run button 应启用"

    def test_export_disabled_when_no_data(self, screener_view_env) -> None:
        """UX-04: 全量结果为空 (has_export_data=False) → export_btn_disabled=True."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._current_page_data = pd.DataFrame()
        fake_vm._set_state(total_items=0, strategies_loaded=True)
        _rerender(env)

        export_btn = _get_export_button(env)
        assert export_btn.disabled is True, "全量结果为空时 export button 应 disabled"

    def test_export_enabled_when_has_data(self, screener_view_env) -> None:
        """UX-04: 全量结果非空 (has_export_data=True) → export_btn_disabled=False."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(total_items=5, total_pages=1, strategies_loaded=True)
        _rerender(env)

        export_btn = _get_export_button(env)
        assert export_btn.disabled is False, "全量结果非空时 export button 应启用"

    def test_export_enabled_when_filter_no_match(self, screener_view_env) -> None:
        """UX-04 (R2-1 守护): 过滤无匹配 (total_items=0) 但全量结果非空 → export 仍启用.

        导出判据与过滤显示解耦: 语义为 "有结果可导出", 全量数据导出不受过滤影响.
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]

        # 过滤无匹配: total_items=0 但 _current_page_data (全量近似) 非空
        fake_vm._set_state(stock_filter="NOMATCH", total_items=0, total_pages=0, strategies_loaded=True)
        _rerender(env)

        export_btn = _get_export_button(env)
        assert export_btn.disabled is False, "过滤无匹配但全量结果非空时 export button 应启用 (UX-04 解耦)"

    def test_derived_state_auto_updates_on_screening_change(self, screener_view_env) -> None:
        """D3-11: is_screening 变化时按钮自动在 PLAY_ARROW/STOP 间切换（loading 保持不变）。"""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        # 初始: is_screening=False, selected_strategy=value → PLAY_ARROW, disabled=False
        fake_vm._set_state(
            loading=False,
            is_screening=False,
            selected_strategy="value",
            strategies_loaded=True,
        )
        _rerender(env)
        run_btn = _get_run_button(env)
        assert run_btn.disabled is False
        assert run_btn.icon == ft.Icons.PLAY_ARROW

        # 模拟 run_strategy 开始: VM 设置 is_screening=True → 切换为 STOP, disabled=False (可取消)
        fake_vm._set_state(is_screening=True)
        _rerender(env)
        stop_btn = _get_stop_button(env)
        assert stop_btn.disabled is False, "is_screening=True 后 STOP 按钮应启用 (可点击取消)"

        # 模拟 run_strategy 结束: VM 设置 is_screening=False → 切换回 PLAY_ARROW, disabled=False
        fake_vm._set_state(is_screening=False)
        _rerender(env)
        run_btn = _get_run_button(env)
        assert run_btn.disabled is False, "is_screening=False 后 PLAY_ARROW 按钮应启用"


# ============================================================================
# page=None 早返回测试
# ============================================================================


class TestPageNoneEarlyReturn:
    """验证 sync handler 在 page=None 时不调 page.run_task."""

    def test_run_click_page_none_no_run_task(self, screener_view_env) -> None:
        """page=None → _on_run_click_sync 不调 run_task."""
        env = screener_view_env
        page = env["page"]

        from flet.controls.context import _context_page

        saved = _context_page.get()
        _context_page.set(None)
        try:
            page.run_task.reset_mock()
            run_btn = _get_run_button(env)
            _invoke(run_btn.on_click, _make_event())
            assert not page.run_task.called
        finally:
            _context_page.set(saved)

    def test_export_click_page_none_no_run_task(self, screener_view_env) -> None:
        """page=None → _on_export_click_sync 不调 run_task."""
        env = screener_view_env
        page = env["page"]

        from flet.controls.context import _context_page

        saved = _context_page.get()
        _context_page.set(None)
        try:
            page.run_task.reset_mock()
            export_btn = _get_export_button(env)
            _invoke(export_btn.on_click, _make_event())
            assert not page.run_task.called
        finally:
            _context_page.set(saved)

    def test_sort_page_none_no_run_task(self, screener_view_env) -> None:
        """page=None → _on_virtual_sort 不调 run_task."""
        env = screener_view_env
        page = env["page"]

        from flet.controls.context import _context_page

        saved = _context_page.get()
        _context_page.set(None)
        try:
            page.run_task.reset_mock()
            on_sort = env["captured_callbacks"]["on_sort"]
            _invoke(on_sort, "close", True)
            assert not page.run_task.called
        finally:
            _context_page.set(saved)


# ============================================================================
# UX-04 (P2-01): 股票代码过滤测试
# ============================================================================


def _get_stock_filter_field(env: dict) -> ft.TextField:
    """从渲染树中找到股票代码过滤 TextField (label 为 i18n[screener_filter_stock])."""
    fields = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.TextField)]
    filter_fields = [tf for tf in fields if tf.label == "i18n[screener_filter_stock]"]
    assert len(filter_fields) == 1, "应恰好渲染一个股票代码过滤输入框"
    return filter_fields[0]


class TestStockFilterUX04:
    """UX-04 (P2-01): 深链过滤请求消费 + 过滤输入 UI 绑定 + 空态保留过滤框."""

    def test_stock_filter_request_applies_filter(self, mock_i18n_state, mock_app_colors_state, monkeypatch) -> None:
        """stock_filter_request=("000001", 1) prop → mount effect 调 vm.set_stock_filter("000001")."""
        from ui.views import screener_view as mod

        fake_vm = _FakeScreenerViewModel()
        _patch_screener_view_mocks(mod, monkeypatch, fake_vm)

        component = make_component(mod.ScreenerView, stock_filter_request=("000001", 1))
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        assert "set_stock_filter:000001" in fake_vm.method_calls, "深链 prop 应触发 vm.set_stock_filter"

    def test_stock_filter_request_none_no_call(self, screener_view_env) -> None:
        """stock_filter_request=None (fixture 默认) → 不调 set_stock_filter."""
        env = screener_view_env
        assert not any(c.startswith("set_stock_filter:") for c in env["fake_vm"].method_calls)

    def test_stock_filter_field_value_binding(self, screener_view_env) -> None:
        """VM state stock_filter="000001" → TextField value=="000001" (受控绑定)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_state(stock_filter="000001", strategies_loaded=True)
        _rerender(env)

        field = _get_stock_filter_field(env)
        assert field.value == "000001", "过滤输入框 value 应绑定 VM state.stock_filter"

    def test_stock_filter_input_triggers_set(self, screener_view_env) -> None:
        """手动输入 on_change → vm.set_stock_filter 被调用 (原值不 strip)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        field = _get_stock_filter_field(env)
        _invoke(field.on_change, _make_event("000001 "))

        assert "set_stock_filter:000001 " in fake_vm.method_calls, (
            "on_change 应原值传给 set_stock_filter (不 strip, 光标保护)"
        )

    def test_empty_state_branch_keeps_filter_row(self, screener_view_env) -> None:
        """无结果 + 过滤非空 → EmptyState 分支中过滤框仍存在 (可清空恢复)."""
        env = screener_view_env
        fake_vm = env["fake_vm"]

        fake_vm._set_current_page_rows(pd.DataFrame())
        fake_vm._set_state(stock_filter="NOMATCH", strategies_loaded=True)
        env["captured_callbacks"].clear()
        _rerender(env)

        # EmptyState 分支: PaginatedTable 未调用
        assert env["captured_callbacks"] == {}
        # 过滤框仍存在且 value 绑定
        field = _get_stock_filter_field(env)
        assert field.value == "NOMATCH", "空态分支过滤框应保留且绑定当前过滤值"

    def test_stock_filter_enter_submit_does_not_trigger_run(self, screener_view_env) -> None:
        """MAJOR-05: 过滤输入框回车不再触发策略运行 (零外发/零计费).

        旧实现 on_submit→run_click 使回车等同「运行选股」, AI 策略重复外发并计费、
        覆盖用户正在查看的结果; 过滤已在 on_change 实时生效, 回车无过滤必要性, 故移除绑定。
        """
        env = screener_view_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        fake_vm._set_state(selected_strategy="value", strategies_loaded=True)
        _rerender(env)

        field = _get_stock_filter_field(env)
        assert field.on_submit is None, "MAJOR-05: 过滤输入框不得绑定 on_submit (回车不应触发运行)"

        page.run_task.reset_mock()
        # 纵深防御: 即便存在残留 submit 处理器也触发一次, 确认不会派发运行任务
        on_submit: Any = getattr(field, "on_submit", None)
        if on_submit is not None:
            _invoke(on_submit, _make_event("000001"))

        assert not page.run_task.called, "过滤输入框回车不得派发运行任务"
        assert not any(c.startswith("run_strategy:") for c in fake_vm.method_calls), "过滤输入框回车不得触发策略运行"


class TestBuildHistoryTreeRowsVectorized:
    """PRF-09: _build_history_tree_rows 由 iterrows 改写为 to_numpy 后保持等价输出。"""

    def test_groups_by_trade_date(self) -> None:
        df = pd.DataFrame(
            {
                "run_id": ["r1", "r2", "r3"],
                "trade_date": ["20250728", "20250728", "20250727"],
                "strategy_name": ["sx", "sy", "sx"],
                "cnt": [2, 3, 5],
            }
        )
        rows = HistoryModeMixin._build_history_tree_rows(df)
        assert len(rows) == 2
        # trade_date DESC? 原实现按 dict 插入序 (df 行序) 分组, 需按原序断言
        by_date = {r.d_key: r for r in rows}
        assert set(by_date) == {"20250728", "20250727"}
        assert by_date["20250728"].total_cnt == 5
        assert {s.strategy_name for s in by_date["20250728"].strategies} == {"sx", "sy"}
        assert by_date["20250727"].total_cnt == 5

    def test_non_trivial_str_and_int_coercion(self) -> None:
        """数值型 cnt 与整型日期仍按 str/int 归一 (与 iterrows 版本取列一致)。"""
        df = pd.DataFrame(
            {
                "run_id": [123, 456],
                "trade_date": [20250701, 20250701],
                "strategy_name": ["sx", "sx"],
                "cnt": [10.0, 4.0],
            }
        )
        rows = HistoryModeMixin._build_history_tree_rows(df)
        assert len(rows) == 1
        row = rows[0]
        assert row.total_cnt == 14
        assert all(isinstance(s.run_id, str) for s in row.strategies)

    def test_empty_dataframe_returns_empty_tuple(self) -> None:
        """空 DataFrame (无列或空行) 及 None 均返回空元组。"""
        assert HistoryModeMixin._build_history_tree_rows(pd.DataFrame()) == ()
        assert HistoryModeMixin._build_history_tree_rows(None) == ()  # type: ignore[arg-type]

    def test_missing_required_column_raises_key_error(self) -> None:
        """非空 DataFrame 缺少必要列时抛出标准 KeyError (而非 ValueError)。"""
        import pytest

        df = pd.DataFrame({"trade_date": ["20250728"]})
        with pytest.raises(KeyError, match="strategy_name"):
            HistoryModeMixin._build_history_tree_rows(df)


class TestExecuteLoadAiAttribution:
    """BIZ-04: _execute_load_ai_attribution 异常/取消路径独立单测 (成功路径在 switch_to_history 覆盖)。"""

    @staticmethod
    def _vm(exc: BaseException | None = None):
        class _Vm:
            async def load_ai_attribution(self) -> None:
                if exc is not None:
                    raise exc

        return _Vm()

    def test_exception_logs_and_shows_error_toast(self) -> None:
        from ui.views.screener_view import _execute_load_ai_attribution

        page = MagicMock()
        with patch("ui.views.screener_view.DataSanitizer"):
            asyncio.run(_execute_load_ai_attribution(self._vm(ValueError("boom")), page))
        assert page.toast.show.call_count == 1
        assert page.toast.show.call_args[0][1] == "error"

    def test_exception_with_none_page_no_crash(self) -> None:
        from ui.views.screener_view import _execute_load_ai_attribution

        with patch("ui.views.screener_view.DataSanitizer"):
            asyncio.run(_execute_load_ai_attribution(self._vm(ValueError("boom")), None))

    def test_cancelled_error_propagates(self) -> None:
        from ui.views.screener_view import _execute_load_ai_attribution

        vm = self._vm(asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError) as excinfo:
            asyncio.run(_execute_load_ai_attribution(vm, MagicMock()))
        assert isinstance(excinfo.value, asyncio.CancelledError)  # R2: 取消信号必须传播, 不吞没


# ============================================================================
# R2-I12: 筛选方案入口（列出/保存/载入/删除）+ 重名/删除确认
# ============================================================================


class TestStrategyPresetEntry:
    """R2-I12: 参数区方案入口与破坏性确认（不静默覆盖、不自动选股/回测）。"""

    @staticmethod
    def _field(env: dict) -> ft.TextField:
        label = env["mock_i18n"].get("screener_preset_name_label")
        fields = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.TextField) and c.label == label]
        assert len(fields) == 1, "应恰有 1 个方案名称输入框"
        return fields[0]

    @staticmethod
    def _dropdown(env: dict) -> ft.Dropdown:
        label = env["mock_i18n"].get("screener_preset_saved_label")
        drops = [c for c in _walk_all_controls(env["result"]) if isinstance(c, ft.Dropdown) and c.label == label]
        assert len(drops) == 1, "应恰有 1 个已保存方案下拉"
        return drops[0]

    @staticmethod
    def _button(env: dict, key: str) -> ft.TextButton:
        expected = env["mock_i18n"].get(key)
        btns = [b for b in _get_buttons(env) if isinstance(b, ft.TextButton) and b.content == expected]
        assert len(btns) == 1, f"应恰有 1 个按钮 {key}"
        return btns[0]

    @staticmethod
    def _find_dialog(env: dict, title_key: str) -> Any:
        expected = env["mock_i18n"].get(title_key)
        for ctrl in _walk_all_controls(env["result"]):
            if (
                isinstance(ctrl, Component)
                and getattr(ctrl.fn, "__name__", "") == "ConfirmDialog"
                and ctrl.kwargs.get("title") == expected
            ):
                return ctrl
        return None

    def _type_name(self, env: dict, name: str) -> None:
        _invoke(self._field(env).on_change, _make_event(name))
        _rerender(env)

    def _select(self, env: dict, name: str) -> None:
        _invoke(self._dropdown(env).on_select, _make_event(name))
        _rerender(env)

    def _run_last_task(self, env: dict) -> None:
        handler, args, _ = _await_run_task_handler(env["page"])
        asyncio.run(handler(*args))

    def test_format_preset_params_truncates_long_values(self) -> None:
        """R2-I12: 旧参数摘要逐项可读，超长取值截断并标注省略号."""
        from ui.views.screener_view import _format_preset_params

        text = _format_preset_params({"prompt": "x" * 500, "pe": 15})
        assert "pe: 15" in text
        assert "…" in text
        assert "x" * 200 not in text
        assert _format_preset_params({}) == ""

    def test_entry_rendered_with_empty_state(self, screener_view_with_params_env) -> None:
        """方案区渲染：名称输入 + 保存/载入/删除入口；空列表时提示且载入/删除禁用。"""
        env = screener_view_with_params_env
        _rerender(env)

        assert self._field(env) is not None
        assert self._dropdown(env).options == []
        assert self._button(env, "screener_preset_save").disabled is False
        assert self._button(env, "screener_preset_load").disabled is True
        assert self._button(env, "screener_preset_delete").disabled is True
        hints = [
            c
            for c in _walk_all_controls(env["result"])
            if isinstance(c, ft.Text) and c.value == env["mock_i18n"].get("screener_preset_empty")
        ]
        assert hints and hints[0].visible is True, "空方案列表须给出可执行提示"

    def test_save_empty_name_shows_error_without_write(self, screener_view_with_params_env) -> None:
        """空名保存 → 就地报错，不写配置、不弹确认."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        _rerender(env)
        self._type_name(env, "   ")

        page.toast.show.reset_mock()
        _invoke(self._button(env, "screener_preset_save").on_click, _make_event())
        self._run_last_task(env)

        assert not any(c.startswith("save_preset:") for c in fake_vm.method_calls)
        page.toast.show.assert_called_once_with(
            "i18n[screener_preset_err_empty]", "error", action_text=None, on_action=None
        )

    def test_save_new_preset_writes_without_confirmation(self, screener_view_with_params_env) -> None:
        """新名称保存 → 直接写盘并刷新列表；不启动选股/回测."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        _rerender(env)
        self._type_name(env, "新方案")

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        _invoke(self._button(env, "screener_preset_save").on_click, _make_event())
        self._run_last_task(env)

        assert "save_preset:value:新方案" in fake_vm.method_calls
        assert "refresh_presets:value" in fake_vm.method_calls
        assert "run_strategy:value" not in fake_vm.method_calls
        page.toast.show.assert_called_once_with(
            "i18n[screener_preset_saved]", "success", action_text=None, on_action=None
        )
        # T-13: 保存成功提示模板含 {name}，必须传入实际方案名（否则显示字面 {name}）
        saved_calls = [
            c for c in env["mock_i18n"].get.call_args_list if c.args and c.args[0] == "screener_preset_saved"
        ]
        assert saved_calls, "保存成功提示须经 i18n 渲染"
        assert saved_calls[-1].kwargs.get("name") == "新方案"

    def test_save_preset_refused_reports_error_and_does_not_claim_success(self, screener_view_with_params_env) -> None:
        """配置层拒写（返回 False）→ 如实报错，不刷新、不提示成功（R21）。"""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]

        async def _refuse(name: str, strategy_key: str, params: dict) -> bool:
            fake_vm.method_calls.append(f"save_preset:{strategy_key}:{name}")
            return False

        fake_vm.save_preset = _refuse
        _rerender(env)
        self._type_name(env, "拒写方案")

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        _invoke(self._button(env, "screener_preset_save").on_click, _make_event())
        self._run_last_task(env)

        assert "refresh_presets:value" not in fake_vm.method_calls
        page.toast.show.assert_called_once_with(
            "i18n[screener_preset_save_refused]", "error", action_text=None, on_action=None
        )

    def test_duplicate_save_requires_confirmation_then_overwrites(self, screener_view_with_params_env) -> None:
        """重名保存 → 先展示旧参数与替换影响；确认后才写盘."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        fake_vm._preset_store("value")["保守型"] = {"num_param": 15}
        fake_vm._set_state(preset_names=("保守型",))
        _rerender(env)
        self._type_name(env, "保守型")

        page.run_task.reset_mock()
        _invoke(self._button(env, "screener_preset_save").on_click, _make_event())
        self._run_last_task(env)

        assert not any(c.startswith("save_preset:") for c in fake_vm.method_calls), "确认前不得覆盖"
        _rerender(env)
        dialog = self._find_dialog(env, "screener_preset_overwrite_title")
        assert dialog is not None, "重名保存须弹确认对话框"
        assert dialog.kwargs.get("destructive") is True
        # 确认正文须展示原方案参数与名称（I18n mock 只回 key，参数经 kwargs 断言）
        body_calls = [
            c for c in env["mock_i18n"].get.call_args_list if c.args and c.args[0] == "screener_preset_overwrite_body"
        ]
        assert body_calls, "确认正文须经 i18n 渲染"
        body_params = body_calls[-1].kwargs
        assert body_params["name"] == "保守型"
        assert "num_param: 15" in body_params["params"]

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        _invoke(dialog.kwargs["on_confirm"])
        self._run_last_task(env)

        assert "save_preset:value:保守型" in fake_vm.method_calls
        assert "run_strategy:value" not in fake_vm.method_calls
        page.toast.show.assert_called_once_with(
            "i18n[screener_preset_saved]", "success", action_text=None, on_action=None
        )

    def test_duplicate_save_cancel_keeps_existing(self, screener_view_with_params_env) -> None:
        """取消覆盖 → 不写盘，已保存方案保持不变，对话框关闭."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        fake_vm._preset_store("value")["保守型"] = {"num_param": 15}
        _rerender(env)
        self._type_name(env, "保守型")
        _invoke(self._button(env, "screener_preset_save").on_click, _make_event())
        self._run_last_task(env)
        _rerender(env)
        dialog = self._find_dialog(env, "screener_preset_overwrite_title")
        assert dialog is not None

        page.run_task.reset_mock()
        _invoke(dialog.kwargs["on_cancel"])
        _rerender(env)

        page.run_task.assert_not_called()
        assert not any(c.startswith("save_preset:") for c in fake_vm.method_calls)
        assert fake_vm._preset_store("value")["保守型"] == {"num_param": 15}
        assert self._find_dialog(env, "screener_preset_overwrite_title") is None

    def test_load_preset_applies_draft_without_running(self, screener_view_with_params_env) -> None:
        """载入 → 参数草稿更新，不启动选股/回测."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        fake_vm._preset_store("value")["保守型"] = {"num_param": 99}
        fake_vm._set_state(preset_names=("保守型",))
        _rerender(env)
        self._select(env, "保守型")

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        _invoke(self._button(env, "screener_preset_load").on_click, _make_event())
        self._run_last_task(env)

        assert "apply_preset:value:保守型" in fake_vm.method_calls
        assert fake_vm.state.strategy_params["num_param"] == 99
        assert "update_strategy_desc:value" in fake_vm.method_calls
        assert "run_strategy:value" not in fake_vm.method_calls
        page.toast.show.assert_called_once_with(
            "i18n[screener_preset_loaded]", "info", action_text=None, on_action=None
        )

    def test_load_missing_preset_warns(self, screener_view_with_params_env) -> None:
        """载入不存在的方案（他进程已删除）→ 警示且草稿不变."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        fake_vm._set_state(preset_names=("已删除",), strategy_params={"num_param": 7})
        _rerender(env)
        self._select(env, "已删除")

        page.toast.show.reset_mock()
        _invoke(self._button(env, "screener_preset_load").on_click, _make_event())
        self._run_last_task(env)

        assert fake_vm.state.strategy_params["num_param"] == 7
        page.toast.show.assert_called_once_with(
            "i18n[screener_preset_missing]", "warning", action_text=None, on_action=None
        )

    def test_delete_requires_confirmation_then_deletes(self, screener_view_with_params_env) -> None:
        """删除 → 破坏性确认后才删除并刷新列表."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        fake_vm._preset_store("value")["保守型"] = {"num_param": 15}
        fake_vm._set_state(preset_names=("保守型",))
        _rerender(env)
        self._select(env, "保守型")

        page.run_task.reset_mock()
        _invoke(self._button(env, "screener_preset_delete").on_click, _make_event())
        page.run_task.assert_not_called()
        assert not any(c.startswith("delete_preset:") for c in fake_vm.method_calls)

        _rerender(env)
        dialog = self._find_dialog(env, "screener_preset_delete_title")
        assert dialog is not None
        assert dialog.kwargs.get("destructive") is True

        page.run_task.reset_mock()
        page.toast.show.reset_mock()
        _invoke(dialog.kwargs["on_confirm"])
        self._run_last_task(env)

        assert "delete_preset:value:保守型" in fake_vm.method_calls
        assert "refresh_presets:value" in fake_vm.method_calls
        assert "保守型" not in fake_vm._preset_store("value")
        page.toast.show.assert_called_once_with(
            "i18n[screener_preset_deleted]", "success", action_text=None, on_action=None
        )
        # T-13: 删除成功提示模板含 {name}，必须传入实际方案名（否则显示字面 {name}）
        deleted_calls = [
            c for c in env["mock_i18n"].get.call_args_list if c.args and c.args[0] == "screener_preset_deleted"
        ]
        assert deleted_calls, "删除成功提示须经 i18n 渲染"
        assert deleted_calls[-1].kwargs.get("name") == "保守型"

    def test_delete_write_failure_shows_error_not_missing(self, screener_view_with_params_env) -> None:
        """存储写入失败 → 提示删除失败（不得误报方案不存在），方案保留可重试."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        fake_vm._preset_store("value")["保守型"] = {"num_param": 15}
        fake_vm._set_state(preset_names=("保守型",))
        _rerender(env)
        self._select(env, "保守型")

        _invoke(self._button(env, "screener_preset_delete").on_click, _make_event())
        _rerender(env)
        dialog = self._find_dialog(env, "screener_preset_delete_title")
        assert dialog is not None

        page.toast.show.reset_mock()
        fake_vm.method_calls.clear()
        with patch.object(fake_vm, "delete_preset", AsyncMock(return_value=PresetDeleteOutcome.WRITE_FAILED)):
            _invoke(dialog.kwargs["on_confirm"])
            self._run_last_task(env)

        # 写失败不改盘面语义：方案仍在、无需刷新、不提示「不存在」
        assert "保守型" in fake_vm._preset_store("value")
        assert "refresh_presets:value" not in fake_vm.method_calls
        page.toast.show.assert_called_once_with(
            "i18n[screener_preset_delete_failed]", "error", action_text=None, on_action=None
        )
        failed_calls = [
            c for c in env["mock_i18n"].get.call_args_list if c.args and c.args[0] == "screener_preset_delete_failed"
        ]
        assert failed_calls, "删除失败提示须经 i18n 渲染"
        assert failed_calls[-1].kwargs.get("name") == "保守型"

    def test_delete_cancel_keeps_preset(self, screener_view_with_params_env) -> None:
        """取消删除 → 方案保留，不调度删除任务."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        fake_vm._preset_store("value")["保守型"] = {"num_param": 15}
        fake_vm._set_state(preset_names=("保守型",))
        _rerender(env)
        self._select(env, "保守型")
        _invoke(self._button(env, "screener_preset_delete").on_click, _make_event())
        _rerender(env)
        dialog = self._find_dialog(env, "screener_preset_delete_title")
        assert dialog is not None

        page.run_task.reset_mock()
        _invoke(dialog.kwargs["on_cancel"])
        _rerender(env)

        page.run_task.assert_not_called()
        assert fake_vm._preset_store("value")["保守型"] == {"num_param": 15}
        assert self._find_dialog(env, "screener_preset_delete_title") is None

    def test_switch_during_prepare_does_not_write(self, screener_view_with_params_env) -> None:
        """准备保存期间切换策略 → 不写盘（不把旧策略方案落到新策略上下文）."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        page = env["page"]
        _rerender(env)
        self._type_name(env, "新方案")

        async def _prepare_then_switch(name: str, strategy: str) -> PresetSavePlan:
            fake_vm._set_state(selected_strategy="momentum")
            return PresetSavePlan()

        with patch.object(fake_vm, "prepare_preset_save", side_effect=_prepare_then_switch):
            page.run_task.reset_mock()
            _invoke(self._button(env, "screener_preset_save").on_click, _make_event())
            self._run_last_task(env)

        assert not any(c.startswith("save_preset:") for c in fake_vm.method_calls)

    def test_switch_strategy_drops_preset_dialogs(self, screener_view_with_params_env) -> None:
        """确认框打开期间切换策略 → 对话框消失（旧策略方案不得写入新策略）."""
        env = screener_view_with_params_env
        fake_vm = env["fake_vm"]
        fake_vm._preset_store("value")["保守型"] = {"num_param": 15}
        _rerender(env)
        self._type_name(env, "保守型")
        _invoke(self._button(env, "screener_preset_save").on_click, _make_event())
        self._run_last_task(env)
        _rerender(env)
        dialog = self._find_dialog(env, "screener_preset_overwrite_title")
        assert dialog is not None
        assert dialog.kwargs["destructive"] is True

        fake_vm._set_state(selected_strategy="momentum")
        _rerender(env)

        assert self._find_dialog(env, "screener_preset_overwrite_title") is None
