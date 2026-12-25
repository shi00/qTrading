"""Agent 统一服务入口（DD §4.1/§4.2）。

本模块只做**事实读写的服务边界**：所有持久事实由 ``AgentDao`` 在显式事务内读写，
服务层不另建执行推进器、不缓存可写状态。

当前分片交付只读查询面与 ``aclose``（F-01 前置）：

- ``read_command`` 查命令保存/投递/消费原事实（§4.2，不生成新决定）；
- ``read_session`` / ``get_snapshot`` / ``read_events`` / ``observe_session`` 为
  §4.1/§4.2 读取入口，直接复用 C-03 一致读取截点与观察实现；
- ``read_cost_projection`` 以 operation 行的 ``invocation_id`` / ``attempt_refs``
  引用原模型调度账本只读投影费用（0 / 已知金额 / 预留 / 未计价 / 读取失败分列，
  不写库、不估算补齐）；
- ``read_delivery`` 查回原交付 manifest 与当前修订（§10.5 unknown/中断核对）；
- ``control`` / ``answer`` / ``search`` / ``stop_using`` / ``mark_read`` 为 §4.1
  统一合同写入口，一律委托既有 DAO 事务；``wait_result`` 为只读等待（组合快照与
  事件，零持久化），超时返回「未收敛」事实而不伪造成果；
- ``submit`` / ``deliver_artifact`` 等写路径中，``submit`` 先落定受理事务；组合根
  注入 ``ResearchDispatcher`` 时，受理成功后立即把回执投递给持久父研究 workflow
  （派发失败/门闩关闭只产生零派发事实，不改写受理）；``submit_and_dispatch``
  额外返回派发事实，未注入派发器时零派发并如实返回 ``dispatch=None``。
- ``set_skill_enabled`` / ``resolve_role_skill_selection`` 承载用户级 Skill 启停与
  角色默认/手选版本解析（F12/F13），只委托 ``SkillCatalogService`` 与既有 DAO；
- ``save_draft`` 只做本地草稿 CAS 持久（不产生派发/费用），随 F-03 交付；
- ``change_session`` 只做会话元数据 CAS（create/rename/pin/archive/unarchive）与
  修订/分支的准备（revise 只核源消息/截点、不改会话因果头；branch 新建会话并
  引用原消息身份/版本/截点，不复制正文、不派发）；因果头在 ``accept_request``
  以修订声明受理新意图时随该事务原子切换（R2-I25）；
- ``transfer_draft`` / ``read_draft_transfer`` 只做草稿跨会话移入与原阶段查回
  （不发送、不派发研究、零费用）。

``aclose`` 只标记服务关闭并拒绝后续读取；DAO/Engine 生命周期归应用组合根
（DD §10.6：宿主关闭由 Runtime 前置门闩编排，服务不越权释放共享引擎）。
"""

from __future__ import annotations

import asyncio
import json
import math
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Protocol, cast

from core.agent_types import (
    NON_RECOVERABLE_DISPLAY_STATES,
    AcceptRequest,
    AgentErrorCode,
    AgentServiceError,
    AgentValidationError,
    AnswerCommandFact,
    AnswerDeliveryOutcome,
    AnswerDeliveryRequest,
    AnswerReceipt,
    ArtifactRead,
    ArtifactReadQuery,
    BusinessSourceItem,
    BusinessSourceRegistrationReceipt,
    ClarificationAnswerFact,
    ClarificationFact,
    CommandReceipt,
    CommandRef,
    CommitState,
    ConsumeAnswerRequest,
    CostProjection,
    DeliveryRead,
    DeliveryState,
    DraftRead,
    DraftReadQuery,
    DraftReceipt,
    DraftSaveCommand,
    DraftTransferCommand,
    DraftTransferReceipt,
    EventPage,
    EventReadQuery,
    ExecutionControlReceipt,
    ExecutionControlRequest,
    GrantRevisionRequest,
    HistoryPage,
    HistoryQuery,
    LEAF_CLARIFICATION_DECISION_KIND,
    LeafQuestionSpec,
    MarkAnswerDeliveredRequest,
    OperationRead,
    OperationReadQuery,
    PendingAnswerPage,
    PlanItemSnapshot,
    PlanProposal,
    Purpose,
    ReadMarkCommand,
    ReadMarkReceipt,
    ResearchEvent,
    ResearchSnapshot,
    RetryCommandRecord,
    RetryExecutionReceipt,
    RetryExecutionRequest,
    RevisionReceipt,
    ReviseQueuedRequest,
    SaveAnswerRequest,
    TOOL_PERMISSION_DECISION_KIND,
    SaveClarificationDecisionRequest,
    SessionRead,
    SessionReadQuery,
    RoleSkillAssignment,
    RoleSkillAssignmentReceipt,
    SessionChangeCommand,
    SkillUninstallReceipt,
    SkillVersionRef,
    SkillVersionView,
    SourceKind,
    SourceRead,
    SourceReadQuery,
    SourceRegistrationRequest,
    SourceStopCommand,
    SourceStopReceipt,
    SubmissionReceipt,
    ToolGrantFact,
    derive_accept_identity,
    derive_retry_workflow_id,
    derive_round_id,
    json_doc,
    plan_spec_digest,
    sha256_hex,
    stable_id,
    validate_draft_read_query,
    validate_draft_save_command,
    validate_draft_transfer_command,
    validate_history_query,
    validate_read_mark_command,
    validate_session_change_command,
    decode_json_doc,
    decode_source_version_ref,
)
from data.persistence.app_state_service import list_app_state, set_app_state
from data.persistence.daos.agent_dao import AgentDao
from data.persistence.daos.ai_usage_dao import AIUsageDao
from data.persistence.daos.base_dao import EngineDisposedError
from services.agent_service.comparison import (
    ACCEPT_FAILED_PREFIX,
    DISPATCH_FAILED_PREFIX,
    STOP_REASON_USER_ENDED_GROUP,
    ComparisonGroupStopOutcome,
    ComparisonGroupView,
    ComparisonLaneObservation,
    ComparisonLaneReceipt,
    ComparisonReadQuery,
    ComparisonRunReceipt,
    ComparisonSubmissionReceipt,
    ComparisonSubmissionRequest,
    FrozenComparisonGroup,
    LaneWithdrawal,
    LaneWithdrawer,
    apply_persisted_lane_notes,
    build_comparison_view,
    build_lane_accept_request,
    comparison_export_rows,
    decode_comparison_manifest,
    drive_comparison_group,
    execute_group_stop,
    freeze_comparison_group,
    observations_from_executions,
    plan_lane_queue,
    plan_lane_retry,
    require_group_lane_consistency,
    verify_group_manifest_authority,
)
from services.agent_service.answer_events import resolve_native_answer_event
from services.agent_service.comparison_notes import AppStateComparisonLaneNotes, ComparisonLaneNotesPort
from services.agent_service.control import RetryLauncher, plan_retry
from services.agent_service.dispatch import (
    BindingIdentityProvider,
    DispatchOutcome,
    ResearchDispatcher,
    ResearchWorkflowResult,
)
from services.agent_service.main_turn import derive_frozen_selection_policy, plan_spec_from_proposal
from services.agent_service.skills import (
    SkillAvailabilityReceipt,
    SkillCatalogService,
    SkillImportReceipt,
    SkillPackageImportRequest,
)
from services.agent_service.sources import BusinessSourceService
from pydantic_ai_harness.ask_user import (
    AskUserAnswer,
    AskUserRequest,
    AskUserResponse,
    Question,
    QuestionOption,
    check_response,
)

from utils.error_classifier import classify_error, classify_severity
from utils.loop_local import get_loop_local
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from core.model_management_types import StockAgentCall
    from services.ai_service.scenario_dispatch import ScenarioDispatch


@dataclass(frozen=True, slots=True)
class WaitResult:
    """``wait_result`` 观察结果：收敛与否如实分列，超时不伪造成果（R21）。

    ``snapshot`` 恒为最后一次一致读取的事实（超时也返回该事实，调用方据此区分
    「还没结果」与「读失败」）；``events`` 为本次等待窗口内追平的事件增量，
    不带持久化副作用。
    """

    execution_id: str
    display_state: str
    converged: bool
    timed_out: bool
    elapsed_ms: int
    snapshot: ResearchSnapshot
    events: tuple[ResearchEvent, ...]


@dataclass(frozen=True, slots=True)
class SubmissionOutcome:
    """受理 + 派发结果：受理回执原样保留，派发事实单列（未接线时为 None）。

    ``dispatch.submitted=False`` 只表示本次零派发及其原因；受理事实仍是
    ``COMMITTED``，不得据未派发把受理读成失败（INV-06）。
    """

    receipt: SubmissionReceipt
    dispatch: DispatchOutcome | None


@dataclass(frozen=True, slots=True)
class ComparisonLaneRetryOutcome:
    """单路重试结果：本路新轮受理/派发事实 + 重读后的组投影（未重跑其他路）。"""

    group_ref: str
    lane_ref: str
    execution_id: str | None
    command_record_id: str | None
    commit_state: CommitState | None
    error_code: str | None
    dispatch: DispatchOutcome | None
    view: ComparisonGroupView


@dataclass(frozen=True, slots=True)
class StockAnalysisRequest:
    """单股股票分析请求（W-11 单入口）：分析输入 + 必填研究请求身份。

    ``agent_call`` 为研究请求身份（会话 + 轮次 + 批次 + 股票），单入口据此单次计费
    并支持按主会话/轮次/批次关联查回；缺省（``None``）时
    :meth:`AgentService.analyze_stock` 显式拒绝（``INPUT_INVALID``），不以内部临时
    身份冒充幂等（R21）。其余字段与 ``AIService.analyze_stock`` 参数一一对应。
    """

    agent_call: StockAgentCall
    stock_info: Mapping[str, Any]
    tech_info: Mapping[str, Any]
    news_list: Sequence[Any] = ()
    global_context: str = ""
    strategy_context: str = ""
    capital_flow_text: str = ""
    financials_text: str = ""
    history_text: str = ""
    on_chunk: Callable[..., Any] | None = None
    history_context: str | None = None
    strategy_key: str | None = None
    include_global_context: bool = True
    include_learning_context: bool = True
    ui_prompt_override: str | None = None
    is_backtest: bool = False
    financial_labels: Sequence[str] | None = None
    capital_labels: Sequence[str] | None = None
    history_labels: Sequence[str] | None = None
    learning_strategy_name: str | None = None
    scenario_dispatch: ScenarioDispatch | None = None

    def as_call_kwargs(self) -> dict[str, Any]:
        """转下游 ``analyze_stock`` 关键字参数（研究请求身份 ``agent_call`` 单列传递）。"""

        return {
            "stock_info": dict(self.stock_info),
            "tech_info": dict(self.tech_info),
            "news_list": list(self.news_list),
            "global_context": self.global_context,
            "strategy_context": self.strategy_context,
            "capital_flow_text": self.capital_flow_text,
            "financials_text": self.financials_text,
            "history_text": self.history_text,
            "on_chunk": self.on_chunk,
            "history_context": self.history_context,
            "strategy_key": self.strategy_key,
            "include_global_context": self.include_global_context,
            "include_learning_context": self.include_learning_context,
            "ui_prompt_override": self.ui_prompt_override,
            "is_backtest": self.is_backtest,
            "financial_labels": list(self.financial_labels) if self.financial_labels is not None else None,
            "capital_labels": list(self.capital_labels) if self.capital_labels is not None else None,
            "history_labels": list(self.history_labels) if self.history_labels is not None else None,
            "learning_strategy_name": self.learning_strategy_name,
            "scenario_dispatch": self.scenario_dispatch,
        }


def _require_positive_seconds(value: object, path: str, identity: str) -> None:
    """等待参数边界校验：布尔/非数值/非正数一律 ``INPUT_INVALID``。"""

    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise AgentServiceError(AgentErrorCode.INPUT_INVALID, f"invalid_range: {path}", identity)


def _dedupe_cost_refs(values: Sequence[str], path: str) -> tuple[str, ...]:
    """费用投影引用入参：非空文本、去重保序；空串/非文本 → ``INPUT_INVALID``。"""

    refs: list[str] = []
    for index, value in enumerate(values):
        if not isinstance(value, str) or value == "":
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, f"invalid_ref: {path}[{index}]", "cost_projection")
        refs.append(value)
    return tuple(dict.fromkeys(refs))


def _projected_cost(value: object) -> Decimal | None:
    """账本金额读数 → Decimal；``None``/布尔/坏值/非有限/负值 → ``None``（未知）。

    坏值不按 0 处理：把不可解析的存量垃圾读成「免费」即伪装缺失（R21），
    归入未计价列由调用方呈现为未知成本。
    """

    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return amount


def _projected_tokens(value: object) -> int:
    """未计价用量规模读数：非非负整数一律 0（仅规模参考，不参与金额判定）。"""

    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _projected_duration(value: object) -> int | None:
    """attempt 耗时读数：非有限非负数值一律 None（DB 为 Double，整型/浮点都接受）。"""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0 or not math.isfinite(value):
        return None
    return round(value)


