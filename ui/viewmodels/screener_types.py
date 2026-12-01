"""ScreenerViewModel 共享类型模块（C3-2 拆分：dataclass 与常量单一归属）。

将 ``screener_view_model.py`` 中的 immutable state dataclass 与流式卡片常量拆出，
消除 VM/View 对状态类型的重复 import 面。本模块为**类型只读正本**：所有 frozen
dataclass 供 VM 各职责 mixin 与 View 消费，``screener_view_model.py`` 负责再导出
以保持既有 ``from ui.viewmodels.screener_view_model import X`` 接口不变。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

import pandas as pd

from data.domain_services.review_stats_service import AiAttributionRow, StrategyStatRow
from ui.viewmodels import Message

# Stream card limit (moved from View, VM owns card lifecycle)
MAX_LOG_CARDS = 10
_MAX_LOG_CARDS = MAX_LOG_CARDS  # 向后兼容别名

# R2-I12: 筛选方案名长度上限（与 View 输入框 max_length 同源，避免两处漂移）。
PRESET_NAME_MAX_LENGTH = 40

__all__ = [
    "MAX_LOG_CARDS",
    "PRESET_NAME_MAX_LENGTH",
    "_MAX_LOG_CARDS",
    "HistoryTreeRow",
    "HistoryTreeState",
    "LogEntry",
    "PresetSavePlan",
    "RealtimeSnapshot",
    "ScreenerRow",
    "ScreenerState",
    "StrategyDepRow",
    "StrategyRunRow",
    "StreamCard",
]


@dataclass(frozen=True)
class LogEntry:
    """Single AI streaming log entry (immutable, §3.0.1)."""

    name: str
    score: float
    thinking: str


@dataclass(frozen=True)
class StreamCard:
    """Single streaming/AI placeholder card (immutable, state-driven).

    - is_analyzing=True: 占位卡 (并发非流式模式, ProgressRing + "分析中")
    - is_analyzing=False: 流式卡 (reasoning + content Markdown)
    """

    name: str
    reasoning: str = ""
    content: str = ""
    is_analyzing: bool = False
    error: str | None = None  # UX-2.3: 失败时终结为错误状态（含重试按钮）


@dataclass(frozen=True)
class StrategyRunRow:
    """历史树中单次回测运行行 (D10: 替换 'strategy_name'/'run_id'/'cnt' 裸 dict).

    strategy_name 为 raw key, View 渲染时调 translate_strategy_name 翻译 (§3.2 VM 不感知 locale).
    """

    strategy_name: str
    run_id: str
    cnt: int


@dataclass(frozen=True)
class HistoryTreeRow:
    """历史树单行 (immutable, state-driven, Task 3.2).

    VM 内聚日期格式化 (不依赖 I18n); strategies 中的 strategy_name 为 raw key,
    View 渲染时调 translate_strategy_name 翻译为当前 locale (§3.2 VM 不感知 locale).
    """

    display_date: str
    d_key: str
    total_cnt: int
    strategies: tuple[StrategyRunRow, ...]


@dataclass(frozen=True)
class HistoryTreeState:
    """历史树子结构 (immutable, state-driven, Task 3.2).

    View 不再持有 rows/offset/has_more/loading 的 use_state, 改为派生自
    state.history_tree (消除双轨状态, 每项业务状态只有一个 owner).
    """

    rows: tuple[HistoryTreeRow, ...] = ()
    offset: int = 0
    has_more: bool = False
    loading: bool = False


@dataclass(frozen=True)
class RealtimeSnapshot:
    """HISTORY 切换前的实时态快照 (M12-017 不可变加固: dict → frozen dataclass).

    frozen 契约使字段缺失在构造期即报错 (不再靠 switch_to_realtime 里 dict .get 静默缺省);
    ai_buffer/stream_buffers 为 VM 内部可变缓冲, 仅随快照整体保存/恢复引用, 不改写其内容.
    """

    full_results: pd.DataFrame | None
    page_no: int
    sort_column: str | None
    sort_ascending: bool
    ai_buffer: list[dict]
    stream_cards: tuple[StreamCard, ...]
    stream_buffers: dict[str, dict]
    # UX-03: 实时筛选的「结果空态原因」与「业务警告」随快照保存/恢复, 避免 REALTIME↔HISTORY
    # 切换后残留污染 HISTORY 空态/横幅 (switch_to_history 清 None/(), 恢复时回填)。
    empty_message: Message | None = None
    warnings: tuple[Message, ...] = ()


@dataclass(frozen=True)
class StrategyDepRow:
    """单个策略的依赖信息行 (D10: 替换 ``{"name": str, "missing_apis": list}`` 裸 dict).

    ``name_key`` 为策略 i18n raw key (VM 装配, 不经 I18n.get, §3.2 不感知 locale),
    View 渲染时按当前 locale 翻译; ``missing_apis`` 用 tuple 保证 frozen 契约.
    """

    key: str
    name_key: str
    missing_apis: tuple[str, ...] = ()
    supports_ai: bool = False


_EMPTY_ROW_MAPPING: Mapping[str, Any] = MappingProxyType({})


@dataclass(frozen=True)
class PresetSavePlan:
    """保存筛选方案前的处置计划 (R2-I12).

    VM 只回传「是否需要确认」与「同名方案的旧参数」，由 View 决定渲染确认对话框；
    ``error_key`` 非 None 表示方案名不合法（i18n key，VM 不感知 locale）。
    重名不得静默覆盖：``exists=True`` 时调用方须先展示 ``existing_params`` 与替换影响，
    用户确认后才调用 ``save_preset``。
    """

    exists: bool = False
    existing_params: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_ROW_MAPPING)
    error_key: str | None = None


@dataclass(frozen=True)
class ScreenerRow:
    """当前页单行原始数据 (C2b 消除双轨制, locale-neutral).

    ``values`` 为唯一 owner ``_update_pagination`` 生成的 column → raw value 只读映射
    (MappingProxyType), VM 不调用 I18n.get (§3.2); View 渲染期经 ``_build_table_data``
    按当前 locale 格式化 unit_yi/wan 等展示。frozen 契约 + 只读映射保证不可变。
    """

    values: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_ROW_MAPPING)

    def __eq__(self, other: object) -> bool:
        """NaN 感知的等价性比较 (第 3 轮对抗检视).

        Python 原生 ``nan == nan`` 恒为 False; A 股策略结果中亏损/无分红/未分析等字段
        普遍包含 NaN。若按原生比较, 切片中只要有任一 NaN 字段就会导致
        ``rows == self._state.current_page_rows`` 恒为 False, 击穿流式输出时的切片引用复用与 View memo。
        本方法在 keys 完全一致前提下, 将 float('nan') 视作等价。
        """
        if self is other:
            return True
        if not isinstance(other, ScreenerRow):
            return False
        if self.values.keys() != other.values.keys():
            return False
        for k, v1 in self.values.items():
            v2 = other.values[k]
            if v1 is v2 or v1 == v2:
                continue
            if isinstance(v1, float) and isinstance(v2, float) and math.isnan(v1) and math.isnan(v2):
                continue
            return False
        return True

    def __hash__(self) -> int:
        """对齐 frozen dataclass 哈希契约 (保证 a == b => hash(a) == hash(b))."""
        return hash(tuple(self.values.keys()))


@dataclass(frozen=True)
class ScreenerState:
    """Immutable state snapshot for ScreenerView (§3.0.1).

    DataFrame (_full_results) is held internally by VM (双轨制, C2b 收敛为唯一切片 owner);
    View 不再直读 _full_results / get_current_page_data, 改读 state.current_page_rows
    (locale-neutral 原始行), 分页/切片元数据原子由 _update_pagination 单点产出。
    """

    # Pagination
    page_no: int = 1
    page_size: int = 50
    total_pages: int = 0
    total_items: int = 0
    # C2b: 当前页 locale-neutral 原始行 (唯一切片 owner 在 _update_pagination 内生成)
    current_page_rows: tuple[ScreenerRow, ...] = ()
    # D7-3: 当前页切片按 ai_status 拆分的三分区 (recommended/excluded/failed)。
    # locale-neutral 原始行, 数据源 _update_pagination 单帧原子产出;
    # View 渲染期按分区标题(i18n key)+计数呈现。ai_status 非三分区值(如
    # skipped/ai_unavailable/policy_not_acknowledged/缺失)一律归入 failed,
    # 保证 current_page_rows 行零丢失 (§3.2 VM 不感知 locale, 不引入状态机)。
    ai_recommended_rows: tuple[ScreenerRow, ...] = ()
    ai_excluded_rows: tuple[ScreenerRow, ...] = ()
    ai_failed_rows: tuple[ScreenerRow, ...] = ()
    # UX-02: 本次结果是否含 AI 三态分区能力 (filtered 含 ai_status 列即 AI 管线介入过)。
    # False 表示结果无 AI 结论可分区 (非AI策略 enable_ai_analysis=False / AI 未执行 /
    # HISTORY 无该列), View 渲染单表而非三分区, 避免把成功的数学筛选误标「分析失败」
    # (05-explainability-ux UX-02; D7-3 三分区的非AI策略回归)。
    show_ai_sections: bool = False
    # MAJOR-06: AI 三分区**全量**计数 (recommended, excluded, failed), 按 **过滤后全量结果集**
    # 统计而非当前页切片长度 —— 分组标题 (页签标签) 的计数口径 (review 09-24 MAJOR-06)。
    # 仅 show_ai_sections 为 True 时有意义; 其余情形为 (0, 0, 0)。
    ai_section_counts: tuple[int, int, int] = (0, 0, 0)
    # MAJOR-06: 当前活动 AI 分区 ("recommended"/"excluded"/"failed") —— 「先分组、再在组内
    # 分页」的切片依据, 由 VM 解析 (请求分组为空时回落到首个非空分组, 默认「推荐」)。
    # View 页签 selected 与表格数据同源于本字段, 不引入 View 侧业务状态。
    ai_active_section: str = "recommended"
    # Sorting
    sort_column: str | None = None
    sort_ascending: bool = True
    # Status bar (message + color)
    loading: bool = False
    # D3-11: 选股运行生命周期（排队/运行/取消/终态）独立于 loading。
    # loading 表示「任意加载操作」（排序 / 历史加载 / 运行），后者会抢占并释放 loading；
    # is_screening 仅由运行入口独占，驱动「运行/停止」按钮与进度指示，避免排序/历史
    # 加载在运行中途把按钮复位成「运行」。
    is_screening: bool = False
    status_message: Message | None = None
    status_color: str = ""
    # Task 5.2: 质量门阻断时的跳转 action key (如 screener_action_go_sync), None 无 action
    status_action_key: str | None = None
    # D3-4: 策略执行期业务警告 (不可变空载 tuple)。与 status_message 并存——放成功/失败
    # 后 status_message 会被 "完成" 状态覆盖，故警告需独立字段，View 在结果区上方单独渲染横幅。
    warnings: tuple[Message, ...] = ()
    # AI streaming logs (append-only tuple)
    logs: tuple[LogEntry, ...] = ()
    # AI streaming/placeholder cards (state-driven, §3.2 MVVM)
    stream_cards: tuple[StreamCard, ...] = ()
    # Task 8.4: 卡片截断提示 — True 表示已有卡片被 _MAX_LOG_CARDS 截断
    stream_cards_truncated: bool = False
    # Strategy selection (R.2.1: 内聚到 VM, 消除 View 双源真相)
    selected_strategy: str | None = None
    tier_hint: str | None = None
    # Mode: "REALTIME" or "HISTORY"
    mode: str = "REALTIME"
    # Task unlock signal (View resets after consuming)
    task_unlocked: bool = False
    # Strategy loading (R.2.6.1: 业务状态迁入 VM, View 构建 Flet Options 时翻译)
    strategies_loaded: bool = False
    # D10: tuple[StrategyDepRow, ...] 不可变行序列 (frozen 契约, 替换裸 dict)
    # name_key 为 raw i18n key, View 渲染时翻译 — 消除 VM 感知 locale 与 stale 翻译
    strategies_with_dep: tuple[StrategyDepRow, ...] = ()
    # Strategy description (R.2.6.2: 业务状态迁入 VM, View 映射 color 标识符到 AppColors)
    # P3-ScreenerVM-I18n-Get-Residual: 改为 Message 结构 (desc_key + params),
    # View 渲染时翻译 (§3.2 VM 不感知 locale).
    strategy_desc: Message | None = None
    strategy_desc_color: str = "default"  # 语义标识符: "default"/"warning"
    # D3: 策略参数 (View 编辑中间态下沉 VM — 消除 View params_ref 双轨).
    # 每次 set_strategy_param 生成新 dict (不可变快照), 切换策略时 init 重置.
    # M12-017: dict → Mapping; set/init/reset 均经 MappingProxyType 只读包装,
    # External 无法就地写. (空默认仍为只读空 dict, 无熵)
    strategy_params: Mapping[str, Any] = field(default_factory=dict)
    # R2-I12: 当前策略已保存的筛选方案名（排序稳定）。View 据此渲染方案列表与空态；
    # 选中的方案名属纯本地交互态，留在 View 的 use_state（不复制业务状态）。
    preset_names: tuple[str, ...] = ()
    # History tree (Task 3.2: 子结构内聚 rows/offset/has_more/loading, 消除 View 双轨状态)
    history_tree: HistoryTreeState = field(default_factory=HistoryTreeState)
    # UX-2.3: 重试中标志，View 派生 run_disabled 禁用主运行按钮
    is_retrying: bool = False
    # 导出进行中标志（P-SCREENER-01: 连点守卫 + 按钮禁用反馈）。CSV/Excel 共享互斥：
    # 同一 _full_results 序列化，任一格式导出期间两按钮均禁用。
    is_exporting: bool = False
    # UX-04 (P2-01): 股票代码过滤 (ts_code 子串匹配, 空串=不过滤; 深链/手动输入两来源)
    stock_filter: str = ""
    # DS-02: 是否排除风险警示股 (ST/*ST)，默认开启；经 get_strategy_data 透传数据层行过滤。
    # SC-01: 被排除数量经 warnings 透传可见；运行时另经 context["exclude_st"] 注入策略基类统一过滤。
    exclude_st: bool = True
    # AI-03(完整版): 上次选股实际消耗的 LLM 调用次数、token 总量与成本(元)。
    # None 表示当次未执行 AI 分析（本轮没有可展示的消耗）；View 据此决定是否渲染汇总行。
    # 元组第 4/5 位为不可计价调用量（unpriced_calls/unpriced_tokens），供 View 追加「成本未知」说明。
    ai_usage_summary: tuple[int, int, float, int, int] | None = None
    # UX-03: 空结果时的可操作原因横幅 Message (i18n key, VM 不感知 locale; None 表示非空结果)。
    # 仅「有候选数据但筛选后无匹配」时设置 —— 区分「无匹配」(可调低条件) 与「无数据」(需先同步),
    # View 在结果区空态渲染该原因, 提示用户如何恢复。
    empty_message: Message | None = None
    # UX-05: 复盘聚合统计（按 (strategy_name, benchmark_code) 分组的日序列统计行）。
    # raw 统计含 SampleGrade 枚举, 不含 locale; View 渲染时映射 i18n key (§3.2).
    strategy_stats: tuple[StrategyStatRow, ...] = ()
    # BIZ-04 第二层: AI 结论快照回放归因统计（按 (strategy_name, benchmark_code, has_ai)
    # 分组的日序列统计行）。raw 统计含 SampleGrade 枚举, 不含 locale; View 渲染时映射 i18n key.
    ai_attribution: tuple[AiAttributionRow, ...] = ()
    # SEC-01 gap3: 运行时 AI 外发确认对话框待确认内容。非 None 且非空表示当前正在等待
    # 用户确认是否同意将该候选池数据外发给所选云端 provider。preview 为脱敏后的真实
    # prompt 预览文本（示例标注），provider 供对话框/回显展示。View 渲染对话框并经 VM
    # 命令 resolve_ai_egress_ack(confirmed) 完成确认；确认后置回 None。
    pending_egress_ack_preview: str = ""
    pending_egress_ack_provider: str = ""
    # AI-01: 运行时「本月存在不可计价调用」保守确认对话框待决标记。为 True 表示当前
    # 正在等待用户确认是否继续发起不可计价调用（进程级一次，本进程确认后不再弹）。
    # View 渲染确认框并经 VM 命令 resolve_ai_unpriced_ack(confirmed) 落地；确认后置回 False。
    pending_unpriced_ack: bool = False
