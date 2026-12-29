"""app_layout — 声明式组件 (Phase F.4).

从命令式容器子类重写为 ``@ft.component`` 函数组件范式
(CLAUDE.md §3.2 MVVM, §3.3 声明式 UI).

变更要点:
- 旧命令式 ``class AppLayout(PageRefMixin, ft.Container)`` → ``@ft.component def AppLayout()``
- 移除 PageRefMixin / _view_cache / did_mount / will_unmount / 防抖级联 / locale 命令式刷新 / update_theme / change_tab / run_strategy_from_home
- i18n/theme 通过 ``ft.use_state(*.get_observable_state)`` 订阅自动重渲染
- 状态驱动: current_tab / nav_collapsed 用 ``use_state`` (纯 UI 状态, YAGNI 不建 VM)
- page 访问: ``ft.context.page`` (try/except 守卫), 不持有 page 引用
- 子视图直接函数调用消费 (HomeView()/ScreenerView()/...), 无 use_ref cache
- 异步任务: ``page.run_task`` 调度; R2 CancelledError 必须 raise
- PageRefMixin 兼容桩已在 Phase G.3 删除 (声明式改造收官)
- Phase 10.2: ViewportState/resize 重渲染链删除 — 7 视图全部 ``_ = viewport`` 零消费,
  resize 防抖仅驱动无消费者的全树重渲染 (YAGNI); 布局响应由 ResponsiveRow 客户端断点承担
"""

import asyncio
import inspect
import logging
from collections.abc import Callable
from enum import IntEnum
from typing import Any, cast

import flet as ft

from services.agent_history import HistoryCleanupGateway
from ui.agent_decision_arbiter import submit_arbitrated_action, submit_decision
from ui.app_services import get_app_services
from ui.components.flet_type_helpers import (
    get_control_attr,
    safe_controls,
    safe_on_change,
    safe_on_click,
)
from ui.egress_status_state import get_egress_status_state, notify_egress_count
from ui.hooks import use_viewmodel
from ui.i18n import I18n, get_observable_state
from ui.pubsub_topics import TOPIC_NAVIGATE
from ui.testing.anchor import anchored
from ui.testing.e2e_ids import EIDS, Eid
from ui.theme import AppColors, AppStyles
from ui.viewmodels.business_research_view_model import (
    NOTICE_DRAFT_EXISTS,
    NOTICE_DRAFT_PREPARED,
    BusinessResearchRequest,
    resolve_business_research_service,
    shared_business_research,
)
from ui.viewmodels.decision_center_view_model import (
    NOTICE_STALE,
    DecisionCenterService,
    resolve_tool_grant_revoker,
    shared_decision_center,
)
from ui.viewmodels.nav_badge_view_model import NavBadgeViewModel
from ui.viewmodels.research_observer_view_model import (
    LOCAL_DESKTOP_USER_SCOPE,
    MaterialCandidate,
    resolve_agent_research_service,
    resolve_artifact_delivery,
    resolve_main_turn_intake,
    shared_research_observer,
)
from ui.views.backtest_view import BacktestView
from ui.views.data_view import DataExplorerView
from ui.views.decision_center_panel import build_decision_center_panel
from ui.views.home_view import HomeView
from ui.viewmodels.research_comparison_view_model import ComparisonServicePort, ResearchComparisonViewModel
from ui.viewmodels.research_workbench_view_model import ResearchWorkbenchViewModel
from ui.views.research_comparison_panel import ResearchComparisonPanel
from ui.views.research_history_panel import ResearchHistoryPanel
from ui.views.research_observer_conversation import MessageActionHandlers
from ui.views.research_observer_composer import PlanEditHandlers
from ui.views.research_observer_panel import ResearchObserverPanel
from ui.views.workbench_panel import WorkbenchPanel
from ui.views.screener_view import ScreenerView
from ui.views.settings_view import SETTINGS_SUBTAB_INDEX, SettingsView
from ui.views.task_center_view import TaskCenterView
from ui.views.watchlist_view import WatchlistView
from utils.app_env import is_e2e_full_mount_mode, is_e2e_mode
from utils.log_decorators import UILogger

logger = logging.getLogger(__name__)

# 应用级待处理提醒轮询间隔（只读聚合查询，不触碰执行；跨页提醒的兜底刷新）
DECISION_CENTER_POLL_SECONDS = 30.0

# --- F-09: 右侧抽屉单槽互斥 + 宽度档位 ---
DRAWER_RESEARCH = "research"
DRAWER_WORKBENCH = "workbench"
DRAWER_COMPARISON = "comparison"
DRAWER_DECISION = "decision"
DRAWER_HISTORY = "history"
#: 标准档位宽度（单抽屉 / 窄视口 / 双抽屉并排时使用）。
DRAWER_WIDTH_STANDARD = 440
#: 宽幅档位宽度（单抽屉且视口足够宽时使用）。
DRAWER_WIDTH_WIDE = 600
#: 允许双抽屉并排的最小视口宽度（低于该值只保留单槽，避免 1024 最小宽度被挤破）。
DUAL_DRAWER_MIN_WIDTH = 1600.0


class NavTabs(IntEnum):
    # MINOR-10: 导航顺序调整为「行情 / 自选 / 选股 / 回测 / 任务 / 数据 / 设置」
    # (自选从末位提到行情之后, 与 _build_nav_destinations 的 nav_items 顺序一致)
    MARKET = 0
    WATCHLIST = 1
    SCREENER = 2
    BACKTEST = 3
    TASKS = 4
    DATA = 5
    SETTINGS = 6


# nav i18n key → EIDS.NAV.{role} 映射 (PR-4 Task 4.0/4.1: nav label anchor 化)
# 与 _build_nav_destinations 的 nav_items 顺序对齐 (MINOR-10 顺序)
_NAV_EIDS: dict[str, Eid] = {
    "nav_market": EIDS.NAV.MARKET,
    "nav_watchlist": EIDS.NAV.WATCHLIST,
    "nav_screener": EIDS.NAV.SCREENER,
    "nav_backtest": EIDS.NAV.BACKTEST,
    "nav_tasks": EIDS.NAV.TASKS,
    "nav_data": EIDS.NAV.DATA,
    "nav_settings": EIDS.NAV.SETTINGS,
}


def _get_page() -> ft.Page | None:
    """安全获取 ``ft.context.page``, 未在渲染上下文时返回 None。"""
    try:
        return ft.context.page
    except RuntimeError:
        return None


def _parse_navigate_message(message: str) -> tuple[str, str | None]:
    """解析 TOPIC_NAVIGATE 消息 "<tab>" / "<tab>:<subtab>" (UX-01 导航深链协议).

    Args:
        message: 协议消息。tab 段保持原样 (后续 upper 查 NavTabs),
            subtab 段归一为小写。

    Returns:
        ``(tab_name, subtab | None)``; 格式非法 (多段 / 空 tab / 空 subtab)
        返回 ``("", None)``。
    """
    parts = message.split(":")
    if not parts[0] or len(parts) > 2 or (len(parts) == 2 and not parts[1]):
        return ("", None)
    return (parts[0], parts[1].lower() if len(parts) == 2 else None)


# ============================================================================
# 键盘快捷键 (MINOR-10): 纯函数解析 + shell 级动作标识
# ============================================================================

# 快捷键动作标识 (由 _resolve_shortcut 产出, AppLayout 内 _dispatch_shortcut 消费)
SHORTCUT_TAB_PREFIX = "tab:"  # "tab:<n>": 切换到导航栏第 n 项 (1-based)
SHORTCUT_FOCUS_NAV = "focus_nav"  # 聚焦导航栏切换按钮

# 快捷键按键 → 导航栏 0-based 索引。键统一取官方 ``ft.KeyboardKey`` 枚举值
# （``DIGIT_1``..``DIGIT_7``），不手拼 "Digit"/"Numpad" 前缀。
# 小键盘键由 ``_normalize_shortcut_key`` 归一化为同一数字键名（``"Numpad 1"`` → ``"1"``），
# 因此无需单列 ``NUMPAD_*`` 条目——列了也永远不会被归一化结果命中（死条目）。
_TAB_SHORTCUT_KEYS: dict[str, int] = {
    ft.KeyboardKey.DIGIT_1: 0,
    ft.KeyboardKey.DIGIT_2: 1,
    ft.KeyboardKey.DIGIT_3: 2,
    ft.KeyboardKey.DIGIT_4: 3,
    ft.KeyboardKey.DIGIT_5: 4,
    ft.KeyboardKey.DIGIT_6: 5,
    ft.KeyboardKey.DIGIT_7: 6,
}


def _normalize_shortcut_key(key: str | None) -> str:
    """归一化按键标签, 容忍跨平台键名变体 (纯函数)。

    Flet ``KeyboardEvent.key`` 为可读键名 (如 ``"1"`` / ``"A"`` / ``"F5"``);
    归一化 ``"Digit1"`` / ``"Numpad1"`` → ``"1"``, ``"KeyA"`` → ``"A"``,
    其余字母统一大写, 便于匹配。Flutter 上报的小键盘键名带空格
    (``"Numpad 1"``), 因此前缀剥离后必须先去除残余空格再判数字。
    """
    if not key:
        return ""
    stripped = key.strip()
    if not stripped:
        return ""
    for prefix in ("Digit", "Numpad"):
        if stripped.startswith(prefix):
            rest = stripped[len(prefix) :].strip()
            if rest.isdigit():
                return rest
    if stripped.startswith("Key") and len(stripped) == 4:
        return stripped[3:].upper()
    return stripped.upper() if len(stripped) == 1 else stripped


def _resolve_shortcut(event: ft.KeyboardEvent) -> str | None:
    """将键盘事件解析为 shell 级快捷键动作, 无匹配返回 ``None`` (纯函数)。

    支持的快捷键 (与 Flet ``Page.on_keyboard_event`` / ``KeyboardEvent`` 对齐):

    - ``Ctrl+1`` ~ ``Ctrl+7`` → ``"tab:<index>"`` (index 0-based): 按导航栏顺序
      切换页面 (Ctrl+1=行情 / 2=自选 / 3=选股 / 4=回测 / 5=任务 / 6=数据 / 7=设置)
    - ``Ctrl+F`` → ``"focus_nav"``: 聚焦导航栏切换按钮 (键盘可达入口)

    仅响应 Ctrl 组合键; 参与 Alt / Meta / Shift 的组合一律忽略, 避免与
    系统 / 输入法 / 浏览器级快捷键冲突。
    """
    if not event.ctrl or event.alt or event.meta or event.shift:
        return None
    key = _normalize_shortcut_key(event.key)
    if not key:
        return None
    if (tab_index := _TAB_SHORTCUT_KEYS.get(key)) is not None and tab_index < len(NavTabs):
        # tab_index 为 0-based 导航序号 (= NavigationRail selected_index)
        return f"{SHORTCUT_TAB_PREFIX}{tab_index}"
    if key == ft.KeyboardKey.F:
        return SHORTCUT_FOCUS_NAV
    return None