def _failed_cost_projection(
    ledger_refs: tuple[str, ...], attempt_refs: tuple[str, ...], read_error: str
) -> CostProjection:
    """读取失败投影：只保引用与失败态，金额/计数不倒推为 0（R21）。"""

    return CostProjection(
        read_state="failed",
        read_error=read_error,
        ledger_refs=ledger_refs,
        attempt_refs=attempt_refs,
        zero_cost_attempts=0,
        known_cny=None,
        reserved_cny=None,
        unpriced_attempts=0,
        unpriced_input_tokens=0,
        unpriced_output_tokens=0,
        total_duration_ms=None,
        unmeasured_duration_attempts=0,
    )


class _LaneDispatchRefused(RuntimeError):
    """单路本次未能派发（只承载原因码，不含正文）；由编排折叠为该路缺口。"""

    def __init__(self, code: str, *, note_prefix: str = DISPATCH_FAILED_PREFIX) -> None:
        super().__init__(code)
        self.code = code
        self.note_prefix = note_prefix


#: 由资产表承载、可在受理期按冻结引用读回的来源类别；``user_message`` / ``mcp_return``
#: 的谱系边由 ``accept_request`` 同事务写入，不在来源准入入口重复承载。
_ASSET_SOURCE_KINDS: frozenset[SourceKind] = frozenset(
    {SourceKind.BUSINESS_SNAPSHOT, SourceKind.ATTACHMENT, SourceKind.RESULT, SourceKind.SUMMARY}
)


@dataclass(frozen=True, slots=True)
class _SourceAdmission:
    """受理前预检通过、待受理后登记的业务来源准入事实。"""

    user_scope: str
    purpose: Purpose
    decision_cutoff: str | None
    explanation_cutoff: str | None
    items: tuple[BusinessSourceItem, ...]


