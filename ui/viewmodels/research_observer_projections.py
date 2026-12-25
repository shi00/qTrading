"""研究观察层投影纯函数与视图类型（自 research_observer_view_model 迁出，行为不变）。

本模块只承载无状态投影/转换纯函数及其返回的不可变视图类型，以及这些函数所需的
共享常量；不依赖 VM、快照状态或 flet（CLAUDE.md §3.2）。原模块再导出这些符号，
导入路径与运行行为保持不变（检视 pydantic-ai upgrade Phase 3 壳层瘦身）。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import PurePath
from typing import Any, Final, Protocol, cast

from core.agent_types import (
    DraftRead,
    LEAF_CLARIFICATION_DECISION_KIND,
    LeafQuestionSpec,
    MessageRole,
    NON_RECOVERABLE_DISPLAY_STATES,
    PAUSABLE_DISPLAY_STATES,
    PendingAnswerFact,
    RESUMABLE_DISPLAY_STATES,
    RETRYABLE_EXECUTION_DISPLAY_STATES,
    RETRYABLE_LEAF_DISPLAY_STATES,
    ReadState,
    SessionRead,
    SourceVersionRef,
    WITHDRAWABLE_DISPLAY_STATES,
    parse_leaf_questions,
)
from services.agent_history import CleanupJobPreview, CleanupOutcome
from ui.viewmodels.ai_brain_settings_view_model import ROLE_PROMPT_NAME_KEYS
from utils.config_handler import ConfigHandler
from utils.config_models import ROLE_PROMPT_DEFAULTS


#: 只有「用户选择/澄清」类决定允许经本观察层作答；授权类决定必须走专用界面。
_ANSWERABLE_DECISION_KINDS = frozenset({"user_choice", LEAF_CLARIFICATION_DECISION_KIND})
#: 问题正文提取的候选键（其余结构化参数保持不展开，避免把授权参数当普通文本展示）。
_QUESTION_KEYS = ("question", "prompt", "text", "title", "label", "description")
#: 答复命令键前缀（P1-05）：按决定身份派生稳定键，重传/重启后仍命中同一命令。
_ANSWER_COMMAND_KEY_PREFIX = "ui-answer:"
MATERIAL_MAX_BYTES: Final[int] = 20_000_000
MATERIAL_MAX_CODEPOINTS: Final[int] = 100_000
MATERIAL_KIND_FILE: Final[str] = "file"
MATERIAL_KIND_FRAGMENT: Final[str] = "fragment"
MATERIAL_KIND_REFERENCE: Final[str] = "reference"
MATERIAL_KINDS: Final[tuple[str, ...]] = (MATERIAL_KIND_FILE, MATERIAL_KIND_FRAGMENT, MATERIAL_KIND_REFERENCE)
#: 单件已读状态（READY=已读；PARTIAL/UNREAD 都按未读计入结论缺口）。
MATERIAL_READ_READY: Final[str] = "ready"
MATERIAL_READ_PARTIAL: Final[str] = "partial"
MATERIAL_READ_UNREAD: Final[str] = "unread"
#: 可解析原因码 → i18n key（拒绝/未读原因都用码，不解析自由文本）。
MATERIAL_REASON_KEYS: Final[Mapping[str, str]] = {
    "material_empty": "agent_research_materials_reason_empty",
    "material_count_exceeded": "agent_research_materials_reason_count",
    "material_bytes_exceeded": "agent_research_materials_reason_bytes",
    "material_kind_invalid": "agent_research_materials_reason_kind",
    "material_content_missing": "agent_research_materials_reason_content_missing",
    "material_decode_failed": "agent_research_materials_reason_decode",
    "material_truncated": "agent_research_materials_reason_truncated",
    "material_extraction_not_wired": "agent_research_materials_reason_not_extracted",
    "material_reference_not_read": "agent_research_materials_reason_reference_unread",
    "material_reference_invalid": "agent_research_materials_reason_reference_invalid",
    "material_duplicate": "agent_research_materials_reason_duplicate",
}
#: 未内置文本解析的格式（PDF/XLSX/图片）如实标未读，不暗 OCR/不冒充已读。
_TEXTUAL_SUFFIXES: Final[frozenset[str]] = frozenset({".txt", ".md", ".csv", ".json"})
#: 清理作业身份约定：本版不暴露清理准备，作业缺失即如实阻断（不构造空作业）。
CLEANUP_JOB_ID_PREFIX: Final[str] = "ui-cleanup:"
#: 会话状态文案 key（未知/已清理/已归档/正常分列；不把未知读成「正常」）。
SESSION_STATUS_UNKNOWN = "agent_research_session_status_unknown"
SESSION_STATUS_CLEANED = "agent_research_session_status_cleaned"
SESSION_STATUS_ARCHIVED = "agent_research_session_status_archived"
SESSION_STATUS_ACTIVE = "agent_research_session_status_active"
#: 研究场景 id（与 ``resolve_agent_model_binding`` 解算的连接来源同一配置域）。
AGENT_RESEARCH_SCENARIO_ID: Final[str] = "agent_research"
#: 研究角色候选（与设置页角色 Prompt 同一来源；子角色只执行主角色分配的单任务，
#: 不能作为首问主研究角色，选择即显式拒绝）。
RESEARCH_ROLE_KEYS: Final[tuple[str, ...]] = ("main", "sub")
#: 角色是否可作为首问主研究角色（子角色仅由主角色分配执行）。
_RESEARCH_MAIN_ROLE: Final[str] = "main"
#: 费用投影状态 → i18n key（未知/未计价/预留分列，不合并成伪零）。
COST_STATE_KEYS: Final[Mapping[str, str]] = {
    "known": "agent_research_cost_state_known",
    "partial": "agent_research_cost_state_partial",
    "unpriced": "agent_research_cost_state_unpriced",
    "reserved": "agent_research_cost_state_reserved",
    "unknown": "agent_research_cost_state_unknown",
    "failed": "agent_research_cost_state_failed",
}
#: 发送前预算状态。
BUDGET_ESTIMATED = "estimated"
BUDGET_UNPRICED = "unpriced"
BUDGET_UNKNOWN = "unknown"
#: 五段耗时（排队/用户等待/实际工作/模型等待/保存）与来源字段说明 key。
#: 来源字段取自既有只读投影，不新增持久化字段、不做估算（R21）。
DURATION_SEGMENTS: Final[tuple[tuple[str, str, str], ...]] = (
    ("queue", "agent_research_duration_queue", "agent_research_duration_source_queue"),
    ("user_wait", "agent_research_duration_user_wait", "agent_research_duration_source_user_wait"),
    ("work", "agent_research_duration_work", "agent_research_duration_source_work"),
    ("model_wait", "agent_research_duration_model_wait", "agent_research_duration_source_model_wait"),
    ("save", "agent_research_duration_save", "agent_research_duration_source_save"),
)
DURATION_UNKNOWN_KEY: Final[str] = "agent_research_duration_unknown"
#: 首层进度文案 key（W-13）：「在做什么 / 等什么 / 已保存 / 下一步」。
#: 数据缺失一律用 ``PROGRESS_UNKNOWN_KEY`` 显式未知，不填业务上合法的默认值（R21）。
PROGRESS_UNKNOWN_KEY = "agent_research_progress_unknown"
PROGRESS_DOING_STREAMING = "agent_research_progress_doing_streaming"
PROGRESS_DOING_RUNNING = "agent_research_progress_doing_running"
PROGRESS_DOING_WAITING_USER = "agent_research_progress_doing_waiting_user"
PROGRESS_DOING_IDLE = "agent_research_progress_doing_idle"
PROGRESS_DOING_NONE = "agent_research_progress_doing_none"
PROGRESS_WAITING_USER = "agent_research_progress_waiting_user"
PROGRESS_WAITING_NONE = "agent_research_progress_waiting_none"
PROGRESS_SAVED_ARTIFACTS = "agent_research_progress_saved_artifacts"
PROGRESS_SAVED_NONE = "agent_research_progress_saved_none"
PROGRESS_NEXT_ANSWER = "agent_research_progress_next_answer"
PROGRESS_NEXT_WAIT = "agent_research_progress_next_wait"
PROGRESS_NEXT_IDLE = "agent_research_progress_next_idle"
#: 在途执行展示状态（排队/运行/依赖/人工等待/暂停中/已暂停/收尾中）。
_ACTIVE_DISPLAY_STATES: Final[frozenset[str]] = frozenset(
    {"queued", "running", "waiting_dependency", "waiting_user", "pausing", "paused", "ending"}
)


class ModelCatalogPort(Protocol):
    """既有模型连接目录读取面（``ModelConfigurationService`` 子集，只读快照）。"""

    async def get_snapshot(self) -> Any: ...


#: 成果导出格式（与服务端 ``DELIVERY_FORMATS`` 同词表；默认 Markdown）。
ARTIFACT_EXPORT_FORMATS: Final[tuple[str, ...]] = ("md", "csv", "xlsx")
DEFAULT_ARTIFACT_EXPORT_FORMAT: Final[str] = "md"


@dataclass(frozen=True)
class ArtifactPreviewView:
    """成果预览（``text`` 可能被 UI 上限截断，``note_key`` 如实说明口径）。"""

    artifact_id: str
    artifact_version: int
    format: str
    text: str
    digest: str
    byte_count: int
    field_count: int
    note_key: str | None


@dataclass(frozen=True)
class ArtifactExportTargetView:
    """覆盖确认绑定的一次目标事实（确认时按此身份/摘要写入，目标变化即失败）。"""

    artifact_key: str
    format: str
    target_path: str
    size: int | None
    digest: str
    volume_serial: int | None
    file_id: int | None


@dataclass(frozen=True)
class ArtifactDeliveryReceiptView:
    """交付回执投影（``unknown`` 为未知态，禁止按成功呈现）。"""

    delivery_id: str
    phase: str
    publish_effect: str
    cancel_effect: str
    error_code: str | None
    next_action: str | None
    output_digest: str | None
    verified_at: str
    target_path: str
    staged_cleaned: bool


@dataclass(frozen=True)
class SessionMessageView:
    """主会话消息的只读投影（``body_ref`` 未载入正文时如实标记不可读）。

    ``session_seq`` 用于确定消息前后顺序（修订取「源消息之前最近一条」为因果
    截点）；``subject_revision`` 是消息事实版本（修订/分支命令的 CAS 预期版），
    缺失（0）时对应动作禁用并给出原因。
    """

    message_id: str
    role: str | None
    body_text: str | None
    body_available: bool
    execution_id: str | None
    occurred_at: str
    session_seq: int = 0
    subject_revision: int = 0


@dataclass(frozen=True)
class ExecutionNodeView:
    """子任务树的只读节点（``depth`` 由父子关系展开计算，展开态由 VM 持久化）。

    ``node_id`` / ``execution_kind`` / ``current_round_id`` / ``revision`` /
    ``dispatch_closed`` 为 W-01 控制动作所需的权威身份与 CAS 预期版；缺失时
    对应动作一律禁用并给出原因，不按猜测值提交。
    """

    execution_id: str
    parent_execution_id: str | None
    display_state: str
    goal_coverage: str
    model_attempt_count: int
    tool_call_count: int
    active_ms: int
    depth: int
    has_children: bool
    node_id: str = ""
    execution_kind: str = ""
    current_round_id: str | None = None
    revision: int = 0
    dispatch_closed: bool = False
    #: 树内 1-based 展示序号（按展开顺序编号；0 表示未编号，视图不带序号）。
    step_index: int = 0


@dataclass(frozen=True)
class ControlActionView:
    """单个可用/不可用控制动作（不可用时给出原因 key，不静默隐藏）。"""

    kind: str
    label_key: str
    enabled: bool
    disabled_reason_key: str | None = None
    requires_reason: bool = False


@dataclass(frozen=True)
class ControlResultView:
    """控制动作结果（成功/冲突/未知如实分列；未知不读成成功，R21）。"""

    execution_id: str
    kind: str
    display_state: str
    applied: bool
    replayed: bool
    reason: str | None
    error_code: str | None
    released_slot_count: int
    open_slot_count: int
    native_control_state: str


@dataclass(frozen=True)
class SessionArtifactView:
    """首屏成果投影（正文未随首屏返回时 ``body_available=False``，不伪造正文）。"""

    artifact_id: str
    artifact_version: int
    artifact_kind: str
    execution_id: str
    round_id: str
    summary: str | None
    body_text: str | None
    body_available: bool
    published_at: str | None
    #: C-1：结果载荷中的核验事实（缺失即 None/0，不猜默认）。
    verification_state: str | None = None
    data_warning_count: int = 0


@dataclass(frozen=True)
class SessionOriginView:
    """会话研究的对象来源投影（只读；缺失项为 None，不填默认值冒充已知，R21）。

    来源优先取草稿载荷里的 ``object_context``（canonical JSON），无该载荷时以
    会话摘要的 ``origin_ref``（``"<kind>:<object_id>"``）兜底；两处都缺时整项为
    None，由视图如实显示「未知」。
    """

    source_module: str | None
    object_kind: str | None
    object_id: str | None
    object_version: str | None
    display_name: str | None
    available_at: str | None
    period: str | None
    availability_state: str | None
    batch_ref: str | None
    summary_items: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class LoadedArtifactBody:
    """按需读取的成果正文（``body_available=False`` 时保留服务端不可用原因）。

    ``object_row_count`` / ``object_column_keys`` 来自保存载荷 ``output.object_rows``：
    仅当存在横评行时自定义列导出入口可见（缺失为 0/空，不伪造数据）。
    """

    key: str
    body_text: str | None
    body_available: bool
    unavailable_reason: str | None
    truncated: bool
    object_row_count: int = 0
    object_column_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class CustomTableExportView:
    """自定义列横评导出结果投影（同步文件已发布的事实，不含路径外信息）。"""

    target_path: str
    row_count: int
    column_count: int
    byte_count: int
    digest: str


@dataclass(frozen=True)
class SessionDraftView:
    """按会话读回的草稿只读投影（R2-I23；读取不发送、不创建研究）。

    ``text``/选择为 None 表示该会话没有可读载荷；``cleaned`` / ``transferred``
    分别表示正文已被清理删除、已移出到其他会话，与「从未保存」不同（R21）。
    """

    session_id: str
    draft_revision: int
    text: str | None
    mode: str | None
    purpose: str | None
    research_date: str | None
    cutoff: str | None
    sources: tuple[str, ...]
    skills: tuple[str, ...]
    mcp_services: tuple[str, ...]
    customized_fields: tuple[str, ...]
    model_selection: str | None
    send_target: str | None
    object_context: str | None
    role_prompt_selection: str | None
    is_empty: bool
    cleaned: bool
    archived: bool
    transferred: bool
    read_at: str
    #: 草稿冻结资料引用（原序；发送时写入 manifest，不按展示文本重解析）。
    source_refs: tuple[SourceVersionRef, ...] = ()


@dataclass(frozen=True)
class PlanStepView:
    """计划预览步骤（只读投影；``depends_on`` 原样保留，不补默认依赖）。"""

    step_id: str
    content: str
    depends_on: tuple[str, ...]
    #: 保存内联编辑时原样回传的执行态字段（读投影不展示，但不得被编辑抹掉）。
    status: str = "pending"
    active_form: str = ""
    parent_id: str | None = None


@dataclass(frozen=True)
class PlanEditStepView:
    """计划内联编辑行（视图输入；保存前不落库）。"""

    step_id: str
    content: str
    depends_text: str


@dataclass(frozen=True)
class PendingDecision:
    """必要决定的只读投影（展示用；不回显完整授权参数）。

    ``execution_id`` / ``round_id`` 为决定的权威归属（R2-I04）：提交时随
    ``decision_id`` 一起回传，证明作答的是用户看到的这一轮、这一决定。
    """

    decision_id: str
    execution_id: str
    round_id: str | None
    decision_kind: str
    revision: int
    created_at: str
    expires_at: str | None
    question_text: str | None
    #: 澄清类决定的可选候选（空集表示未提供，不伪造候选）。
    options: tuple[str, ...] = ()
    #: 澄清类决定的影响说明（``None`` 表示未提供，不伪造说明）。
    impact: str | None = None
    #: 澄清类决定的逐题结构化规格（空元组表示仅兼容单文本作答）。
    questions: tuple[LeafQuestionSpec, ...] = ()

    @property
    def answerable(self) -> bool:
        """是否允许本观察层提交（仅 user_choice 类文本答复）。"""

        return self.decision_kind in _ANSWERABLE_DECISION_KINDS


@dataclass(frozen=True)
class PendingAnswerView:
    """跨会话待处理项的只读投影（P1-05）：记录/交付/消费分列。

    ``stage`` 取 :data:`PENDING_STAGES`；``command_record_id`` 仅交付/消费阶段存在，
    重试投递按它定位原命令（不新建答复、不换命令键）。
    """

    session_id: str
    session_title: str | None
    decision_id: str
    execution_id: str
    round_id: str | None
    decision_kind: str
    revision: int
    stage: str
    created_at: str
    expires_at: str | None
    question_text: str | None
    command_record_id: str | None
    delivery_state: str | None
    consumption_state: str | None

    @property
    def answerable(self) -> bool:
        """阶段为待答复且属于本观察层可提交的决定类型。"""

        return self.stage == "answer" and self.decision_kind in _ANSWERABLE_DECISION_KINDS

    @property
    def retryable_delivery(self) -> bool:
        """待交付且投递未被判为 unknown（unknown 不重发、不冒充已投递）。"""

        return self.stage == "delivery" and self.delivery_state == "not_delivered"

    def belongs_to(self, session_id: str | None) -> bool:
        return session_id is not None and self.session_id == session_id


@dataclass(frozen=True)
class SessionListItemView:
    """会话列表项只读投影（标题/时点/状态/元数据版）。

    ``title`` 为 None 表示标题读取失败或缺失（View 显示未命名，不伪造标题）；
    ``revision`` 为 None 表示该会话摘要未读到，改名/置顶/归档等 CAS 动作被拒绝
    （不以猜测的预期版覆盖）。
    """

    session_id: str
    title: str | None
    updated_at: str | None
    revision: int | None
    pinned: bool
    archived: bool
    cleaned: bool
    status_unknown: bool = False

    @property
    def status_key(self) -> str:
        """状态文案 key（未知优先，不把读取失败读成「正常」）。"""

        if self.status_unknown:
            return SESSION_STATUS_UNKNOWN
        if self.cleaned:
            return SESSION_STATUS_CLEANED
        if self.archived:
            return SESSION_STATUS_ARCHIVED
        return SESSION_STATUS_ACTIVE


@dataclass(frozen=True)
class MaterialCandidate:
    """View 侧提交的一件候选资料（文件字节/片段文本/引用标识；尚未判定已读）。"""

    kind: str
    display_name: str
    data: bytes | None = None
    text: str | None = None
    captured_at: str | None = None
    content_at: str | None = None
    source_id: str | None = None
    source_version: str | None = None


@dataclass(frozen=True)
class ResearchMaterialView:
    """已接收资料：已读状态 + 三类时点（缺失保持 None，View 渲染「未知」）。"""

    key: str
    kind: str
    display_name: str
    source_id: str
    source_version: str
    read_state: str
    reason_code: str | None
    captured_at: str | None
    content_at: str | None
    byte_size: int | None
    codepoints: int | None

    @property
    def is_read(self) -> bool:
        return self.read_state == MATERIAL_READ_READY

    @property
    def read_key(self) -> str:
        if self.read_state == MATERIAL_READ_READY:
            return "agent_research_materials_read_ready"
        if self.read_state == MATERIAL_READ_PARTIAL:
            return "agent_research_materials_read_partial"
        return "agent_research_materials_read_unread"

    @property
    def reason_key(self) -> str | None:
        if self.reason_code is None:
            return None
        return MATERIAL_REASON_KEYS.get(self.reason_code, "agent_research_materials_reason_unknown")

    @property
    def kind_key(self) -> str:
        if self.kind == MATERIAL_KIND_FILE:
            return "agent_research_materials_kind_file"
        if self.kind == MATERIAL_KIND_FRAGMENT:
            return "agent_research_materials_kind_fragment"
        return "agent_research_materials_kind_reference"


@dataclass(frozen=True)
class RejectedMaterialView:
    """超限/非法候选资料：保留拒绝事实与可解析原因码（不静默丢弃）。"""

    display_name: str
    kind: str
    reason_code: str

    @property
    def reason_key(self) -> str:
        return MATERIAL_REASON_KEYS.get(self.reason_code, "agent_research_materials_reason_unknown")


@dataclass(frozen=True)
class DispatchReasonView:
    """零派发的结构化原因（稳定原因码 + 键值参数；View 按码 i18n，不拼接自由文本）。"""

    code: str
    params: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ModelConnectionOption:
    """工具栏可选的模型连接（研究场景路由候选的只读投影 + 资格判定）。

    ``position`` 为路由候选序（1 起）；``effective`` 为真正承载本次研究的连接
    （``resolve_agent_model_binding`` 按场景路由首选解算）。非首选候选仍可选定
    （仅在首选不可用时按路由回退顺序生效）；资格不合法的连接带 ``reject_key``，
    由命令显式拒绝而不是静默隐藏。
    """

    connection_id: str
    display_name: str
    model: str
    context_window: int | None
    position: int
    effective: bool
    reject_key: str | None

    @property
    def eligible(self) -> bool:
        return self.reject_key is None


@dataclass(frozen=True)
class RoleOption:
    """可选的研究角色（与设置页角色 Prompt 同一来源，版本随首问冻结）。"""

    role_key: str
    name_key: str
    version: str | None
    reject_key: str | None
    #: 自定义角色的用户可读展示名（预置角色为 ``None``，由 View 按 ``name_key`` 渲染）。
    display_name: str | None = None

    @property
    def eligible(self) -> bool:
        return self.reject_key is None


@dataclass(frozen=True)
class SkillOption:
    """当前角色已授权的单个 Skill 版本（只来自 ``RoleSkillAssignment.enabled``）。"""

    skill_id: str
    version: str
    display_name: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.skill_id, self.version)


@dataclass(frozen=True)
class BudgetEstimate:
    """发送前预算提示：可估算时给金额与单位，不可估时显式未计价/未知（R21）。

    ``amount_cny`` 为 ``None`` 时不得在界面显示 0；仅 ``estimated`` 状态携带金额；
    ``basis_key`` 说明估算口径（仅正文 + 输出预留，不含系统提示/资料/工具）。
    """

    state: str
    state_key: str
    amount_cny: Decimal | None
    unit_key: str
    basis_key: str | None
    input_tokens: int | None
    output_reserve_tokens: int | None
    tokens_verified: bool


@dataclass(frozen=True)
class CostUsageView:
    """费用只读投影（本轮/累计）：已知、未计价、预留中、未知、读取失败分列。

    ``total_duration_ms`` / ``unmeasured_duration_attempts`` 为账本 attempt 耗时
    合计与未测量计数（缺失为 None/0，不填伪值）；仅未测量为 0 时合计可作总等待。
    """

    state: str
    state_key: str
    known_cny: Decimal | None
    reserved_cny: Decimal | None
    unpriced_attempts: int | None
    truncated: bool
    read_error: str | None
    total_duration_ms: int | None = None
    unmeasured_duration_attempts: int = 0


@dataclass(frozen=True)
class DurationSegment:
    """单段耗时：有来源事实给毫秒 + 来源字段 key，缺来源显式未知（不以 0 冒充）。"""

    segment: str
    label_key: str
    source_key: str
    value_ms: int | None
    unknown_key: str | None


@dataclass(frozen=True)
class ProgressSummaryView:
    """首层进度四问的 i18n key（数据缺失为 ``PROGRESS_UNKNOWN_KEY``，不猜）。"""

    doing_key: str = PROGRESS_UNKNOWN_KEY
    waiting_key: str = PROGRESS_UNKNOWN_KEY
    saved_key: str = PROGRESS_UNKNOWN_KEY
    next_key: str = PROGRESS_UNKNOWN_KEY


#: 未读到会话时的默认进度（四项均为显式未知）。
_UNKNOWN_PROGRESS: Final[ProgressSummaryView] = ProgressSummaryView()


@dataclass(frozen=True)
class HistoryHitView:
    """历史命中只读投影：摘要 + 准确地址（不含正文；正文经准确地址按需读取）。"""

    hit_kind: str
    session_id: str
    created_at: str
    summary_text: str | None
    location: str
    role: str | None = None
    artifact_kind: str | None = None


@dataclass(frozen=True)
class HistoryUsageView:
    """空间占用摘要（计数口径）：``exact_bytes=None`` 表示字节用量未知，不填 0（R21）。"""

    session_id: str | None
    sessions_listed: int
    sessions_truncated: bool
    executions: int
    messages: int
    messages_truncated: bool
    artifacts: int
    artifacts_truncated: bool
    archived_sessions: int
    cleaned_sessions: int
    exact_bytes: int | None = None


@dataclass(frozen=True)
class CleanupPreviewView:
    """清理作业预览投影：冻结集合计数 + 原摘要/修订（确认时回传，不另造集合）。"""

    cleanup_job_id: str
    phase: str
    exact_count: int
    session_count: int
    asset_count: int
    preview_digest: str
    expected_revision: int
    verified: bool


@dataclass(frozen=True)
class CleanupReceiptView:
    """清理回执投影：``verified`` 才算清除；``retry_pending`` 如实保留为未完成。"""

    cleanup_job_id: str
    phase: str
    replayed: bool
    verified: bool
    verified_counts: tuple[tuple[str, int], ...]
    tombstoned: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class SourceStopReceiptView:
    """停止使用来源回执：禁用的落定修订与是否重放（零复活）。"""

    source_id: str
    source_version: str
    disabled_revision: int
    already_disabled: bool
    disabled_at: str


def _decode_question_payload(question_payload: str | None) -> dict[str, object] | None:
    """CanonicalJson 载荷 → 字典（不可解释即 ``None``，不猜）。"""

    if not question_payload:
        return None
    try:
        decoded = json.loads(question_payload)
    except (TypeError, ValueError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _extract_question_text(question_payload: str | None) -> str | None:
    """从 CanonicalJson 载荷提取可读问题文本（不可解释则 None，不猜）。"""

    decoded = _decode_question_payload(question_payload)
    if decoded is None:
        return None
    for key in _QUESTION_KEYS:
        value = decoded.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _extract_question_options(question_payload: str | None) -> tuple[str, ...]:
    """提取澄清候选（仅非空文本；缺失/非法即空集，不补默认候选）。"""

    decoded = _decode_question_payload(question_payload)
    if decoded is None:
        return ()
    raw = decoded.get("options")
    if not isinstance(raw, list):
        return ()
    return tuple(item.strip() for item in raw if isinstance(item, str) and item.strip())


def _extract_question_impact(question_payload: str | None) -> str | None:
    """提取澄清影响说明（缺失/空白即 ``None``，不渲染空占位）。"""

    decoded = _decode_question_payload(question_payload)
    if decoded is None:
        return None
    raw = decoded.get("impact")
    if isinstance(raw, str) and raw.strip():
        return raw
    return None


def _pending_decisions(read: SessionRead) -> tuple[PendingDecision, ...]:
    """从会话首读中挑出未答复决定（已答复/已消费不在待处理列表）。"""

    pending: list[PendingDecision] = []
    for decision in read.decisions:
        if decision.answer_command_id is not None:
            continue
        pending.append(
            PendingDecision(
                decision_id=decision.decision_id,
                execution_id=decision.execution_id,
                round_id=decision.round_id,
                decision_kind=decision.decision_kind,
                revision=decision.revision,
                created_at=decision.created_at,
                expires_at=decision.expires_at,
                question_text=_extract_question_text(decision.question_payload),
                options=_extract_question_options(decision.question_payload),
                impact=_extract_question_impact(decision.question_payload),
                questions=(
                    parse_leaf_questions(_decode_question_payload(decision.question_payload))
                    if decision.decision_kind in _ANSWERABLE_DECISION_KINDS
                    else ()
                ),
            )
        )
    return tuple(pending)


def _pending_answer_view(fact: PendingAnswerFact) -> PendingAnswerView:
    """聚合事实 → 只读投影（阶段与命令态原样保留，未知不猜）。"""

    return PendingAnswerView(
        session_id=fact.session_id,
        session_title=fact.session_title,
        decision_id=fact.decision_id,
        execution_id=fact.execution_id,
        round_id=fact.round_id,
        decision_kind=fact.decision_kind,
        revision=fact.revision,
        stage=fact.stage,
        created_at=fact.created_at,
        expires_at=fact.expires_at,
        question_text=_extract_question_text(fact.question_payload),
        command_record_id=fact.command_record_id,
        delivery_state=_tag_text(fact.delivery_state),
        consumption_state=_tag_text(fact.consumption_state),
    )


def _answer_command_key(decision_id: str) -> str:
    """答复命令键：按决定身份派生（同一决定的每次提交命中同一命令）。"""

    return f"{_ANSWER_COMMAND_KEY_PREFIX}{decision_id}"


def _artifact_key(artifact_id: str, artifact_version: int) -> str:
    """成果选择键（与 ``LoadedArtifactBody.key`` 同构）。"""

    return f"{artifact_id}:{artifact_version}"


def object_rows_meta(payload: object) -> tuple[int, tuple[str, ...]]:
    """从成果保存载荷 ``output.object_rows`` 投影（行数, 列键）；缺失即 ``(0, ())``。

    只做只读投影，不推断、不补列：列键按首次出现顺序收集，供自定义列导出入口
    展示与默认列集合（R21：缺失为 0/空，不伪造数据）。
    """

    if not isinstance(payload, Mapping):
        return 0, ()
    output = payload.get("output")
    if not isinstance(output, Mapping):
        return 0, ()
    rows = output.get("object_rows")
    if not isinstance(rows, list):
        return 0, ()
    keys: list[str] = []
    valid_rows = 0
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        valid_rows += 1
        for key in row:
            if isinstance(key, str) and key and key not in keys:
                keys.append(key)
    return valid_rows, tuple(keys)


def _artifact_export_block_key(artifact_key: str, format_name: str, target_path: str) -> str:
    """未知回执的封锁键：同一成果+格式+目标在核对前不得再次导出（§10.5）。"""

    return f"{artifact_key}|{format_name}|{target_path}"


def _artifact_export_extension(format_name: str) -> str:
    """默认导出文件名后缀（格式词表已冻结，未知格式回落为 ``md``）。"""

    return format_name if format_name in ARTIFACT_EXPORT_FORMATS else DEFAULT_ARTIFACT_EXPORT_FORMAT


def _unknown_session_item(session_id: str) -> SessionListItemView:
    """会话摘要读取失败时的列表项：身份已知、标题/时点/版未知（R21）。"""

    return SessionListItemView(
        session_id=session_id,
        title=None,
        updated_at=None,
        revision=None,
        pinned=False,
        archived=False,
        cleaned=False,
        status_unknown=True,
    )


def _history_hit_view(hit: Any) -> HistoryHitView:
    """历史命中 → 只读投影（准确地址逐段拼装；缺字段不补造）。"""

    parts: list[str] = []
    if hit.execution_id:
        parts.append(f"execution:{hit.execution_id}")
    if hit.node_id:
        parts.append(f"node:{hit.node_id}")
    if hit.round_id:
        parts.append(f"round:{hit.round_id}")
    if hit.message_id:
        parts.append(f"message:{hit.message_id}")
    if hit.artifact_id:
        version = f"@{hit.artifact_version}" if hit.artifact_version is not None else ""
        parts.append(f"artifact:{hit.artifact_id}{version}")
    return HistoryHitView(
        hit_kind=hit.hit_kind,
        session_id=hit.session_id,
        created_at=hit.created_at,
        summary_text=hit.summary_text,
        location=" · ".join(parts) or hit.session_id,
        role=hit.role,
        artifact_kind=hit.artifact_kind,
    )


def _cleanup_job_id(session_id: str) -> str:
    """会话对应的清理作业身份（准备由服务侧冻结；本版不构造空作业）。"""

    return f"{CLEANUP_JOB_ID_PREFIX}{session_id}"


def _cleanup_preview_view(preview: CleanupJobPreview) -> CleanupPreviewView:
    return CleanupPreviewView(
        cleanup_job_id=preview.cleanup_job_id,
        phase=preview.phase.value,
        exact_count=len(preview.exact_ids),
        session_count=len(preview.session_ids),
        asset_count=len(preview.asset_keys),
        preview_digest=preview.preview_digest,
        expected_revision=preview.expected_revision,
        verified=preview.verified,
    )


def _cleanup_receipt_view(outcome: CleanupOutcome) -> CleanupReceiptView:
    return CleanupReceiptView(
        cleanup_job_id=outcome.cleanup_job_id,
        phase=outcome.phase.value,
        replayed=outcome.replayed,
        verified=outcome.verified,
        verified_counts=outcome.verified_counts,
        tombstoned=outcome.tombstoned,
    )


def _is_expired(expires_at: str | None) -> bool:
    """决定是否已过期（UTC 微秒 ISO；不可解析时不臆断，交给 DAO 新鲜核）。

    过期决定在 UI 层即拒绝，避免发出注定被 ``POLICY_DENIED`` 的写调用。
    """

    if expires_at is None:
        return False
    try:
        deadline = datetime.strptime(expires_at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        return False
    return deadline <= datetime.now(UTC)


def _origin_text(value: Any) -> str | None:
    """来源字段 → 文本；非字符串/空串返回 None（类型不符即未知，不猜语义）。"""

    if isinstance(value, str) and value:
        return value
    return None


def _origin_summary_items(value: Any) -> tuple[tuple[str, str], ...]:
    """``object_context.summary`` → 稳定的 (键, 文本) 序列；缺失/非映射为空元组。

    标量取 ``str()``；容器取 canonical JSON（``ensure_ascii=False`` + 键排序），
    保证复制文本可复现（同一事实同一文本）。
    """

    if not isinstance(value, dict):
        return ()
    items: list[tuple[str, str]] = []
    for key in sorted(value, key=str):
        item = value[key]
        if isinstance(item, (dict, list, tuple)):
            items.append((str(key), json.dumps(item, ensure_ascii=False, sort_keys=True)))
        else:
            items.append((str(key), str(item)))
    return tuple(items)


def _session_origin_view(
    object_context: str | None,
    origin_ref: str | None = None,
) -> SessionOriginView | None:
    """会话来源投影：优先 canonical JSON ``object_context``，无载荷时 ``origin_ref`` 兜底。

    JSON 非法或顶层不是对象 → None（不抛、不猜）；``origin_ref`` 仅在前者缺失
    （None/空串）时使用，按第一个 ``:`` 拆成 ``kind`` / ``object_id``。
    """

    if object_context:
        try:
            payload = json.loads(object_context)
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        return SessionOriginView(
            source_module=_origin_text(payload.get("source_module")),
            object_kind=_origin_text(payload.get("object_kind")),
            object_id=_origin_text(payload.get("object_id")),
            object_version=_origin_text(payload.get("object_version")),
            display_name=_origin_text(payload.get("display_name")),
            available_at=_origin_text(payload.get("available_at")),
            period=_origin_text(payload.get("period")),
            availability_state=_origin_text(payload.get("availability_state")),
            batch_ref=_origin_text(payload.get("batch_ref")),
            summary_items=_origin_summary_items(payload.get("summary")),
        )
    if not origin_ref:
        return None
    kind, separator, object_id = origin_ref.partition(":")
    return SessionOriginView(
        source_module=None,
        object_kind=kind or None,
        object_id=(object_id or None) if separator else None,
        object_version=None,
        display_name=None,
        available_at=None,
        period=None,
        availability_state=None,
        batch_ref=None,
        summary_items=(),
    )


def _session_draft_view(read: DraftRead) -> SessionDraftView:
    """DAO 读回 → 只读投影（无载荷时字段为 None，不伪造空正文/默认选择）。"""

    payload = read.payload
    return SessionDraftView(
        session_id=read.session_id,
        draft_revision=read.draft_revision,
        text=payload.text if payload is not None else None,
        mode=_tag_text(payload.mode) if payload is not None else None,
        purpose=_tag_text(payload.purpose) if payload is not None else None,
        research_date=payload.research_date if payload is not None else None,
        cutoff=payload.cutoff if payload is not None else None,
        source_refs=payload.source_refs if payload is not None else (),
        sources=(
            tuple(f"{_tag_text(ref.source_kind)}:{ref.source_id}@{ref.source_version}" for ref in payload.source_refs)
            if payload is not None
            else ()
        ),
        skills=(
            tuple(f"{ref.skill_id}@{ref.version}" for ref in payload.skill_versions) if payload is not None else ()
        ),
        mcp_services=(
            tuple(f"{ref.service_id}@{ref.config_version}" for ref in payload.mcp_selection)
            if payload is not None
            else ()
        ),
        customized_fields=payload.customized_fields if payload is not None else (),
        model_selection=payload.model_selection if payload is not None else None,
        send_target=payload.send_target if payload is not None else None,
        object_context=payload.object_context if payload is not None else None,
        role_prompt_selection=payload.role_prompt_selection if payload is not None else None,
        is_empty=read.is_empty,
        cleaned=read.cleaned,
        archived=read.archived,
        transferred=read.transferred,
        read_at=read.read_at,
    )


def _tag_text(value: Any) -> str | None:
    """枚举/文本标签 → 文本（None 透传，未知保持原值不猜语义）。"""

    if value is None:
        return None
    return getattr(value, "value", value)


def _execution_ids(executions: tuple[Any, ...]) -> frozenset[str]:
    return frozenset(execution.execution_id for execution in executions)


def _children_map(executions: tuple[Any, ...]) -> dict[str | None, list[Any]]:
    """按父子关系分组；父节点不在本页时归一为根（不丢节点、不猜归属）。"""

    ids = _execution_ids(executions)
    children: dict[str | None, list[Any]] = {}
    for execution in executions:
        parent = execution.parent_execution_id if execution.parent_execution_id in ids else None
        children.setdefault(parent, []).append(execution)
    return children


def _subtree_ids(executions: tuple[Any, ...], root_id: str) -> frozenset[str]:
    """计算某执行及其全部后代的 id 集（环形父子引用以已访问集合截断）。"""

    children = _children_map(executions)
    if root_id not in _execution_ids(executions):
        return frozenset()
    seen: set[str] = set()
    stack = [root_id]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(child.execution_id for child in children.get(current, ()))
    return frozenset(seen)


def _flatten_executions(
    executions: tuple[Any, ...],
    *,
    collapsed: frozenset[str],
    only_ids: frozenset[str] | None,
) -> tuple[ExecutionNodeView, ...]:
    """把执行父子关系展开为只读树（收起节点隐藏后代；仅展示 ``only_ids`` 子树）。"""

    children = _children_map(executions)
    ids = _execution_ids(executions)
    roots = [
        execution
        for execution in executions
        if execution.parent_execution_id not in ids
        or (only_ids is not None and execution.parent_execution_id not in only_ids)
    ]
    if only_ids is not None:
        roots = [execution for execution in roots if execution.execution_id in only_ids]
    nodes: list[ExecutionNodeView] = []

    def _walk(execution: Any, depth: int, path: frozenset[str]) -> None:
        child_nodes = children.get(execution.execution_id, ())
        visible_children = [child for child in child_nodes if child.execution_id not in path]
        nodes.append(
            ExecutionNodeView(
                execution_id=execution.execution_id,
                parent_execution_id=execution.parent_execution_id,
                display_state=execution.display_state,
                goal_coverage=execution.goal_coverage,
                model_attempt_count=execution.model_attempt_count,
                tool_call_count=execution.tool_call_count,
                active_ms=execution.active_ms,
                depth=depth,
                has_children=bool(visible_children),
                node_id=str(getattr(execution, "node_id", "") or ""),
                execution_kind=str(getattr(execution, "execution_kind", "") or ""),
                current_round_id=getattr(execution, "current_round_id", None),
                revision=int(getattr(execution, "revision", 0) or 0),
                dispatch_closed=bool(getattr(execution, "dispatch_closed", False)),
                step_index=len(nodes) + 1,
            )
        )
        if execution.execution_id in collapsed:
            return
        for child in visible_children:
            _walk(child, depth + 1, path | {execution.execution_id})

    for root in roots:
        _walk(root, 0, frozenset())
    return tuple(nodes)


def _branch_source_message_id(summary: Any) -> str | None:
    """会话分支元数据里的源消息 id（非分支会话/坏载荷返回 ``None``，不猜）。"""

    raw = getattr(summary, "branch_metadata", None)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(decoded, dict):
        return None
    value = decoded.get("source_message_id")
    return value if isinstance(value, str) and value else None


def _project_messages(
    messages: tuple[Any, ...],
    *,
    only_ids: frozenset[str] | None,
) -> tuple[SessionMessageView, ...]:
    """消息只读投影：选中子任务时只保留该子树消息，会话级消息（无 execution）始终保留。"""

    projected: list[SessionMessageView] = []
    for item in messages:
        if only_ids is not None and item.execution_id is not None and item.execution_id not in only_ids:
            continue
        role = getattr(item.role, "value", item.role)
        projected.append(
            SessionMessageView(
                message_id=item.message_id,
                role=role,
                body_text=item.body_text,
                body_available=item.body_text is not None,
                execution_id=item.execution_id,
                occurred_at=item.occurred_at,
                session_seq=int(getattr(item, "session_seq", 0) or 0),
                subject_revision=int(getattr(item, "subject_revision", 0) or 0),
            )
        )
    return tuple(projected)


def _result_verification_fields(result_payload: Any) -> tuple[str | None, int]:
    """结果载荷 → 核验投影；解析失败/缺字段一律 None/0（R21）。

    权威载荷把可信度元数据放在 ``trust`` 节点（``encode_research_result_payload``），
    不得从顶层取值——否则核验状态永远读不到、已知告警被丢弃（BT-03）。
    """

    if not isinstance(result_payload, str) or not result_payload:
        return None, 0
    try:
        decoded = json.loads(result_payload)
    except (TypeError, ValueError):
        return None, 0
    if not isinstance(decoded, dict):
        return None, 0
    trust = decoded.get("trust")
    if not isinstance(trust, dict):
        return None, 0
    verification = trust.get("verification_state")
    warnings = trust.get("data_warnings")
    count = len(warnings) if isinstance(warnings, list) else 0
    return (verification if isinstance(verification, str) else None, count)


def _project_artifacts(
    artifacts: tuple[Any, ...],
    *,
    only_ids: frozenset[str] | None,
) -> tuple[SessionArtifactView, ...]:
    """成果只读投影（成果必属某执行；选中子任务时只保留该子树成果）。"""

    projected: list[SessionArtifactView] = []
    for item in artifacts:
        if only_ids is not None and item.execution_id not in only_ids:
            continue
        verification_state, data_warning_count = _result_verification_fields(getattr(item, "result_payload", None))
        projected.append(
            SessionArtifactView(
                artifact_id=item.artifact_id,
                artifact_version=item.artifact_version,
                artifact_kind=item.artifact_kind,
                execution_id=item.execution_id,
                round_id=item.round_id,
                summary=item.summary,
                body_text=item.body_text,
                body_available=item.body_text is not None,
                published_at=item.published_at,
                verification_state=verification_state,
                data_warning_count=data_warning_count,
            )
        )
    return tuple(projected)


def _normalized_selection(executions: tuple[Any, ...], selected: str | None) -> str | None:
    """选中项在新快照中不存在时回落为整会话视图（不展示不可解释的空子树）。"""

    if selected is None:
        return None
    return selected if selected in _execution_ids(executions) else None


def _normalized_collapsed(executions: tuple[Any, ...], collapsed: tuple[str, ...]) -> tuple[str, ...]:
    """收起集合按当前快照裁剪（已消失的执行不长期占用状态）。"""

    ids = _execution_ids(executions)
    return tuple(sorted(execution_id for execution_id in collapsed if execution_id in ids))


def _research_route(snapshot: Any) -> Mapping[str, Any] | None:
    """从连接目录快照取研究场景路由（缺失/停用/无候选返回 None，不猜默认）。"""

    for route in getattr(snapshot, "scenario_routes", ()) or ():
        if not isinstance(route, Mapping) or route.get("scenario_id") != AGENT_RESEARCH_SCENARIO_ID:
            continue
        if not route.get("enabled") or not route.get("candidates"):
            return None
        return route
    return None


def _research_connections(snapshot: Any) -> dict[str, Mapping[str, Any]]:
    """连接目录快照 → connection_id → 连接定义（非映射行跳过，不臆造字段）。"""

    connections: dict[str, Mapping[str, Any]] = {}
    for connection in getattr(snapshot, "connections", ()) or ():
        if not isinstance(connection, Mapping):
            continue
        connection_id = connection.get("connection_id")
        if isinstance(connection_id, str) and connection_id:
            connections.setdefault(connection_id, connection)
    return connections


def _positive_int(value: object) -> int | None:
    """正整数读取（布尔/非法值 → None）。"""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def build_model_connection_options(snapshot: Any) -> tuple[ModelConnectionOption, ...]:
    """研究场景路由候选 → 工具栏连接选项（全序保留，非法候选带拒绝 key）。

    只投影 ``resolve_agent_model_binding`` 实际会解算的同一条路径
    （``scenario_routes[agent_research].candidates``）；不在该路由内的连接不出现在
    选项里（选了也不生效，选择时显式拒绝）。
    """

    route = _research_route(snapshot)
    if route is None:
        return ()
    connections = _research_connections(snapshot)
    options: list[ModelConnectionOption] = []
    seen: set[str] = set()
    for index, raw_id in enumerate(route.get("candidates") or (), start=1):
        if not isinstance(raw_id, str) or not raw_id or raw_id in seen:
            continue
        seen.add(raw_id)
        connection = connections.get(raw_id)
        if connection is None:
            options.append(
                ModelConnectionOption(
                    connection_id=raw_id,
                    display_name=raw_id,
                    model="",
                    context_window=None,
                    position=index,
                    effective=False,
                    reject_key="agent_research_model_selection_unknown",
                )
            )
            continue
        name = connection.get("name")
        model = connection.get("model")
        enabled = bool(connection.get("enabled", True))
        options.append(
            ModelConnectionOption(
                connection_id=raw_id,
                display_name=name if isinstance(name, str) and name else raw_id,
                model=model if isinstance(model, str) else "",
                context_window=_positive_int(connection.get("context_window")),
                position=index,
                effective=not options,
                reject_key=None if enabled else "agent_research_model_selection_disabled",
            )
        )
    return tuple(options)


def _frozen_role_version(role_key: str) -> str | None:
    """角色 Prompt 版本：优先设置页已保存版本，缺省用默认版本（与叶运行同源）。"""

    defaults = ROLE_PROMPT_DEFAULTS.get(role_key)
    if defaults is None:
        return None
    default_version = defaults[1]
    saved = ConfigHandler.get_ai_role_prompt_version(role_key)
    version = saved if isinstance(saved, str) and saved.strip() else default_version
    return version if isinstance(version, str) and version.strip() else None


def build_role_options() -> tuple[RoleOption, ...]:
    """研究角色选项：主角色可选；子角色仅由主角色分配执行，选择即显式拒绝。"""

    options: list[RoleOption] = []
    for role_key in RESEARCH_ROLE_KEYS:
        version = _frozen_role_version(role_key)
        reject_key: str | None = None
        if role_key not in ROLE_PROMPT_DEFAULTS:
            reject_key = "agent_research_role_selection_unknown"
        elif version is None:
            reject_key = "agent_research_role_selection_version_missing"
        elif role_key != _RESEARCH_MAIN_ROLE:
            reject_key = "agent_research_role_selection_child_role"
        options.append(
            RoleOption(
                role_key=role_key,
                name_key=ROLE_PROMPT_NAME_KEYS.get(role_key, "agent_research_role_name_unknown"),
                version=version,
                reject_key=reject_key,
            )
        )
    return tuple(options)


def _decimal_amount(value: object) -> Decimal | None:
    """金额读取：非法/缺失 → None（未知不填 0）。"""

    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None


def cost_state_view(
    state: str,
    *,
    known_cny: Decimal | None = None,
    reserved_cny: Decimal | None = None,
    unpriced_attempts: int | None = None,
    truncated: bool = False,
    read_error: str | None = None,
    total_duration_ms: int | None = None,
    unmeasured_duration_attempts: int = 0,
) -> CostUsageView:
    """费用状态 → 只读视图（未知/未计价不提升为已知金额）。"""

    return CostUsageView(
        state=state,
        state_key=COST_STATE_KEYS.get(state, COST_STATE_KEYS["unknown"]),
        known_cny=known_cny,
        reserved_cny=reserved_cny,
        unpriced_attempts=unpriced_attempts,
        truncated=truncated,
        read_error=read_error,
        total_duration_ms=total_duration_ms,
        unmeasured_duration_attempts=unmeasured_duration_attempts,
    )


def unavailable_cost_view(error_key: str | None = None) -> CostUsageView:
    """费用读取面不可用/失败（不显示 0，不冒充已结算）。"""

    return cost_state_view("failed" if error_key else "unknown", read_error=error_key)


def _projection_duration_fields(projection: Any) -> tuple[int | None, int]:
    """账本投影 → (耗时合计, 未测量数)；非法/缺失读数按未知处理（R21）。"""

    total = getattr(projection, "total_duration_ms", None)
    valid_total = total if isinstance(total, int) and not isinstance(total, bool) and total >= 0 else None
    unmeasured = getattr(projection, "unmeasured_duration_attempts", 0)
    valid_unmeasured = (
        unmeasured if isinstance(unmeasured, int) and not isinstance(unmeasured, bool) and unmeasured >= 0 else 0
    )
    return valid_total, valid_unmeasured


def _parse_wire_moment(value: object) -> datetime | None:
    """wire 时间戳（``...Z``）→ 带时区时间；非字符串/非法文案 → None（未知不猜）。"""

    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _delta_ms(later: object, earlier: object) -> int | None:
    """两时间戳差（毫秒）：任一端缺失/非法或出现负值 → None（不臆造区间）。"""

    end = _parse_wire_moment(later)
    start = _parse_wire_moment(earlier)
    if end is None or start is None:
        return None
    delta_ms = int((end - start).total_seconds() * 1000)
    return delta_ms if delta_ms >= 0 else None


def _user_intake_moment(snapshot: Any) -> object:
    """本执行首个用户提问的提交时刻（消息页内最早 ``role=user`` 的 committed_at）。"""

    items = getattr(getattr(snapshot, "messages_page", None), "items", ()) or ()
    candidates: list[object] = []
    for item in items:
        if getattr(item, "role", None) != MessageRole.USER:
            continue
        committed_at = getattr(item, "committed_at", None)
        if _parse_wire_moment(committed_at) is not None:
            candidates.append(committed_at)
    if not candidates:
        return None
    return min(candidates, key=lambda value: cast(datetime, _parse_wire_moment(value)))


def _user_wait_ms(snapshot: Any) -> int | None:
    """用户等待：需要答复→答复被消费的累计时长（任一答复缺失/未消费 → 未知）。"""

    decisions = tuple(getattr(snapshot, "decisions", ()) or ())
    answered = [
        decision
        for decision in decisions
        if getattr(decision, "answer_schema", None) is not None
        or getattr(decision, "answer_consumed_at", None) is not None
    ]
    if not answered:
        return None
    total = 0
    for decision in answered:
        waited = _delta_ms(
            getattr(decision, "answer_consumed_at", None),
            getattr(decision, "created_at", None),
        )
        if waited is None:
            return None
        total += waited
    return total


def _save_ms(snapshot: Any) -> int | None:
    """保存：工作结束（execution.ended_at）→ 成果发布（published_at 最大值）。"""

    execution = getattr(snapshot, "execution", None)
    ended_at = getattr(execution, "ended_at", None)
    items = getattr(getattr(snapshot, "artifacts_page", None), "items", ()) or ()
    published: list[str] = [
        item.published_at
        for item in items
        if isinstance(getattr(item, "published_at", None), str) and getattr(item, "published_at", "")
    ]
    if not published:
        return None
    latest = max(published, key=lambda value: cast(datetime, _parse_wire_moment(value)))
    return _delta_ms(latest, ended_at)


def derive_duration_values(snapshot: Any) -> dict[str, int | None]:
    """执行快照 → 五段耗时毫秒值（无来源/不可解算的段为 None，由视图显式未知）。

    来源字段：
    - 排队：``message.committed_at``(role=user 最早) → ``execution.created_at``；
    - 用户等待：``decision.created_at`` → ``decision.answer_consumed_at``（逐条求和）；
    - 实际工作：``execution.active_ms``（既有累计活跃时长）；
    - 模型等待：无可见 attempt 时间戳投影 → 未知；
    - 保存：``execution.ended_at`` → ``artifact.published_at``（最大值）。
    """

    execution = getattr(snapshot, "execution", None)
    return {
        "queue": _delta_ms(getattr(execution, "created_at", None), _user_intake_moment(snapshot)),
        "user_wait": _user_wait_ms(snapshot),
        "work": getattr(getattr(snapshot, "usage", None), "active_ms", None),
        "model_wait": None,
        "save": _save_ms(snapshot),
    }


def build_duration_segments(
    *,
    active_ms: int | None = None,
    queue_ms: int | None = None,
    user_wait_ms: int | None = None,
    model_wait_ms: int | None = None,
    save_ms: int | None = None,
) -> tuple[DurationSegment, ...]:
    """五段耗时投影：有来源事实给毫秒，缺来源显式未知（R21，不以 0 冒充）。"""

    values: Mapping[str, int | None] = {
        "queue": queue_ms,
        "user_wait": user_wait_ms,
        "work": active_ms,
        "model_wait": model_wait_ms,
        "save": save_ms,
    }
    return tuple(
        DurationSegment(
            segment,
            label_key,
            source_key,
            values.get(segment),
            None if values.get(segment) is not None else DURATION_UNKNOWN_KEY,
        )
        for segment, label_key, source_key in DURATION_SEGMENTS
    )


def _billing_of(connection: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """连接计费子域（缺失按空映射；不臆造单价）。"""

    billing = connection.get("billing") if connection is not None else None
    return billing if isinstance(billing, Mapping) else {}


def estimate_budget(
    *,
    text: str,
    connection: Mapping[str, Any] | None,
    token_counter: Callable[[str, str | None], tuple[int, bool]],
) -> BudgetEstimate:
    """发送前预算：按连接计费快照 + 正文 token 估算（不可估即显式未计价/未知）。

    估算口径如实标注（仅正文 + 输出预留），不把「未含系统提示/资料/工具」的
    小计伪装成整次请求的确定费用；单价缺失或按用量计费时不给金额（R21）。
    """

    billing = _billing_of(connection)
    unit_key = "agent_research_budget_unit_per_request"
    if connection is None:
        return BudgetEstimate(
            state=BUDGET_UNKNOWN,
            state_key="agent_research_budget_unknown_no_model",
            amount_cny=None,
            unit_key=unit_key,
            basis_key=None,
            input_tokens=None,
            output_reserve_tokens=None,
            tokens_verified=False,
        )
    if billing.get("mode") != "estimate_cost":
        return BudgetEstimate(
            state=BUDGET_UNPRICED,
            state_key="agent_research_budget_unpriced_usage_only",
            amount_cny=None,
            unit_key=unit_key,
            basis_key=None,
            input_tokens=None,
            output_reserve_tokens=None,
            tokens_verified=False,
        )
    if billing.get("pricing_unit") != "llm_tokens":
        return BudgetEstimate(
            state=BUDGET_UNPRICED,
            state_key="agent_research_budget_unpriced_encoder",
            amount_cny=None,
            unit_key=unit_key,
            basis_key=None,
            input_tokens=None,
            output_reserve_tokens=None,
            tokens_verified=False,
        )
    input_price = _decimal_amount(billing.get("input_price_per_m"))
    output_price = _decimal_amount(billing.get("output_price_per_m"))
    if input_price is None or output_price is None:
        return BudgetEstimate(
            state=BUDGET_UNPRICED,
            state_key="agent_research_budget_unpriced_price_missing",
            amount_cny=None,
            unit_key=unit_key,
            basis_key=None,
            input_tokens=None,
            output_reserve_tokens=None,
            tokens_verified=False,
        )
    stripped = text.strip()
    if not stripped:
        return BudgetEstimate(
            state=BUDGET_UNKNOWN,
            state_key="agent_research_budget_unknown_no_text",
            amount_cny=None,
            unit_key=unit_key,
            basis_key=None,
            input_tokens=None,
            output_reserve_tokens=None,
            tokens_verified=False,
        )
    model_ref = connection.get("model") if connection is not None else None
    provider = connection.get("provider") if connection is not None else None
    tokenizer_model = (
        f"{provider}/{model_ref}"
        if isinstance(provider, str) and provider and isinstance(model_ref, str) and model_ref
        else (model_ref if isinstance(model_ref, str) and model_ref else None)
    )
    input_tokens, verified = token_counter(stripped, tokenizer_model)
    # 惰性 import：避免 UI 模块导入期拉入 AI 服务组合根重依赖。
    from services.ai_service.token_budget import OUTPUT_RESERVE_TOKENS

    total = (
        Decimal(input_tokens) / Decimal(1_000_000) * input_price
        + Decimal(OUTPUT_RESERVE_TOKENS) / Decimal(1_000_000) * output_price
    )
    return BudgetEstimate(
        state=BUDGET_ESTIMATED,
        state_key="agent_research_budget_estimated",
        amount_cny=total,
        unit_key=unit_key,
        basis_key="agent_research_budget_basis",
        input_tokens=input_tokens,
        output_reserve_tokens=OUTPUT_RESERVE_TOKENS,
        tokens_verified=verified,
    )


def _default_model_catalog() -> ModelCatalogPort | None:
    """生产缺省连接目录（惰性 import：UI 不 import app，只依赖服务层只读快照）。"""

    from services.model_configuration_service import ModelConfigurationService

    return cast(ModelCatalogPort, ModelConfigurationService())


def _default_token_counter(text: str, model: str | None) -> tuple[int, bool]:
    """生产缺省 token 计数（惰性 import：避免 UI 模块导入期拉入 AI 服务重依赖）。"""

    from services.ai_service.token_budget import count_tokens_with_basis

    return count_tokens_with_basis(text, model)


def _materials_transfer_supported(service: object | None) -> bool:
    """资料并入/转移能力探测：仅当 facade 同时具备读稿与转移命令入口才可用。"""

    if service is None:
        return False
    return callable(getattr(service, "read_draft", None)) and callable(getattr(service, "transfer_draft", None))


def _material_view(
    *,
    kind: str,
    display_name: str,
    source_id: str,
    source_version: str,
    read_state: str,
    reason_code: str | None,
    captured_at: str | None,
    content_at: str | None,
    byte_size: int | None,
    codepoints: int | None,
) -> ResearchMaterialView:
    return ResearchMaterialView(
        key=f"{kind}:{source_id}:{source_version}",
        kind=kind,
        display_name=display_name or source_id,
        source_id=source_id,
        source_version=source_version,
        read_state=read_state,
        reason_code=reason_code,
        captured_at=captured_at,
        content_at=content_at,
        byte_size=byte_size,
        codepoints=codepoints,
    )


def _material_from_candidate(candidate: MaterialCandidate) -> tuple[ResearchMaterialView | None, str | None]:
    """候选资料 → 已读状态投影；返回 ``(视图, None)`` 或 ``(None, 拒绝原因码)``。

    只对内置文本格式做真实解码并标「已读」；PDF/XLSX/图片等未接线解析标「未读」
    并给 ``material_extraction_not_wired``，绝不伪造已读（R21）。
    """

    if candidate.kind not in MATERIAL_KINDS:
        return None, "material_kind_invalid"
    captured_at = candidate.captured_at
    content_at = candidate.content_at
    if candidate.kind == MATERIAL_KIND_FILE:
        data = candidate.data
        if data is None:
            return None, "material_content_missing"
        size = len(data)
        if size > MATERIAL_MAX_BYTES:
            return None, "material_bytes_exceeded"
        display_name = candidate.display_name or "file"
        source_id = candidate.source_id or f"file:{display_name}"
        source_version = candidate.source_version or hashlib.sha256(data).hexdigest()
        if PurePath(display_name).suffix.lower() not in _TEXTUAL_SUFFIXES:
            return (
                _material_view(
                    kind=candidate.kind,
                    display_name=display_name,
                    source_id=source_id,
                    source_version=source_version,
                    read_state=MATERIAL_READ_UNREAD,
                    reason_code="material_extraction_not_wired",
                    captured_at=captured_at,
                    content_at=content_at,
                    byte_size=size,
                    codepoints=None,
                ),
                None,
            )
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return (
                _material_view(
                    kind=candidate.kind,
                    display_name=display_name,
                    source_id=source_id,
                    source_version=source_version,
                    read_state=MATERIAL_READ_UNREAD,
                    reason_code="material_decode_failed",
                    captured_at=captured_at,
                    content_at=content_at,
                    byte_size=size,
                    codepoints=None,
                ),
                None,
            )
        codepoints = len(text)
        truncated = codepoints > MATERIAL_MAX_CODEPOINTS
        return (
            _material_view(
                kind=candidate.kind,
                display_name=display_name,
                source_id=source_id,
                source_version=source_version,
                read_state=MATERIAL_READ_PARTIAL if truncated else MATERIAL_READ_READY,
                reason_code="material_truncated" if truncated else None,
                captured_at=captured_at,
                content_at=content_at,
                byte_size=size,
                codepoints=codepoints,
            ),
            None,
        )
    if candidate.kind == MATERIAL_KIND_FRAGMENT:
        text = candidate.text
        if text is None or not text.strip():
            return None, "material_empty"
        encoded = text.encode("utf-8")
        if len(encoded) > MATERIAL_MAX_BYTES:
            return None, "material_bytes_exceeded"
        display_name = candidate.display_name or "fragment"
        source_id = candidate.source_id or f"fragment:{hashlib.sha256(encoded).hexdigest()[:16]}"
        source_version = candidate.source_version or hashlib.sha256(encoded).hexdigest()
        codepoints = len(text)
        truncated = codepoints > MATERIAL_MAX_CODEPOINTS
        return (
            _material_view(
                kind=candidate.kind,
                display_name=display_name,
                source_id=source_id,
                source_version=source_version,
                read_state=MATERIAL_READ_PARTIAL if truncated else MATERIAL_READ_READY,
                reason_code="material_truncated" if truncated else None,
                captured_at=captured_at,
                content_at=content_at,
                byte_size=len(encoded),
                codepoints=codepoints,
            ),
            None,
        )
    if not candidate.source_id or not candidate.source_version:
        return None, "material_reference_invalid"
    text = candidate.text or ""
    if not text.strip():
        return (
            _material_view(
                kind=candidate.kind,
                display_name=candidate.display_name or candidate.source_id,
                source_id=candidate.source_id,
                source_version=candidate.source_version,
                read_state=MATERIAL_READ_UNREAD,
                reason_code="material_reference_not_read",
                captured_at=captured_at,
                content_at=content_at,
                byte_size=None,
                codepoints=None,
            ),
            None,
        )
    codepoints = len(text)
    truncated = codepoints > MATERIAL_MAX_CODEPOINTS
    return (
        _material_view(
            kind=candidate.kind,
            display_name=candidate.display_name or candidate.source_id,
            source_id=candidate.source_id,
            source_version=candidate.source_version,
            read_state=MATERIAL_READ_PARTIAL if truncated else MATERIAL_READ_READY,
            reason_code="material_truncated" if truncated else None,
            captured_at=captured_at,
            content_at=content_at,
            byte_size=len(text.encode("utf-8")),
            codepoints=codepoints,
        ),
        None,
    )


def _to_service_material(material: ResearchMaterialView) -> Any:
    """UI 资料视图 → 服务层资料事实（惰性 import：UI 不在导入期拉入服务重依赖）。"""

    from services.agent_service.business_research import ResearchMaterial

    read_state = {
        MATERIAL_READ_READY: ReadState.READY,
        MATERIAL_READ_PARTIAL: ReadState.PARTIAL,
    }.get(material.read_state, ReadState.UNKNOWN)
    return ResearchMaterial(
        kind=material.kind,
        source_id=material.source_id,
        source_version=material.source_version,
        display_name=material.display_name,
        read_state=read_state,
        missing_reason=material.reason_code,
        captured_at=material.captured_at,
        content_at=material.content_at,
        byte_size=material.byte_size,
    )


def _materials_command_id(
    target_session_id: str, target_revision: int, materials: Sequence[ResearchMaterialView]
) -> str:
    """幂等命令 id：目标 + 预期版 + 资料清单摘要（重复点击复用同一命令）。"""

    fingerprint = "|".join(f"{material.key}@{material.source_version}" for material in materials)
    digest = hashlib.sha256(f"{target_session_id}:{target_revision}:{fingerprint}".encode()).hexdigest()
    return f"ui-materials-{digest[:32]}"


def _business_research_preparer(service: Any) -> Any:
    from services.agent_service.business_research import BusinessResearchPreparer

    preparer = getattr(service, "_business_research_preparer", None)
    if preparer is not None:
        return preparer
    return BusinessResearchPreparer(service)


def _ancestor_path(executions: tuple[Any, ...], execution_id: str | None) -> tuple[str, ...]:
    """从根到该执行的父链（不含自身；父不在本页或环形引用即截断）。"""

    if execution_id is None:
        return ()
    parents = {execution.execution_id: execution.parent_execution_id for execution in executions}
    path: list[str] = []
    seen: set[str] = set()
    current = parents.get(execution_id)
    while isinstance(current, str) and current in parents and current not in seen:
        seen.add(current)
        path.append(current)
        current = parents[current]
    path.reverse()
    return tuple(path)


def _progress_summary(
    *,
    session_known: bool,
    executions: Sequence[Any],
    pending_count: int,
    artifact_count: int,
    streaming: bool,
) -> ProgressSummaryView:
    """首层进度四问（由已知事实推导；未读到会话时四项全为显式未知，R21）。"""

    if not session_known:
        return _UNKNOWN_PROGRESS
    active = any(getattr(item, "display_state", None) in _ACTIVE_DISPLAY_STATES for item in executions)
    if streaming:
        doing = PROGRESS_DOING_STREAMING
    elif active:
        doing = PROGRESS_DOING_RUNNING
    elif pending_count > 0:
        doing = PROGRESS_DOING_WAITING_USER
    elif executions:
        doing = PROGRESS_DOING_IDLE
    else:
        doing = PROGRESS_DOING_NONE
    waiting = PROGRESS_WAITING_USER if pending_count > 0 else PROGRESS_WAITING_NONE
    saved = PROGRESS_SAVED_ARTIFACTS if artifact_count > 0 else PROGRESS_SAVED_NONE
    if pending_count > 0:
        next_key = PROGRESS_NEXT_ANSWER
    elif streaming or active:
        next_key = PROGRESS_NEXT_WAIT
    else:
        next_key = PROGRESS_NEXT_IDLE
    return ProgressSummaryView(doing_key=doing, waiting_key=waiting, saved_key=saved, next_key=next_key)


#: 控制动作文案 key（显式命令族；不按模糊参数切换动作）。
CONTROL_LABEL_KEYS: Final[dict[str, str]] = {
    "pause": "agent_research_control_pause",
    "resume": "agent_research_control_resume",
    "terminate": "agent_research_control_terminate",
    "close_unknown": "agent_research_control_close_unknown",
    "withdraw_queued": "agent_research_control_withdraw",
    "retry": "agent_research_control_retry",
}

#: 不可用原因 key（不可用动作一律显式禁用并给原因，不静默隐藏）。
CONTROL_DISABLED_TERMINAL: Final[str] = "agent_research_control_disabled_terminal"
CONTROL_DISABLED_NOT_PAUSABLE: Final[str] = "agent_research_control_disabled_not_pausable"
CONTROL_DISABLED_NO_ROUND: Final[str] = "agent_research_control_disabled_no_round"
CONTROL_DISABLED_NOT_RESUMABLE: Final[str] = "agent_research_control_disabled_not_resumable"
CONTROL_DISABLED_DISPATCHED: Final[str] = "agent_research_control_disabled_dispatched"
CONTROL_DISABLED_RETRY_STATE: Final[str] = "agent_research_control_disabled_retry_state"
CONTROL_DISABLED_RETRY_ROOT: Final[str] = "agent_research_control_disabled_retry_root"
CONTROL_UNAVAILABLE_KEY: Final[str] = "agent_research_control_unavailable"

#: 控制命令键前缀（按执行身份 + 版 + 原因派生稳定键，双击/重传命中同一命令）。
_CONTROL_COMMAND_KEY_PREFIX = "ui-control:"


def _control_action(
    kind: str,
    *,
    enabled: bool,
    disabled_reason_key: str | None = None,
    requires_reason: bool = False,
) -> ControlActionView:
    return ControlActionView(
        kind=kind,
        label_key=CONTROL_LABEL_KEYS[kind],
        enabled=enabled,
        disabled_reason_key=None if enabled else disabled_reason_key,
        requires_reason=requires_reason,
    )


def control_actions_for(node: ExecutionNodeView, *, root: ExecutionNodeView | None) -> tuple[ControlActionView, ...]:
    """按节点/根事实给出控制动作表（纯函数；不可用给原因，不猜可提交）。

    - 暂停/继续/终止/未知结案：任一非终态节点可用；暂停要求有效轮；
    - 撤回：仅未派发排队项（无有效轮、门闩未关）可用；
    - 重试：仅非根的可重试叶（``failed`` / ``ended``）且根处于可重试状态时可用。
    """

    terminal = node.display_state in NON_RECOVERABLE_DISPLAY_STATES
    has_round = node.current_round_id is not None
    actions: list[ControlActionView] = []

    if node.display_state in PAUSABLE_DISPLAY_STATES:
        actions.append(_control_action("pause", enabled=has_round, disabled_reason_key=CONTROL_DISABLED_NO_ROUND))
    elif node.display_state in RESUMABLE_DISPLAY_STATES:
        actions.append(_control_action("pause", enabled=False, disabled_reason_key=CONTROL_DISABLED_NOT_PAUSABLE))
    else:
        actions.append(
            _control_action(
                "pause",
                enabled=False,
                disabled_reason_key=CONTROL_DISABLED_TERMINAL if terminal else CONTROL_DISABLED_NOT_PAUSABLE,
            )
        )

    actions.append(
        _control_action(
            "resume",
            enabled=node.display_state in RESUMABLE_DISPLAY_STATES,
            disabled_reason_key=CONTROL_DISABLED_TERMINAL if terminal else CONTROL_DISABLED_NOT_RESUMABLE,
        )
    )
    actions.append(
        _control_action(
            "terminate",
            enabled=not terminal,
            disabled_reason_key=CONTROL_DISABLED_TERMINAL,
            requires_reason=True,
        )
    )
    actions.append(
        _control_action(
            "close_unknown",
            enabled=not terminal,
            disabled_reason_key=CONTROL_DISABLED_TERMINAL,
            requires_reason=True,
        )
    )
    withdrawable = node.display_state in WITHDRAWABLE_DISPLAY_STATES and not has_round and not node.dispatch_closed
    actions.append(
        _control_action(
            "withdraw_queued",
            enabled=withdrawable,
            disabled_reason_key=CONTROL_DISABLED_TERMINAL if terminal else CONTROL_DISABLED_DISPATCHED,
        )
    )
    if node.parent_execution_id is not None:
        retryable_leaf = node.display_state in RETRYABLE_LEAF_DISPLAY_STATES
        root_retryable = (
            root is not None
            and root.display_state in RETRYABLE_EXECUTION_DISPLAY_STATES
            and root.current_round_id is not None
        )
        actions.append(
            _control_action(
                "retry",
                enabled=retryable_leaf and root_retryable,
                disabled_reason_key=CONTROL_DISABLED_RETRY_ROOT if retryable_leaf else CONTROL_DISABLED_RETRY_STATE,
            )
        )
    return tuple(actions)