@ft.component
def _build_pages_stack(
    current_tab: int,
    settings_subtab_request: tuple[str, int] | None = None,
    screener_stock_request: tuple[str, int] | None = None,
    backtest_prefill_request: int | None = None,
    on_start_research: Any = None,
    mcp_lifecycle: Any = None,
    agent_service: Any = None,
    user_scope: str = "local-desktop",
    watchlist_stock_request: tuple[str, int] | None = None,
    roles_catalog: Any = None,
) -> ft.Stack:
    """构造所有页面控件的 ``ft.Stack`` (``visible`` prop 控制显示/隐藏)。

    项目内存硬约束 #34: state-driven rendering (ft.Stack + visible prop)
    替代条件渲染 (if/else 创建不同控件)。所有页面控件预先创建并放入 Stack,
    通过 ``visible`` prop 切换显示/隐藏, 不再动态创建/销毁控件。

    声明式范式: 每次重渲染重新构造控件树, 由 Flet diff 算法决定实际 DOM 更新。
    子视图内部用 ``use_state``/``use_viewmodel`` 持久化自身状态, 重建不丢失。

    E2E 模式优化: ``E2E_TESTING=true`` 时只构造当前激活视图, 非激活视图用空
    ``ft.Container`` 占位 (UX-06 实测: litellm 已由 ai_service._ensure_litellm_loaded
    双层惰性移除 import 阻塞, 但非激活视图构造仍含单例注册表/策略注册表初始化 +
    控件树构建 (机器负载相关, 本机 ~0.1-1.0s), 在 MainThread 同步执行会阻塞 Flet
    patch 下发导致 E2E 浏览器超时)。E2E 测试不需要非激活视图的 VM 状态, 跳过是
    安全的 (与 home_view._init_and_load 的 E2E_TESTING 跳过范式一致)。

    F07 生产挂载场景: ``E2E_FULL_MOUNT=true`` (``is_e2e_full_mount_mode()``) 时,
    全部视图按生产模型常驻构造 (非激活视图不再空占位), 供
    ``tests/e2e/test_production_mount.py`` 覆盖「切页不销毁组件 / use_state 跨页
    保持 / use_dialog overlay 跨页存活」。两种模式的覆盖边界:
    - 快速 smoke (仅 ``E2E_TESTING=true``): 按页挂载, 覆盖导航/单页局部交互,
      切走即销毁组件 (重建必丢 use_state), 启动快;
    - full-mount (``E2E_FULL_MOUNT=true``): 生产常驻 parity, 覆盖跨页状态保持
      与 overlay 存活, 启动构造成本与生产一致。
    仅设置 ``E2E_FULL_MOUNT`` 而非 ``E2E_TESTING`` 时本分支不生效 (生产路径,
    ``is_e2e`` 为 False 短路)。

    冷启动性能基线 (UX-06, 本机 proxy 实测, 波动随机器负载): 依赖库 import
    5.3-9.6s + 单例 ~0.46s + 全页渲染 ~0.1-1.0s; 低负载样本 ≈6.5-7s,
    冷首启/高负载可能超 8s SLA (见 scripts/probe/startup_perf.py 与技术债
    P3-UX06-Startup-SLA-E2E-Gap)。

    Args:
        current_tab: 当前激活的 NavTabs 值, 控制 visible prop。
        settings_subtab_request: UX-01 导航深链的 settings 子页请求
            ``(subtab_key, seq)``, 透传给 SettingsView。
        screener_stock_request: UX-04 导航深链的 screener 股票代码过滤请求
            ``(code, seq)``, 透传给 ScreenerView。
        backtest_prefill_request: F13 选股→回测透传请求序号 (单调递增), 透传给
            BacktestView; 常驻回测页据此在「激活 + 新序号」时消费 pending prefill
            (不依赖重新 mount), None 表示尚无回测导航请求。
        watchlist_stock_request: 成果卡「查看当前个股」深链请求
            ``(code, seq)``, 透传给 WatchlistView (仅定位并展示当前资料)。
    """
    is_e2e = is_e2e_mode()

    def _make_content(view_factory, is_active: bool) -> ft.Control:
        # E2E 快速 smoke 模式下非激活视图返回空 Container, 避免调用 view_factory() 触发
        # VM 构造链 (单例注册表/策略注册表初始化 + View 控件树构建, 负载相关 ~0.1-1.0s)
        # 阻塞 Flet patch 下发; F07 full-mount 场景池 (E2E_FULL_MOUNT=true) 例外——
        # 全部视图按生产模型常驻构造, 见 docstring 两种模式的覆盖边界
        if is_e2e and not is_e2e_full_mount_mode() and not is_active:
            return ft.Container(expand=True)
        return view_factory()

    # R2-I06: 仅在接线上存在准备入口时注入（未接线不改变既有视图构造契约）
    research_props = {"on_start_research": on_start_research} if on_start_research is not None else {}

    # P1-01 渲染防火墙: 7 个常驻视图统一经 ``ft.memo`` 包裹。壳层任一局部状态
    # （研究面板打字 / 决策轮询 / 外发计数 / 角标 / 折叠侧栏）触发的重渲染，只要
    # 视图自身 props 未变且自身未被 subscribe 标脏，就在 ``Component.before_update``
    # 处短路，不再级联重建隐藏视图。memo 包装器每次渲染新建：``memo_wrapper`` 仅设置
    # 本次渲染的 memo 标志后转调组件函数，真正参与状态迁移的 ``Component.fn`` 仍是
    # 稳定的视图函数（见 flet ``memo`` / ``render_component`` 源码），故 use_state
    # 跨渲染保持。
    pages = [
        ft.Container(
            content=_make_content(
                lambda: ft.memo(HomeView)(active=current_tab == NavTabs.MARKET, **research_props),
                current_tab == NavTabs.MARKET,
            ),
            expand=True,
            visible=current_tab == NavTabs.MARKET,
        ),
        ft.Container(
            content=_make_content(
                lambda: ft.memo(ScreenerView)(
                    active=current_tab == NavTabs.SCREENER,
                    stock_filter_request=screener_stock_request,
                    **research_props,
                ),
                current_tab == NavTabs.SCREENER,
            ),
            expand=True,
            visible=current_tab == NavTabs.SCREENER,
        ),
        ft.Container(
            content=_make_content(
                lambda: ft.memo(BacktestView)(
                    active=current_tab == NavTabs.BACKTEST,
                    prefill_request=backtest_prefill_request,
                    **research_props,
                ),
                current_tab == NavTabs.BACKTEST,
            ),
            expand=True,
            visible=current_tab == NavTabs.BACKTEST,
        ),
        ft.Container(
            content=_make_content(
                lambda: ft.memo(DataExplorerView)(active=current_tab == NavTabs.DATA),
                current_tab == NavTabs.DATA,
            ),
            expand=True,
            visible=current_tab == NavTabs.DATA,
        ),
        ft.Container(
            content=_make_content(
                lambda: ft.memo(TaskCenterView)(active=current_tab == NavTabs.TASKS),
                current_tab == NavTabs.TASKS,
            ),
            expand=True,
            visible=current_tab == NavTabs.TASKS,
        ),
        ft.Container(
            content=_make_content(
                lambda: ft.memo(SettingsView)(
                    active=current_tab == NavTabs.SETTINGS,
                    target_subtab=settings_subtab_request,
                    mcp_lifecycle=mcp_lifecycle,
                    agent_service=agent_service,
                    user_scope=user_scope,
                    roles_catalog=roles_catalog,
                ),
                current_tab == NavTabs.SETTINGS,
            ),
            expand=True,
            visible=current_tab == NavTabs.SETTINGS,
        ),
        ft.Container(
            content=_make_content(
                lambda: ft.memo(WatchlistView)(
                    active=current_tab == NavTabs.WATCHLIST,
                    stock_detail_request=watchlist_stock_request,
                    **research_props,
                ),
                current_tab == NavTabs.WATCHLIST,
            ),
            expand=True,
            visible=current_tab == NavTabs.WATCHLIST,
        ),
    ]
    # 根因防范 (PR #472 E2E 修复): 显式 fit=StackFit.EXPAND。默认 LOOSE 会按子项 Intrinsic
    # Preferred Height 自底向上塌缩，含 expand=True 弹性空间的子视图会被挤压至 0 高度。
    return ft.Stack(safe_controls(pages), expand=True, fit=ft.StackFit.EXPAND)


def _build_nav_destinations(running_count: int = 0) -> list[ft.NavigationRailDestination]:
    """构造导航栏目的地列表 (i18n 变化时由组件重渲染自动刷新)。

    Args:
        running_count: TaskManager 中 RUNNING 状态任务数 (Phase 6.1, FR-UX-006)。
            ``nav_tasks`` 项 icon 上叠加数字角标, >0 时显示。
    """
    nav_items = [
        (ft.Icons.DASHBOARD_OUTLINED, ft.Icons.DASHBOARD, "nav_market"),
        (ft.Icons.STAR_OUTLINE, ft.Icons.STAR, "nav_watchlist"),
        (ft.Icons.FILTER_ALT_OUTLINED, ft.Icons.FILTER_ALT, "nav_screener"),
        (ft.Icons.ASSESSMENT_OUTLINED, ft.Icons.ASSESSMENT, "nav_backtest"),
        (ft.Icons.FORMAT_LIST_BULLETED_OUTLINED, ft.Icons.FORMAT_LIST_BULLETED, "nav_tasks"),
        (ft.Icons.STORAGE_OUTLINED, ft.Icons.STORAGE_ROUNDED, "nav_data"),
        (ft.Icons.SETTINGS_OUTLINED, ft.Icons.SETTINGS, "nav_settings"),
    ]
    destinations: list[ft.NavigationRailDestination] = []
    for icon, selected_icon, label_key in nav_items:
        # Phase 6.1 FR-UX-006: nav_tasks 的未选中/选中图标均挂载 running_count 角标,
        # 保证进入任务中心后选中态仍显示运行中任务数 (两处须为独立控件实例)。
        icon_content: ft.IconData | ft.Icon = icon
        selected_icon_content: ft.IconData | ft.Icon = selected_icon
        if label_key == "nav_tasks" and running_count > 0:
            icon_content = _build_nav_badge_icon(icon, running_count)
            selected_icon_content = _build_nav_badge_icon(selected_icon, running_count)
        # PR-4 Task 4.0/4.1: nav label anchor 化 (LABEL kind, 走 textContent 通道)
        # Task 4.0 PoC 验证 T-3: 折叠态 (extended=False) 下 anchor 是否仍暴露到 DOM
        label_control = anchored(
            _NAV_EIDS[label_key],
            ft.Text(
                I18n.get(label_key),
                size=AppStyles.FONT_SIZE_BODY_SM,
                weight=ft.FontWeight.BOLD,
            ),
        )
        destinations.append(
            ft.NavigationRailDestination(
                icon=icon_content,
                selected_icon=selected_icon_content,
                label=label_control,
            )
        )
    return destinations


def _build_nav_badge_icon(icon: ft.IconData, running_count: int) -> ft.Icon:
    """构造带运行中任务数角标的 nav_tasks icon (Phase 6.1, FR-UX-006).

    Flet 1.1 起 ``ft.Icon`` 原生支持 ``badge`` 属性, 直接用 ``ft.Badge`` 挂载,
    无需手工 ``ft.Stack`` 叠加。``running_count`` 上限 99, 超过显示 "99+"。

    Args:
        icon: 基础 icon (ft.Icons.FORMAT_LIST_BULLETED_OUTLINED 等)。
        running_count: RUNNING 状态任务数 (>0 由调用方保证)。
    """
    badge_text = str(running_count) if running_count <= 99 else "99+"
    return ft.Icon(
        icon,
        badge=ft.Badge(
            label=badge_text,
            bgcolor=AppColors.ERROR,
            text_color=AppColors.ON_ERROR,
        ),
    )


def _live_watch_session_id(*, drawer_visible: bool, session_id: str | None) -> str | None:
    """F-08：观察层可见且有会话时返回持久事件订阅目标，否则 None（无会话零副作用）。"""

    if not drawer_visible or session_id is None:
        return None
    return session_id


def _should_start_live_watch(*, session_id: str | None, vm_available: bool) -> bool:
    """仅当目标会话存在且观察 VM 可用时建立持久事件订阅。"""

    return session_id is not None and vm_available


def _should_refresh_decision_center(*, has_active_executions: bool, decision_available: bool) -> bool:
    """有活跃执行才在实时刷新后同步决定中心（缩短叶工具审批发现延迟）。"""

    return has_active_executions and decision_available


def _start_live_watch(
    *,
    session_id: str | None,
    vm_available: bool,
    page: Any,
    research_vm: Any,
    decision_available: bool,
    decision_refresh: Callable[[], Any],
) -> Any | None:
    """F-08：启动持久事件订阅任务；无会话/VM 不可用/无 page 时返回 None（零副作用）。

    仅做编排：节流、取消与失败降级由 ``ResearchObserverViewModel.watch_live_events`` 负责。
    """

    if page is None or not _should_start_live_watch(session_id=session_id, vm_available=vm_available):
        return None

    def _on_live_activity() -> None:
        if _should_refresh_decision_center(
            has_active_executions=bool(research_vm.state.has_active_executions),
            decision_available=decision_available,
        ):
            decision_refresh()

    async def _watch() -> None:
        await research_vm.watch_live_events(on_activity=_on_live_activity)

    return page.run_task(_watch)


def _cancel_live_watch(task: Any | None) -> bool:
    """取消订阅任务；返回是否确实调用了 cancel（无任务/无 cancel 能力时不报错）。"""

    cancel = getattr(task, "cancel", None)
    if not callable(cancel):
        return False
    cancel()
    return True


def _is_window_focus_event(event: Any) -> bool:
    """Flet 窗口事件是否为 FOCUS（缺失 type 时按非 FOCUS 处理）。"""

    return getattr(event, "type", None) == ft.WindowEventType.FOCUS


async def _dispatch_previous_window_event(previous: Callable[[Any], Any] | None, event: Any) -> None:
    """链式转发应用层既有 ``window.on_event``；async handler 必须 await，异常原样传播。"""

    if not callable(previous):
        return
    outcome = previous(event)
    if inspect.isawaitable(outcome):
        await outcome


def _should_catch_up_on_focus(*, event: Any, drawer_visible: bool, vm_available: bool) -> bool:
    """F-08：仅 FOCUS 且观察层打开、观察 VM 可用时追平持久水位。"""

    return _is_window_focus_event(event) and drawer_visible and vm_available


