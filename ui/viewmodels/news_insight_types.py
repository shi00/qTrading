"""NewsInsightViewModel 共享不可变状态类型（新闻风险解读第一期 Phase D1）。

设计依据：``reviews/新闻风险解读方案.md`` §12（UI 状态机）+ §3.2 MVVM 状态契约。

约束（对齐 CLAUDE.md §3.2 / mvvm.md）：
- 全部 frozen dataclass，禁止 dict/list 可变字段；行/事件/证据用 tuple。
- VM 只产出 i18n key（``Message``）与原始枚举值，不感知 locale；View 渲染期翻译。
- 本模块只 import stdlib + ``ui.viewmodels.Message``，不 import flet（VM 层 R16/宪法）。
"""

from __future__ import annotations

from dataclasses import dataclass

from ui.viewmodels import Message

# 状态机阶段（§12）：idle / loading_evidence / evidence_ready / analyzing / ready / degraded / error
PHASE_IDLE = "idle"
PHASE_LOADING_EVIDENCE = "loading_evidence"
PHASE_EVIDENCE_READY = "evidence_ready"
PHASE_ANALYZING = "analyzing"
PHASE_READY = "ready"
PHASE_DEGRADED = "degraded"
PHASE_ERROR = "error"

__all__ = [
    "PHASE_ANALYZING",
    "PHASE_DEGRADED",
    "PHASE_ERROR",
    "PHASE_EVIDENCE_READY",
    "PHASE_IDLE",
    "PHASE_LOADING_EVIDENCE",
    "PHASE_READY",
    "EvidenceItem",
    "NewsInsightState",
    "RiskEvent",
    "RiskQuote",
    "SourceCoverage",
]


@dataclass(frozen=True)
class RiskQuote:
    """事件的一条原文摘录引用（仅指向本次输入证据的 ``news_id``，§9.4）。

    D09-04：``news_id`` 来自 DB ``JSONB`` 历史快照（不经模型复验），缺失/非法一律为
    ``None``（未知，R21），不得填 0 冒充真实证据编号。
    """

    news_id: int | None
    quote: str


@dataclass(frozen=True)
class RiskEvent:
    """单个风险事件（不可变；供 View 渲染事件卡片）。"""

    event_type: str
    severity: str
    company_role: str
    event_status: str
    impact_horizon: str
    fact: str
    impact_reasoning: str
    uncertainty: str
    # D09-04：None=未记录/非法（未知，R21），不得填 0 冒充合法置信度
    confidence: int | None = None
    evidence_quotes: tuple[RiskQuote, ...] = ()


@dataclass(frozen=True)
class SourceCoverage:
    """单个来源覆盖状态（§8.1：announcement / news / telegraph）。"""

    source: str
    status: str  # "ok" / "fail"
    fetched: int = 0
    adopted: int = 0
    earliest: str | None = None
    latest: str | None = None
    # D5-05：来源查询命中硬上限，覆盖不完整（R21：不得按完整覆盖展示）
    truncated: bool = False


@dataclass(frozen=True)
class EvidenceItem:
    """单条证据的展示视图（来源名/标题/摘录，供 View 展示原始来源，§12 必须项）。"""

    news_id: int
    source_kind: str | None = None
    source: str | None = None
    title: str | None = None
    quoteable_text: str = ""
    url: str | None = None
    publish_time: str | None = None


@dataclass(frozen=True)
class NewsInsightState:
    """新闻风险解读不可变状态快照（§12 状态机）。"""

    phase: str = PHASE_IDLE
    ts_code: str = ""
    stock_name: str = ""
    # 分析结果（ready 时非空）
    risk_level: str | None = None  # "low"/"medium"/"high"/"critical"/None（None=未知，R21）
    risk_level_text: str | None = None  # 由 View 映射后的文字说明（运行期翻译填充，非 i18n key）
    confidence: int | None = None  # AI 置信度（0-100），None=未知
    summary: str | None = None
    events: tuple[RiskEvent, ...] = ()
    # D14-002：证据引用校验剔除事件的受控质量提示（count + reason 代码，不含 fact/quote）。
    # None=未记录（旧快照/非成功分析，R21，不得渲染成「无剔除」）；0=已校验且无剔除。
    events_dropped_count: int | None = None
    events_dropped_reasons: tuple[str, ...] = ()
    # 复用历史快照标注（§11 cache_hit/subset）
    reused: bool = False
    reuse_type: str = "none"
    # 窗口与覆盖（§12 必须显示）
    window_label: str = "unknown"
    # 快照真实生成时间（CST 展示串）；None=未记录（R21，禁止用读取时刻伪造）
    analysis_time: str | None = None
    # 复用场景的本次缓存读取时间（CST 展示串）；非复用为 None（UIR-F05-003）
    cache_read_time: str | None = None
    # 本次分析的执行元数据（8 键白名单，按 key 排序的不可变 (key, value) 对）；
    # None=未记录（旧链 / 历史快照，R21，不得渲染成「无异常」）。UIR-F05-002
    execution_metadata: tuple[tuple[str, str], ...] | None = None
    coverage: tuple[SourceCoverage, ...] = ()
    # 证据列表（evidence_ready/degraded 时展示；无证据为空 tuple）
    evidence: tuple[EvidenceItem, ...] = ()
    # 业务/状态提示（i18n key；error/degraded 时非空）
    message: Message | None = None