def _opt_manifest_text(value: object, field: str, identity: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AgentServiceError(AgentErrorCode.INPUT_INVALID, f"frozen manifest {field} must be text", identity)
    return value


def _manifest_frozen_section(manifest: Mapping[str, Any]) -> Mapping[str, Any]:
    """冻结 manifest 的共享输入段：比较组嵌在 ``shared``，单模型为扁平顶层。"""

    shared = manifest.get("shared")
    return shared if isinstance(shared, Mapping) else manifest


class AnswerSender(Protocol):
    """答复原生发送端口（P1-05）：由组合根注入；未注入时交付 fail-closed。

    实现必须以 ``fact.client_command_id`` 为幂等键把已保存答复投递给等待中的
    原生执行；本端口只负责发送，投递核定由服务层按原命令 CAS 落定。
    """

    async def send_answer(self, fact: AnswerCommandFact) -> None: ...


class StockAnalysisPort(Protocol):
    """股票分析执行端口（W-11）：通常为 ``services.ai_service.AIService``。

    端口只负责真实执行，不承担受理/计费身份语义——同一 ``request_id`` 的单飞与
    去重由下游 ``StockAnalysisService`` 的请求门保证，本入口不重复计费。
    """

    async def analyze_stock(
        self,
        stock_info: dict,
        tech_info: dict,
        news_list: list,
        global_context: str = "",
        strategy_context: str = "",
        capital_flow_text: str = "",
        financials_text: str = "",
        history_text: str = "",
        on_chunk: Any = None,
        history_context: str | None = None,
        strategy_key: str | None = None,
        include_global_context: bool = True,
        include_learning_context: bool = True,
        ui_prompt_override: str | None = None,
        is_backtest: bool = False,
        *,
        financial_labels: list[str] | None = None,
        capital_labels: list[str] | None = None,
        history_labels: list[str] | None = None,
        learning_strategy_name: str | None = None,
        scenario_dispatch: Any = None,
        agent_call: StockAgentCall | None = None,
    ) -> dict[str, Any] | None: ...


def _default_stock_analysis_port() -> StockAnalysisPort:
    """懒加载共享 ``AIService`` 单例作为默认执行端口（避免导入期拉起 LiteLLM）。"""

    from services.ai_service import AIService

    return AIService()


class UserMemoryClearer(Protocol):
    """用户级跨会话记忆清理端口（C3 后续）：由组合根注入真实记忆存储。

    实现只清用户命名空间下的记忆文件，不触碰产品库会话历史；返回删除行数。
    """

    async def clear_user_memory(self, user_scope: str) -> int: ...


class AgentService:
    """统一受理/查询 facade（DD §4.1）。构造后由应用组合根持有同一实例。"""

    def __init__(
        self,
        dao: AgentDao,
        usage_dao: AIUsageDao | None = None,
        *,
        dispatcher: ResearchDispatcher | None = None,
        skills: SkillCatalogService | None = None,
        answer_sender: AnswerSender | None = None,
        lane_withdrawer: LaneWithdrawer | None = None,
        lane_notes: ComparisonLaneNotesPort | None = None,
        retry_launcher: RetryLauncher | None = None,
        retry_binding_identity_provider: BindingIdentityProvider | None = None,
        memory_clearer: UserMemoryClearer | None = None,
    ) -> None:
        """``usage_dao`` 为共享模型调度账本（同一引擎）；缺省时费用投影如实报读取失败。

        ``dispatcher`` 由组合根在宿主就绪后注入（受理 → 持久 workflow 派发）；
        缺省时服务只提供受理事实与读取面（零派发，不伪造投递）。``skills`` 承载
        用户级 Skill 启停与角色版本选择（F12/F13），未接线时相关入口如实报
        ``PERSISTENCE_UNAVAILABLE``，不伪造已生效。``answer_sender`` 为答复原生
        发送端口（P1-05）：未注入时答复保存仍成功，但交付入口 fail-closed 拒绝。
        ``lane_withdrawer`` 为比较组停止的真实撤单端口；未接线时未派发路如实标
        「撤回未确认」，不把停止计划伪装成已撤回。默认（未注入）时直连 DAO
        撤单写接口 ``AgentDao.withdraw_comparison_lane``；DAO 未提供该接口或撤回
        未确认时逐路如实标未确认。``lane_notes`` 为比较路明确拒绝原因的持久化端口
        （N29）：未注入时复用本 DAO 引擎写 ``app_state``（无引擎则不持久化，读取
        面退回按执行行重建）。``retry_launcher`` 为单任务重试的原生投递端口
        （W-01）；未注入时重试只落持久事实并如实标 ``not_wired``，不伪造已重跑。
        ``retry_binding_identity_provider`` 为重试轮的冻结绑定身份来源（与首次
        派发同一权威快照）；注入投递端口而未接线时重试 fail-closed，不派发注定
        无法建立轮次的载荷。``memory_clearer`` 为用户级跨会话记忆清理端口；
        未注入时清理入口 fail-closed 报不可用，不把「无操作」当「已清除」。
        """

        self._dao = dao
        self._usage_dao = usage_dao
        self._dispatcher = dispatcher
        self._skills = skills
        self._answer_sender = answer_sender
        self._lane_withdrawer = lane_withdrawer
        self._lane_notes = lane_notes
        self._retry_launcher = retry_launcher
        self._retry_binding_identity_provider = retry_binding_identity_provider
        self._memory_clearer = memory_clearer
        #: 已停止的比较组（组派发门关闭事实）：在途编排的下一路一律零派发。
        self._stopped_groups: set[str] = set()
        # 进程内交付单飞（同一命令在途时不并发重发；原生发送按命令键幂等）。
        self._answer_delivery_inflight: set[str] = set()
        self._closed = False

    # ------------------------------------------------------------------
    # 读取面（§4.1 get_snapshot / §4.2 read_* / observe）
    # ------------------------------------------------------------------

    async def read_command(self, ref: CommandRef, *, user_scope: str, target_id: str) -> CommandReceipt:
        """查命令原回执（保存/投递/消费分列）；未知时不猜、不重发。

        ``target_id`` 必须给出：``CommandRef`` 不携带 target，同一命令键跨 target
        合法并存；缺失即拒绝（不在同域内回退到另一 target 的同键命令，检视 T-07）。
        """

        self._require_open("read_command")
        return await self._dao.read_command(ref, user_scope=user_scope, target_id=target_id)

    async def read_session(self, query: SessionReadQuery, *, user_scope: str) -> SessionRead:
        """主会话/目录首屏（§4.2）：多执行摘要与首屏分页，不复制成果正文。"""

        self._require_open("read_session")
        return await self._dao.get_session_read(query, user_scope=user_scope)

    async def get_snapshot(
        self,
        execution_id: str,
        *,
        user_scope: str,
        limit: int = 50,
        round_id: str | None = None,
        message_cursor: str | None = None,
        artifact_cursor: str | None = None,
    ) -> ResearchSnapshot:
        """执行快照（§4.3）：同一可靠截点的水位/投影/分页。"""

        self._require_open("get_snapshot")
        return await self._dao.get_execution_snapshot(
            execution_id,
            user_scope=user_scope,
            limit=limit,
            round_id=round_id,
            message_cursor=message_cursor,
            artifact_cursor=artifact_cursor,
        )

    async def read_cost_projection(
        self,
        *,
        ledger_refs: Sequence[str],
        attempt_refs: Sequence[str] = (),
    ) -> CostProjection:
        """执行费用的只读投影（§4.3 usage 费用面；ADR-0014 引用原账本）。

        ``ledger_refs`` 为原账本 invocation_id（operation 行的 ``invocation_id``），
        ``attempt_refs`` 为调用方已知的 attempt 引用；二者去重保序回传。只读：
        仅调用账本读取方法，零写入、零估算补齐、零预留/结算状态推进。

        五态分别保真（见 :class:`CostProjection`）：读取失败返回
        ``read_state="failed"`` 且金额不倒推为 0；无已计价 attempt 时
        ``known_cny`` 为 ``None``（未知）而非 ``Decimal("0")``。引用存在但账本
        无行按未计价（未知成本）计入，不丢引用。``CancelledError`` 继续传播（R2）。
        """

        self._require_open("read_cost_projection")
        ledger = _dedupe_cost_refs(ledger_refs, "ledger_refs")
        declared_attempts = _dedupe_cost_refs(attempt_refs, "attempt_refs")
        usage_dao = self._usage_dao
        if usage_dao is None:
            return _failed_cost_projection(ledger, declared_attempts, "ledger_unavailable")
        try:
            rows: list[dict[str, Any]] = []
            for ref in ledger:
                rows.extend(await usage_dao.read_request_attempts(invocation_id=ref))
            reserved = await usage_dao.read_active_reserved_cny(invocation_ids=ledger) if ledger else {}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_code = str(classify_error(exc, context="general").get("code", type(exc).__name__))
            return _failed_cost_projection(ledger, declared_attempts, error_code)

        observed: dict[str, dict[str, Any]] = {}
        for row in rows:
            attempt_id = row.get("attempt_id")
            if isinstance(attempt_id, str) and attempt_id:
                observed.setdefault(attempt_id, row)
        # 引用完整：调用方声明的引用 + 账本实读 attempt，去重保序。
        attempt_ids = tuple(dict.fromkeys((*declared_attempts, *observed)))

        known: Decimal | None = None
        zero_cost_attempts = 0
        unpriced_attempts = sum(1 for ref in declared_attempts if ref not in observed)
        unpriced_input_tokens = 0
        unpriced_output_tokens = 0
        total_duration_ms: int | None = None
        unmeasured_duration_attempts = unpriced_attempts
        for row in observed.values():
            duration_ms = _projected_duration(row.get("duration_ms"))
            if duration_ms is None:
                unmeasured_duration_attempts += 1
            else:
                total_duration_ms = duration_ms if total_duration_ms is None else total_duration_ms + duration_ms
            amount = _projected_cost(row.get("cost_cny"))
            if amount is None:
                unpriced_attempts += 1
                unpriced_input_tokens += _projected_tokens(row.get("input_total_tokens"))
                unpriced_output_tokens += _projected_tokens(row.get("output_tokens"))
                continue
            known = amount if known is None else known + amount
            if amount == 0:
                zero_cost_attempts += 1

        reserved_cny = sum(reserved.values(), Decimal("0")) if ledger else None
        return CostProjection(
            read_state="ok",
            read_error=None,
            ledger_refs=ledger,
            attempt_refs=attempt_ids,
            zero_cost_attempts=zero_cost_attempts,
            known_cny=known,
            reserved_cny=reserved_cny,
            unpriced_attempts=unpriced_attempts,
            unpriced_input_tokens=unpriced_input_tokens,
            unpriced_output_tokens=unpriced_output_tokens,
            total_duration_ms=total_duration_ms,
            unmeasured_duration_attempts=unmeasured_duration_attempts,
            observed_attempt_count=len(observed),
        )

    async def read_events(self, query: EventReadQuery) -> EventPage:
        """可靠事件增量（§4.4）：用户域与水位由 query 承载。"""

        self._require_open("read_events")
        return await self._dao.read_events(query)

    async def read_source(self, query: SourceReadQuery, *, user_scope: str) -> SourceRead:
        """精确资料卡/依据详情（§4.2）：只读已准备好的选定表示。

        未准备表示由 DAO 返回 ``read_state`` 与原因（不现场解析、不扩大范围）；
        版本/摘要/定位不符为 ``REVISION_CONFLICT``，坏事实为 ``OPERATION_UNKNOWN``。
        """

        self._require_open("read_source")
        return await self._dao.read_source(query, user_scope=user_scope)

    async def read_artifact(self, query: ArtifactReadQuery, *, user_scope: str) -> ArtifactRead:
        """完整成果/历史/多模型单路（§4.2）：准确版本，正文按游标分块传输。

        正文未保存与已清理分别给出明确原因（不空正文冒充成果）；身份不符为
        ``INPUT_INVALID``，坏行/坏载荷为 ``OPERATION_UNKNOWN``/``PERSISTENCE_UNAVAILABLE``。
        """

        self._require_open("read_artifact")
        return await self._dao.read_artifact(query, user_scope=user_scope)

    async def read_delivery(self, *, user_scope: str, operation_id: str) -> DeliveryRead:
        """原交付查回（§10.5）：按原 operation 定位 manifest 与当前修订。

        unknown/中断核对只读原身份与事实，不按当前表单重推目标/格式；未开始
        交付返回 ``manifest=None``（初始态），坏行为 ``OPERATION_UNKNOWN``。
        """

        self._require_open("read_delivery")
        return await self._dao.read_delivery(user_scope=user_scope, operation_id=operation_id)

    async def read_operation(self, query: OperationReadQuery, *, user_scope: str) -> OperationRead:
        """公开过程/完整工具返回（§4.2）：调用元数据与 effect/io 事实单列。

        ``unknown`` 原样返回且不给结果（不猜成功/失败）；大结果按 ``result_ref``
        正文游标分页；身份不符为 ``INPUT_INVALID``。
        """

        self._require_open("read_operation")
        return await self._dao.read_operation(query, user_scope=user_scope)

    def observe_session(
        self,
        session_id: str,
        *,
        user_scope: str,
        after_seq: int = 0,
        poll_interval_s: float = 0.25,
    ) -> AsyncIterator[ResearchEvent]:
        """会话可靠事件订阅（§4.2 observe_session）：退订只关本观察者，不控制执行。"""

        self._require_open("observe_session")
        return self._dao.observe_session_events(
            session_id,
            user_scope=user_scope,
            after_seq=after_seq,
            poll_interval_s=poll_interval_s,
        )

    async def search(self, query: HistoryQuery, *, user_scope: str) -> HistoryPage:
        """历史搜索（§4.2 ``search``）：返回原查询页，不借当前表单重推范围。

        边界整份校验（R02 范围/值集/游标语法），失败为 ``INPUT_INVALID`` 且不
        触达 DAO；``user_scope`` 必填并作为用户域唯一来源（与 query 内 scope 分列，
        不互相顶替）。游标失效、覆盖域修订等原样由 DAO 抛类型化错误，不把读取
        失败读成「无命中」（R21）。
        """

        self._require_open("search")
        if not isinstance(user_scope, str) or not user_scope:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                "invalid_type: $.user_scope",
                "history",
            )
        try:
            validate_history_query(query)
        except AgentValidationError as exc:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                f"{exc.code}: {exc.field_path}",
                f"{user_scope}/history",
            ) from exc
        return await self._dao.search_history(query, user_scope=user_scope)

    async def read_plan(self, *, user_scope: str, execution_id: str, plan_revision: int) -> PlanProposal:
        """读取已保存的用户可读计划版（只读；不生成、不推进计划）。

        未保存的计划版由 DAO 抛类型化错误，不返回空计划冒充（R21）；调用方据
        ``plan_revision`` 精确读取，避免把新版计划当作界面呈现的旧版。
        """

        self._require_open("read_plan")
        if not isinstance(user_scope, str) or not user_scope:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "invalid_type: $.user_scope", "plan")
        if not isinstance(execution_id, str) or not execution_id:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "invalid_type: $.execution_id", "plan")
        if isinstance(plan_revision, bool) or not isinstance(plan_revision, int) or plan_revision < 1:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "invalid_revision: $.plan_revision", "plan")
        proposal = await self._dao.read_plan_proposal(
            user_scope=user_scope,
            execution_id=execution_id,
            plan_revision=plan_revision,
        )
        if proposal is None:
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN,
                "plan proposal not found",
                f"{user_scope}/{execution_id}@{plan_revision}",
            )
        return proposal

    async def save_plan_items(
        self,
        *,
        user_scope: str,
        execution_id: str,
        expected_revision: int,
        items: Sequence[PlanItemSnapshot],
    ) -> PlanProposal:
        """保存用户内联编辑后的计划版（CAS 追加不可变提案；不改已派发计划图）。

        步骤结构/状态/id 唯一由 DAO 统一校验（``INPUT_INVALID``）；版本落后→
        ``REVISION_CONFLICT``，不静默覆盖他人修改。
        """

        self._require_open("save_plan_items")
        if not isinstance(user_scope, str) or not user_scope:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "invalid_type: $.user_scope", "plan")
        if not isinstance(execution_id, str) or not execution_id:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "invalid_type: $.execution_id", "plan")
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "invalid_revision: $.expected_revision", "plan")
        return await self._dao.save_plan_proposal(
            user_scope=user_scope,
            execution_id=execution_id,
            expected_revision=expected_revision,
            items=items,
        )

    async def wait_result(
        self,
        execution_id: str,
        *,
        user_scope: str,
        timeout_s: float,
        poll_interval_s: float = 0.5,
        limit: int = 50,
        after_seq: int = 0,
    ) -> WaitResult:
        """只读等待收敛（§4.1 ``wait_result``）：组合快照与事件，零持久化。

        每次轮询以 ``get_execution_snapshot`` 取一致截点、以 ``read_events`` 追平
        会话事件增量；``read_events`` 单页有界，故本轮持续读取直到 ``has_more``
        为假（T-05：不得在终态返回时漏掉同窗口后续事件，末事件必须完整）；期限
        到达即停止续读，避免追平拖过调用方 ``timeout_s``；``display_state``
        进入终态集（``NON_RECOVERABLE_DISPLAY_STATES``）才算收敛。到达调用方给定的
        ``timeout_s`` 仍未收敛时返回 ``converged=False``/``timed_out=True`` 与最后一次
        快照事实，**不伪造结果、不写任何事实**（R21）。等待用 ``asyncio.sleep``
        让出事件循环；取消按 ``CancelledError`` 原样传播（R2），不转译成 ACK/空结果。
        """

        self._require_open("wait_result")
        _require_positive_seconds(timeout_s, "$.timeout_s", execution_id)
        _require_positive_seconds(poll_interval_s, "$.poll_interval_s", execution_id)
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + timeout_s
        cursor = after_seq
        observed: list[ResearchEvent] = []
        while True:
            snapshot = await self._dao.get_execution_snapshot(
                execution_id,
                user_scope=user_scope,
                limit=limit,
            )
            page = await self._dao.read_events(
                EventReadQuery(
                    user_scope=user_scope,
                    session_id=snapshot.identity.session_id,
                    after_seq=cursor,
                    limit=limit,
                )
            )
            # 单页有界：追平到末页才进入收敛判定，避免终态返回时漏掉后续事件（T-05）。
            while True:
                if page.has_more and not page.events:
                    # has_more 却空页违反事件页合同：显式失败，不静默当作追平完成（R21）。
                    raise AgentServiceError(
                        AgentErrorCode.OPERATION_UNKNOWN,
                        "event page claims more but returned no events",
                        execution_id,
                    )
                observed.extend(page.events)
                cursor = page.last_seq
                # 追平受调用方期限约束：期限已到即停止续读，收敛与否仍按已取快照
                # 如实判定（不把期限外的读取拖成无限循环）。
                if not page.has_more or loop.time() >= deadline:
                    break
                page = await self._dao.read_events(
                    EventReadQuery(
                        user_scope=user_scope,
                        session_id=snapshot.identity.session_id,
                        after_seq=cursor,
                        limit=limit,
                    )
                )
            state = snapshot.execution.display_state
            converged = state in NON_RECOVERABLE_DISPLAY_STATES
            elapsed_ms = int((loop.time() - started) * 1000)
            if converged:
                return WaitResult(
                    execution_id=execution_id,
                    display_state=state,
                    converged=True,
                    timed_out=False,
                    elapsed_ms=elapsed_ms,
                    snapshot=snapshot,
                    events=tuple(observed),
                )
            remaining = deadline - loop.time()
            if remaining <= 0:
                return WaitResult(
                    execution_id=execution_id,
                    display_state=state,
                    converged=False,
                    timed_out=True,
                    elapsed_ms=elapsed_ms,
                    snapshot=snapshot,
                    events=tuple(observed),
                )
            await asyncio.sleep(min(poll_interval_s, remaining))

    # ------------------------------------------------------------------
    # 多模型独立分析（F37/SQ-08）
    # ------------------------------------------------------------------

    @staticmethod
    def _group_accept_locks() -> dict[str, asyncio.Lock]:
        """按组键串行受理的比较组锁表（绑定当前事件循环，R11）。"""

        return get_loop_local("agent_comparison_group_accept_locks", dict)

    async def _accept_comparison_group(
        self, request: ComparisonSubmissionRequest
    ) -> tuple[FrozenComparisonGroup, tuple[tuple[str, SubmissionReceipt | None, str | None], ...]]:
        """冻结共同输入、核验组权威 manifest 后逐路受理。

        组键（``user_scope`` + ``session_id`` + ``group_command_id``）只允许一个
        完整冻结 manifest：先读既有权威版本并逐项核验，再建任何路。同键携不同
        模型集合/连接版本 → 整组 ``INPUT_CONFLICT``（零新路）；读到的 manifest
        未覆盖该组已持久化的全部路（旧版/部分写入）→ ``OPERATION_UNKNOWN``。
        同一组的并发受理在本进程内按组键串行，避免两次不同模型集合各自读到
        「无既有组」后混入同一组。
        """

        try:
            group = freeze_comparison_group(
                user_scope=request.user_scope,
                session_id=request.session_id,
                source_module=request.source_module,
                group_command_id=request.group_command_id,
                shared=request.shared,
                lanes=request.lanes,
            )
        except AgentValidationError as exc:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                f"{exc.code}: {exc.field_path}",
                f"{request.user_scope}/{request.session_id}",
            ) from exc
        lock = self._group_accept_locks().setdefault(group.group_ref, asyncio.Lock())
        async with lock:
            await self._verify_group_authority(group)
            accepts = [
                build_lane_accept_request(
                    group,
                    lane,
                    expected_revision=request.expected_revision,
                    node_id=request.node_id,
                    workflow_id=request.workflow_id,
                    source_display_name=request.source_display_name,
                )
                for lane in group.lanes
            ]
            # T-08：整组共享同一冻结 manifest，故受理前只做一次无副作用准入预检；
            # 失败即整组零受理（不静默放行带资料的比较），不写任何受理事实。
            admission = await self._prepare_source_admission(accepts[0]) if accepts else None
            accepted: list[tuple[str, SubmissionReceipt | None, str | None]] = []
            for lane, accept in zip(group.lanes, accepts, strict=True):
                try:
                    receipt = await self._dao.accept_request(accept)
                except asyncio.CancelledError:
                    raise
                except AgentServiceError as exc:
                    accepted.append((lane.lane_ref, None, exc.code.value))
                    continue
                # 准入已通过；受理后按同一判据登记本路来源（consumer 绑定本路执行）。
                await self._register_source_admission(admission, receipt)
                accepted.append((lane.lane_ref, receipt, None))
        return group, tuple(accepted)

    async def _verify_group_authority(self, group: FrozenComparisonGroup) -> None:
        """核验该组键的权威冻结 manifest（不存在 = 本组首版，由本条提交建立）。"""

        identity = f"{group.user_scope}/{group.session_id}/{group.group_ref}"
        payload = await self._dao.read_comparison_manifest(user_scope=group.user_scope, group_ref=group.group_ref)
        if payload is None:
            return
        try:
            authoritative = decode_comparison_manifest(decode_json_doc(payload))
            verify_group_manifest_authority(authoritative, group)
        except AgentValidationError as exc:
            raise AgentServiceError(
                AgentErrorCode.INPUT_CONFLICT,
                f"{exc.code}: {exc.field_path}",
                identity,
            ) from exc
        except ValueError as exc:
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN, "comparison manifest unreadable", identity
            ) from exc
        session = await self._dao.get_session_read(
            SessionReadQuery(session_id=group.session_id, limit=50),
            user_scope=group.user_scope,
        )
        persisted = frozenset(
            row_lane
            for row in session.executions
            for row_lane in (getattr(row, "comparison_lane_ref", None),)
            if getattr(row, "comparison_group_ref", None) == group.group_ref and isinstance(row_lane, str)
        )
        try:
            require_group_lane_consistency(authoritative, persisted)
        except AgentValidationError as exc:
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN,
                f"{exc.code}: {exc.field_path}",
                identity,
            ) from exc

    def _lane_note_store(self) -> ComparisonLaneNotesPort | None:
        """比较路原因存储：显式注入优先；否则复用本 DAO 引擎写 ``app_state``。

        引擎不可得（未接线 / 测试替身）时返回 ``None``：不持久化，读取面按执行行
        重建（与修复前一致），不伪造已记录原因。
        """

        if self._lane_notes is not None:
            return self._lane_notes
        engine = getattr(self._dao, "engine", None)
        if engine is None:
            return None
        return AppStateComparisonLaneNotes(
            write=lambda key, value: set_app_state(engine, key, value, strict=True),
            scan=lambda prefix: list_app_state(engine, prefix),
        )

    @staticmethod
    async def _persist_lane_refusal(
        store: ComparisonLaneNotesPort | None, group_ref: str, lane_ref: str, note: str
    ) -> None:
        """持久化明确拒绝原因；排队/已启动不写。

        写失败只告警降级（本批即时回执已如实），不因辅助记事阻断推进；取消照常
        传播（R2）。
        """

        if store is None or not note.startswith((DISPATCH_FAILED_PREFIX, ACCEPT_FAILED_PREFIX)):
            return
        try:
            await store.save(group_ref, lane_ref, note)
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            # R5：生命周期错误不得被降级为「记事失败」而静默继续。
            raise
        except Exception as exc:
            logger.warning(
                "[Comparison] lane refusal note not persisted (group=%s lane=%s): %s",
                group_ref,
                lane_ref,
                DataSanitizer.sanitize_error(exc),
            )

    @staticmethod
    def _lane_receipts(
        accepted: tuple[tuple[str, SubmissionReceipt | None, str | None], ...],
        dispatch_outcomes: Mapping[str, DispatchOutcome] | None = None,
        capacity_reasons: Mapping[str, str] | None = None,
    ) -> tuple[ComparisonLaneReceipt, ...]:
        """逐路受理 + 派发事实。

        真实派发结果优先；未被派发的**已受理**路若被限额挡下（本批从未尝试），
        回执如实记 ``dispatch_submitted=False`` 并带上真实容量原因，不折叠成
        「未尝试」（``None``）。受理失败的路保持 ``None``（原因在 ``error_code``）。
        """

        receipts: list[ComparisonLaneReceipt] = []
        for lane_ref, receipt, error_code in accepted:
            outcome = dispatch_outcomes.get(lane_ref) if dispatch_outcomes is not None else None
            capacity_reason = capacity_reasons.get(lane_ref) if capacity_reasons is not None else None
            if outcome is not None:
                dispatch_submitted, dispatch_reason = outcome.submitted, outcome.reason
            elif receipt is not None and capacity_reason is not None:
                dispatch_submitted, dispatch_reason = False, capacity_reason
            else:
                dispatch_submitted, dispatch_reason = None, None
            receipts.append(
                ComparisonLaneReceipt(
                    lane_ref=lane_ref,
                    execution_id=receipt.execution_id if receipt is not None else None,
                    command_record_id=receipt.command_record_id if receipt is not None else None,
                    commit_state=receipt.commit_state if receipt is not None else None,
                    error_code=error_code,
                    dispatch_submitted=dispatch_submitted,
                    dispatch_reason=dispatch_reason,
                )
            )
        return tuple(receipts)

    async def submit_comparison(self, request: ComparisonSubmissionRequest) -> ComparisonSubmissionReceipt:
        """受理一组多模型独立分析（F37）：共同输入一次冻结，逐路独立完整任务。

        组内各路共享同一规范 manifest（相同正文/资料/用途/cutoff/历史前缀/角色
        Prompt/Skills/MCP 范围/输出要求），各自使用所选具体连接（冻结 ID/revision，
        运行期不得替换）。每路是 ``comparison_lane`` 独立总执行，按用户所选顺序
        逐路排队；某一路受理失败如实记录该路错误码，不伪造已受理，不影响其他
        路已保存事实。组受理成功不代表已派发或已消费（INV-06）。
        """

        self._require_open("submit_comparison")
        group, accepted = await self._accept_comparison_group(request)
        return ComparisonSubmissionReceipt(
            group_ref=group.group_ref,
            manifest_digest=group.manifest_digest,
            lane_count=len(group.lanes),
            lanes=self._lane_receipts(accepted),
        )

    async def run_comparison(
        self,
        request: ComparisonSubmissionRequest,
        *,
        active_total_executions: int = 0,
        active_session_executions: int = 0,
    ) -> ComparisonRunReceipt:
        """发起/推进一组多模型比较（F37 生产入口）：受理 → 逐路派发 → 本批观察。

        每路经与单模型研究相同的 ``ResearchDispatcher`` 派发（计划准入、门闩、
        准入失败均沿用原语义；未注入派发器时零派发）。逐路按 D05 总位/会话单总
        执行顺序推进，单路派发失败只标该路 ``dispatch_failed``，不阻断其他路；
        本批只回传终态事实，未完成的路保持未收敛，再次调用同一输入即可接续
        （受理与派发均幂等，不重复执行/计费）。明确拒绝原因（零派发/受理失败）
        另按组/路持久化，使重开与行导出与即时响应同因；排队与未知不写。被限额
        挡下、本批未尝试派发的已受理路，回执记 ``dispatch_submitted=False`` 并
        给出真实容量原因（全局总位或本会话单总执行）。``CancelledError`` 传播（R2）。
        """

        self._require_open("run_comparison")
        group, accepted = await self._accept_comparison_group(request)
        by_lane = {lane_ref: receipt for lane_ref, receipt, _ in accepted}
        accept_errors = {lane_ref: code for lane_ref, receipt, code in accepted if receipt is None}
        dispatcher = self._dispatcher
        if dispatcher is None:
            observations = tuple(
                ComparisonLaneObservation(
                    lane_ref=lane_ref,
                    execution_id=receipt.execution_id if receipt is not None else None,
                    note=f"accept_failed:{accept_errors[lane_ref]}" if receipt is None else None,
                )
                for lane_ref, receipt, _ in accepted
            )
            return ComparisonRunReceipt(
                group_ref=group.group_ref,
                manifest_digest=group.manifest_digest,
                lanes=self._lane_receipts(accepted),
                view=build_comparison_view(group, observations),
                dispatcher_wired=False,
            )

        dispatch_outcomes: dict[str, DispatchOutcome] = {}
        attempted: set[str] = set()
        note_store = self._lane_note_store()

        async def start_lane(lane: Any) -> str:
            attempted.add(lane.lane_ref)
            if group.group_ref in self._stopped_groups:
                # 组停止已落定：任何在途编排的下一路一律零派发（不再启动新路）。
                raise _LaneDispatchRefused("group_stopped")
            receipt = by_lane.get(lane.lane_ref)
            if receipt is None:
                raise _LaneDispatchRefused(
                    accept_errors.get(lane.lane_ref) or "accept_failed", note_prefix=ACCEPT_FAILED_PREFIX
                )
            outcome = await dispatcher.dispatch(receipt, user_scope=request.user_scope, mode=group.shared.mode)
            dispatch_outcomes[lane.lane_ref] = outcome
            if not outcome.submitted:
                raise _LaneDispatchRefused(outcome.reason or "not_submitted")
            return outcome.workflow_id

        async def observe_lanes(children: tuple[tuple[str, str], ...]) -> dict[str, ComparisonLaneObservation]:
            session = await self._dao.get_session_read(
                SessionReadQuery(session_id=group.session_id, limit=50),
                user_scope=request.user_scope,
            )
            facts = observations_from_executions(group, session.executions)
            wanted = {lane_ref for lane_ref, _ in children}
            result: dict[str, ComparisonLaneObservation] = {}
            for observation in facts:
                if observation.lane_ref not in wanted:
                    continue
                state = observation.display_state
                if state is None or state not in NON_RECOVERABLE_DISPLAY_STATES:
                    # 非终态不作为本批事实：保持未收敛，下一批再观察（不伪造终态）。
                    continue
                result[observation.lane_ref] = await self._with_lane_cost(observation, user_scope=request.user_scope)
            return result

        view = await drive_comparison_group(
            group,
            start_lane,
            observe_lanes,
            active_total_executions=active_total_executions,
            active_session_executions=active_session_executions,
            idle_observation_limit=1,
            record_lane_note=lambda lane_ref, note: self._persist_lane_refusal(
                note_store, group.group_ref, lane_ref, note
            ),
        )
        # 本批被限额挡下、从未尝试派发的路：即时回执给出真实容量原因（总位/会话）。
        capacity_reasons = {
            decision.lane_ref: decision.reason
            for decision in plan_lane_queue(
                group,
                active_total_executions=active_total_executions,
                active_session_executions=active_session_executions,
            )
            if decision.decision == "queued" and decision.reason is not None and decision.lane_ref not in attempted
        }
        return ComparisonRunReceipt(
            group_ref=group.group_ref,
            manifest_digest=group.manifest_digest,
            lanes=self._lane_receipts(accepted, dispatch_outcomes, capacity_reasons),
            view=view,
            dispatcher_wired=True,
        )

    async def retry_comparison_lane(
        self,
        query: ComparisonReadQuery,
        lane_ref: str,
        *,
        expected_revision: int,
        node_id: str = "root",
        source_display_name: str = "用户消息",
    ) -> ComparisonLaneRetryOutcome:
        """只重试某一路（F37）：本路新轮身份 + 新 workflow，不重跑其他路。

        只对**可靠无成果**（``failed``/``withdrawn``）的路开放；运行中、排队/未
        派发、结果未知、已完整的路一律拒绝（不重跑 unknown；未派发/受理失败的
        路用同一 ``run_comparison`` 幂等推进，避免重复受理同一路）。受理与派发
        失败逐项如实返回，不伪造已派发；``CancelledError`` 传播（R2）。
        """

        self._require_open("retry_comparison_lane")
        group, observations, executions = await self._load_comparison_state(query)
        identity = f"{query.user_scope}/{query.session_id}/{group.group_ref}/{lane_ref}"
        if group.group_ref in self._stopped_groups:
            # 组已停止：重试即新派发，一律拒绝（不复活已停止的组）。
            raise AgentServiceError(
                AgentErrorCode.REVISION_CONFLICT,
                "comparison group is stopped",
                identity,
            )
        view = build_comparison_view(group, observations)
        lane_view = next((lane for lane in view.lanes if lane.lane_ref == lane_ref), None)
        if lane_view is None:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "unknown comparison lane", identity)
        retryable = lane_view.reliable_result is False
        if not retryable:
            raise AgentServiceError(
                AgentErrorCode.REVISION_CONFLICT,
                f"lane is not retryable: {lane_view.reason}",
                identity,
            )
        lane = next(item for item in group.lanes if item.lane_ref == lane_ref)
        attempts = sum(1 for row in executions if getattr(row, "comparison_lane_ref", None) == lane_ref)
        round_id = stable_id("comparison_round", [group.group_ref, lane_ref, str(attempts + 1)])
        retry = plan_lane_retry(group, lane_ref, round_id=round_id)
        accept = build_lane_accept_request(
            group,
            lane,
            expected_revision=expected_revision,
            node_id=node_id,
            workflow_id="comparison",
            source_display_name=source_display_name,
            business_request_id=retry.business_request_id,
            client_command_id=retry.client_command_id,
        )
        try:
            # T-08：重试与普通/比较走同一批准入——先无副作用预检，失败即显式拒绝
            # （零受理），不静默放行带资料的重试。
            admission = await self._prepare_source_admission(accept)
        except asyncio.CancelledError:
            raise
        except AgentServiceError as exc:
            return ComparisonLaneRetryOutcome(
                group_ref=group.group_ref,
                lane_ref=lane_ref,
                execution_id=None,
                command_record_id=None,
                commit_state=None,
                error_code=exc.code.value,
                dispatch=None,
                view=view,
            )
        try:
            receipt = await self._dao.accept_request(accept)
        except asyncio.CancelledError:
            raise
        except AgentServiceError as exc:
            return ComparisonLaneRetryOutcome(
                group_ref=group.group_ref,
                lane_ref=lane_ref,
                execution_id=None,
                command_record_id=None,
                commit_state=None,
                error_code=exc.code.value,
                dispatch=None,
                view=view,
            )
        await self._register_source_admission(admission, receipt)
        dispatch: DispatchOutcome | None = None
        if self._dispatcher is not None:
            dispatch = await self._dispatcher.dispatch(receipt, user_scope=query.user_scope, mode=group.shared.mode)
            if not dispatch.submitted:
                await self._persist_lane_refusal(
                    self._lane_note_store(),
                    group.group_ref,
                    lane_ref,
                    f"{DISPATCH_FAILED_PREFIX}{dispatch.reason or 'not_submitted'}",
                )
        _, latest = await self._load_comparison(query)
        return ComparisonLaneRetryOutcome(
            group_ref=group.group_ref,
            lane_ref=lane_ref,
            execution_id=receipt.execution_id,
            command_record_id=receipt.command_record_id,
            commit_state=receipt.commit_state,
            error_code=None,
            dispatch=dispatch,
            view=latest,
        )

    async def _with_lane_cost(
        self, observation: ComparisonLaneObservation, *, user_scope: str
    ) -> ComparisonLaneObservation:
        """给一路观察附上原账本费用投影（只读；读取失败如实标 failed，不倒推 0）。"""

        execution_id = observation.execution_id
        if execution_id is None:
            return observation
        try:
            refs = await self._dao.read_execution_cost_refs(user_scope=user_scope, execution_id=execution_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_code = str(classify_error(exc, context="general").get("code", type(exc).__name__))
            return replace(observation, cost=_failed_cost_projection((), (), error_code))
        if refs is None:
            return replace(observation, cost=_failed_cost_projection((), (), "cost_reference_unreadable"))
        return replace(
            observation,
            cost=await self.read_cost_projection(ledger_refs=refs[0], attempt_refs=refs[1]),
        )

    async def _load_comparison_state(
        self, query: ComparisonReadQuery
    ) -> tuple[FrozenComparisonGroup, tuple[ComparisonLaneObservation, ...], tuple[object, ...]]:
        """读比较组共同 manifest + 会话内逐路事实（可选逐路费用，零派发）。

        逐路事实由执行行重建；明确拒绝原因另从持久化记录补回（仅用于从未推进的
        路），使重开与行导出与即时响应同因（N29）。
        """

        self._require_open("read_comparison")
        identity = f"{query.user_scope}/{query.session_id}/{query.group_ref}"
        if not isinstance(query.user_scope, str) or query.user_scope == "":
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "user_scope must be non-empty text", identity)
        if not isinstance(query.session_id, str) or query.session_id == "":
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "session_id must be non-empty text", identity)
        if not isinstance(query.group_ref, str) or query.group_ref == "":
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "group_ref must be non-empty text", identity)
        if isinstance(query.limit, bool) or not isinstance(query.limit, int) or not 1 <= query.limit <= 50:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "invalid_range: $.limit", identity)
        payload = await self._dao.read_comparison_manifest(user_scope=query.user_scope, group_ref=query.group_ref)
        if payload is None:
            raise AgentServiceError(AgentErrorCode.OPERATION_UNKNOWN, "comparison group not found", identity)
        try:
            group = decode_comparison_manifest(decode_json_doc(payload))
        except (AgentValidationError, ValueError) as exc:
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN, "comparison manifest unreadable", identity
            ) from exc
        if group.user_scope != query.user_scope or group.session_id != query.session_id:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "comparison group outside target session", identity)
        session = await self._dao.get_session_read(
            SessionReadQuery(session_id=query.session_id, limit=query.limit),
            user_scope=query.user_scope,
        )
        observations = observations_from_executions(group, session.executions)
        note_store = self._lane_note_store()
        if note_store is not None:
            try:
                notes = await note_store.load(group.group_ref)
            except asyncio.CancelledError:
                raise
            except (AgentServiceError, EngineDisposedError):
                raise
            except Exception as exc:
                # 读取失败不得伪装成「没有拒绝原因」（R21）：明确报持久化不可用。
                error_code = str(classify_error(exc, context="general").get("code", type(exc).__name__))
                raise AgentServiceError(
                    AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                    f"comparison lane notes unreadable: {error_code}",
                    identity,
                ) from exc
            observations = apply_persisted_lane_notes(group, observations, session.executions, notes)
        if query.include_cost:
            observations = tuple(
                [await self._with_lane_cost(observation, user_scope=query.user_scope) for observation in observations]
            )
        return group, observations, session.executions

    async def _load_comparison(self, query: ComparisonReadQuery) -> tuple[FrozenComparisonGroup, ComparisonGroupView]:
        """读比较组事实并收敛（只读，零派发）。"""

        group, observations, _ = await self._load_comparison_state(query)
        return group, build_comparison_view(group, observations)

    async def read_comparison(self, query: ComparisonReadQuery) -> ComparisonGroupView:
        """只读比较（F37）：按准确组身份查各路既有成果与状态，零模型/零新派发。

        未知/未启动/结果未确认逐路如实保留，不伪造成功或失败（R21）；历史按组
        找回，不按当前设置重推连接或共同输入。``include_cost=True`` 时逐路读取
        原账本费用投影（只读，不重复计价），任何一路未知都不拼成完整总费用。
        """

        _, view = await self._load_comparison(query)
        return view

    async def export_comparison(self, query: ComparisonReadQuery) -> tuple[dict[str, str], ...]:
        """只读导出（沿 F26 原成果规则）：逐路原状态，不新增合并报告或模型调用。"""

        view = await self.read_comparison(query)
        return comparison_export_rows(view)

    async def stop_comparison_group(
        self,
        query: ComparisonReadQuery,
        *,
        reason: str = STOP_REASON_USER_ENDED_GROUP,
    ) -> ComparisonGroupStopOutcome:
        """组一致停止（F37）：先关本组派发门，再撤单未派发路并逐路核对结果。

        共同资料被停止使用时所有路共享同一冻结输入，故组内一致处理：未派发路
        经撤单端口真实撤回（默认直连 ``AgentDao.withdraw_comparison_lane``，可用
        构造参数覆盖；撤回未确认/已派发 → 该路如实标未确认，不把计划当已撤回）；
        在途路只停新派发（原生退出未核定前不算已停止）；已完成成果与费用保留。
        派发门关闭后任何在途编排的下一路零派发。
        """

        group, view = await self._load_comparison(query)
        observations = tuple(
            ComparisonLaneObservation(
                lane_ref=lane.lane_ref,
                display_state=lane.display_state,
                reliable_result=lane.reliable_result,
                artifact_refs=lane.artifact_refs,
                execution_id=lane.execution_id,
            )
            for lane in view.lanes
        )
        # 先关派发门（撤单前落定），使并发的 run_comparison 不再启动任何新路。
        self._stopped_groups.add(group.group_ref)
        withdraw_lane = self._lane_withdrawer
        if withdraw_lane is None:
            withdraw_lane = self._dao_lane_withdrawer(group.user_scope)
        return await execute_group_stop(
            group,
            observations,
            reason=reason,
            withdraw_lane=withdraw_lane,
        )

    def _dao_lane_withdrawer(self, user_scope: str) -> LaneWithdrawer | None:
        """DAO 撤单端口的默认接线：未实现该写接口时返回 ``None``（逐路如实标未确认）。

        这是组停止「真实撤回未派发路」的生产默认端口：调用
        ``AgentDao.withdraw_comparison_lane``（只改排队态、幂等、已派发标 preserve），
        并把 DAO 的可核事实映射为逐路 ``LaneWithdrawal``；不伪报成功（R21）。
        """

        withdraw = getattr(self._dao, "withdraw_comparison_lane", None)
        if not callable(withdraw):
            return None
        withdraw_call = cast("Callable[..., Awaitable[Any]]", withdraw)

        async def _withdraw(lane: Any, execution_id: str | None, _reason: str) -> LaneWithdrawal:
            if execution_id is None:
                return LaneWithdrawal(lane_ref=lane.lane_ref, withdrawn=False, reason="execution_unknown")
            outcome = await withdraw_call(user_scope=user_scope, execution_id=execution_id)
            return LaneWithdrawal(
                lane_ref=lane.lane_ref,
                withdrawn=bool(outcome.withdrawn),
                reason=None if outcome.withdrawn else outcome.reason,
            )

        return _withdraw

    # ------------------------------------------------------------------
    # 写入面（受理）
    # ------------------------------------------------------------------

    async def submit(self, request: AcceptRequest, *, command: CommandRef) -> SubmissionReceipt:
        """受理入口（§4.1/§5.1/INV-01）：可信命令引用必须与受理输入逐字段一致。

        受理事务落定后，若组合根注入了 ``ResearchDispatcher``，立即把回执投递给
        持久父研究 workflow（派发失败/门闩关闭只产生零派发事实，不回滚也不改写
        受理）；需要同时拿到派发事实时用 ``submit_and_dispatch``。``commit_state``
        始终只描述保存事实，不代表已投递或已消费（INV-06）。

        拒绝语义：命令引用与受理输入任一字段不一致 → ``INPUT_INVALID``（不以
        调用方声称的幂等键覆盖真实身份）；受理输入本身不合法 → 由
        ``derive_accept_identity`` 的校验转为 ``INPUT_INVALID``（类型错不吞）。

        受理事务失败分列（N12）：确定未写（事务未提交）→ ``PERSISTENCE_UNAVAILABLE``，
        可用**同一命令键**重试；提交已发起但确认中断 → ``OPERATION_UNKNOWN``，须按
        **原身份**（同 user_scope/source_module/business_request_id/命令键）查回，
        不得换键补写。派发失败只折叠为 ``submitted=False``，不影响本分列。
        """

        receipt, _ = await self._accept_and_dispatch(request, command=command)
        return receipt

    async def accept(self, request: AcceptRequest, *, command: CommandRef) -> SubmissionReceipt:
        """仅受理落定、不自动派发（执行模式首问：先产出计划，再由入口显式派发）。

        与 ``submit`` 共用同一校验/准入/落定路径；区别只在于不调用派发器，因此
        调用方必须自行对回执做显式派发（或如实记录零派发），不得把「已受理」
        当成「已启动」。``CancelledError`` 照常传播（R2）。
        """

        return await self._accept_request(request, command=command)

    async def _accept_and_dispatch(
        self, request: AcceptRequest, *, command: CommandRef
    ) -> tuple[SubmissionReceipt, DispatchOutcome | None]:
        """校验 → 受理事务落定 → 按注入的派发器投递（未注入即零派发）。

        dispatch 的失败已在派发器内折叠为 ``submitted=False`` + 原因（不抛出），
        故受理成功语义不受派发结果影响；``CancelledError`` 照常传播（R2）。
        """

        receipt = await self._accept_request(request, command=command)
        dispatcher = self._dispatcher
        if dispatcher is None:
            return receipt, None
        # 派发使用受理时权威模式（P1-03）：重放查回的是原受理回执，不能拿本次请求
        # 的模式覆盖。历史回执无 mode 字段时，受理事务已按冻结 manifest 证明请求
        # 模式与受理时一致（DAO ``_legacy_intent_replays``），故回退到请求值仍等价。
        dispatch_mode = receipt.mode if receipt.mode is not None else request.mode
        outcome = await dispatcher.dispatch(receipt, user_scope=request.user_scope, mode=dispatch_mode)
        return receipt, outcome

    async def _accept_request(self, request: AcceptRequest, *, command: CommandRef) -> SubmissionReceipt:
        """校验命令引用与准入 → 受理事务落定 → 登记来源（不派发）。"""

        self._require_open("submit")
        identity = f"{request.user_scope}/{request.session_id}"
        try:
            # 只借校验与稳定身份派生（§3.3.2）；持久 PK 仍由 DAO 事务内再派生一次。
            derive_accept_identity(request)
        except AgentValidationError as exc:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, f"{exc.code}: {exc.field_path}", identity) from exc
        mismatches = [
            name
            for name, ref_value, request_value in (
                ("user_scope", command.user_scope, request.user_scope),
                ("source_module", command.source_module, request.source_module),
                ("business_request_id", command.business_request_id, request.business_request_id),
                ("command_id", command.command_id, request.client_command_id),
                ("expected_revision", command.expected_revision, request.expected_revision),
            )
            if ref_value != request_value
        ]
        if mismatches:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                f"command ref does not match request: {','.join(mismatches)}",
                identity,
            )
        # I63/T-08：受理前做无副作用的时点/来源准入预检；准入失败即零受理（不留
        # 「已受理」痕迹），不写受理事实、不发起外发。
        admission = await self._prepare_source_admission(request)
        receipt = await self._dao.accept_request(request)
        # 准入通过后才登记已核来源（同一判据重放），consumer 绑定本次执行身份。
        await self._register_source_admission(admission, receipt)
        return receipt

    async def _admit_business_sources(self, request: AcceptRequest, receipt: SubmissionReceipt) -> None:
        """受理期业务来源 PIT 准入（I63）：先预检再登记（保留的兼容入口）。

        准入失败（时点未知/晚于截止/来源缺失）原样抛出；调用方据此中断派发
        （零派发，R21/R24）。生产写路径已改为受理前预检 + 受理后登记，本入口
        供既有调用点与测试沿用。
        """

        admission = await self._prepare_source_admission(request)
        await self._register_source_admission(admission, receipt)

    async def _prepare_source_admission(self, request: AcceptRequest) -> _SourceAdmission | None:
        """无副作用准入预检（受理前）：解析冻结 manifest、只读来源、按截止界判时点。

        不写受理事实、不登记、不外发；未携带来源返回 ``None``。非资产类来源
        （``user_message`` / ``mcp_return``，其谱系边由 ``accept_request`` 同事务写入）
        不由本入口承载，跳过。
        """

        label = f"{request.user_scope}/{request.session_id}"
        try:
            manifest = json.loads(request.manifest_payload)
        except (TypeError, ValueError) as exc:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "frozen manifest is not valid JSON", label) from exc
        if not isinstance(manifest, dict):
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "frozen manifest must be an object", label)
        section = _manifest_frozen_section(manifest)
        raw_refs = section.get("source_refs")
        if raw_refs in (None, []):
            return None
        if not isinstance(raw_refs, list):
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "frozen manifest source_refs must be a list", label)
        try:
            refs = tuple(
                decode_source_version_ref(item, f"$.manifest.source_refs[{index}]")
                for index, item in enumerate(raw_refs)
            )
        except AgentValidationError as exc:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID, f"invalid frozen source ref: {exc.code}", label
            ) from exc
        refs = tuple(ref for ref in refs if ref.source_kind in _ASSET_SOURCE_KINDS)
        if not refs:
            return None
        cutoff = _opt_manifest_text(section.get("cutoff"), "cutoff", label)
        explanation_cutoff = _opt_manifest_text(section.get("explanation_cutoff"), "explanation_cutoff", label)
        items = await self._dao.read_business_source_items(user_scope=request.user_scope, refs=refs)
        if not items:
            return None
        # 无副作用判定：与登记复用同一判据（含事后解释的两条界）；失败即零受理。
        BusinessSourceService(self._dao).precheck(
            SourceRegistrationRequest(
                user_scope=request.user_scope,
                consumer_kind="execution",
                consumer_id="admission-precheck",
                consumer_version="1",
                purpose=request.purpose,
                decision_cutoff=cutoff,
                explanation_cutoff=explanation_cutoff,
                selected=items,
            )
        )
        return _SourceAdmission(
            user_scope=request.user_scope,
            purpose=request.purpose,
            decision_cutoff=cutoff,
            explanation_cutoff=explanation_cutoff,
            items=items,
        )

    async def _register_source_admission(self, admission: _SourceAdmission | None, receipt: SubmissionReceipt) -> None:
        """受理后登记已核来源（consumer 绑定本次执行身份）；同一判据重放。"""

        if admission is None:
            return
        await BusinessSourceService(self._dao).register(
            SourceRegistrationRequest(
                user_scope=admission.user_scope,
                consumer_kind="execution",
                consumer_id=receipt.execution_id,
                consumer_version="1",
                purpose=admission.purpose,
                decision_cutoff=admission.decision_cutoff,
                explanation_cutoff=admission.explanation_cutoff,
                selected=admission.items,
            )
        )

    async def submit_and_dispatch(self, request: AcceptRequest, *, command: CommandRef) -> SubmissionOutcome:
        """受理 + 派发（组合根注入派发器时的生产入口）：可靠保存后才投递。

        受理事实与派发事实分开返回：派发失败/门闩关闭不影响已保存的受理
        （``receipt`` 仍为原回执），``dispatch.submitted`` 如实标注零派发原因。
        未注入派发器时 ``dispatch=None``（零派发，不伪造已投递）。
        """

        receipt, outcome = await self._accept_and_dispatch(request, command=command)
        return SubmissionOutcome(receipt=receipt, dispatch=outcome)

    async def read_research_result(self, workflow_id: str) -> ResearchWorkflowResult:
        """读回已派发研究的持久结果（原生状态 + 成功输出；不等待不推断）。"""

        self._require_open("read_research_result")
        dispatcher = self._dispatcher
        if dispatcher is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "research dispatcher is not wired",
                "agent_service",
            )
        return await dispatcher.read_result(workflow_id)

    async def control(
        self, request: ReviseQueuedRequest | ExecutionControlRequest
    ) -> RevisionReceipt | ExecutionControlReceipt:
        """控制入口（§4.1 ``control``）：按**显式命令类型**分派，不用模糊参数。

        - ``ReviseQueuedRequest``：排队期修订（SQ-07，既有能力原样保留）；
        - ``ExecutionControlRequest``：暂停 / 继续 / 终止 / 未知结案 / 排队撤回
          （W-01）。暂停只关**目标执行**的派发门、不连带其它执行；继续从持久
          状态重开派发门；终止与未知结案分列（``ended`` vs ``closed_unknown``，
          未知不伪装为完成，R21）；已获准入的资源票据按事实处理，**未核实退出
          一律不释放名额**。

        两类请求都走「同命令键同输入查回原回执、异输入冲突」的幂等契约；暂停/
        继续等应用事实由 DAO 事务落库，原生控制面（DBOS 取消/复接）未接线时
        回执如实标 ``native_control_state=not_wired``，不冒充已生效于原生。

        原生投递接续归 Runtime（submit 回执 ``workflow_id`` 后的 launch，E-04/Q5）；
        本入口不派发、不越权推进。
        """

        self._require_open("control")
        if isinstance(request, ReviseQueuedRequest):
            return await self._dao.revise_queued(request)
        if isinstance(request, ExecutionControlRequest):
            return await self._dao.apply_execution_control(request)
        raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "unsupported control request type", "control")

    async def retry_execution(self, request: RetryExecutionRequest) -> RetryExecutionReceipt:
        """单任务重试（W-01）：按持久计划与被观察叶状态重算**精确范围**后落事实。

        - 计划来源：权威 manifest → 冻结角色/能力策略 → 当前计划提案 →
          ``PlanSpecProposal``（与派发面同源，不另造计划）；
        - 范围：``compute_retry_scope`` + ``build_retry_payload``，只重做目标叶及
          传递下游，范围外已完成前置原样保留；未知/完成/进行中叶拒绝重试；
        - 载荷准入事实：角色/能力策略取权威冻结手选集，绑定身份取与首次派发
          同一权威快照；已接线投递端口但身份不可得时 fail-closed（不派发注定
          无法建立轮次的载荷）；
        - 落库：``record_retry_command`` 以 CAS + 命令键幂等记录重试事实（置
          ``planned``，旧轮成果不改写）；
        - 派发：仅当组合根注入 ``retry_launcher`` 时才投递原生载荷；未接线时
          回执如实标 ``dispatch_state=not_wired``，不伪造已重跑；
        - 三态分列：落库成功（``applied``）与投递结果是两个事实——投递端明确
          拒绝记 ``failed``（附原因），投递过程异常记 ``unknown``（可能已在原生
          受理，不冒充成功也不断言未投递），成功记 ``submitted``（仅表示已交
          持久 workflow，实际推进归父 workflow）。
        """

        self._require_open("retry_execution")
        identity = f"{request.user_scope}/{request.execution_id}"
        manifest = await self._dao.read_authoritative_manifest(
            user_scope=request.user_scope, execution_id=request.execution_id
        )
        if manifest is None:
            raise AgentServiceError(AgentErrorCode.OPERATION_UNKNOWN, "authoritative manifest unavailable", identity)
        try:
            policy = derive_frozen_selection_policy(manifest)
        except AgentValidationError as exc:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, f"{exc.code}: {exc.field_path}", identity) from exc
        if policy is None:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE, "frozen role/capability selection unavailable", identity
            )
        launcher = self._retry_launcher
        # 投递端口已接线时，重试轮必须带同一冻结绑定身份：父 workflow 入口据此
        # 建立真实轮次（缺身份即零叶派发），不以自造身份或当前请求覆盖旧轮归属。
        binding_identity = None
        if launcher is not None:
            provider = self._retry_binding_identity_provider
            if provider is not None:
                binding_identity = await provider(request.user_scope, request.execution_id)
            if binding_identity is None:
                raise AgentServiceError(
                    AgentErrorCode.CONFIG_UNAVAILABLE, "retry binding identity unavailable", identity
                )
        proposal = await self._dao.read_current_plan_proposal(
            user_scope=request.user_scope, execution_id=request.execution_id
        )
        if proposal is None:
            raise AgentServiceError(AgentErrorCode.OPERATION_UNKNOWN, "plan proposal unavailable", identity)
        try:
            plan = plan_spec_from_proposal(proposal, policy)
        except AgentValidationError as exc:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, f"{exc.code}: {exc.field_path}", identity) from exc
        session = await self._dao.get_session_read(
            SessionReadQuery(session_id=request.session_id, limit=1), user_scope=request.user_scope
        )
        node_states = {
            execution.node_id: execution.display_state
            for execution in session.executions
            if execution.parent_execution_id == request.execution_id
        }
        # 身份链：命令键 → 重试 workflow 身份 → 轮次身份（与父入口/绑定同口径）。
        retry_workflow_id = derive_retry_workflow_id(
            user_scope=request.user_scope,
            execution_id=request.execution_id,
            client_command_id=request.client_command_id,
        )
        new_round_id = derive_round_id(
            user_scope=request.user_scope,
            execution_id=request.execution_id,
            workflow_id=retry_workflow_id,
        )
        digest = plan_spec_digest(plan)
        retry_plan = plan_retry(
            plan,
            targets=request.targets,
            node_states=node_states,
            execution_id=request.execution_id,
            new_round_id=new_round_id,
            plan_digest=digest,
            role_capabilities={policy.role_key: policy.capabilities},
            binding_identity=binding_identity,
        )
        dao_request = RetryCommandRecord(
            user_scope=request.user_scope,
            session_id=request.session_id,
            execution_id=request.execution_id,
            client_command_id=request.client_command_id,
            expected_execution_revision=request.expected_execution_revision,
            round_id=request.round_id,
            targets=request.targets,
            new_round_id=new_round_id,
            redo=retry_plan.scope.redo,
            preserved=retry_plan.scope.preserved,
            plan_digest=digest,
            payload_digest=sha256_hex(json_doc(retry_plan.payload)),
        )
        receipt = await self._dao.record_retry_command(dao_request)
        if launcher is None:
            # 未注入投递端口：只落库，如实标 not_wired，不伪造已重跑。
            return receipt
        try:
            submitted, reason = await launcher.launch(
                retry_plan.payload,
                workflow_id=retry_workflow_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 异常时无法证明「未投递」（可能在原生受理后才中断）：如实标未知，
            # 既不当成功，也不断言落库后一定没有 workflow（R21）。
            classification = classify_error(exc, context="retry_launch")
            severity = classify_severity(exc, context="retry_launch")
            return replace(
                receipt,
                dispatch_state="unknown",
                dispatch_reason=f"{severity}:{classification.get('code', type(exc).__name__)}",
            )
        if not submitted:
            # 投递端明确拒绝（门闩关闭等）：命令已落库但本次确未投递。
            return replace(receipt, dispatch_state="failed", dispatch_reason=reason)
        # submitted 只表示已交原生持久 workflow，不代表叶已重跑（实际推进归父）。
        return replace(receipt, dispatch_state="submitted", dispatch_reason=reason)

    async def answer(self, request: SaveAnswerRequest) -> AnswerReceipt:
        """答复入口（§4.1 ``answer``）：委托答复线性化事务，回执三态分列。

        保存成功不代表已投递/已消费（INV-06）。同一入口兼「投递 + 查回」：同
        命令键同规范输入且决定已指向该命令 → DAO 查回**原回执**（零新行、不按
        当前状态重判）；同键异输入 → ``INPUT_CONFLICT``；决定已被其他命令应答
        或预期版不符 → ``REVISION_CONFLICT``。原生 send 后的投递核定与消费事实
        归 Runtime 路径，本入口不代做。
        """

        self._require_open("answer")
        return await self._dao.save_answer(request)

    async def read_pending_answers(self, *, user_scope: str, limit: int = 200) -> PendingAnswerPage:
        """跨会话待处理聚合（P1-05）：记录/交付/消费三态分列，徽标取真实合计。"""

        self._require_open("read_pending_answers")
        return await self._dao.read_pending_answers(user_scope=user_scope, limit=limit)

    async def clear_user_memory(self, user_scope: str, *, confirmed: bool) -> int:
        """清除用户级跨会话记忆（破坏性）：需显式确认，未接线即 fail-closed。

        只清 Agent 运行库 ``agent_ds.agent_memory`` 中 ``<user_scope>/`` 前缀的
        行，不触碰产品库会话历史；清理作用于调用时已持久化的行（在途回落后写入
        的新记忆不在本次集合内）。返回删除行数；``confirmed=False`` 零副作用。
        """

        self._require_open("clear_user_memory")
        label = f"{user_scope}/clear_memory"
        if not isinstance(user_scope, str) or not user_scope:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "user_scope must be non-empty text", label)
        if not confirmed:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "memory clear requires explicit confirmation", label)
        clearer = self._memory_clearer
        if clearer is None:
            raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "memory clearing is not wired", label)
        return await clearer.clear_user_memory(user_scope)

    async def revoke_tool_grant(self, request: GrantRevisionRequest) -> ToolGrantFact:
        """工具许可撤销（W-07 facade）：委托 DAO 的 grant_revision CAS。

        ``pending|granted|claimed→revoked`` 单胜者；CAS 败者 ``REVISION_CONFLICT``
        原样传播（不吞没、不把未知当撤销成功）。撤销不绑定派发 operation，也不
        核期限/轮次：过期、未答或旧轮许可仍可被撤销。
        """

        self._require_open("revoke_tool_grant")
        return await self._dao.revoke_tool_grant(request)

    async def save_clarification_decision(self, request: SaveClarificationDecisionRequest) -> ClarificationFact:
        """派发前提问的澄清决定（§4.1 facade）：幂等落决定，重放查回原事实。"""

        self._require_open("save_clarification_decision")
        return await self._dao.save_clarification_decision(request)

    async def consume_clarification(self, *, user_scope: str, session_id: str) -> tuple[ClarificationAnswerFact, ...]:
        """取走本会话未消费的澄清问答（下一轮只注入一次，只消费真实答复）。"""

        self._require_open("consume_clarification")
        return await self._dao.consume_clarification(user_scope=user_scope, session_id=session_id)

    async def restore_clarification_consumption(
        self, *, user_scope: str, session_id: str, decision_ids: tuple[str, ...]
    ) -> int:
        """撤销本轮澄清答复消费（模型/计划端口失败时补偿，避免答复静默丢失）。"""

        self._require_open("restore_clarification_consumption")
        return await self._dao.restore_clarification_consumption(
            user_scope=user_scope,
            session_id=session_id,
            decision_ids=decision_ids,
        )

    async def deliver_answer(self, request: AnswerDeliveryRequest) -> AnswerDeliveryOutcome:
        """答复交付（P1-05）：保存与投递分离，成功后才按原命令核定 delivered。

        - 已 ``delivered`` → 返回原事实（零重发）；
        - ``delivery_unknown`` → ``OPERATION_UNKNOWN``（不可确证，不重发、不冒认）；
        - 未注入发送器 → ``PERSISTENCE_UNAVAILABLE``（fail-closed，不伪造已投递）；
        - 发送失败 → ``NOT_DELIVERED`` + 原因码（同一命令可重试；原生发送按命令键
          幂等，重试不产生第二条答复）。
        """

        self._require_open("deliver_answer")
        user_scope = request.user_scope
        command_record_id = request.command_record_id
        identity = f"{user_scope}/{command_record_id}"
        if not isinstance(user_scope, str) or user_scope == "":
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "user_scope must be non-empty text", identity)
        if not isinstance(command_record_id, str) or command_record_id == "":
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "command_record_id must be non-empty text", identity)
        fact = await self._dao.read_answer_command(user_scope=user_scope, command_record_id=command_record_id)
        if fact.delivery_state is DeliveryState.DELIVERED:
            return AnswerDeliveryOutcome(
                command_record_id=fact.command_record_id,
                decision_id=fact.decision_id,
                delivery_state=DeliveryState.DELIVERED,
                consumption_state=fact.consumption_state,
                reason=None,
                verified_at=fact.verified_at,
            )
        if fact.delivery_state is DeliveryState.DELIVERY_UNKNOWN:
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN,
                "answer delivery state unknown; not re-sending",
                identity,
            )
        if fact.decision_kind in (TOOL_PERMISSION_DECISION_KIND, LEAF_CLARIFICATION_DECISION_KIND):
            return await self._deliver_native_answer(fact, user_scope)
        sender = self._answer_sender
        if sender is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "answer delivery sender is not wired",
                identity,
            )
        if command_record_id in self._answer_delivery_inflight:
            return AnswerDeliveryOutcome(
                command_record_id=fact.command_record_id,
                decision_id=fact.decision_id,
                delivery_state=DeliveryState.NOT_DELIVERED,
                consumption_state=fact.consumption_state,
                reason="delivery_in_flight",
                verified_at=None,
            )
        self._answer_delivery_inflight.add(command_record_id)
        try:
            try:
                await sender.send_answer(fact)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return AnswerDeliveryOutcome(
                    command_record_id=fact.command_record_id,
                    decision_id=fact.decision_id,
                    delivery_state=DeliveryState.NOT_DELIVERED,
                    consumption_state=fact.consumption_state,
                    reason=f"send_failed:{classify_error(exc, context='general').get('code', type(exc).__name__)}",
                    verified_at=None,
                )
            delivered = await self._dao.mark_answer_delivered(
                MarkAnswerDeliveredRequest(user_scope=user_scope, command_record_id=command_record_id)
            )
        finally:
            self._answer_delivery_inflight.discard(command_record_id)
        return AnswerDeliveryOutcome(
            command_record_id=delivered.command_record_id,
            decision_id=fact.decision_id,
            delivery_state=delivered.delivery_state,
            consumption_state=fact.consumption_state,
            reason=None,
            verified_at=delivered.verified_at,
        )

    async def _deliver_native_answer(self, fact: AnswerCommandFact, user_scope: str) -> AnswerDeliveryOutcome:
        """原生等待决定的答复投递：消费 → 唤醒 external event → 成功后才核定 delivered。

        这类决定没有原生消息队列目的地（``workflow_id`` 只用于审计归属），等待者
        是本进程内的 ``wait_for_external_event``；故不注入发送器也能交付。

        - 无 ``resume_token`` → ``OPERATION_UNKNOWN``（不冒充「已唤醒」）；
        - ``consume_answer`` 失败即止（不改 delivered），保证「已投递」不先于
          「已消费」；
        - 唤醒经 :func:`~services.agent_service.answer_events.resolve_native_answer_event`
          按令牌分流（持久令牌 → DBOS 答复，旧令牌 → 进程内，``raise_on_transient=True``
          要求瞬态失败可见）；该函数返回 ``False`` 表示没有可投递通道（令牌非法/
          workflow 不存在），此时答复已消费，照常核定交付，不把业务上已生效的答复
          改写为失败；
        - 引擎瞬态失败（``DBOSException``）不核定交付：保持 ``NOT_DELIVERED`` +
          ``reason`` 允许重试（同一事件 topic 带幂等键，重试不产生第二条答复），
          不把「未唤醒」伪装成「已唤醒」（R21）；
        - ``CancelledError`` 原样传播（R2），单飞标记在 ``finally`` 释放；
        - 同一命令在途时不并发重发（``_answer_delivery_inflight`` 单飞）。
        """

        # 惰性导入：避免 service 导入期拉起 DBOS 运行时（与 answer_events 同口径）。
        from dbos import error as dbos_error

        identity = f"{user_scope}/{fact.command_record_id}"
        token = fact.resume_token
        if token is None:
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN,
                "native answer has no external event token",
                identity,
            )
        try:
            payload = json.loads(fact.request_payload)
        except (TypeError, ValueError) as exc:
            raise AgentServiceError(AgentErrorCode.OPERATION_UNKNOWN, "answer payload is not json", identity) from exc
        if not isinstance(payload, dict):
            raise AgentServiceError(AgentErrorCode.OPERATION_UNKNOWN, "answer payload must be an object", identity)
        if fact.decision_kind == LEAF_CLARIFICATION_DECISION_KIND:
            event_payload = self._leaf_answer_event_payload(fact, payload, identity)
        else:
            event_payload = {**payload, "decision_id": fact.decision_id}
        command_record_id = fact.command_record_id
        if command_record_id in self._answer_delivery_inflight:
            return AnswerDeliveryOutcome(
                command_record_id=fact.command_record_id,
                decision_id=fact.decision_id,
                delivery_state=DeliveryState.NOT_DELIVERED,
                consumption_state=fact.consumption_state,
                reason="delivery_in_flight",
                verified_at=None,
            )
        self._answer_delivery_inflight.add(command_record_id)
        try:
            consumed = await self._dao.consume_answer(
                ConsumeAnswerRequest(user_scope=user_scope, command_record_id=command_record_id)
            )
            try:
                woken = await resolve_native_answer_event(token, event_payload, raise_on_transient=True)
            except asyncio.CancelledError:
                raise
            except dbos_error.DBOSException as exc:
                # 通道状态未知：不核定交付，保持可重试（不得据此宣称已唤醒）。
                # 只记异常类型，不记消息，避免 DSN/凭据入日志（R9）。
                logger.warning(
                    "[AgentService] native answer event delivery failed: %s (%s)",
                    fact.decision_id,
                    type(exc).__name__,
                )
                return AnswerDeliveryOutcome(
                    command_record_id=fact.command_record_id,
                    decision_id=fact.decision_id,
                    delivery_state=DeliveryState.NOT_DELIVERED,
                    consumption_state=consumed.consumption_state,
                    reason=f"event_failed:{classify_error(exc, context='general').get('code', type(exc).__name__)}",
                    verified_at=None,
                )
            delivered = await self._dao.mark_answer_delivered(
                MarkAnswerDeliveredRequest(user_scope=user_scope, command_record_id=command_record_id)
            )
        finally:
            self._answer_delivery_inflight.discard(command_record_id)
        if not woken:
            # 等待者已超时/已重放/workflow 已终态：答复已消费并核定交付，不伪造「唤醒成功」。
            logger.warning("[AgentService] native answer event is no longer waiting: %s", fact.decision_id)
        return AnswerDeliveryOutcome(
            command_record_id=delivered.command_record_id,
            decision_id=fact.decision_id,
            delivery_state=delivered.delivery_state,
            consumption_state=consumed.consumption_state,
            reason=None,
            verified_at=delivered.verified_at,
        )

    def _leaf_answer_event_payload(
        self, fact: AnswerCommandFact, payload: dict[str, Any], identity: str
    ) -> dict[str, Any]:
        """把叶内追问答复规范为原生 ``AskUserResponse`` 结构（不猜题目，R21）。

        结构化 ``answers`` 原样转写；仅文本时只允许映射到唯一一题的自定义答复，
        多题或无题目结构一律拒绝（不把文本硬塞给未知题目）。构造与校验都发生在
        消费之前，避免「已消费但无法唤醒」。
        """

        answers = payload.get("answers")
        if isinstance(answers, list) and answers:
            event_answers = [self._leaf_answer_entry(item, identity) for item in answers]
        else:
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "leaf answer payload is empty", identity)
            questions = fact.leaf_questions
            if not questions:
                raise AgentServiceError(
                    AgentErrorCode.OPERATION_UNKNOWN,
                    "leaf text answer cannot map to questions without structure",
                    identity,
                )
            if len(questions) != 1:
                raise AgentServiceError(
                    AgentErrorCode.INPUT_INVALID,
                    "leaf text answer cannot cover multiple questions",
                    identity,
                )
            event_answers = [{"header": questions[0].header, "custom_answer": text}]
        event_payload = {"answers": event_answers, "cancelled": False}
        self._validate_leaf_answer(fact.leaf_questions, event_payload, identity)
        return event_payload

    @staticmethod
    def _leaf_answer_entry(item: object, identity: str) -> dict[str, Any]:
        """单题答复 → 原生 ``AskUserAnswer`` wire 结构（选项与自定义文本互斥）。"""

        if not isinstance(item, dict):
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "leaf answer entry must be an object", identity)
        header = item.get("header")
        if not isinstance(header, str) or not header.strip():
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "leaf answer header is required", identity)
        entry: dict[str, Any] = {"header": header}
        selected = item.get("selected")
        if selected is not None:
            if not isinstance(selected, list) or any(
                not isinstance(label, str) or not label.strip() for label in selected
            ):
                raise AgentServiceError(
                    AgentErrorCode.INPUT_INVALID, "leaf answer selected must be non-empty text list", identity
                )
            entry["selected"] = list(selected)
        custom = item.get("custom_answer")
        if custom is not None:
            if not isinstance(custom, str) or not custom.strip():
                raise AgentServiceError(
                    AgentErrorCode.INPUT_INVALID, "leaf custom answer must be non-empty text", identity
                )
            entry["custom_answer"] = custom
        return entry

    @staticmethod
    def _validate_leaf_answer(
        questions: tuple[LeafQuestionSpec, ...], event_payload: dict[str, Any], identity: str
    ) -> None:
        """用原生 ``check_response`` 预校验候选答复（题目规格可完整重建时才执行）。"""

        if not questions or not all(2 <= len(question.options) <= 6 for question in questions):
            return
        try:
            request = AskUserRequest(
                questions=tuple(
                    Question(
                        header=question.header,
                        question=question.question,
                        options=tuple(QuestionOption(label=option) for option in question.options),
                        multi_select=question.multi_select,
                    )
                    for question in questions
                )
            )
            response = AskUserResponse(
                answers=tuple(
                    AskUserAnswer(
                        header=answer["header"],
                        selected=tuple(answer.get("selected", ())),
                        custom_answer=answer.get("custom_answer"),
                    )
                    for answer in event_payload["answers"]
                )
            )
            check_response(request, response)
        except Exception as exc:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                "leaf answer does not match the asked questions",
                identity,
            ) from exc

    async def stop_using(self, request: SourceStopCommand) -> SourceStopReceipt:
        """停止使用来源入口（§4.1 ``stop_using``）：委托源禁用事务，零新出站。

        DAO 层幂等键为**源身份**（source_id + source_version）：已禁用重放返回
        原事实 ``already_disabled=True``（零新事实、不复活）；``command_id`` 仅
        审计透传，命令键查重/同键异输入冲突由后续命令落库路径承载（本层不伪称
        已完成命令键去重）。禁用先胜：只改当前可用性投影，不改冻结事实。
        """

        self._require_open("stop_using")
        return await self._dao.stop_source_use(request)

    async def set_skill_enabled(
        self, ref: SkillVersionRef, *, user_scope: str, enabled: bool
    ) -> SkillAvailabilityReceipt:
        """用户级 Skill 版本启停（F12）：委托 ``SkillCatalogService``。

        停用受活动引用保护（版本仍被角色版本绑定时 ``POLICY_DENIED``）；未注入
        Skill 目录服务时如实返回未接线，不伪造已生效。``CancelledError`` 传播（R2）。
        """

        self._require_open("set_skill_enabled")
        skills = self._skills
        if skills is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "skill catalog is not wired",
                "agent_service",
            )
        return await skills.set_skill_enabled(ref, user_scope=user_scope, enabled=enabled)

    async def preview_skill_package(self, request: SkillPackageImportRequest) -> SkillImportReceipt:
        """导入预检（发布前预览清单/权限/文件摘要）；未接线时如实报未接线。"""

        self._require_open("preview_skill_package")
        skills = self._skills
        if skills is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "skill catalog is not wired",
                "agent_service",
            )
        return await skills.preview_package(request)

    async def import_skill_package(self, request: SkillPackageImportRequest) -> SkillImportReceipt:
        """导入/更新 Skill 包（发布 + 登记）；未接线时如实报未接线。"""

        self._require_open("import_skill_package")
        skills = self._skills
        if skills is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "skill catalog is not wired",
                "agent_service",
            )
        return await skills.import_package(request)

    async def list_skills(self, *, user_scope: str) -> tuple[SkillVersionView, ...]:
        """用户域已登记 Skill 版本只读列表（设置页 Skills 管理）。"""

        self._require_open("list_skills")
        skills = self._skills
        if skills is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "skill catalog is not wired",
                "agent_service",
            )
        return await skills.list_skills(user_scope=user_scope)

    async def uninstall_skill(self, ref: SkillVersionRef, *, user_scope: str) -> SkillUninstallReceipt:
        """卸载 Skill 版本（被角色/会话引用时阻删并指出引用方）。"""

        self._require_open("uninstall_skill")
        skills = self._skills
        if skills is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "skill catalog is not wired",
                "agent_service",
            )
        return await skills.uninstall_version(ref, user_scope=user_scope)

    async def assign_role_skills(
        self,
        assignment: RoleSkillAssignment,
        *,
        user_scope: str,
        display_name: str,
    ) -> RoleSkillAssignmentReceipt:
        """保存角色版本对 Skill 版本的启用/默认引用（默认⊆启用由合同校验）。"""

        self._require_open("assign_role_skills")
        skills = self._skills
        if skills is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "skill catalog is not wired",
                "agent_service",
            )
        return await skills.assign_role_skills(assignment, user_scope=user_scope, display_name=display_name)

    async def read_role_skill_assignment(
        self, *, user_scope: str, role_id: str, role_version: str
    ) -> RoleSkillAssignment | None:
        """读回角色版本的 Skill 启用/默认集合；未配置返回 ``None``。"""

        self._require_open("read_role_skill_assignment")
        skills = self._skills
        if skills is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "skill catalog is not wired",
                "agent_service",
            )
        return await skills.read_role_skill_assignment(
            user_scope=user_scope,
            role_id=role_id,
            role_version=role_version,
        )

    async def validate_role_skill_assignment(
        self, assignment: RoleSkillAssignment, *, user_scope: str
    ) -> tuple[SkillVersionRef, ...]:
        """保存前一致性校验：引用已安装/可用、默认⊆启用、无版本冲突。"""

        self._require_open("validate_role_skill_assignment")
        skills = self._skills
        if skills is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "skill catalog is not wired",
                "agent_service",
            )
        return await skills.validate_role_skill_assignment(assignment, user_scope=user_scope)

    async def resolve_role_skill_selection(
        self,
        *,
        user_scope: str,
        role_id: str,
        role_version: str,
        hand_picked: Sequence[SkillVersionRef] = (),
        is_child: bool = False,
    ) -> tuple[SkillVersionRef, ...]:
        """角色默认/手选 Skill 版本解析（F28/I60）：委托 ``SkillCatalogService``。

        主角色取默认 ∪ 手选、子角色仅自身默认；同 ``skill_id`` 版本冲突与未配置
        绑定均为 ``INPUT_INVALID``。未注入 Skill 目录服务时如实返回未接线。
        """

        self._require_open("resolve_role_skill_selection")
        skills = self._skills
        if skills is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "skill catalog is not wired",
                "agent_service",
            )
        return await skills.resolve_role_skill_selection(
            user_scope=user_scope,
            role_id=role_id,
            role_version=role_version,
            hand_picked=hand_picked,
            is_child=is_child,
        )

    async def mark_read(self, command: ReadMarkCommand) -> ReadMarkReceipt:
        """已读标记入口（§4.1 ``mark_read``）：委托 GREATEST/并集合并事务。

        边界整份校验（水位与 scope digest 同给同缺、身份为字符串），失败为
        ``INPUT_INVALID`` 且不触达 DAO；merge 天然幂等，本次无状态变化即重放
        （``replayed=True``），不全局清零、不回退水位（R22）。
        """

        self._require_open("mark_read")
        identity = f"{command.user_scope}/{command.session_id}/{command.command_id}"
        try:
            validate_read_mark_command(command)
        except AgentValidationError as exc:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                f"{exc.code}: {exc.field_path}",
                identity,
            ) from exc
        return await self._dao.save_read_mark_max(command)

    async def save_draft(self, command: DraftSaveCommand) -> DraftReceipt:
        """本地自动草稿保存（§4.2 ``save_draft``）：可靠 draft revision，不发送。

        命令在边界处整份校验（全键/标签/集合/基线摘要/禁凭据），失败为
        ``INPUT_INVALID``，不触达 DAO；CAS 冲突、同键异输入与重放语义由 DAO
        事务裁决（``REVISION_CONFLICT`` / ``INPUT_CONFLICT`` / 查回原回执）。

        写事务失败分列（N12）：确定未写（事务未提交）→ ``PERSISTENCE_UNAVAILABLE``，
        同一命令键重试安全；提交已发起但确认中断 → ``OPERATION_UNKNOWN``，须按原
        身份查回，不得换键补写、不得先清草稿。
        """

        self._require_open("save_draft")
        try:
            validate_draft_save_command(command)
        except AgentValidationError as exc:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                f"{exc.code}: {exc.field_path}",
                f"{command.command.user_scope}/{command.session_id}",
            ) from exc
        return await self._dao.save_draft(command)

    async def register_draft_sources(
        self,
        *,
        user_scope: str,
        session_id: str,
        draft_revision: int,
        items: tuple[BusinessSourceItem, ...],
    ) -> BusinessSourceRegistrationReceipt:
        """草稿期业务来源登记（R2-I06）：只登记准确源版引用，不发送、不派发。

        登记语义见 ``BusinessSourceService.register_draft_sources``：草稿期不
        冒充 PIT 已准入（截止界在发送/受理时由用户确认后重判，R21/R24）。
        """

        self._require_open("register_draft_sources")
        return await BusinessSourceService(self._dao).register_draft_sources(
            user_scope=user_scope,
            session_id=session_id,
            draft_revision=draft_revision,
            items=items,
        )

    async def change_session(self, command: SessionChangeCommand) -> CommandReceipt:
        """会话元数据命令（§4.2 ``change_session``）：元数据五动作 + 修订/分支。

        边界整份校验（动作自身字段、预期版与命令引用一致、源消息身份/版本）；
        ``revise`` 只准备新稿（核源消息/截点、不改因果头），``branch`` 只新建
        会话并引用原前缀，均不复制正文、不派发；因果头由受理事务（
        ``accept_request`` 的修订声明）原子切换，CAS/重放/冲突由 DAO 事务裁决。
        """

        self._require_open("change_session")
        try:
            validate_session_change_command(command)
        except AgentValidationError as exc:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                f"{exc.code}: {exc.field_path}",
                f"{command.command.user_scope}/{command.session_id}",
            ) from exc
        return await self._dao.change_session(command)

    async def transfer_draft(self, command: DraftTransferCommand) -> DraftTransferReceipt:
        """草稿移入（§4.2 ``transfer_draft``）：唯一可发送归属，不发送。

        边界整份校验（双方身份/预期版、源类别约束、payload 摘要、确认位），失败
        为 ``INPUT_INVALID`` 且不触达 DAO；双方 CAS、源 claim 仲裁与源清空由 DAO
        单事务裁决（``REVISION_CONFLICT`` / ``INPUT_CONFLICT``）。
        """

        self._require_open("transfer_draft")
        try:
            validate_draft_transfer_command(command)
        except AgentValidationError as exc:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                f"{exc.code}: {exc.field_path}",
                f"{command.command.user_scope}/{command.target_session_id}",
            ) from exc
        return await self._dao.transfer_draft(command)

    async def read_draft_transfer(
        self, ref: CommandRef, *, user_scope: str, target_session_id: str
    ) -> DraftTransferReceipt:
        """只查原转移回执（§4.2 ``read_draft_transfer``）：零移动、零发送。

        读取失败由 DAO 抛类型化错误（不存在/非转移命令/目标缺失 → ``INPUT_INVALID``；
        坏回执 → ``OPERATION_UNKNOWN``），服务不把失败读成「未转移」。
        ``target_session_id`` 必须给出：同一命令键跨目标会话合法并存，缺失即拒绝
        （不在同域内回退到另一目标会话的转移记录，检视 T-07）。
        """

        self._require_open("read_draft_transfer")
        return await self._dao.read_draft_transfer(ref, user_scope=user_scope, target_session_id=target_session_id)

    async def read_draft(self, query: DraftReadQuery, *, user_scope: str) -> DraftRead:
        """按会话读回完整草稿正文与未发送选择（§4.2 读取面）：只读、不发送。

        边界整份校验（会话非空、稿版从 1 起），失败为 ``INPUT_INVALID`` 且不触达
        DAO；稿版不符由 DAO 抛 ``REVISION_CONFLICT``（不静默返回旧稿），坏载荷
        ``OPERATION_UNKNOWN``，服务不把失败读成「无稿/空稿」（R21）。
        """

        self._require_open("read_draft")
        try:
            validate_draft_read_query(query)
        except AgentValidationError as exc:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                f"{exc.code}: {exc.field_path}",
                f"{user_scope}/{query.session_id}",
            ) from exc
        return await self._dao.read_draft(query, user_scope=user_scope)

    # ------------------------------------------------------------------
    # 股票/批量分析单入口（W-11）
    # ------------------------------------------------------------------

    async def analyze_stock(
        self,
        request: StockAnalysisRequest,
        *,
        port: StockAnalysisPort | None = None,
    ) -> dict[str, Any] | None:
        """股票分析唯一公开入口（W-11）：一次受理、单次计费、身份可查回。

        ``request.agent_call`` 为必填研究请求身份（会话 + 轮次 + 批次 + 股票）；
        缺省即 ``INPUT_INVALID``，不以内部临时身份冒充幂等（R21）。真实执行委托
        ``port``（缺省懒加载共享 ``AIService`` 单例）；同一 ``request_id`` 的单飞/
        去重由下游 ``StockAnalysisService`` 请求门保证，本入口不重复计费。

        结果 dict 恒携带 ``stock_agent_call`` 身份投影（下游未写时在此补齐，失败/
        不支持路径同样保留，R21）；撤权/准入阻断由下游以 ``LegacyDispatchBlockedError``
        明确抛出，本入口不改换模型重试（NFR-R08）。
        """

        self._require_open("analyze_stock")
        agent_call = request.agent_call
        if agent_call is None:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                "agent_call is required for stock analysis single entry",
                "agent_service/stock_analysis",
            )
        executor = port if port is not None else _default_stock_analysis_port()
        result = await executor.analyze_stock(**request.as_call_kwargs(), agent_call=agent_call)
        if isinstance(result, dict) and "stock_agent_call" not in result:
            result["stock_agent_call"] = agent_call.as_metadata()
        return result

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def aclose(self) -> None:
        """关闭服务入口（幂等）：只停止本 facade，不释放共享 DAO/Engine。"""

        self._closed = True

    def _require_open(self, operation: str) -> None:
        if self._closed:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                f"agent service is closed ({operation})",
                "agent_service",
            )