def _install_window_focus_handler(
    *,
    page: Any,
    drawer_visible: Callable[[], bool],
    vm_available: Callable[[], bool],
    request_catch_up: Callable[[], Any],
) -> Any:
    """安装 FOCUS→catch_up 处理器并返回原处理器（供 cleanup 恢复）。

    ``drawer_visible`` / ``vm_available`` 以回调形式在事件发生时求值，避免安装时快照过期。
    """

    window = getattr(page, "window", None) if page is not None else None
    if window is None:
        return None
    previous = getattr(window, "on_event", None)

    async def _on_window_event(event: Any) -> None:
        await _dispatch_previous_window_event(previous, event)
        if _should_catch_up_on_focus(
            event=event,
            drawer_visible=drawer_visible(),
            vm_available=vm_available(),
        ):
            request_catch_up()

    window.on_event = _on_window_event
    return previous


def _restore_window_event_handler(*, page: Any | None, previous: Any) -> bool:
    """恢复原 ``window.on_event``；page/window 不可用时返回 False（不抛错）。"""

    window = getattr(page, "window", None) if page is not None else None
    if window is None:
        return False
    window.on_event = previous
    return True


# ============================================================================
# P1-01 状态源下沉：壳层局部状态隔离
# ============================================================================


@ft.component
def NavRailShell(
    current_tab: int,
    nav_badge_vm: NavBadgeViewModel,
    on_nav_change: Any,
    research_open: bool,
    comparison_open: bool,
    workbench_open: bool,
    decision_open: bool,
    on_toggle_research: Any,
    on_toggle_comparison: Any,
    on_toggle_workbench: Any,
    on_toggle_decision: Any,
    research_toggle_holder: Any,
    nav_toggle_holder: Any,
) -> ft.NavigationRail:
    """导航栏壳层（P1-01）：独占 ``nav_collapsed`` 与 ``nav_badge_vm`` 订阅。

    折叠态、任务角标、待处理角标的变更只重渲染本组件，不再触达 7 个常驻视图；
    ``current_tab`` / 抽屉开合态 / 回调由 ``AgentDrawersHost`` 以 props 下发。
    """
    ft.use_state(get_observable_state)
    ft.use_state(AppColors.get_observable_state)
    nav_collapsed, set_nav_collapsed = ft.use_state(False)
    nav_badge_state, _ = use_viewmodel(vm=nav_badge_vm)

    def _toggle_nav(_e: ft.ControlEvent | None = None) -> None:
        set_nav_collapsed(lambda collapsed: not collapsed)

    collapse_btn = ft.IconButton(
        icon=ft.Icons.MENU_OPEN,
        selected=nav_collapsed,
        selected_icon=ft.Icons.MENU,
        on_click=safe_on_click(_toggle_nav),
        tooltip=I18n.get("nav_toggle_collapse"),
        icon_size=AppStyles.FONT_SIZE_HEADLINE,
    )
    # MINOR-10: 刷新导航栏切换按钮引用 (供键盘 Ctrl+F 聚焦最新实例)
    nav_toggle_holder.current = collapse_btn
    # P02: 公共区研究入口（不新增第八业务导航；展开非模态观察层）
    research_toggle = ft.IconButton(
        icon=ft.Icons.SCIENCE_OUTLINED,
        selected=research_open,
        selected_icon=ft.Icons.SCIENCE,
        icon_size=AppStyles.FONT_SIZE_HEADLINE,
        tooltip=I18n.get("agent_research_toggle"),
        on_click=safe_on_click(on_toggle_research),
    )
    research_toggle_holder.current = research_toggle
    # W-18: 公共区研究工作台入口（四视角只读投影；不新增业务导航）
    workbench_toggle = ft.IconButton(
        icon=ft.Icons.DASHBOARD_OUTLINED,
        selected=workbench_open,
        selected_icon=ft.Icons.DASHBOARD,
        icon_size=AppStyles.FONT_SIZE_HEADLINE,
        tooltip=I18n.get("agent_workbench_toggle"),
        on_click=safe_on_click(on_toggle_workbench),
    )
    # F37: 公共区多模型对比入口（独立面板；两路连接选择 + 只读组投影）
    comparison_toggle = ft.IconButton(
        icon=ft.Icons.COMPARE_ARROWS,
        selected=comparison_open,
        icon_size=AppStyles.FONT_SIZE_HEADLINE,
        tooltip=I18n.get("agent_comparison_toggle"),
        on_click=safe_on_click(on_toggle_comparison),
    )
    # W-07: 任意页可达的统一决定/授权入口（非第八业务导航；角标=待处理决定数）
    decision_toggle = ft.IconButton(
        icon=ft.Icons.PENDING_ACTIONS,
        selected=decision_open,
        icon_size=AppStyles.FONT_SIZE_HEADLINE,
        tooltip=I18n.get("agent_decision_center_open"),
        badge=ft.Badge(label=str(nav_badge_state.pending_decisions)) if nav_badge_state.pending_decisions > 0 else None,
        on_click=safe_on_click(on_toggle_decision),
    )
    brand_text = ft.Text(
        I18n.get("app_brand"),
        size=AppStyles.FONT_SIZE_LG,
        weight=ft.FontWeight.BOLD,
        color=AppColors.TEXT_PRIMARY,
        visible=not nav_collapsed,
    )
    brand_header = ft.Container(
        content=ft.Column(
            [
                collapse_btn,
                ft.Image(
                    src="/icon.png",
                    width=48,
                    height=48,
                    fit=ft.BoxFit.CONTAIN,
                ),
                brand_text,
                # P02: 公共区研究入口（不新增第八业务导航；展开非模态观察层）
                research_toggle,
                comparison_toggle,
                decision_toggle,
                workbench_toggle,
            ],
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=5,
        ),
        padding=ft.Padding.only(top=10, bottom=10),
    )

    return ft.NavigationRail(
        selected_index=int(current_tab),
        label_type=ft.NavigationRailLabelType.ALL,
        extended=not nav_collapsed,
        min_width=80,
        min_extended_width=180,
        # 窗口最小高度 640 (app/window_lifecycle.py): brand_header 固定在顶部,
        # 目的地区在高度不足时滚动, 避免 7 项在底部溢出不可达。
        scrollable=True,
        bgcolor=AppColors.SURFACE,
        indicator_color=AppColors.PRIMARY,
        indicator_shape=ft.RoundedRectangleBorder(radius=4),
        leading=brand_header,
        destinations=_build_nav_destinations(running_count=nav_badge_state.running_count),
        on_change=safe_on_change(on_nav_change),
    )


@ft.component
def StatusBarShell(
    research_vm: Any,
    on_toggle_decision: Any,
    on_toggle_history: Any,
) -> ft.Container:
    """底部状态栏壳层（P1-01）：独占外发计数与待处理计数的订阅。

    会话外发计数 / 待处理决定数变化只重渲染本组件，不再级联 7 个常驻视图。
    """
    ft.use_state(get_observable_state)
    ft.use_state(AppColors.get_observable_state)
    # SEC-03: 状态栏「本会话外发 N 次」指示器数据源 (会话计数变化自动重渲染)
    egress_status_state, _ = ft.use_state(get_egress_status_state)
    # W-07/F31: 持续待处理指示（跨页可见；只订阅待处理计数所在切片）
    research_state, _ = use_viewmodel(vm=research_vm.execution_slice)

    # --- SEC-03 状态栏指示器: 注册 EgressAudit 会话计数 listener (挂载即订阅, 卸载退订) ---
    # 与 _setup_navigate 的 pubsub 订阅不同, add_listener 返回非对称退订句柄,
    # 须用方法级 holder 在 setup/cleanup 间传递 (Flet use_effect cleanup 不接收
    # setup 返回值, 见 mcp_flet use_effect 签名)。
    # UIR-X01-001: holder 必须跨渲染稳定 —— 锁定版本 use_effect 每次渲染把 hook.cleanup
    # 重写为最新渲染的闭包 (dependencies=[] 只跳过 setup 重跑, 见 flet use_effect 源码),
    # 若 holder 是普通局部变量 (如 list), 卸载时执行的新轮 cleanup 闭包捕获的是新一轮
    # 渲染的新容器, 挂载时写入的退订句柄永远取不到 (listener 泄漏 + 重复 mount 叠加)。
    # use_ref(None) 返回的 MutableRef 由组件 hook 跨渲染持有同一实例, setup 写入与
    # cleanup 读取同一 .current。
    egress_unsub_holder: Any = ft.use_ref(None)

    def _setup_egress_listener() -> None:
        from utils.egress_audit import EgressAudit

        # D09-12: page 在 setup（有 page 上下文）时捕获并随回调传递 —— EgressAudit.record()
        # 在 AI 后台协程（TaskManager 任务）中同步回调监听器, 该上下文无 ft.context.page,
        # notify_egress_count 需 page 才能把 Observable 写入封送回事件循环
        # (Page.run_task 会设置 page ContextVar), 否则抛 RuntimeError 被审计层隔离吞掉,
        # 状态栏「本会话外发 N 次」静默失灵。
        page = _get_page()

        def _on_egress_count(count: int) -> None:
            notify_egress_count(count, page)

        egress_unsub_holder.current = EgressAudit().add_listener(_on_egress_count)

    def _cleanup_egress_listener() -> None:
        # 读后即清空 holder: 同一 effect 的 cleanup 若被重复调度 (重复卸载 / 依赖变化前
        # 清理), 也不会二次调用已失效的退订句柄
        unsub = egress_unsub_holder.current
        egress_unsub_holder.current = None
        if unsub is not None:
            unsub()

    ft.use_effect(_setup_egress_listener, dependencies=[], cleanup=_cleanup_egress_listener)

    # --- SEC-03 状态栏指示器: 底部轻量「本会话外发 N 次」---
    # 数据源 egress_status_state.count（内存读, 无阻塞, R16）; 会话计数进程内单调、重启归零。
    status_bar_items: list[ft.Control] = [
        ft.Icon(
            ft.Icons.SHIELD,
            size=AppStyles.FONT_SIZE_BODY_SM,
            color=AppColors.TEXT_HINT,
        ),
        ft.Text(
            I18n.get("egress_session_indicator").format(count=egress_status_state.count),
            size=AppStyles.FONT_SIZE_CAPTION,
            color=AppColors.TEXT_HINT,
        ),
    ]
    # W-07/F31: 持续待处理指示（任意页可见；非抢焦点，显式点击打开统一决定界面）
    pending_badge_count = research_state.pending_count
    if pending_badge_count > 0:
        status_bar_items.append(ft.Container(expand=True))
        status_bar_items.append(
            ft.TextButton(
                content=ft.Row(
                    [
                        ft.Icon(
                            ft.Icons.NOTIFICATIONS_OUTLINED,
                            size=AppStyles.FONT_SIZE_BODY_SM,
                            color=AppColors.ERROR,
                        ),
                        ft.Text(
                            I18n.get("agent_research_pending_fmt").format(count=pending_badge_count),
                            size=AppStyles.FONT_SIZE_CAPTION,
                            color=AppColors.ERROR,
                        ),
                    ],
                    spacing=AppStyles.SPACING_XS,
                ),
                tooltip=I18n.get("agent_decision_center_open"),
                on_click=safe_on_click(on_toggle_decision),
            )
        )
    status_bar_items.append(
        ft.IconButton(
            icon=ft.Icons.HISTORY,
            icon_size=AppStyles.FONT_SIZE_BODY_SM,
            tooltip=I18n.get("agent_research_history_toggle"),
            on_click=safe_on_click(on_toggle_history),
        )
    )
    return ft.Container(
        content=ft.Row(status_bar_items, spacing=6),
        padding=ft.Padding.only(left=16, right=16, top=6, bottom=6),
        bgcolor=AppColors.SURFACE,
        border=ft.Border(top=ft.BorderSide(1, AppColors.BORDER)),
    )


@ft.component
def AgentDrawersHost(
    agent_wiring: Any | None,
    body: ft.Control,
    current_tab: int,
    current_tab_ref: Any,
    nav_intent_seq_ref: Any,
    nav_intent_holder: Any,
    start_research_holder: Any,
    research_toggle_holder: Any,
    nav_toggle_holder: Any,
    on_nav_change: Any,
) -> ft.Container:
    """壳层宿主（P1-01）：独占研究/对比/工作台/决定 VM 及各自开合态。

    - 研究面板打字、决策轮询、抽屉开合只重渲染本组件与其抽屉，7 个常驻视图
      经 ``ft.memo`` 防火墙短路（props 不变即跳过）。
    - ``start_research`` 经 ``start_research_holder`` 暴露给 ``AppLayout`` 的稳定
      回调（业务视图注入的回调引用不随渲染变化）。
    - 业务导航 / 快捷键 / 深链的「收起观察层 + 导航意图」经 ``nav_intent_holder``
      暴露给 ``AppLayout``，保证 N08 迟到回执判定读取同一序号。
    """
    ft.use_state(get_observable_state)
    ft.use_state(AppColors.get_observable_state)

    # --- Phase 6.1 FR-UX-006: nav_tasks 运行中任务数角标 (TaskManager.subscribe 驱动) ---
    _, nav_badge_vm = use_viewmodel(factory=NavBadgeViewModel)

    # --- P02: 壳层公共研究观察层（跨页共享 VM；观察不控制执行） ---
    research_service, research_unavailable_key = resolve_agent_research_service(agent_wiring)
    main_turn_intake = resolve_main_turn_intake(agent_wiring)
    # W-04: 清理确认门面（复用 CleanupService/执行编排；未接线如实阻断，不伪造可清理）。
    # 门面按接线对象缓存：本组件每次重渲染都重建闭包，若每次都新建 HistoryCleanupGateway，
    # shared_research_observer 会因清理端口身份变化而重建共享 VM（并 dispose 旧 VM），
    # 把打字中的首问草稿等瞬时状态连带丢弃（收起观察层/重开即丢字）。
    cleanup_wiring = getattr(agent_wiring, "cleanup", None)
    cleanup_gateway_ref: Any = ft.use_ref(None)
    cleanup_gateway_key_ref: Any = ft.use_ref(None)
    if cleanup_wiring is None:
        cleanup_gateway = None
    elif cleanup_gateway_key_ref.current is cleanup_wiring:
        cleanup_gateway = cleanup_gateway_ref.current
    else:
        cleanup_gateway = HistoryCleanupGateway(store=cleanup_wiring.store, execution=cleanup_wiring.execution)
        cleanup_gateway_ref.current = cleanup_gateway
        cleanup_gateway_key_ref.current = cleanup_wiring
    research_vm = shared_research_observer(
        research_service,
        user_scope=str(getattr(agent_wiring, "user_scope", LOCAL_DESKTOP_USER_SCOPE)),
        unavailable_reason_key=research_unavailable_key,
        intake=main_turn_intake,
        mcp_catalog=getattr(agent_wiring, "mcp_lifecycle", None),
        role_catalog=getattr(agent_wiring, "role_catalog", None),
        delivery=resolve_artifact_delivery(agent_wiring),
        cleanup=cleanup_gateway,
        cleanup_unavailable_reason=str(getattr(agent_wiring, "cleanup_failure", "") or "") or None,
        session_models=getattr(agent_wiring, "session_models", None),
        # F-02：会话级临时流展示通道（进程内、不落库）；未接线时为 None。
        stream_hub=getattr(agent_wiring, "stream_hub", None),
    )
    # F-12：壳层只订阅粗粒度 panel 切片（剔除流式/预算/费用高频态）；
    # 高频子树在 ResearchObserverPanel 内经各自切片局部订阅。
    research_state, _ = use_viewmodel(vm=research_vm.slices.panel)
    # F-12：工作台需要计划/Skill/MCP 候选与模型/角色/费用等字段（panel 切片已剔除），
    # 用独立工作台切片订阅，保证候选与配置事实完整且不接收高频流式广播。
    workbench_source_state, _ = use_viewmodel(vm=research_vm.slices.workbench)
    # F-09: 右侧抽屉收敛为「单槽互斥 + 宽视口第二槽」。
    # 各抽屉共享 VM 常驻于组件 hook（不随面板卸载销毁），切换抽屉不丢草稿。
    active_drawer, set_active_drawer = ft.use_state(None)
    secondary_drawer, set_secondary_drawer = ft.use_state(None)
    # 事件/效果闭包读取最新槽位（避免 stale 快照）；use_ref 仅允许 None 初始值。
    active_drawer_ref: Any = ft.use_ref(None)
    secondary_drawer_ref: Any = ft.use_ref(None)
    active_drawer_ref.current = active_drawer
    secondary_drawer_ref.current = secondary_drawer
    # 视口是否允许双抽屉（ft.use_page_size + selector：只在跨断点时重渲染，避免拖动窗口
    # 逐像素重建 7 页 Stack）。宽度尚未测量时 selector 返回 None，表示未知、不做收拢副作用。
    dual_drawer_allowed = ft.use_page_size(
        lambda size: (float(size.width) >= DUAL_DRAWER_MIN_WIDTH) if size.width else None
    )
    # D09-11: 接线事实在渲染顶层解析一次，供三处 VM 接线复用（重渲染不再重复推导）。
    wiring_user_scope = str(getattr(agent_wiring, "user_scope", LOCAL_DESKTOP_USER_SCOPE))
    # F37: 多模型对比接线（独立面板；不改动研究观察层热点文件）
    # D09-11: 私有 VM 按「服务 / 作用域 / 不可用原因」键在 ref 中缓存——键变即销毁旧实例
    # 重建；卸载经显式 cleanup 销毁当前实例（外部 VM 模式不代管生命周期）。用 ref 缓存
    # 而非 ``use_viewmodel(factory=...)``，否则接线变化后实例永久停留在首帧依赖上。
    comparison_service = cast(ComparisonServicePort | None, research_service)
    comparison_key_ref: Any = ft.use_ref(None)
    comparison_vm_ref: Any = ft.use_ref(None)
    cached_comparison_key = comparison_key_ref.current
    if (
        cached_comparison_key is None
        or cached_comparison_key[0] is not comparison_service
        or cached_comparison_key[1] != wiring_user_scope
        or cached_comparison_key[2] != research_unavailable_key
    ):
        stale_comparison_vm = comparison_vm_ref.current
        if stale_comparison_vm is not None:
            stale_comparison_vm.dispose()
        comparison_vm_ref.current = ResearchComparisonViewModel(
            comparison_service,
            user_scope=wiring_user_scope,
            unavailable_reason_key=research_unavailable_key,
        )
        comparison_key_ref.current = (comparison_service, wiring_user_scope, research_unavailable_key)
    resolved_comparison_vm: ResearchComparisonViewModel = comparison_vm_ref.current
    comparison_state, comparison_vm = use_viewmodel(vm=resolved_comparison_vm)

    def _dispose_comparison_vm() -> None:
        """卸载销毁私有对比 VM；共享单例不经此处（由各自模块工厂管理生命周期）。"""

        vm = comparison_vm_ref.current
        comparison_vm_ref.current = None
        comparison_key_ref.current = None
        if vm is not None:
            vm.dispose()

    ft.use_effect(lambda: None, dependencies=[], cleanup=_dispose_comparison_vm)
    # W-18: 研究工作台（非模态四视角；只读投影研究观察快照，不派发研究）
    workbench_state, workbench_vm = use_viewmodel(factory=ResearchWorkbenchViewModel)
    # W-07: 应用级统一决定/授权界面（跨页可达；与观察层共用同一 facade）
    # D09-11: 会话级共享单例走外部 VM 模式（hook 只订阅不 dispose）；接线变化由
    # shared_decision_center 自行重建并销毁旧实例，壳层卸载不得销毁共享实例。
    decision_shared_vm = shared_decision_center(
        cast(DecisionCenterService | None, research_service),
        user_scope=wiring_user_scope,
        unavailable_reason_key=research_unavailable_key,
        revoker=resolve_tool_grant_revoker(agent_wiring),
        data_consent=getattr(agent_wiring, "data_consent", None),
    )
    decision_state, decision_vm = use_viewmodel(vm=decision_shared_vm)
    # W-04: 历史面板（目录/检索/用量/清理确认/停止使用来源；与观察层同一 VM）
    decision_notice: str | None = None
    decision_notice, set_decision_notice = ft.use_state(lambda: decision_notice)
    # R2-I06: 业务对象 → 研究草稿准备（只准备不发送；与观察层共用同一 facade）
    # D09-11: 同上，会话级共享单例外部 VM 模式消费（hook 只退订，不 dispose 共享实例）。
    business_service, business_unavailable_key = resolve_business_research_service(agent_wiring)
    business_shared_vm = shared_business_research(
        business_service,
        user_scope=wiring_user_scope,
        unavailable_reason_key=business_unavailable_key,
    )
    business_state, business_vm = use_viewmodel(vm=business_shared_vm)

    def _effective_viewport_width() -> float:
        """当前视口宽度：优先实时 page.width，回退到 use_page_size 的断点结论。

        与 OPT-2 蓝图的有意偏离：蓝图建议断点判断直接返回 use_page_size 布尔；此处保留
        实时像素读取，供抽屉宽度档位（440/600）等**本次渲染的尺寸计算**使用——它只读不写、
        不构成重渲染触发源（重渲染仅由 ``dual_drawer_allowed`` 的离散值变化触发），
        见 docs/flet/v1-api-constraints.md §4「读取像素值做布局分档」条款。
        """

        page = _get_page()
        live = getattr(page, "width", None) if page is not None else None
        if isinstance(live, int | float) and float(live) > 0:
            return float(live)
        return DUAL_DRAWER_MIN_WIDTH if dual_drawer_allowed else 0.0

    def _dual_drawers_allowed() -> bool:
        """仅宽视口允许双抽屉并排（1024 最小宽度只保留单槽）。"""

        return _effective_viewport_width() >= DUAL_DRAWER_MIN_WIDTH

    def _drawer_slots() -> tuple[str | None, str | None]:
        return active_drawer_ref.current, secondary_drawer_ref.current

    def _set_drawer_slots(primary: str | None, secondary: str | None) -> None:
        # 先同步 ref 再 set state：重渲染调度存在延迟窗口，窗口内的事件读取须拿最新槽位。
        active_drawer_ref.current = primary
        secondary_drawer_ref.current = secondary
        cast(Any, set_active_drawer)(primary)
        cast(Any, set_secondary_drawer)(secondary)

    def _drawer_active(kind: str) -> bool:
        return kind in _drawer_slots()

    def _drawer_visible(kind: str) -> bool:
        """按钮选中态：窄视口只认主槽（第二槽隐藏时不再显示为选中）。"""

        primary, secondary = _drawer_slots()
        if kind == primary:
            return True
        return kind == secondary and _dual_drawers_allowed()

    def _close_drawer(kind: str) -> None:
        """关闭指定抽屉；主槽关闭时把第二槽提升为主槽（不丢可见面）。"""

        primary, secondary = _drawer_slots()
        if primary == kind:
            _set_drawer_slots(secondary, None)
        elif secondary == kind:
            _set_drawer_slots(primary, None)

    def _drawer_open_effects(kind: str) -> None:
        """抽屉打开时的只读加载（不控制执行、不自动弹窗）。"""

        if kind == DRAWER_RESEARCH:
            set_decision_notice(None)
            _refresh_research()
        elif kind == DRAWER_COMPARISON:
            comparison_vm.set_session(research_state.session_id)
            page = _get_page()
            if page is not None and comparison_state.available:
                page.run_task(comparison_vm.load_connections)
                if comparison_state.group_ref:
                    page.run_task(comparison_vm.refresh)
        elif kind == DRAWER_HISTORY:
            if not research_vm.state.available:
                return
            research_vm.refresh_history_usage()
            page = _get_page()
            if page is not None and not research_vm.state.sessions:
                page.run_task(research_vm.load_sessions)
        elif kind == DRAWER_DECISION:
            _refresh_decisions()

    def _open_drawer(kind: str) -> None:
        """显式打开抽屉（已在第二槽时提升为主槽；不改变其他槽内容）。"""

        primary, secondary = _drawer_slots()
        if secondary == kind:
            _set_drawer_slots(kind, primary)
            return
        if primary == kind:
            return
        if primary is not None and _dual_drawers_allowed():
            _set_drawer_slots(kind, primary)
        else:
            _set_drawer_slots(kind, None)
        _drawer_open_effects(kind)

    def _toggle_drawer(kind: str) -> None:
        """切换抽屉：已打开则关闭；新入口自动切换，窄视口只保留一个。"""

        if _drawer_active(kind):
            _close_drawer(kind)
            return
        _open_drawer(kind)

    def _collapse_secondary_when_narrow() -> None:
        """视口跨入窄断点时自动收起第二槽，避免双抽屉并排挤破 1024 最小宽度。

        ``ft.use_page_size(selector)`` 只在双抽屉许可翻转时重渲染；槽位收拢是渲染后的
        副作用，放在 effect 中执行（依赖该布尔结论），不在渲染期改状态。宽度未知
        （``None``）时不做收拢，避免启动首帧误关用户已打开的第二槽。
        """

        if dual_drawer_allowed is False and secondary_drawer_ref.current is not None:
            _set_drawer_slots(active_drawer_ref.current, None)

    ft.use_effect(_collapse_secondary_when_narrow, dependencies=[dual_drawer_allowed])

    def _note_nav_intent() -> None:
        """登记一次导航意图（同步递增，供迟到回执判定用户是否已离开）。"""

        nav_intent_seq_ref.current = int(nav_intent_seq_ref.current or 0) + 1

    def _refresh_research() -> None:
        """只读刷新观察层（不停止/取消任何研究）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.refresh)

    def _collapse_research() -> None:
        """只收起观察层：不清空草稿、不停止/取消研究（观察不控制执行）。

        业务导航/快捷键切换都走到这里：顺手只读刷新一次，让其他会话的新决定
        无需手动点刷新即可进入徽标（P1-05 导航补齐；仍不控制任何执行）。
        """

        _close_drawer(DRAWER_RESEARCH)
        _refresh_research()

    def _handle_nav_intent() -> None:
        """导航意图 + 收起观察层（壳层导航副作用统一入口）。"""

        _note_nav_intent()
        _collapse_research()

    # 暴露给 AppLayout 的键盘/深链/导航切换：长期闭包经 holder 取最新实现。
    nav_intent_holder.current = _handle_nav_intent

    def _return_focus_to_toggle() -> None:
        """把焦点还给观察入口按钮（返焦；观察层非模态，不抢占业务导航焦点）。"""
        toggle = research_toggle_holder.current
        page = _get_page()
        if toggle is not None and page is not None:
            page.run_task(toggle.focus)

    def _toggle_research(_e: ft.ControlEvent | None = None) -> None:
        if _drawer_active(DRAWER_RESEARCH):
            _close_drawer(DRAWER_RESEARCH)
            _return_focus_to_toggle()
            return
        _open_drawer(DRAWER_RESEARCH)

    def _close_research_from_panel() -> None:
        """面板关闭按钮：关闭观察层并把焦点还给入口（与切换按钮关闭一致）。"""

        _close_drawer(DRAWER_RESEARCH)
        _return_focus_to_toggle()

    def _load_mcp_scope() -> None:
        """观察层挂载时读取 MCP 服务目录（只读；不连接任何服务）。"""
        page = _get_page()
        if page is not None:
            page.run_task(research_vm.load_mcp_scope)

    def _load_model_selection() -> None:
        """观察层挂载时读取研究场景模型候选与角色选项（只读；不改任何配置）。"""
        page = _get_page()
        if page is not None:
            page.run_task(research_vm.load_model_selection)

    def _select_model(connection_id: str) -> None:
        """选择研究模型连接（异步校验命令；非法选择由 VM 显式拒绝）。"""
        page = _get_page()
        if page is not None and connection_id:
            page.run_task(research_vm.select_model_connection, connection_id)

    def _select_session_model(connection_id: str) -> None:
        """选择本会话模型连接（写入会话键；对新回合生效）。"""
        page = _get_page()
        if page is not None and connection_id:
            page.run_task(research_vm.select_session_model, connection_id)

    def _clear_session_model() -> None:
        """清除会话级模型选择（回到角色/路由默认继承）。"""
        page = _get_page()
        if page is not None:
            page.run_task(research_vm.clear_session_model)

    def _refresh_usage() -> None:
        """刷新本轮/累计费用与五段耗时（只读投影）。"""
        page = _get_page()
        if page is not None:
            page.run_task(research_vm.refresh_usage)

    def _refresh_budget() -> None:
        """重算发送前预算提示（token 计数在 VM 内经 CPU 池执行）。"""
        page = _get_page()
        if page is not None:
            page.run_task(research_vm.refresh_budget_hint)

    def _load_sessions() -> None:
        """观察层挂载时读取会话列表（只读；不创建、不切换会话）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.load_sessions)

    def _open_session(session_id: str) -> None:
        """切换到列表中的精确会话（只读导航；不派发研究）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.open_session, session_id)

    def _create_session() -> None:
        """新建空会话（标题来自列表输入框；不派发研究）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.create_session)

    def _commit_rename() -> None:
        """提交会话改名（CAS 动作；异步调度，事件处理器内不做同步 IO）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.commit_rename)

    def _pin_session(session_id: str) -> None:
        """置顶会话（只改元数据；不改变研究执行）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.pin_session, session_id)

    def _archive_session(session_id: str) -> None:
        """归档会话（只改元数据；不终止执行）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.archive_session, session_id)

    def _toggle_history(_e: ft.ControlEvent | None = None) -> None:
        """展开/收起历史面板；展开时刷新占用摘要并按需读取会话目录（只读）。"""
        _toggle_drawer(DRAWER_HISTORY)

    def _history_search() -> None:
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.run_history_search)

    def _history_load_more() -> None:
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.load_more_history)

    def _history_refresh_usage() -> None:
        research_vm.refresh_history_usage()

    def _history_begin_cleanup() -> None:
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.begin_cleanup)

    def _history_confirm_cleanup() -> None:
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.confirm_cleanup, True)

    def _history_stop_source() -> None:
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.stop_source_use)

    def _toggle_comparison(_e: ft.ControlEvent | None = None) -> None:
        """展开/收起对比面板；展开时只读加载连接目录并同步当前会话。"""

        _toggle_drawer(DRAWER_COMPARISON)

    def _schedule_comparison(command: Any, *args: Any) -> None:
        """异步命令统一经 page.run_task 调度（事件处理器内不做同步 IO，R16）。"""
        page = _get_page()
        if page is not None:
            page.run_task(command, *args)

    def _toggle_workbench(_e: ft.ControlEvent | None = None) -> None:
        """展开/收起研究工作台（纯视图层；不改研究观察层热点文件）。"""
        _toggle_drawer(DRAWER_WORKBENCH)

    def _on_draft_change(decision_id: str, text: str) -> None:
        research_vm.set_answer_draft(decision_id, text)

    def _toggle_observer_option(decision_id: str, header: str, option: str) -> None:
        research_vm.set_decision_option(decision_id, header, option)

    def _set_observer_question_draft(decision_id: str, header: str, text: str) -> None:
        research_vm.set_decision_question_draft(decision_id, header, text)

    def _start_research(request: BusinessResearchRequest, reader: Any | None = None) -> None:
        """业务入口发起准备（异步调度；事件处理器内不做同步 IO，R16）。"""
        page = _get_page()
        if page is not None:
            # N08: 冻结发起时的页面与导航意图序号，回执到达时核对是否已离开。
            page.run_task(
                _prepare_research,
                request,
                reader,
                current_tab_ref.current,
                nav_intent_seq_ref.current or 0,
            )

    async def _prepare_research(
        request: BusinessResearchRequest,
        reader: Any | None,
        origin_tab: int | None,
        nav_seq: int,
    ) -> None:
        """只准备草稿（不发送、不派发）；成功/失败都只改提示，不导航、不重跑业务。

        N08: 回执可能晚于用户导航到达——仅当用户仍停留在发起页且期间无新导航
        意图时才展开观察层；已离开则只留提示，不重开、不改当前页。
        """
        await business_vm.prepare(request, backtest_reader=reader)
        notice_key = business_vm.state.notice_key
        if notice_key is None:
            return
        set_decision_notice(I18n.get(notice_key))
        prepared_session_id = business_vm.state.last_session_id
        if prepared_session_id is None or notice_key not in (NOTICE_DRAFT_PREPARED, NOTICE_DRAFT_EXISTS):
            return
        if (nav_intent_seq_ref.current or 0) != nav_seq or current_tab_ref.current != origin_tab:
            # N08: 用户已离开发起页（或有新的导航意图）：不重开观察层、不代用户导航。
            return
        # 草稿已可见：展开观察层并导航到回执给出的精确会话（不以历史首条代替）
        _open_drawer(DRAWER_RESEARCH)
        await research_vm.open_session(prepared_session_id)

    # 曝光给 AppLayout 的稳定回调（AppLayout 经 use_callback 保持引用稳定）。
    start_research_holder.current = _start_research

    def _toggle_execution(execution_id: str) -> None:
        """只改子任务树展开态（共享 VM 持久化，切页不丢；不控制执行）。"""
        research_vm.toggle_execution(execution_id)

    def _select_execution(execution_id: str | None) -> None:
        """只改观察位置（整会话 / 某执行子树）；不派发、不取消研究。"""
        research_vm.select_execution(execution_id)

    def _control_execution(kind: str, execution_id: str) -> None:
        """提交显式控制命令（暂停/继续/撤回；异步调度，事件处理器不阻塞，R16）。"""
        page = _get_page()
        if page is None or not research_vm.state.available:
            return
        if kind == "pause":
            page.run_task(research_vm.pause_execution, execution_id)
        elif kind == "resume":
            page.run_task(research_vm.resume_execution, execution_id)
        elif kind == "withdraw_queued":
            page.run_task(research_vm.withdraw_execution, execution_id)

    def _retry_execution(execution_id: str, target_node_id: str) -> None:
        """提交单任务重试（服务按持久计划重算精确范围；不在 UI 内计算）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.retry_execution, execution_id, target_node_id)

    def _prompt_control_reason(execution_id: str, kind: str) -> None:
        """进入终止/未知结案的原因输入态（纯展示，不发命令）。"""
        research_vm.prompt_control_reason(execution_id, kind)

    def _control_reason_submit() -> None:
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.submit_control_reason)

    def _load_artifact(artifact_id: str, artifact_version: int, execution_id: str, round_id: str) -> None:
        """按需只读读取成果正文（异步调度，事件处理器内不做同步 IO）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.load_artifact, artifact_id, artifact_version, execution_id, round_id)

    def _load_draft(session_id: str, draft_revision: int) -> None:
        """按卡片绑定的会话/稿版只读读回草稿正文（不发送、不创建研究；R2-I23）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.load_draft, session_id, draft_revision)

    def _send_draft(session_id: str, draft_revision: int) -> None:
        """把草稿载入发送区（正文/模式/冻结资料引用）；真正发送仍由用户点发送。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.prepare_draft_send, session_id, draft_revision)

    def _confirm_preflight() -> None:
        """确认本次外发并发送（资料并入会话草稿后携带冻结引用；逐派发仍重新核权）。"""
        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.confirm_preflight_and_send)

    def _cancel_preflight() -> None:
        if research_vm.state.available:
            research_vm.cancel_preflight()

    def _send_first_question() -> None:
        """首问发送（异步调度；事件处理器内不做同步 IO，R16）。"""

        page = _get_page()
        if page is not None and research_vm.state.composer_available:
            page.run_task(research_vm.send_first_question)

    def _start_confirmed_plan() -> None:
        """开始已审计划（异步调度；零派发时由 VM 如实展示原因）。"""

        page = _get_page()
        if page is not None and research_vm.state.composer_available:
            page.run_task(research_vm.start_confirmed_plan)

    # --- 研究资料（添加资料 / 并入既有研究 / 草稿转移） ---
    def _pick_materials() -> None:
        """打开文件选择并读入候选资料（异步调度；文件读取经 IO 池，R16）。"""

        page = _get_page()
        if page is None or not research_vm.state.available:
            return
        page.run_task(_pick_materials_async)

    async def _pick_materials_async() -> None:
        services = get_app_services()
        if services is None:
            return
        try:
            picked = await services.file_picker.pick_files(
                dialog_title=I18n.get("agent_research_materials_add"),
                allow_multiple=True,
                with_data=True,
            )
        except Exception:
            return
        candidates: list[MaterialCandidate] = []
        for picked_file in picked:
            # 原生选择已在 with_data=True 下读入字节；缺失则如实留空 → VM 拒绝并给原因码。
            candidates.append(MaterialCandidate(kind="file", display_name=picked_file.name, data=picked_file.bytes))
        research_vm.attach_materials(candidates)

    def _remove_material(key: str) -> None:
        research_vm.remove_material(key)

    def _add_materials_to_session() -> None:
        """并入目标会话既有草稿（只保存、不发送；能力/目标缺失由 VM 如实报码）。"""

        page = _get_page()
        if page is not None and research_vm.state.materials_transfer_available:
            page.run_task(research_vm.add_materials_to_existing_session)

    def _transfer_draft() -> None:
        """把资料包作为草稿转移到目标会话（不发送；失败如实报码）。"""
        page = _get_page()
        if page is not None and research_vm.state.materials_transfer_available:
            page.run_task(research_vm.transfer_draft_to_target)

    # --- 消息修订 / 分支 / 局部复制 ---
    def _submit_edited_message() -> None:
        """修订重发（异步调度；先 REVISE 校验再以修订声明受理，R16/R2）。"""

        page = _get_page()
        if page is not None:
            page.run_task(research_vm.submit_edit_message)

    def _branch_from_message(message_id: str) -> None:
        """从前缀新建研究分支并就位该分支（异步调度；能力缺失由 VM 报原因码）。"""

        page = _get_page()
        if page is not None:
            page.run_task(research_vm.branch_from_message, message_id)

    message_handlers = MessageActionHandlers(
        on_begin_edit=research_vm.begin_edit_message,
        on_edit_text=research_vm.set_edit_text,
        on_submit_edit=_submit_edited_message,
        on_cancel_edit=research_vm.cancel_edit_message,
        on_branch=_branch_from_message,
        on_selection=research_vm.set_copy_toolbar,
        on_copy=research_vm.copy_toolbar_text,
        on_copy_summary=research_vm.copy_toolbar_summary,
        on_copy_done=research_vm.note_message_copy_done,
        on_copy_failed=research_vm.note_message_copy_failed,
    )

    def _submit_decision(decision_id: str, execution_id: str, round_id: str) -> None:
        """统一决定提交入口（旧 Dialog 打开/他人占用时拒绝，不排队、不伪造）。

        ``execution_id`` / ``round_id`` 来自界面呈现的决定投影：提交绑定到用户
        实际看到的那一轮研究，VM 与 DAO 会复核归属，过期视图不会误答。
        """
        page = _get_page()
        if page is None:
            return
        refusal = submit_decision(
            page=page,
            vm=research_vm,
            owner="research_observer",
            decision_id=decision_id,
            execution_id=execution_id,
            round_id=round_id,
        )
        set_decision_notice(I18n.get(refusal) if refusal is not None else None)

    def _retry_delivery(decision_id: str) -> None:
        """按原答复命令重试交付（不新建答复；异步调度，事件处理器内不做同步 IO）。"""

        page = _get_page()
        if page is not None and research_vm.state.available:
            page.run_task(research_vm.retry_delivery, decision_id)

    # --- W-07: 统一决定界面命令（全部经仲裁层；不排队、不抢焦点） ---
    def _refresh_decisions() -> None:
        """只读刷新跨会话待处理（不触碰执行状态）。"""

        page = _get_page()
        if page is not None and decision_vm.state.available:
            page.run_task(decision_vm.refresh)

    def _toggle_decision_center(_e: ft.ControlEvent | None = None) -> None:
        """打开/关闭统一决定面板（用户显式点击；新事项不自动弹出）。"""

        _toggle_drawer(DRAWER_DECISION)

    def _submit_center_action(decision_id: str, action: Any) -> None:
        """统一决定界面的写入动作：单槽仲裁 → 事件循环任务内执行一次。"""

        page = _get_page()
        if page is None:
            return
        item = decision_vm.state.item_by_id(decision_id)
        if item is None:
            # 决定已移出待处理列表：不绕过单槽/模态仲裁执行远端写，如实提示过期。
            decision_vm.report_refusal(NOTICE_STALE)
            return
        refusal = submit_arbitrated_action(
            page=page,
            owner="decision_center",
            decision_id=decision_id,
            execution_id=item.execution_id,
            round_id=item.round_id,
            action=action,
        )
        if refusal is not None:
            decision_vm.report_refusal(refusal)

    def _allow_decision(decision_id: str) -> None:
        _submit_center_action(decision_id, lambda: decision_vm.allow(decision_id))

    def _deny_decision(decision_id: str) -> None:
        _submit_center_action(decision_id, lambda: decision_vm.deny(decision_id))

    def _answer_decision(decision_id: str) -> None:
        _submit_center_action(decision_id, lambda: decision_vm.submit_answer(decision_id))

    def _toggle_decision_option(decision_id: str, header: str, option: str) -> None:
        decision_vm.set_decision_option(decision_id, header, option)

    def _set_decision_question_draft(decision_id: str, header: str, text: str) -> None:
        decision_vm.set_decision_question_draft(decision_id, header, text)

    def _defer_decision(decision_id: str) -> None:
        """「稍后」只降噪，不写服务、不移出待处理（期限不变）。"""

        decision_vm.defer(decision_id)

    def _retry_center_delivery(decision_id: str) -> None:
        _submit_center_action(decision_id, lambda: decision_vm.retry_delivery(decision_id))

    def _load_authorization_scope(decision_id: str) -> None:
        """按需只读加载授权范围（许可状态/版本；不触碰执行）。"""

        page = _get_page()
        if page is not None:
            page.run_task(decision_vm.load_authorization_detail, decision_id)

    def _revoke_authorization(decision_id: str) -> None:
        _submit_center_action(decision_id, lambda: decision_vm.revoke(decision_id))

    def _locate_source_session(session_id: str) -> None:
        """提醒定位：切到源会话（用户显式点击；不自动跳转、不抢焦点）。"""

        if not session_id:
            return
        _open_drawer(DRAWER_RESEARCH)
        _open_session(session_id)

    # --- W-07: 统一决定界面的跨页提醒（只读轮询 + 非抢焦点读屏公告） ---
    decision_poll_holder: Any = ft.use_ref(None)
    decision_announce_service: Any = ft.use_ref(None)

    def _setup_decision_poll() -> None:
        """挂载即只读刷新；运行期低频轮询让其他页也能收到新待处理（不抢焦点）。"""

        _refresh_decisions()
        if not decision_vm.state.available:
            return
        page = _get_page()
        if page is None:
            return

        async def _tick() -> None:
            try:
                while True:
                    await asyncio.sleep(DECISION_CENTER_POLL_SECONDS)
                    await decision_vm.refresh()
            except asyncio.CancelledError:
                raise  # R2: 取消必须传播

        decision_poll_holder.current = page.run_task(_tick)

    def _cleanup_decision_poll() -> None:
        task = decision_poll_holder.current
        decision_poll_holder.current = None
        cancel = getattr(task, "cancel", None)
        if callable(cancel):
            cancel()

    def _sync_decision_badge() -> None:
        """待处理决定数同步到导航角标（与业务任务运行数分列，不混淆）。"""

        nav_badge_vm.set_pending_decisions(decision_vm.state.pending_count)

    def _announce_decision_change() -> None:
        """新增/解除阻塞时经平台语义服务礼仪式播报（不抢焦点、不弹窗）。"""
        announcement = decision_vm.state.announcement
        if announcement is None:
            return
        page = _get_page()
        if page is None:
            return
        service = decision_announce_service.current
        if service is None:
            service = ft.SemanticsService()
            decision_announce_service.current = service
        text = I18n.get(announcement.key).format(**dict(announcement.params))
        page.run_task(service.announce_message, text)

    ft.use_effect(_setup_decision_poll, dependencies=[decision_state.available], cleanup=_cleanup_decision_poll)
    ft.use_effect(_sync_decision_badge, dependencies=[decision_state.pending_count])
    ft.use_effect(_announce_decision_change, dependencies=[decision_state.announcement_seq])

    # --- F-08: 观察层实时同步（持久事件订阅）---
    # 观察层打开且已有会话时订阅 ``observe_session``（持久事件，非 F-02 的进程内展示流），
    # 收到事件即节流触发只读 refresh，把执行推进/成果落库/新审批同步到 UI（≤300ms）；
    # 关闭抽屉或切会话即退订（cleanup 取消任务并关闭迭代器）。无会话时零副作用。
    live_watch_holder: Any = ft.use_ref(None)
    live_watch_session = _live_watch_session_id(
        drawer_visible=_drawer_visible(DRAWER_RESEARCH),
        session_id=research_state.session_id,
    )

    def _setup_live_sync() -> None:
        page = _get_page()
        live_watch_holder.current = _start_live_watch(
            session_id=live_watch_session,
            vm_available=research_vm.state.available,
            page=page,
            research_vm=research_vm,
            decision_available=decision_state.available,
            decision_refresh=lambda: page.run_task(decision_vm.refresh) if page is not None else None,
        )

    def _cleanup_live_sync() -> None:
        _cancel_live_watch(live_watch_holder.current)
        live_watch_holder.current = None

    ft.use_effect(_setup_live_sync, dependencies=[live_watch_session], cleanup=_cleanup_live_sync)

    # --- F-08: 窗口返焦追平（观察层打开时 focus → catch_up）---
    # 链式保留应用层已有的 window.on_event（关闭确认等），仅追加 FOCUS 分支；
    # 切回窗口时以持久事件水位 + 会话快照追平，避免停在失焦前的旧状态。
    window_event_prev_holder: Any = ft.use_ref(None)
    window_page_holder: Any = ft.use_ref(None)

    def _setup_window_focus() -> None:
        page = _get_page()
        window_page_holder.current = page
        window_event_prev_holder.current = _install_window_focus_handler(
            page=page,
            drawer_visible=lambda: _drawer_visible(DRAWER_RESEARCH),
            vm_available=lambda: research_vm.state.available,
            request_catch_up=lambda: page.run_task(research_vm.catch_up) if page is not None else None,
        )

    def _cleanup_window_focus() -> None:
        # 用 setup 时捕获的 page 恢复：cleanup 阶段 ft.context.page 可能不可用。
        _restore_window_event_handler(page=window_page_holder.current, previous=window_event_prev_holder.current)
        window_page_holder.current = None
        window_event_prev_holder.current = None

    ft.use_effect(_setup_window_focus, dependencies=[], cleanup=_cleanup_window_focus)

    # --- 渲染 ---
    def _on_nav_change_with_intent(e: ft.ControlEvent) -> None:
        """业务导航：先收起观察层并登记意图，再交给 AppLayout 切页。"""

        _handle_nav_intent()
        on_nav_change(e)

    primary_slot, secondary_slot = _drawer_slots()
    if not _dual_drawers_allowed():
        secondary_slot = None
    open_drawers = [kind for kind in (primary_slot, secondary_slot) if kind is not None]
    drawer_width = (
        DRAWER_WIDTH_WIDE
        if len(open_drawers) == 1 and _effective_viewport_width() >= DUAL_DRAWER_MIN_WIDTH
        else DRAWER_WIDTH_STANDARD
    )

    nav_rail = NavRailShell(
        current_tab=current_tab,
        nav_badge_vm=nav_badge_vm,
        on_nav_change=_on_nav_change_with_intent,
        research_open=_drawer_visible(DRAWER_RESEARCH),
        comparison_open=_drawer_visible(DRAWER_COMPARISON),
        workbench_open=_drawer_visible(DRAWER_WORKBENCH),
        decision_open=_drawer_visible(DRAWER_DECISION),
        on_toggle_research=_toggle_research,
        on_toggle_comparison=_toggle_comparison,
        on_toggle_workbench=_toggle_workbench,
        on_toggle_decision=_toggle_decision_center,
        research_toggle_holder=research_toggle_holder,
        nav_toggle_holder=nav_toggle_holder,
    )

    # P02: 非模态研究观察层（展开时占用右侧公共区；业务页仍常驻，不销毁现场）
    # R2-I06: 准备结果的显式提示（来源失效/重复发起都保留原稿，只改提示不伪装）
    business_notice_text = I18n.get(business_state.notice_key) if business_state.notice_key else None

    def _build_drawer_panel(kind: str) -> ft.Control | None:
        if kind == DRAWER_RESEARCH:
            return ResearchObserverPanel(
                state=research_state,
                slices=research_vm.slices,
                notice=business_notice_text or decision_notice,
                width=drawer_width,
                on_close=_close_research_from_panel,
                on_refresh=_refresh_research,
                on_draft_change=_on_draft_change,
                on_submit=_submit_decision,
                on_option_toggle=_toggle_observer_option,
                on_question_draft_change=_set_observer_question_draft,
                on_toggle_execution=_toggle_execution,
                on_select_execution=_select_execution,
                on_load_artifact=_load_artifact,
                on_load_draft=_load_draft,
                on_send_draft=_send_draft,
                on_confirm_preflight=_confirm_preflight,
                on_cancel_preflight=_cancel_preflight,
                on_toggle_artifact_selection=research_vm.toggle_artifact_selection,
                on_select_all_artifacts=research_vm.select_all_artifacts,
                on_clear_artifact_selection=research_vm.clear_artifact_selection,
                on_artifact_format_change=research_vm.set_artifact_export_format,
                on_artifact_target_path_change=research_vm.set_artifact_export_target_path,
                on_preview_artifact=research_vm.preview_selected_artifact,
                on_copy_artifacts=research_vm.copy_selected_artifacts,
                on_artifact_copy_done=research_vm.confirm_artifact_copy,
                on_artifact_copy_failed=research_vm.note_artifact_copy_failed,
                on_request_export=research_vm.request_selected_export,
                on_confirm_export=research_vm.confirm_selected_export,
                on_cancel_export=research_vm.cancel_selected_export,
                on_request_custom_table_export=research_vm.request_custom_table_export,
                on_confirm_custom_table_export=research_vm.confirm_custom_table_export,
                on_cancel_custom_table_export=research_vm.cancel_custom_table_export,
                on_composer_text=research_vm.set_composer_text,
                on_composer_mode=research_vm.set_composer_mode,
                on_toggle_compact=lambda: research_vm.set_composer_compact(not research_vm.state.composer_compact_next),
                on_compact_focus_change=research_vm.set_composer_compact_focus,
                on_send=_send_first_question,
                on_start_plan=_start_confirmed_plan,
                plan_edit_handlers=PlanEditHandlers(
                    on_begin_edit=research_vm.begin_plan_edit,
                    on_content_change=lambda index, text: research_vm.update_plan_edit_step(index, content=text),
                    on_depends_change=lambda index, text: research_vm.update_plan_edit_step(index, depends_text=text),
                    on_add_step=research_vm.add_plan_edit_step,
                    on_remove_step=research_vm.remove_plan_edit_step,
                    on_save=research_vm.save_plan_edit,
                    on_cancel=research_vm.cancel_plan_edit,
                ),
                message_handlers=message_handlers,
                on_retry_delivery=_retry_delivery,
                on_toggle_mcp_scope=research_vm.toggle_mcp_scope,
                on_load_mcp_scope=_load_mcp_scope,
                on_select_model=_select_model,
                on_select_session_model=_select_session_model,
                on_clear_session_model=_clear_session_model,
                on_select_role=research_vm.select_role,
                on_toggle_deep_review=research_vm.toggle_deep_review,
                on_toggle_role_skill=research_vm.toggle_role_skill,
                on_add_materials=_pick_materials,
                on_remove_material=_remove_material,
                on_select_material_target=research_vm.select_materials_target,
                on_add_materials_to_session=_add_materials_to_session,
                on_transfer_draft=_transfer_draft,
                on_load_model_selection=_load_model_selection,
                on_refresh_usage=_refresh_usage,
                on_refresh_budget=_refresh_budget,
                on_load_sessions=_load_sessions,
                on_open_session=_open_session,
                on_new_session_title=research_vm.set_new_session_title,
                on_create_session=_create_session,
                on_begin_rename=research_vm.begin_rename,
                on_rename_text=research_vm.set_rename_text,
                on_commit_rename=_commit_rename,
                on_cancel_rename=research_vm.cancel_rename,
                on_pin_session=_pin_session,
                on_archive_session=_archive_session,
                control_actions=research_vm.control_actions,
                on_control_execution=_control_execution,
                on_retry_execution=_retry_execution,
                on_prompt_control_reason=_prompt_control_reason,
                on_control_reason_change=research_vm.update_control_reason,
                on_control_reason_submit=_control_reason_submit,
                on_control_reason_cancel=research_vm.cancel_control_reason,
            )
        if kind == DRAWER_WORKBENCH:
            return WorkbenchPanel(
                state=workbench_source_state,
                workbench_state=workbench_state,
                width=drawer_width,
                on_close=lambda: _close_drawer(DRAWER_WORKBENCH),
                on_perspective=workbench_vm.set_perspective,
                on_overview_query=workbench_vm.set_overview_query,
                on_select_evidence=lambda row_id: workbench_vm.select_evidence(row_id),
                on_command=lambda: workbench_vm.insert_query_token("/"),
                on_reference=lambda: workbench_vm.insert_query_token("@"),
                on_skill=lambda: workbench_vm.insert_query_token("@skill"),
                on_mcp=lambda: workbench_vm.insert_query_token("@mcp"),
                on_query_candidate=workbench_vm.select_query_candidate,
            )
        if kind == DRAWER_COMPARISON:
            return ResearchComparisonPanel(
                state=comparison_state,
                width=drawer_width,
                on_close=lambda: _close_drawer(DRAWER_COMPARISON),
                on_lane=comparison_vm.set_lane,
                on_text=comparison_vm.set_text,
                on_mode=comparison_vm.set_mode,
                on_view_mode=comparison_vm.set_view_mode,
                on_submit=lambda: _schedule_comparison(comparison_vm.submit),
                on_refresh=lambda: _schedule_comparison(comparison_vm.refresh),
                on_retry_lane=lambda lane_ref: _schedule_comparison(comparison_vm.retry_lane, lane_ref),
                on_expand_body=lambda lane_ref: _schedule_comparison(comparison_vm.expand_lane_body, lane_ref),
                on_collapse_body=comparison_vm.collapse_lane_body,
                on_stop=lambda: _schedule_comparison(comparison_vm.stop_group),
                on_mcp_disconnect=comparison_vm.report_shared_mcp_disconnect,
            )
        if kind == DRAWER_DECISION:
            return build_decision_center_panel(
                decision_state,
                width=drawer_width,
                on_close=lambda: _close_drawer(DRAWER_DECISION),
                on_refresh=_refresh_decisions,
                on_allow=_allow_decision,
                on_deny=_deny_decision,
                on_defer=_defer_decision,
                on_submit_answer=_answer_decision,
                on_draft_change=decision_vm.set_answer_draft,
                on_option_toggle=_toggle_decision_option,
                on_question_draft_change=_set_decision_question_draft,
                on_retry_delivery=_retry_center_delivery,
                on_load_detail=_load_authorization_scope,
                on_revoke=_revoke_authorization,
                on_locate=_locate_source_session,
                on_dismiss_reminder=decision_vm.dismiss_reminder,
            )
        if kind == DRAWER_HISTORY:
            return ResearchHistoryPanel(
                state=research_state,
                width=drawer_width,
                on_close=lambda: _close_drawer(DRAWER_HISTORY),
                on_query_text=research_vm.set_history_query,
                on_scope_filter=research_vm.set_history_scope_filter,
                on_status_filter=research_vm.set_session_status_filter,
                on_search=_history_search,
                on_load_more=_history_load_more,
                on_refresh_usage=_history_refresh_usage,
                on_open_session=_open_session,
                on_begin_cleanup=_history_begin_cleanup,
                on_confirm_cleanup=_history_confirm_cleanup,
                on_cancel_cleanup=research_vm.cancel_cleanup,
                on_stop_source_id=research_vm.set_stop_source_id,
                on_stop_source_version=research_vm.set_stop_source_version,
                on_stop_using=_history_stop_source,
            )
        return None

    drawer_panels: list[ft.Control] = [
        panel for panel in (_build_drawer_panel(kind) for kind in open_drawers) if panel is not None
    ]

    body_controls: list[ft.Control] = [nav_rail, ft.VerticalDivider(width=1), body, *drawer_panels]
    body_region = ft.Container(
        content=ft.Row(safe_controls(body_controls), expand=True),
        expand=True,
    )

    # 观察层收起时提示不得留在关着的面板内：失败/来源失效等结果在壳层可见。
    shell_notice = (
        ft.Container(
            content=ft.Row(
                [
                    ft.Text(
                        decision_notice,
                        size=AppStyles.FONT_SIZE_BODY_SM,
                        color=AppColors.TEXT_PRIMARY,
                        expand=True,
                    ),
                    ft.IconButton(
                        icon=ft.Icons.CLOSE,
                        icon_size=AppStyles.FONT_SIZE_BODY_SM,
                        tooltip=I18n.get("common_close"),
                        on_click=safe_on_click(lambda _e: set_decision_notice(None)),
                    ),
                ],
                spacing=AppStyles.SPACING_SM,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.Padding.symmetric(horizontal=AppStyles.SPACING_MD, vertical=AppStyles.SPACING_XS),
            bgcolor=AppColors.SURFACE,
            border=ft.Border(top=ft.BorderSide(1, AppColors.BORDER)),
        )
        if decision_notice and not _drawer_active(DRAWER_RESEARCH)
        else None
    )

    # MINOR-10: 状态栏由 Stack overlay 改为 Column 真实布局行 —— 状态栏占据自身
    # 高度, body 区域自动让出底部空间, 任意视口 (含 1280x672) 下分页栏 / 结果表底部
    # 均不会被状态栏遮挡 (原 overlay 方案会覆盖 body 底部约 29px)。
    return ft.Container(
        content=ft.Column(
            [
                body_region,
                *([shell_notice] if shell_notice is not None else []),
                StatusBarShell(
                    research_vm=research_vm,
                    on_toggle_decision=_toggle_decision_center,
                    on_toggle_history=_toggle_history,
                ),
            ],
            spacing=0,
            expand=True,
            # MINOR-10: STRETCH 保证两行均撑满宽度 (Flet Column 默认 START 只给
            # 子控件固有宽度, 与 data_view.py 经验一致), 保持原 Stack 全宽表现。
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        ),
        expand=True,
    )


@ft.component
def AppLayout(agent_wiring: Any | None = None) -> ft.Container:
    """主应用布局 (声明式).

    CLAUDE.md §3.2 MVVM + §3.3 声明式 UI:
    - i18n/theme 通过 ``ft.use_state(*.get_observable_state)`` 自动重渲染
    - 状态驱动: current_tab 用 ``use_state`` (纯 UI 状态, YAGNI 不建 VM)
    - page 访问: ``ft.context.page`` (try/except 守卫), 不持有 page 引用
    - 子视图直接函数调用消费 (无 use_ref cache), 每次重渲染重新构造
    - 异步任务: ``page.run_task`` 调度; R2 CancelledError 必须 raise

    P1-01（检视）: 状态源下沉 + 渲染防火墙。
    - 壳层局部状态（导航折叠/角标、外发计数、研究/对比/工作台/决定抽屉）下沉到
      ``NavRailShell`` / ``StatusBarShell`` / ``AgentDrawersHost``，变更只重渲染局部；
    - 7 个常驻视图经 ``ft.memo`` 包裹，props 不变时跳过重渲染；
    - ``start_research`` 经 ``ft.use_callback(dependencies=[])`` 保持引用稳定，
      避免每次壳层渲染产生新回调击穿 memo。
    """
    # --- Subscribe to i18n + theme changes (auto-rerender) ---
    ft.use_state(get_observable_state)
    ft.use_state(AppColors.get_observable_state)

    # --- Pure UI state ---
    current_tab, set_current_tab = ft.use_state(NavTabs.MARKET)
    # APP-F1: current_tab 跨渲染镜像 ref —— use_effect(dependencies=[]) 的长期订阅
    # 闭包 (_on_navigate → _apply_navigate) 与防抖协程 (_do_tab_switch) 捕获的是
    # 挂载时 state 快照, 同页判断读闭包 current_tab 会拿到 stale 值 (先切走再导航
    # 回初始 tab 被误判 same-tab 吞掉)。经 use_ref 每渲染同步最新 tab, 长期闭包
    # 只读 ref 不读 stale state (与 shortcut_dispatch_holder / navigate_page_holder
    # 的跨 effect 引用惯例一致)。ref 统一存 int, 避免枚举/整型混比歧义。
    current_tab_ref: Any = ft.use_ref(None)
    # 每渲染同步 (hook 体内赋值, 与 nav_toggle_holder.current = collapse_btn 同款);
    # 兜底覆盖 ref 初始化与其他潜在 state 写入路径, 保证 ref 与 state 渲染值一致。
    current_tab_ref.current = int(current_tab)
    # UX-01 导航深链: settings 子页请求 (subtab_key, seq), seq 递增使重复深链可重触发
    settings_subtab_request: tuple[str, int] | None = None
    settings_subtab_request, set_settings_subtab_request = ft.use_state(settings_subtab_request)
    # UX-04 导航深链: screener 股票代码过滤请求 (code, seq), seq 递增使重复深链可重触发
    screener_stock_request: tuple[str, int] | None = None
    screener_stock_request, set_screener_stock_request = ft.use_state(screener_stock_request)
    # 成果卡深链: 关注页「查看当前个股」请求 (code, seq), seq 递增使重复深链可重触发
    watchlist_stock_request: tuple[str, int] | None = None
    watchlist_stock_request, set_watchlist_stock_request = ft.use_state(watchlist_stock_request)
    # F13 常驻回测页透传: 回测导航请求序号 (单调递增), seq 变化使「已挂载/同 tab」的
    # 回测页仍触发现有 pending prefill 消费 (函数式更新防订阅时闭包 stale 快照)
    backtest_prefill_request: int | None = None
    backtest_prefill_request, set_backtest_prefill_request = ft.use_state(backtest_prefill_request)

    # N08: 导航意图序号 —— 业务导航 / 快捷键切页 / 深链导航同步递增；建稿回执
    # 迟到时据此核对用户是否已离开发起页，不据过期操作重开观察层。
    nav_intent_seq_ref: Any = ft.use_ref(None)
    if nav_intent_seq_ref.current is None:
        nav_intent_seq_ref.current = 0
    # 壳层导航副作用（收起观察层 + 导航意图）与 start_research 的跨组件桥：
    # 长期闭包（键盘 / pubsub / 视图回调）经 holder 取壳层最新实现。
    nav_intent_holder: Any = ft.use_ref(None)
    start_research_holder: Any = ft.use_ref(None)
    research_toggle_holder: Any = ft.use_ref(None)
    nav_toggle_holder: Any = ft.use_ref(None)

    # --- Tab 切换 (P2-07: 立即切换, 取消 50ms 防抖) ---
    def _do_tab_switch(new_tab: int) -> None:
        # APP-F1: 同页判断读 ref 最新值, 不读闭包捕获的 stale current_tab
        # (订阅闭包/旧渲染闭包捕获的是挂载时快照, 先切走再切回会被误判 same-tab 吞掉)
        if new_tab != current_tab_ref.current:
            tab_name = NavTabs(new_tab).name.lower()
            UILogger.log_action("AppLayout", "Navigate", f"tab={tab_name}")
            set_current_tab(NavTabs(new_tab))
            # APP-F1: set 后立即同步 ref —— 重渲染调度存在延迟窗口, 窗口内
            # 后续切页调用读 ref 须拿到最新值, 保证「快速连续点击最后一次生效」
            current_tab_ref.current = new_tab

    def _on_nav_change(e: ft.ControlEvent) -> None:
        # P02: 业务导航（含当前业务项）的收起观察层 / 导航意图已由 Host 处理
        selected = get_control_attr(e.control, ft.NavigationRail, "selected_index")
        if selected == int(current_tab):
            return
        if _get_page() is None:
            return
        _do_tab_switch(selected)

    # --- MINOR-10 键盘快捷键: Ctrl+1..7 切页 / Ctrl+F 聚焦导航栏 ---
    # holder 持有「每渲染刷新的最新动作分派器」与「导航栏切换按钮」引用:
    # use_effect(dependencies=[]) 只在挂载时执行一次, 其闭包捕获挂载时快照;
    # 经 holder 每渲染刷新引用, 键盘回调始终派发到最新闭包 (避免 stale current_tab)。
    shortcut_dispatch_holder: Any = ft.use_ref(None)
    # holder 持有安装时的 page: cleanup 阶段 ft.context.page 不可用时不漏清键盘回调
    keyboard_page_holder: Any = ft.use_ref(None)

    def _dispatch_shortcut(action: str) -> None:
        """执行 shell 级快捷键动作 (每次渲染重建, 闭包捕获最新 state / 控件)。"""
        page = _get_page()
        if page is None:
            return
        if action.startswith(SHORTCUT_TAB_PREFIX):
            # P02: Ctrl+1—7（含当前业务项）只收起观察层，不清稿、不控制执行
            handler = nav_intent_holder.current
            if handler is not None:
                handler()
            target = int(action[len(SHORTCUT_TAB_PREFIX) :])
            _do_tab_switch(target)
        elif action == SHORTCUT_FOCUS_NAV:
            toggle = nav_toggle_holder.current
            if toggle is not None:
                UILogger.log_action("AppLayout", "Shortcut", "focus_nav")
                page.run_task(toggle.focus)

    # 每渲染刷新分派器引用 (键盘回调经 holder 取最新闭包)
    shortcut_dispatch_holder.current = _dispatch_shortcut

    def _on_keyboard(e: ft.KeyboardEvent) -> None:
        """Page 级键盘回调: 解析快捷键后派发到最新分派器。"""
        action = _resolve_shortcut(e)
        if action is None:
            return
        dispatch = shortcut_dispatch_holder.current
        if dispatch is not None:
            dispatch(action)

    def _setup_keyboard() -> None:
        page = _get_page()
        if page is None:
            return
        keyboard_page_holder.current = page
        page.on_keyboard_event = _on_keyboard
        page.schedule_update()

    def _cleanup_keyboard() -> None:
        page = keyboard_page_holder.current
        keyboard_page_holder.current = None
        if page is not None:
            page.on_keyboard_event = None
            page.schedule_update()

    ft.use_effect(_setup_keyboard, dependencies=[], cleanup=_cleanup_keyboard)

    # NOTE(lazy): 「刷新」(F5/Ctrl+R) 快捷键未接线. ceiling: shell 层无「无破坏性全局
    # 刷新」原语 —— 复用 cache_cleared 信号会误清空首页状态, 重挂载当前页会取消运行中的
    # 回测 (BacktestViewModel.dispose → cancel_backtest). upgrade: 各子视图暴露统一 reload
    # 命令后接线 (需改动 ui/views/**, 超出 MINOR-10 文件白名单).

    # --- PubSub 导航订阅 (P1-3 批次 2 #55): home_view ErrorState CTA 通过 TOPIC_NAVIGATE 广播 ---

    # holder 持有订阅时捕获的 page 引用: Flet PubSubHub 对 sync handler 经
    # ThreadPoolExecutor 分发 (生产入口恒配 executor), 回调在池线程执行,
    # ContextVar (ft.context.page) 不跨线程传播 → 池线程内 _get_page() 恒为 None,
    # 且池线程内禁止直接调用 hook state setter (setter → _schedule_update →
    # context.page 抛 RuntimeError, 即 F07-FULLMOUNT-1)。
    # 经 holder 取订阅时的 page + page.run_task 调度, 把上下文依赖段 (_apply_navigate)
    # 送回事件循环 task 执行 (与 shortcut_dispatch_holder 的跨 effect 引用传递惯例一致)。
    navigate_page_holder: Any = ft.use_ref(None)

    async def _apply_navigate(target_tab: int, subtab: str | None) -> None:
        """TOPIC_NAVIGATE 上下文依赖段: hook setter 分派 + 切页 (事件循环 task 中执行).

        由 _on_navigate 经 page.run_task 调度, 本协程运行在事件循环上且
        ft.context.page 可用, hook state setter (→ _schedule_update →
        context.page) 才能安全执行 (F07-FULLMOUNT-1)。

        Args:
            target_tab: 目标 NavTabs 的 int 值。
            subtab: 深链 subtab 段 (settings=子页 key / screener=股票代码 /
                watchlist=个股代码), 无深链时为 None。

        Note:
            本协程闭包捕获的是订阅时 (use_effect(dependencies=[]) 只执行一次)
            的 state 快照 → 同页判断禁止读闭包 current_tab (stale, 会把「先切走
            再导航回初始 tab」误判 same-tab 吞掉), 须经 current_tab_ref 读最新
            值 (APP-F1); state 写入保持函数式更新。
        """
        # 业务导航（含深链）一律先收起观察层：不清稿、不停止/取消研究
        handler = nav_intent_holder.current
        if handler is not None:
            handler()
        # F13: 每次 backtest 导航递增透传请求序号 (函数式更新, 防闭包 stale 快照)。
        # 置于 same-tab 早返回之前 —— 即使回测页已挂载或当前 tab 相同, 新序号仍触发
        # BacktestView 消费 pending prefill (常驻页不重新 mount, 仅靠序号驱动)。
        if target_tab == int(NavTabs.BACKTEST):
            set_backtest_prefill_request(lambda old: (old + 1) if old is not None else 1)
        # UX-01/UX-04: 深链 subtab 分派 (settings=子页 key / screener=股票代码);
        # 未知/越页子页降级为切主 tab (不吞导航)
        subtab_handled = False
        if subtab is not None and target_tab == int(NavTabs.SETTINGS):
            if subtab in SETTINGS_SUBTAB_INDEX:
                # 函数式更新: 读取 hook.value 动态值递增 seq, 防闭包 stale 快照
                set_settings_subtab_request(lambda old: (subtab, (old[1] + 1) if old else 1))
                subtab_handled = True
            # settings 未知子页 → 落入下方 warning 降级
        elif subtab is not None and target_tab == int(NavTabs.SCREENER):
            # UX-04: screener 段语义 = 股票代码 (任意非空字符串, 无白名单)
            set_screener_stock_request(lambda old: (subtab, (old[1] + 1) if old else 1))
            subtab_handled = True
        elif subtab is not None and target_tab == int(NavTabs.WATCHLIST):
            # 成果卡「查看当前个股」: 关注页按代码打开当前资料 (代码消费端 upper 归一)
            set_watchlist_stock_request(lambda old: (subtab, (old[1] + 1) if old else 1))
            subtab_handled = True
        if subtab is not None and not subtab_handled:
            logger.warning(
                "[AppLayout] Unknown subtab %r for tab %s, fallback to main tab",
                subtab,
                NavTabs(target_tab).name.lower(),
            )
            subtab = None
        # APP-F1: 同页判断读 ref 最新值, 不读订阅闭包捕获的 stale current_tab ——
        # 旧实现与挂载时 MARKET 快照比较, 先切走再导航回初始 tab 被误判 same-tab 吞掉
        if target_tab == current_tab_ref.current:
            # same-tab: 深链/透传请求已先行 set (见上), 不重复切页/日志
            return
        _do_tab_switch(target_tab)

    def _on_navigate(topic: str, message: str) -> None:
        """TOPIC_NAVIGATE 事件处理: 解析导航消息并调度切页 (UX-01 深链协议).

        消息格式: "<tab>" 或 "<tab>:<subtab>" (subtab 段语义由目标 tab 定义:
        settings = 子页 key 白名单, screener = 股票代码任意非空段 UX-04,
        watchlist = 个股代码任意非空段)。
        未知子页降级为切主 tab, 不吞导航; 格式非法整体忽略。

        Note:
            本 handler 是订阅时闭包 (use_effect(dependencies=[]) 只执行一次)。
            Flet PubSubHub 对 sync handler 经 ThreadPoolExecutor 分发 (生产入口
            恒配 executor), 本函数运行在池线程 —— ft.context.page 不可用
            (ContextVar 不跨线程传播), 因此此处只做纯解析 (无 context 依赖),
            上下文依赖段 (hook state setter / 切页) 一律经 page.run_task 调度到
            _apply_navigate 在事件循环 task 中执行 (F07-FULLMOUNT-1)。
            page 引用经 navigate_page_holder 取订阅时快照, 不依赖执行线程。
        """
        if topic != TOPIC_NAVIGATE:
            return
        tab_name, subtab = _parse_navigate_message(message)
        if not tab_name:
            logger.warning("[AppLayout] Invalid navigation message format: %s", message)
            return
        try:
            target_tab = NavTabs[tab_name.upper()]
        except KeyError:
            logger.warning("[AppLayout] Unknown navigation target: %s", message)
            return
        page = navigate_page_holder.current
        if page is None:
            return
        page.run_task(_apply_navigate, int(target_tab), subtab)

    def _setup_navigate() -> None:
        page = _get_page()
        if page is None:
            return
        navigate_page_holder.current = page
        page.pubsub.subscribe_topic(TOPIC_NAVIGATE, _on_navigate)

    def _cleanup_navigate() -> None:
        # 用订阅时捕获的 page 退订: cleanup 阶段 ft.context.page 可能不可用,
        # 仅靠 _get_page() 会漏退订, 使 handler 残留在 PubSubHub。
        page = navigate_page_holder.current
        navigate_page_holder.current = None
        if page is not None:
            page.pubsub.unsubscribe_topic(TOPIC_NAVIGATE)

    ft.use_effect(_setup_navigate, dependencies=[], cleanup=_cleanup_navigate)

    # P1-01: 业务视图注入的 start_research 引用必须跨渲染稳定，否则每次壳层渲染
    # 都会击穿 7 个视图的 memo。实现体由 AgentDrawersHost 每渲染写入 holder，
    # 本 trampoline 只读 holder（不捕获任何易变状态），dependencies=[] 恒定复用。
    def _start_research_trampoline(request: BusinessResearchRequest, reader: Any | None = None) -> None:
        handler = start_research_holder.current
        if handler is not None:
            handler(request, reader)

    start_research = ft.use_callback(_start_research_trampoline, dependencies=[])

    body = ft.Container(
        content=_build_pages_stack(
            int(current_tab),
            settings_subtab_request,
            screener_stock_request,
            backtest_prefill_request,
            start_research,
            getattr(agent_wiring, "mcp_lifecycle", None),
            getattr(agent_wiring, "service", None),
            str(getattr(agent_wiring, "user_scope", LOCAL_DESKTOP_USER_SCOPE)),
            watchlist_stock_request=watchlist_stock_request,
            roles_catalog=getattr(agent_wiring, "role_catalog", None),
        ),
        expand=True,
        padding=AppStyles.SPACING_XL,
        bgcolor=AppColors.BACKGROUND,
    )

    return ft.Container(
        content=AgentDrawersHost(
            agent_wiring=agent_wiring,
            body=body,
            current_tab=int(current_tab),
            current_tab_ref=current_tab_ref,
            nav_intent_seq_ref=nav_intent_seq_ref,
            nav_intent_holder=nav_intent_holder,
            start_research_holder=start_research_holder,
            research_toggle_holder=research_toggle_holder,
            nav_toggle_holder=nav_toggle_holder,
            on_nav_change=_on_nav_change,
        ),
        expand=True,
    )
