"""主回合生产实现（F01/F03/F16/F21；契约 §4/§4.1）。

职责边界：

- **原生 Agent 主回合**：:class:`MainTurnRunner` 直接构建并运行原生
  ``pydantic_ai.Agent``（不再有自研外层执行循环）：讨论模式挂已准入只读工具 +
  原生 ``AskUser(answerer=None)``；计划模式挂原生 ``Planning(PlanProposalStore,
  enable_subtasks=True)`` + ``AskUser(answerer=None)``。澄清由 ``AskUser`` 的
  ``DeferredToolRequests`` 投影为既有 ``SaveClarificationDecisionRequest``（无阻塞
  两回合澄清，兼容 ``consume_clarification``），讨论直答经
  :class:`DiscussionAnswerRecorder` 入会话历史。
- **讨论/计划零研究动作**：讨论只把获准资料以读工具交给 Agent 并直接作答；计划只
  交付可读计划（由原生 ``Planning`` 写入 ``PlanProposalStore``）并等待用户
  「开始这份计划」。两者研究取数/检索/MCP 研究调用/叶子派发均为 0。
- **执行**：才允许一层委派；已确认计划经受理回执投递到持久研究 workflow（派发
  准入在 ``dispatch``，本模块只提供计划来源与角色能力来源）。执行模式首问的
  自动规划由 ``MainTurnIntake`` 以 ``Mode.PLAN`` 走同一原生主回合后显式派发。
- **可读计划 → 可执行计划显式映射**：计划模式把原生 ``Planning`` 保存的步骤作为
  用户可读计划；「开始这份计划」再按该计划版经 :func:`plan_spec_from_proposal`
  生成 ``PlanSpecProposal``（可执行节点表）。两者共用同一份步骤内容。
- **角色能力来源**：只复用本次请求已冻结的 Skill/MCP 显式手选集
  （:func:`derive_frozen_selection_policy`），不新增角色能力配置表；角色已选定但
  未勾选 Skill/MCP 是**已核准的零能力集**（纯内部资料分析可执行），角色缺失/歧义
  才是未知并 fail-closed（``None``），均不得解释为「全部允许」。
- **如实拒绝**：计划来源/能力来源/受理事实任一不可得即零派发；``CancelledError``
  原样传播（R2），其余异常只记录脱敏原因，不伪造已派发（R21）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any, Final, Protocol, cast

from pydantic_ai import Conversation
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse
from pydantic_ai_harness.planning import PlanStore

from core.agent_types import (
    AcceptRequest,
    AgentErrorCode,
    AgentServiceError,
    AgentValidationError,
    CanonicalJson,
    ClarificationAnswerFact,
    ClarificationFact,
    CommandReceipt,
    CommandRef,
    ConversationBranchOrigin,
    EventFact,
    EventKind,
    EventPayloadKind,
    LeafQuestionSpec,
    MessageRole,
    Mode,
    PlanNodeSpec,
    PlanProposal,
    PlanSpecProposal,
    Purpose,
    RecordEventRequest,
    ResearchResult,
    ResearchResultDraft,
    SaveClarificationDecisionRequest,
    SessionAction,
    SessionChangeCommand,
    SourceVersionRef,
    MCPServiceIdentity,
    SubmissionReceipt,
    decode_json_doc,
    decode_source_version_ref,
    derive_accept_identity,
    derive_round_id,
    encode_mcp_service_identity,
    encode_source_version_ref,
    is_digest,
    json_doc,
    sha256_hex,
    stable_id,
)
from services.agent_service.builtin_read_tools import GENERAL_READ_TOOL_NAMES
from services.agent_service.dispatch import (
    PLAN_UNAVAILABLE,
    DispatchOutcome,
    PlanSpecProvider,
    ResearchDispatcher,
    RoleCapabilityProvider,
    zero_dispatch,
)
from services.agent_service.session_model import SessionModelStore
from utils.sanitizers import DataSanitizer

__all__ = [
    "ClarificationProposal",
    "DiscussionAnswerRecorder",
    "FrozenSelectionPolicy",
    "GovernedTurnResult",
    "LoopIdentity",
    "LoopRunOutcome",
    "LoopRunState",
    "MainTurnIntake",
    "MainTurnIntakeResult",
    "MainTurnOutcome",
    "MainTurnRequest",
    "MainTurnRunner",
    "PlanReference",
    "PublicMessageStore",
    "ResearchResultProducer",
    "ResearchResultStore",
    "build_comparison_plan_spec",
    "build_plan_spec_provider",
    "build_role_capability_provider",
    "decode_plan_reference",
    "derive_frozen_selection_policy",
    "plan_spec_from_proposal",
]

logger = logging.getLogger(__name__)

#: 路由级模型引用（真实模型名由执行器落账；回合身份只需稳定、可追溯的引用）。
MAIN_TURN_MODEL_REF: Final[str] = "agent_research:governed"

#: 澄清问题的可答窗口：超期即不再注入下一轮，不把过期问答冒充已澄清。
CLARIFICATION_VALIDITY: Final[timedelta] = timedelta(days=7)

#: 单回合加载的会话消息上限（与 ``AgentDaoHistorySource`` 的公开历史上限同量级）。
CONVERSATION_HISTORY_LIMIT: Final[int] = 2000

#: 计划引用在冻结 manifest 中的顶层键（「开始这份计划」新意图据此定位已审版本）。
PLAN_REFERENCE_KEY: Final[str] = "plan_ref"
#: 计划来源在冻结 manifest 中的顶层键：``auto`` 表示执行模式首问由主回合自动规划。
PLAN_SOURCE_KEY: Final[str] = "plan_source"
#: 自动规划来源取值（仅执行模式首问冻结；其余入口仍只认显式 ``plan_ref``）。
PLAN_SOURCE_AUTO: Final[str] = "auto"
#: 深度复核开关在冻结 manifest 中的共享段键（仅显式开启时写入；缺省表示未开启）。
DEEP_REVIEW_KEY: Final[str] = "deep_review"

_PLAN_REFERENCE_KEYS: Final[frozenset[str]] = frozenset({"execution_id", "plan_revision"})


def _clarification_expiry() -> str:
    """澄清问题的有界人答窗口（UTC 微秒 Z 文本，与 DAO wire 时点一致）。"""

    return (datetime.now(UTC) + CLARIFICATION_VALIDITY).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _fail(code: str, path: str) -> AgentValidationError:
    return AgentValidationError(code, path)


# ---------------------------------------------------------------------------
# 回合身份与成果契约（原 loop.py 保留部分；自研执行循环已删除）
# ---------------------------------------------------------------------------

#: 讨论直答的成果类别（不作为研究结果冒充股票 final）。
ANSWER_RESULT_KIND: Final[str] = "explanation"
#: 计划工具默认白名单（原生 Planning 注册自己的读写工具，此常量保留以兼容输入契约）。
DEFAULT_PLAN_TOOLS: Final[frozenset[str]] = frozenset({"write_plan", "read_plan"})


class LoopRunState(Enum):
    """回合成功终态（失败/取消/限额不返回成功状态）。"""

    ANSWERED = "answered"
    PLANNED = "planned"
    RESEARCHED = "researched"
    CLARIFIED = "clarified"


@dataclass(frozen=True, slots=True)
class LoopIdentity:
    """一次回合的冻结身份与溯源引用（成果归属，调用方提供）。"""

    user_scope: str
    session_id: str
    execution_id: str
    round_id: str
    node_id: str
    input_revision: int
    actual_input_digest: str
    actual_model_ref: str
    plan_version: int | None = None
    parent_artifact_refs: tuple[str, ...] = ()
    source_refs: tuple[SourceVersionRef, ...] = ()
    ledger_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("user_scope", "session_id", "execution_id", "round_id", "node_id", "actual_model_ref"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"identity {name} must be non-empty text")
        if isinstance(self.input_revision, bool) or not isinstance(self.input_revision, int) or self.input_revision < 1:
            raise ValueError("identity input_revision must be a positive int")
        if not is_digest(self.actual_input_digest):
            raise ValueError("identity actual_input_digest must be a lowercase sha256 digest")
        if self.plan_version is not None and (
            isinstance(self.plan_version, bool) or not isinstance(self.plan_version, int) or self.plan_version < 1
        ):
            raise ValueError("identity plan_version must be a positive int or None")
        for name in ("parent_artifact_refs", "ledger_refs"):
            values = getattr(self, name)
            if not isinstance(values, tuple) or any(not isinstance(item, str) or not item for item in values):
                raise ValueError(f"identity {name} must be a tuple of non-empty text")
        if not isinstance(self.source_refs, tuple) or any(
            not isinstance(ref, SourceVersionRef) for ref in self.source_refs
        ):
            raise ValueError("identity source_refs must be a tuple of SourceVersionRef")


@dataclass(frozen=True, slots=True)
class ClarificationProposal:
    """澄清提案：可读问题 + 候选选项 + 影响说明 + 原生逐题结构（均可为空）。

    ``questions`` 保留每个问题的 ``header`` / 正文 / 候选 / 是否多选；多问题场景
    不再把候选压平成空集，UI 可逐题渲染可点选控件。
    """

    text: str
    options: tuple[str, ...] = ()
    impact: str = ""
    questions: tuple[LeafQuestionSpec, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("clarification text must be non-empty")
        if not isinstance(self.options, tuple) or any(not isinstance(item, str) or not item for item in self.options):
            raise ValueError("clarification options must be a tuple of non-empty text")
        if not isinstance(self.impact, str):
            raise ValueError("clarification impact must be text")
        if not isinstance(self.questions, tuple) or any(
            not isinstance(item, LeafQuestionSpec) for item in self.questions
        ):
            raise ValueError("clarification questions must be a tuple of LeafQuestionSpec")


@dataclass(frozen=True, slots=True)
class LoopRunOutcome:
    """回合成功终态（保存失败会抛错，不构造本对象）。

    讨论 ``ANSWERED`` 不产出轮绑定成果（答复已作为公开消息入会话历史，由
    ``discussion_answer_text`` 携带）；计划 ``PLANNED`` 不产出轮绑定成果（计划步骤
    由原生 ``Planning`` 写入计划存储，引用由 :class:`MainTurnOutcome` 携带）；
    ``CLARIFIED`` 只携带澄清提案。
    """

    state: LoopRunState
    result: ResearchResult | None
    turns: int
    tool_calls: int
    delegations: int
    observations: tuple[Any, ...] = ()
    clarification: ClarificationProposal | None = None
    discussion_answer_text: str | None = None


@dataclass(frozen=True, slots=True)
class GovernedTurnResult:
    """原生 Agent 一次主回合的结果（由 ``main_turn_model`` 产出）。

    ``state`` 为 ``ANSWERED`` / ``PLANNED`` / ``CLARIFIED``；``clarification`` 非空
    表示 ``AskUser`` 以 ``DeferredToolRequests`` 结束（无阻塞两回合澄清）。计划
    步骤已由原生 ``Planning`` 写入 ``PlanStore``，本结果不复制步骤内容。
    """

    state: LoopRunState
    text: str | None = None
    clarification: ClarificationProposal | None = None
    #: 本回合运行产生的原生会话（含用量/修订/暂停态）；未接线或替身运行时为 None。
    conversation: Conversation | None = None


class ResearchResultStore(Protocol):
    """成果可靠保存端口（生产为 :class:`~data.persistence.daos.agent_dao.AgentDao`）。"""

    async def save_research_result(self, draft: ResearchResultDraft) -> ResearchResult: ...


class ResearchResultProducer:
    """把回合终态产出为已可靠保存的 :class:`ResearchResult`。

    保存失败或保存端口未确认（``final_output_saved=False``）一律抛
    ``PERSISTENCE_UNAVAILABLE``：执行结束与成果保存必须同时成立，不以内存文本冒充
    已保存成果（R21）。
    """

    def __init__(self, store: ResearchResultStore) -> None:
        self._store = store

    async def produce(
        self,
        *,
        identity: LoopIdentity,
        text: str,
        result_kind: str,
        execution_state: str,
    ) -> ResearchResult:
        draft = ResearchResultDraft(
            user_scope=identity.user_scope,
            session_id=identity.session_id,
            execution_id=identity.execution_id,
            round_id=identity.round_id,
            node_id=identity.node_id,
            input_revision=identity.input_revision,
            actual_input_digest=identity.actual_input_digest,
            actual_model_ref=identity.actual_model_ref,
            result_kind=result_kind,
            summary=None,
            key_points=(),
            body_text=text,
            structured_fields=None,
            object_rows=(),
            evidence_links=(),
            # 来源是否仍可得不由回合猜测：未核定写 unknown，读取时按原事实呈现。
            source_available_state="unknown",
            coverage=None,
            missing_fields=(),
            failed_signal_dates=(),
            data_warnings=(),
            limitations=(),
            verification_state="unverified",
            execution_state=execution_state,
            goal_coverage="unknown",
            convergence_confirmed=False,
            unknown_operation_refs=(),
            ledger_refs=identity.ledger_refs,
            plan_version=identity.plan_version,
            parent_artifact_refs=identity.parent_artifact_refs,
            source_refs=identity.source_refs,
            # 主回合产出的成果是本轮主结果：只有它能置 ``agent_round.final_saved``。
            round_final=True,
        )
        saved = await self._store.save_research_result(draft)
        if not isinstance(saved, ResearchResult) or saved.final_output_saved is not True:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "research result save was not confirmed",
                f"{identity.user_scope}/{identity.execution_id}",
            )
        return saved


class PublicMessageStore(Protocol):
    """会话公开消息可靠写入端口（生产为 :meth:`AgentDao.record_event`）。"""

    async def record_event(self, request: RecordEventRequest) -> EventFact: ...

    async def record_event_with_conversation(
        self,
        request: RecordEventRequest,
        *,
        conversation: Conversation,
        scope: str,
        prompt_message_id: str | None = None,
    ) -> EventFact:
        """同一事务写公开消息事件与原生会话（生产为 ``AgentDao.record_event_with_conversation``）。"""
        ...


class DiscussionAnswerRecorder:
    """把讨论直答作为 ``assistant`` 公开消息写入会话历史。

    讨论模式零研究派发、不建轮（``ResearchDispatcher`` 对非执行模式
    ``zero_dispatch``），因此直答不是研究轮成果：不得以轮绑定成果保存
    （§9.7 轮归属不放宽，也不伪造轮/工作流）。消息为纯 session 事件
    （execution/round 均为 NULL，§9.6 CHECK），与受理消息 M1 同一形态；
    写入失败原样抛出，不以内存文本冒充已保存答复。
    """

    def __init__(self, store: PublicMessageStore) -> None:
        self._store = store

    async def record(
        self,
        *,
        identity: LoopIdentity,
        text: str,
        conversation: Conversation | None = None,
        prompt_message_id: str | None = None,
    ) -> None:
        if not isinstance(text, str) or not text.strip():
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                "discussion answer text is empty",
                f"{identity.user_scope}/{identity.execution_id}",
            )
        # 稳定身份：同一轮同一节点重复执行重放同一消息，不重复落行（§9.6 去重）。
        message_id = stable_id(
            "message",
            [
                identity.user_scope,
                identity.session_id,
                identity.execution_id,
                identity.node_id,
                str(identity.input_revision),
                ANSWER_RESULT_KIND,
            ],
        )
        occurred_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        request = RecordEventRequest(
            user_scope=identity.user_scope,
            session_id=identity.session_id,
            message_id=message_id,
            native_event_id=message_id,
            event_kind=EventKind.PUBLIC_MESSAGE_SAVED,
            subject_id=message_id,
            subject_revision=1,
            payload_kind=EventPayloadKind.PUBLIC_MESSAGE.value,
            payload_canonical_json=json_doc(
                {"schema_version": 1, "message_id": message_id, "role": MessageRole.ASSISTANT.value}
            ),
            occurred_at=occurred_at,
            role=MessageRole.ASSISTANT,
            body_text=text,
            # 模型答复可能承载外部资料内容：按不可信文本中和后再投影
            # （原值仍落 body_text，公开导出/搜索投影经 R9 脱敏）。
            body_untrusted=True,
            search_text=text,
        )
        if conversation is None:
            await self._store.record_event(request)
        else:
            # ADR-0020 S2：答复事件与原生会话同一事务提交或回滚；S3 同事务登记
            # 用户提示消息 → 会话条目映射（供后续分支 fork 定位）。
            await self._store.record_event_with_conversation(
                request,
                conversation=conversation,
                scope=identity.user_scope,
                prompt_message_id=prompt_message_id,
            )


# ---------------------------------------------------------------------------
# 冻结手选集合 → 角色能力（唯一来源）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FrozenSelectionPolicy:
    """本次请求冻结的角色与能力（来自显式手选 Skill/MCP 集合）。"""

    role_key: str
    capabilities: frozenset[str]
    source_refs: tuple[SourceVersionRef, ...] = ()


def _manifest_object(manifest_payload: str) -> dict[str, Any]:
    """规范 manifest → 对象（非规范/非对象一律拒绝，不做宽容解析）。"""

    if not isinstance(manifest_payload, str) or not manifest_payload:
        raise _fail("invalid_type", "$.manifest_payload")
    decoded = decode_json_doc(manifest_payload)
    if not isinstance(decoded, dict):
        raise _fail("invalid_type", "$.manifest_payload")
    return decoded


def _frozen_section(manifest: Mapping[str, Any]) -> Mapping[str, Any]:
    """冻结输入段：比较组 manifest 取 ``shared``，普通 manifest 取顶层。"""

    shared = manifest.get("shared")
    if isinstance(shared, Mapping):
        return shared
    return manifest


def _ref_pairs(value: object, path: str) -> tuple[tuple[str, str], ...]:
    """``[[id, version], ...]`` → 去空值对；形状非法即拒绝（不猜语义）。"""

    if value in (None, []):
        return ()
    if not isinstance(value, list):
        raise _fail("invalid_type", path)
    pairs: list[tuple[str, str]] = []
    for index, item in enumerate(value):
        if not isinstance(item, Sequence) or isinstance(item, (str, bytes)) or len(item) != 2:
            raise _fail("invalid_type", f"{path}[{index}]")
        first, second = item[0], item[1]
        if not isinstance(first, str) or not first or not isinstance(second, str) or not second:
            raise _fail("invalid_value", f"{path}[{index}]")
        pairs.append((first, second))
    return tuple(pairs)


def _source_refs(section: Mapping[str, Any]) -> tuple[SourceVersionRef, ...]:
    """冻结资料引用（可为空；非法引用即拒绝，不静默丢弃）。"""

    raw = section.get("source_refs")
    if raw in (None, []):
        return ()
    if not isinstance(raw, list):
        raise _fail("invalid_type", "$.manifest_payload.source_refs")
    return tuple(
        decode_source_version_ref(item, f"$.manifest_payload.source_refs[{index}]") for index, item in enumerate(raw)
    )


def _capture_frozen_role_prompt_snapshots(
    role_prompt_refs: Sequence[tuple[str, str]], *, user_scope: str
) -> tuple[dict[str, str], ...]:
    """受理时冻结内置研究角色的正文快照（默认正文 + 已保存追加）。

    仅内置角色（``main`` / ``sub``）可在此读取同源正文；自定义角色正文由角色目录
    冻结定义承载（不经设置页）。若本次读取的正文版本与调用方手选版本不一致，
    说明受理前设置已被改过，显式失败而不冻结「名不副实」的快照（R21）。
    """

    from utils.config.llm import RESEARCH_ROLE_KEYS, read_research_role_prompt

    snapshots: list[dict[str, str]] = []
    for role_id, version in role_prompt_refs:
        if role_id not in RESEARCH_ROLE_KEYS:
            continue
        text, current_version = read_research_role_prompt(role_id)
        if current_version != version:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE,
                f"role prompt version changed before acceptance: {current_version} != {version}",
                user_scope,
            )
        snapshots.append({"role_id": role_id, "version": version, "text": text})
    return tuple(snapshots)


def derive_frozen_selection_policy(manifest_payload: str) -> FrozenSelectionPolicy | None:
    """冻结 manifest → 角色能力策略；不可判定返回 ``None``（fail-closed）。

    - 角色：``role_prompt_refs`` 必须恰好一项（读计划步骤不含角色字段，多个角色
      无法无歧义映射，按不可判定处理）；
    - 能力：``skill_refs`` 每项生成 ``skill:<id>@<version>``，``mcp_scope_digest``
      非空时生成 ``mcp_scope:<digest>``；
    - **显式零能力**：角色已选定且冻结段携带 ``skill_refs`` 键、其值为空（且无 MCP
      摘要），是用户明确核准的「零外部能力集」（``frozenset()``），返回空能力策略
      而非 ``None``——纯内部资料分析节点（``capabilities=()``）可执行，不得因未
      勾选 Skill/MCP 阻断；
    - **策略缺失未知**：缺少角色、角色歧义，或冻结段缺少 ``skill_refs`` 键（无法
      区分「显式零选择」与「未填写」）时返回 ``None``，由调用方零派发；不得把未知
      或空能力解释为全部允许（契约 §6 默认拒绝，R21）。
    """

    section = _frozen_section(_manifest_object(manifest_payload))
    roles = _ref_pairs(section.get("role_prompt_refs"), "$.manifest_payload.role_prompt_refs")
    if len(roles) != 1:
        return None
    if "skill_refs" not in section:
        # 无法区分「用户显式未选择」与「该字段缺失」：按未知处理，不猜零能力。
        return None
    capabilities = {
        f"skill:{skill_id}@{version}"
        for skill_id, version in _ref_pairs(section.get("skill_refs"), "$.manifest_payload.skill_refs")
    }
    digest = section.get("mcp_scope_digest")
    if isinstance(digest, str) and digest:
        capabilities.add(f"mcp_scope:{digest}")
    return FrozenSelectionPolicy(
        role_key=roles[0][0],
        capabilities=frozenset(capabilities),
        source_refs=_source_refs(section),
    )


# ---------------------------------------------------------------------------
# 已确认计划版本 → 可执行节点表
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlanReference:
    """「开始这份计划」引用的已确认计划版本（源执行 + 计划版）。"""

    execution_id: str
    plan_revision: int


def decode_plan_reference(manifest_payload: str) -> PlanReference | None:
    """冻结 manifest → 计划引用；未携带返回 ``None``，形状非法即拒绝。"""

    section = _frozen_section(_manifest_object(manifest_payload))
    raw = section.get(PLAN_REFERENCE_KEY)
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _fail("invalid_type", f"$.manifest_payload.{PLAN_REFERENCE_KEY}")
    if set(raw) != _PLAN_REFERENCE_KEYS:
        raise _fail("invalid_keys_unknown", f"$.manifest_payload.{PLAN_REFERENCE_KEY}")
    execution_id = raw["execution_id"]
    revision = raw["plan_revision"]
    if not isinstance(execution_id, str) or not execution_id:
        raise _fail("invalid_value", f"$.manifest_payload.{PLAN_REFERENCE_KEY}.execution_id")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise _fail("invalid_revision", f"$.manifest_payload.{PLAN_REFERENCE_KEY}.plan_revision")
    return PlanReference(execution_id=execution_id, plan_revision=revision)


def plan_spec_from_proposal(proposal: PlanProposal, policy: FrozenSelectionPolicy) -> PlanSpecProposal:
    """已确认计划版 → ``PlanSpecProposal``（角色/能力/来源均由冻结手选集派生）。

    节点身份取计划步骤 ``id``，目标取用户可见正文 ``content``，依赖取步骤
    ``depends_on``；能力集为本次手选全集（节点不得超出），来源引用取冻结请求的
    资料引用。图合法性（空计划/环/缺引用/角色/能力）仍由派发前
    ``admit_research_plan`` 判定：非法图零执行。
    """

    if not isinstance(proposal, PlanProposal):
        raise _fail("invalid_type", "$.plan_proposal")
    if not isinstance(policy, FrozenSelectionPolicy):
        raise _fail("invalid_type", "$.role_policy")
    capabilities = tuple(sorted(policy.capabilities))
    nodes: list[PlanNodeSpec] = []
    for index, item in enumerate(proposal.items):
        target = item.content
        if not isinstance(target, str) or not target.strip():
            # 可执行节点必须有可读目标；空步骤不伪造为非空目标（R21）。
            raise _fail("invalid_value", f"$.plan_proposal.items[{index}].content")
        nodes.append(
            PlanNodeSpec(
                node_id=item.id,
                target=target,
                role_key=policy.role_key,
                depends_on=item.depends_on,
                capabilities=capabilities,
                source_refs=policy.source_refs,
            )
        )
    return PlanSpecProposal(nodes=tuple(nodes))


# ---------------------------------------------------------------------------
# 计划来源 / 角色能力来源（生产端口）
# ---------------------------------------------------------------------------


class _ManifestReader(Protocol):
    async def read_authoritative_manifest(self, *, user_scope: str, execution_id: str) -> str | None: ...


class _PlanProposalReader(Protocol):
    async def read_plan_proposal(
        self, *, user_scope: str, execution_id: str, plan_revision: int
    ) -> PlanProposal | None: ...


def _auto_plan_requested(manifest: Mapping[str, Any]) -> bool:
    """冻结 manifest 是否声明「执行模式首问自动规划」（只认显式值，不猜）。"""

    return _frozen_section(manifest).get(PLAN_SOURCE_KEY) == PLAN_SOURCE_AUTO


def _is_comparison_manifest(manifest: Mapping[str, Any]) -> bool:
    """比较组 manifest 以 ``shared`` 共同输入 + ``lanes`` 逐路冻结为标志。"""

    return isinstance(manifest.get("shared"), Mapping) and isinstance(manifest.get("lanes"), list)


#: 比较路确定性计划节点身份（与执行根 ``root`` 区分，避免叶身份歧义）。
COMPARISON_PLAN_NODE_ID: Final[str] = "comparison_analysis"


def build_comparison_plan_spec(manifest_payload: str, policy: FrozenSelectionPolicy) -> PlanSpecProposal | None:
    """比较组冻结输入 → 单节点确定性计划（不读模型提案、不另选连接）。

    目标取共同输入正文，角色/能力/来源全部取冻结手选集（角色、资料范围、Skill/MCP
    能力），因此同一 manifest 每次派发得到同一计划；比较路各自的模型连接由
    ``require_lane_parameters`` 在运行期锁定，不在计划节点里承载或覆盖。
    """

    section = _frozen_section(_manifest_object(manifest_payload))
    target = section.get("text")
    if not isinstance(target, str) or not target.strip():
        return None
    return PlanSpecProposal(
        nodes=(
            PlanNodeSpec(
                node_id=COMPARISON_PLAN_NODE_ID,
                target=target,
                role_key=policy.role_key,
                capabilities=tuple(sorted(policy.capabilities)),
                source_refs=policy.source_refs,
            ),
        )
    )


def build_plan_spec_provider(dao: _ManifestReader, proposals: _PlanProposalReader | None = None) -> PlanSpecProvider:
    """生产计划来源：显式计划引用优先，其次执行模式首问的自动规划版本。

    - 显式 ``plan_ref``（「开始这份计划」）→ 已确认计划版 → 可执行节点表；
    - ``plan_source=auto``（执行模式首问）→ 本执行当前计划版（主回合已保存且经
      ``decode_plan_proposal`` 严格校验）→ 可执行节点表；无保存版即不可得；
    - 角色/能力仍只取冻结手选集（``derive_frozen_selection_policy``）：角色缺失/
      歧义即不可得（``None``）；已选定角色的零能力是已核准空集，可映射纯分析节点；
      其余形状一律返回 ``None``（派发侧据此 ``PLAN_UNAVAILABLE`` 零派发）。
    """

    reader: _PlanProposalReader = proposals if proposals is not None else cast(_PlanProposalReader, dao)

    async def _provide(user_scope: str, execution_id: str) -> PlanSpecProposal | None:
        manifest = await dao.read_authoritative_manifest(user_scope=user_scope, execution_id=execution_id)
        if manifest is None:
            return None
        decoded = _manifest_object(manifest)
        reference = decode_plan_reference(manifest)
        if reference is not None:
            proposal = await reader.read_plan_proposal(
                user_scope=user_scope,
                execution_id=reference.execution_id,
                plan_revision=reference.plan_revision,
            )
        elif _auto_plan_requested(decoded):
            current = getattr(dao, "read_current_plan_proposal", None)
            if not callable(current):
                return None
            read_current = cast(Any, current)
            proposal = await read_current(user_scope=user_scope, execution_id=execution_id)
        elif _is_comparison_manifest(decoded):
            # 比较组共同输入没有模型计划提案：按冻结手选集构造确定性单节点计划；
            # 角色/能力不可判定时仍 fail-closed（派发侧 PLAN_UNAVAILABLE）。
            policy = derive_frozen_selection_policy(manifest)
            if policy is None:
                return None
            return build_comparison_plan_spec(manifest, policy)
        else:
            return None
        if proposal is None:
            return None
        policy = derive_frozen_selection_policy(manifest)
        if policy is None:
            return None
        return plan_spec_from_proposal(proposal, policy)

    return _provide


def build_role_capability_provider(dao: _ManifestReader) -> RoleCapabilityProvider:
    """生产角色能力来源：只取本次请求冻结的 Skill/MCP 手选集合（零能力即空集）。"""

    async def _provide(user_scope: str, execution_id: str) -> Mapping[str, frozenset[str]] | None:
        manifest = await dao.read_authoritative_manifest(user_scope=user_scope, execution_id=execution_id)
        if manifest is None:
            return None
        policy = derive_frozen_selection_policy(manifest)
        if policy is None:
            return None
        return {policy.role_key: policy.capabilities}

    return _provide


# ---------------------------------------------------------------------------
# 唯一循环的生产构造
# ---------------------------------------------------------------------------


class SessionHistoryReader(Protocol):
    """本会话有序公开历史的读取端口（生产为 ``AgentDaoHistorySource``）。

    ``cutoff_message_id`` 为修订保留的最后一条消息（含该条）；``source_message_id``
    为被编辑的源消息，仅在未显式给截点时用于取「严格早于源消息」的前缀。二者只由
    同会话修订使用（ADR-0020 S4：分支由会话存储 ``fork`` 承接，种子读取不带标记）。
    端口负责按用户域只读公开投影（R9 脱敏）。
    """

    async def run_history(
        self,
        *,
        run_id: str,
        cutoff_message_id: str | None = None,
        source_message_id: str | None = None,
    ) -> Sequence[ModelMessage]: ...


class ConversationHistoryStore(Protocol):
    """原生会话读取端口（生产为 ``AgentDao``，ADR-0020 S2/S3）。"""

    async def load_conversation(
        self,
        conversation_id: str,
        *,
        scope: str,
        limit: int | None = None,
    ) -> Conversation | None: ...

    async def read_branch_origin(
        self,
        *,
        user_scope: str,
        session_id: str,
    ) -> ConversationBranchOrigin | None:
        """分支会话的冻结来源；非分支返回 ``None``（S3）。"""
        ...

    async def fork_conversation(
        self,
        source_conversation_id: str,
        *,
        scope: str,
        new_conversation_id: str,
        cutoff_message_id: str | None = None,
        source_message_id: str | None = None,
    ) -> Conversation | None:
        """从源会话共享条目派生新会话；源无 store 记录或无映射返回 ``None``（S3）。"""
        ...


class ConversationSaver(Protocol):
    """原生会话保存端口（生产为 ``AgentDao.save_conversation``，ADR-0020 S2）。"""

    async def save_conversation(
        self,
        conversation: Conversation,
        *,
        scope: str,
        prompt_message_id: str | None = None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class MainTurnRequest:
    """一次主回合的冻结身份、模式与提示（模式只由用户选择，模型不得切换）。"""

    identity: LoopIdentity
    mode: Mode
    prompt_text: str
    source_refs: tuple[SourceVersionRef, ...] = ()
    read_tool_names: frozenset[str] = frozenset()
    plan_tool_names: frozenset[str] = DEFAULT_PLAN_TOOLS
    #: 本轮之前已答复且尚未消费的澄清问答（由受理入口取一次，只注入不重取）。
    clarification_answers: tuple[ClarificationAnswerFact, ...] = ()
    #: 会话/角色层解析出的首选模型连接；``None`` 表示继承场景路由默认顺序。
    preferred_connection_id: str | None = None
    #: 受理时冻结的前序公开消息（同会话追问 / 修订 / 分支前缀的因果截断结果）。
    history_messages: tuple[ModelMessage, ...] = ()
    #: 本回合的原生会话上下文（store 为正本时非空；与 ``history_messages`` 二选一）。
    conversation: Conversation | None = None
    #: 本回合受理的用户消息 ID（用于把用户提示条目登记进会话映射，ADR-0020 S3）。
    prompt_message_id: str | None = None
    #: 本轮前主动整理上下文（历史压缩）；``compact_focus`` 为可选保留重点。
    compact: bool = False
    compact_focus: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.identity, LoopIdentity):
            raise ValueError("main turn identity must be a LoopIdentity")
        if not isinstance(self.mode, Mode):
            raise ValueError("main turn mode must be a Mode")
        if not isinstance(self.prompt_text, str) or not self.prompt_text.strip():
            raise ValueError("main turn prompt_text must be non-empty text")
        if self.preferred_connection_id is not None and (
            not isinstance(self.preferred_connection_id, str) or not self.preferred_connection_id.strip()
        ):
            raise ValueError("main turn preferred_connection_id must be non-empty text")
        for name in ("read_tool_names", "plan_tool_names"):
            value = getattr(self, name)
            if not isinstance(value, frozenset) or any(not isinstance(item, str) or not item for item in value):
                raise ValueError(f"main turn {name} must be a frozenset of non-empty text")
        if not isinstance(self.clarification_answers, tuple) or any(
            not isinstance(item, ClarificationAnswerFact) for item in self.clarification_answers
        ):
            raise ValueError("main turn clarification_answers must be a tuple of ClarificationAnswerFact")
        if not isinstance(self.history_messages, tuple) or any(
            not isinstance(item, (ModelRequest, ModelResponse)) for item in self.history_messages
        ):
            raise ValueError("main turn history_messages must be a tuple of ModelMessage")
        if self.conversation is not None and not isinstance(self.conversation, Conversation):
            raise ValueError("main turn conversation must be a Conversation")
        if self.prompt_message_id is not None and (
            not isinstance(self.prompt_message_id, str) or not self.prompt_message_id
        ):
            raise ValueError("main turn prompt_message_id must be non-empty text or None")
        if not isinstance(self.compact, bool):
            raise ValueError("main turn compact must be a bool")
        if self.compact_focus is not None and (
            not isinstance(self.compact_focus, str) or not self.compact_focus.strip()
        ):
            raise ValueError("main turn compact_focus must be non-empty text or None")
        if self.compact_focus is not None and not self.compact:
            raise ValueError("main turn compact_focus requires compact=True")


@dataclass(frozen=True, slots=True)
class MainTurnOutcome:
    """主回合结果：回合终态 + 计划模式保存的计划引用（未保存为 ``None``）。

    ``clarification`` 为澄清终态携带的提案（``CLARIFIED`` 时非空且无成果）。
    """

    outcome: LoopRunOutcome
    plan_reference: PlanReference | None = None
    clarification: ClarificationProposal | None = None


#: 一次原生 Agent 运行（无参协程；请求/计划存储/工具已在工厂期注入）。
GovernedTurnRunner = Callable[[], Awaitable[GovernedTurnResult]]
#: 主回合原生 Agent 端口工厂：按请求、计划存储与读工具产出该次运行。
TurnFactory = Callable[[MainTurnRequest, PlanStore | None, Sequence[Any] | None], GovernedTurnRunner]


class MainTurnRunner:
    """生产主回合：直接运行原生 ``pydantic_ai.Agent``，讨论/计划零研究动作。

    ``tools`` 在讨论模式只应包含调用方登记的「已准备资料」读工具（原生
    ``pydantic_ai`` 工具）；计划模式的读写步骤由原生 ``Planning`` 注册。两种模式
    都不注入研究工具或委派端口，因此构造上不可能产生取数、检索、MCP 研究调用或
    叶派发（零叶子派发，契约 §4.1）。
    """

    def __init__(
        self,
        *,
        producer: ResearchResultProducer,
        tools: Sequence[Any] | None = None,
        plan_store_factory: Any | None = None,
        turn_factory: TurnFactory | None = None,
        answer_messages: DiscussionAnswerRecorder | None = None,
        conversation_saver: ConversationSaver | None = None,
    ) -> None:
        self._producer = producer
        self._tools = tools
        self._plan_store_factory = plan_store_factory
        self._turn_factory = turn_factory
        self._answer_messages = answer_messages
        self._conversation_saver = conversation_saver

    async def _persist_conversation(
        self,
        request: MainTurnRequest,
        conversation: Conversation | None,
    ) -> None:
        """按本回合是否以 store 为正本保存原生会话（ADR-0020 S2）。

        未参与 store（``request.conversation is None``）时不保存；参与但保存端口
        未接线或会话不可得即显式失败，不以「已答复」冒充「已持久化」（R21）。
        """

        if request.conversation is None:
            return
        if conversation is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "main turn conversation unavailable",
                f"{request.identity.user_scope}/{request.identity.execution_id}",
            )
        saver = self._conversation_saver
        if saver is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "conversation store not wired",
                f"{request.identity.user_scope}/{request.identity.execution_id}",
            )
        await saver.save_conversation(
            conversation,
            scope=request.identity.user_scope,
            prompt_message_id=request.prompt_message_id,
        )

    async def run(self, request: MainTurnRequest, *, turn: GovernedTurnRunner | None = None) -> MainTurnOutcome:
        """推进一次主回合；计划成功交付时返回原生 ``Planning`` 保存的计划引用。"""

        mode = request.mode
        plan_store: PlanStore | None = None
        if mode is Mode.PLAN and self._plan_store_factory is not None:
            plan_store = self._plan_store_factory(request.identity)
        runner = turn
        if runner is None and self._turn_factory is not None:
            runner = self._turn_factory(request, plan_store, self._tools)
        if runner is None:
            # 未注入模型端口：零模型调用、零成果（不伪造回合）。
            raise AgentServiceError(
                AgentErrorCode.POLICY_DENIED,
                "main turn model port not wired",
                request.identity.execution_id,
            )
        result = await runner()
        conversation = result.conversation
        if result.clarification is not None:
            # 澄清终态无成果，也不存在可保存的计划版（不伪造计划/直答）；
            # 暂停态随会话保存，下一回合可继续（ADR-0020）。
            await self._persist_conversation(request, conversation)
            outcome = LoopRunOutcome(
                state=LoopRunState.CLARIFIED,
                result=None,
                turns=1,
                tool_calls=0,
                delegations=0,
                clarification=result.clarification,
            )
            return MainTurnOutcome(outcome=outcome, clarification=result.clarification)
        if mode is Mode.PLAN:
            # 计划步骤已由原生 ``Planning`` 写入计划存储：非空计划项 + 递增 revision 才算确认。
            plan_items = await plan_store.get_items() if plan_store is not None else []
            revision = getattr(plan_store, "revision", 0)
            if not plan_items or not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
                raise AgentServiceError(
                    AgentErrorCode.OPERATION_UNKNOWN,
                    "empty plan steps",
                    request.identity.execution_id,
                )
            await self._persist_conversation(request, conversation)
            plan_reference = PlanReference(execution_id=request.identity.execution_id, plan_revision=revision)
            outcome = LoopRunOutcome(state=LoopRunState.PLANNED, result=None, turns=1, tool_calls=0, delegations=0)
            return MainTurnOutcome(outcome=outcome, plan_reference=plan_reference)
        # 讨论直答：作为 assistant 公开消息入会话历史（非轮绑定成果）。
        text = result.text if isinstance(result.text, str) else ""
        if not text.strip():
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN,
                "empty main turn answer",
                request.identity.execution_id,
            )
        if self._answer_messages is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "discussion answer message store not wired",
                f"{request.identity.user_scope}/{request.identity.execution_id}",
            )
        if request.conversation is not None and conversation is None:
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "main turn conversation unavailable",
                f"{request.identity.user_scope}/{request.identity.execution_id}",
            )
        # 以 store 为正本时答复事件与会话同事务提交；否则保持旧 record_event 行为。
        await self._answer_messages.record(
            identity=request.identity,
            text=text,
            conversation=conversation if request.conversation is not None else None,
            prompt_message_id=request.prompt_message_id,
        )
        outcome = LoopRunOutcome(
            state=LoopRunState.ANSWERED,
            result=None,
            turns=1,
            tool_calls=0,
            delegations=0,
            # 记录成功即答复已确认落库；结论区据此展示，不从内存另造文本。
            discussion_answer_text=text,
        )
        return MainTurnOutcome(outcome=outcome)


def _plan_failure_cause(exc: Exception) -> str:
    """把计划生成失败转成稳定原因码（供 UI i18n；不拼接自由文本）。"""

    if isinstance(exc, AgentServiceError):
        return exc.code.value
    return type(exc).__name__


# ---------------------------------------------------------------------------
# 首问 / 开始计划 受理入口（组合根注入 facade）
# ---------------------------------------------------------------------------


class AgentIntakeFacade(Protocol):
    """本入口需要的 facade 子集（P01 ``AgentService`` 结构性满足）。"""

    async def change_session(self, command: SessionChangeCommand) -> CommandReceipt: ...

    async def accept(self, request: AcceptRequest, *, command: CommandRef) -> SubmissionReceipt: ...

    async def submit_and_dispatch(self, request: AcceptRequest, *, command: CommandRef) -> Any: ...

    async def save_clarification_decision(self, request: SaveClarificationDecisionRequest) -> ClarificationFact: ...

    async def consume_clarification(
        self, *, user_scope: str, session_id: str
    ) -> tuple[ClarificationAnswerFact, ...]: ...

    async def restore_clarification_consumption(
        self, *, user_scope: str, session_id: str, decision_ids: tuple[str, ...]
    ) -> int: ...


@dataclass(frozen=True, slots=True)
class MainTurnIntakeResult:
    """一次受理结果：会话 + 受理回执 + 派发事实（``None`` = 未接线派发器）。"""

    session_id: str
    receipt: SubmissionReceipt
    dispatch: DispatchOutcome | None
    plan_reference: PlanReference | None = None
    #: 讨论/计划模式的主回合终态（执行模式由持久 workflow 承接，此处为 None）。
    main_turn: MainTurnOutcome | None = None
    #: 本次主回合产出的澄清决定身份（未澄清为 ``None``）。
    clarification_decision_id: str | None = None
    #: 受理落库的用户消息 ID（主回合保存会话时登记映射，ADR-0020 S3）。
    prompt_message_id: str | None = None


class MainTurnIntake:
    """首问与「开始这份计划」的受理入口（创建会话 → 受理 → 派发）。

    讨论/计划请求同样经受理落库；真实派发仍由 ``ResearchDispatcher`` 按冻结模式
    判定（讨论/计划零派发）。「开始这份计划」把源计划执行冻结的输入完整带入新
    意图，只改 ``mode=execute`` 并追加计划引用，不扩大资料/权限/截止范围。

    **执行模式首问**：受理后先由主回合产出计划（同一 ``decode_plan_proposal``
    严格校验并保存计划版），再显式派发；模型不可用/提案非法/无角色策略时返回
    ``PLAN_UNAVAILABLE`` 结构化原因，零派发且不伪造已启动（R21）。
    """

    def __init__(
        self,
        facade: AgentIntakeFacade,
        *,
        manifest_reader: _ManifestReader,
        user_scope: str,
        source_module: str = "ui",
        source_display_name: str = "Agent",
        main_turn: MainTurnRunner | None = None,
        dispatcher: ResearchDispatcher | None = None,
        session_models: SessionModelStore | None = None,
        history_source: SessionHistoryReader | None = None,
        conversation_store: ConversationHistoryStore | None = None,
    ) -> None:
        self._facade = facade
        self._manifest_reader = manifest_reader
        self._user_scope = user_scope
        self._source_module = source_module
        self._source_display_name = source_display_name
        self._main_turn = main_turn
        self._dispatcher = dispatcher
        self._session_models = session_models
        self._history_source = history_source
        self._conversation_store = conversation_store

    async def start_question(
        self,
        text: str,
        *,
        mode: Mode,
        session_id: str | None = None,
        session_title: str | None = None,
        expected_revision: int | None = None,
        role_prompt_refs: Sequence[tuple[str, str]] = (),
        skill_refs: Sequence[tuple[str, str]] = (),
        mcp_selection: Sequence[MCPServiceIdentity] = (),
        deep_review: bool = False,
        revise_source_message_id: str | None = None,
        revise_causal_cutoff_message_id: str | None = None,
        model_connection_id: str | None = None,
        source_refs: Sequence[SourceVersionRef] = (),
        compact: bool = False,
        compact_focus: str | None = None,
    ) -> MainTurnIntakeResult:
        """首问：必要时新建会话，冻结本次手选集合后受理。

        讨论/计划零研究派发；执行模式受理后先产出计划再派发。``role_prompt_refs``
        / ``skill_refs`` / ``mcp_selection`` 为本次显式手选集。角色已选定且三者无
        Skill/MCP 时是已核准的零能力集（纯分析可执行）；角色缺失/歧义才是未知，
        由能力来源 fail-closed（``None``）；不由本入口补默认角色/能力。
        可选修订声明：仅编辑并重发旧问题时声明，随新意图在同一受理事务内原子
        切换因果头（不覆盖原消息历史）；缺省表示普通新问题。主回合请求在受理前
        冻结本会话前序公开消息（分支/修订按因果截点截断）作为 ``message_history``；
        读取失败原样传播（含 ``CancelledError``，R2），不以「无历史」掩盖不可得（R21）。

        ``deep_review`` 为本次显式手选的深度复核开关，随同一 manifest 冻结；缺省
        （``False``）不加一轮自查，叶侧据冻结值挂 ``RefineOutput``，不猜用户意图。

        ``model_connection_id`` 为本次显式模型选择：非 ``None`` 时先写入会话键
        （未注入会话模型存储即显式失败，不静默丢弃用户选择）；``None`` 时读该
        会话既有值作为本回合首选（恢复的会话沿用上次选择），无值即继承默认。
        读取/写入失败原样传播，不吞（``CancelledError`` 亦如此，R2）。

        ``source_refs`` 为调用方（草稿/业务对象入口）显式准备好的资料引用，按原序
        冻结进 manifest；缺省为空表示本次未携带资料。非法引用显式拒绝，不静默丢弃。
        """

        question = text.strip()
        if not question:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "question text is empty", self._user_scope)
        if mode not in (Mode.DISCUSS, Mode.PLAN, Mode.EXECUTE):
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "unsupported mode", self._user_scope)
        # fail-closed 前移：模型存储未接线时不得先建会话再失败（避免孤儿会话）。
        # ``_resolve_preferred_connection`` 内保留同一守卫，防御其他调用路径。
        if model_connection_id is not None and self._session_models is None:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE,
                "session model store not wired",
                self._user_scope,
            )
        target_session = session_id
        created_session = target_session is None
        revision = 0 if expected_revision is None else expected_revision
        if target_session is None:
            target_session = f"session-{uuid.uuid4().hex}"
            revision = 0
            await self._facade.change_session(
                SessionChangeCommand(
                    command=CommandRef(
                        user_scope=self._user_scope,
                        source_module=self._source_module,
                        business_request_id=target_session,
                        command_id=f"ui-{uuid.uuid4().hex}",
                        expected_revision=0,
                    ),
                    action=SessionAction.CREATE,
                    session_id=target_session,
                    expected_session_revision=0,
                    title=self._title(question, session_title),
                )
            )
        preferred_connection_id = await self._resolve_preferred_connection(target_session, model_connection_id)
        # 同步配置读取经 IO 线程池（R16）：与版本绑定同一来源冻结正文快照。
        from utils.thread_pool import TaskType, ThreadPoolManager

        role_prompt_snapshots = await ThreadPoolManager().run_async(
            TaskType.IO, _capture_frozen_role_prompt_snapshots, role_prompt_refs, user_scope=self._user_scope
        )
        manifest = self._base_manifest(
            text=question,
            mode=mode,
            purpose=Purpose.CONCEPT,
            role_prompt_refs=role_prompt_refs,
            role_prompt_snapshots=role_prompt_snapshots,
            skill_refs=skill_refs,
            mcp_selection=mcp_selection,
            deep_review=deep_review,
            source_refs=source_refs,
        )
        # 受理前冻结前序上下文：store 命中即以会话为正本；无记录按公开历史一次性
        # 播种；分支由 store.fork 承接；同会话修订保留唯一的标记读取点（ADR-0020 S4）。
        conversation: Conversation | None = None
        history_messages: tuple[ModelMessage, ...] = ()
        if self._main_turn is not None:
            conversation, history_messages = await self._prepare_conversation(
                target_session,
                created=created_session,
                cutoff_message_id=revise_causal_cutoff_message_id,
                source_message_id=revise_source_message_id,
            )
        if mode is Mode.EXECUTE:
            return await self._start_execute_question(
                target_session,
                expected_revision=revision,
                manifest=manifest,
                question=question,
                preferred_connection_id=preferred_connection_id,
                revise_source_message_id=revise_source_message_id,
                revise_causal_cutoff_message_id=revise_causal_cutoff_message_id,
                history_messages=history_messages,
                conversation=conversation,
            )
        result = await self._submit(
            target_session,
            expected_revision=revision,
            manifest=manifest,
            revise_source_message_id=revise_source_message_id,
            revise_causal_cutoff_message_id=revise_causal_cutoff_message_id,
        )
        if self._main_turn is None:
            return result
        # 讨论/计划：受理后由生产主回合产出直答/可读计划；零研究动作由回合端口保证。
        identity = self._main_turn_identity(target_session, result.receipt, manifest=manifest)
        clarification_answers = await self._consume_clarification(target_session)
        try:
            turn_outcome = await self._main_turn.run(
                MainTurnRequest(
                    identity=identity,
                    mode=mode,
                    prompt_text=question,
                    clarification_answers=clarification_answers,
                    preferred_connection_id=preferred_connection_id,
                    history_messages=history_messages,
                    conversation=conversation,
                    prompt_message_id=result.prompt_message_id,
                    # B-3：用户显式要求本轮前整理上下文（可选保留重点）。
                    compact=compact,
                    compact_focus=compact_focus,
                    # A-5a：讨论/执行主回合只开放已准备资料的通用只读工具白名单。
                    read_tool_names=frozenset(GENERAL_READ_TOOL_NAMES),
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            # 回合失败时答复未进入任何 prompt：补偿还原，避免静默丢失（原异常照抛）。
            await self._restore_clarification(target_session, clarification_answers)
            raise
        clarification_decision_id = await self._save_clarification(
            session_id=target_session,
            identity=identity,
            outcome=turn_outcome,
        )
        return replace(
            result,
            main_turn=turn_outcome,
            plan_reference=turn_outcome.plan_reference or result.plan_reference,
            clarification_decision_id=clarification_decision_id,
        )

    async def _seed_history(self, session_id: str) -> tuple[ModelMessage, ...]:
        """读取本会话公开历史作为一次性种子（未知会话为空，不伪造历史）。

        只服务两组场景：store 无记录的旧会话首回合播种；未接线会话存储时的旧
        ``message_history`` 行为。不带任何截断标记：分支由 ``store.fork`` 承接，
        同会话修订由 :meth:`_revision_history` 承接。读取失败原样传播（含
        ``CancelledError``，R2），不以「无历史」掩盖不可得（R21）。
        """

        source = self._history_source
        if source is None:
            return ()
        return tuple(await source.run_history(run_id=session_id))

    async def _revision_history(
        self,
        session_id: str,
        *,
        cutoff_message_id: str | None,
        source_message_id: str | None,
    ) -> tuple[ModelMessage, ...]:
        """同会话修订/重答的因果前缀（主回合唯一的截断标记读取点，ADR-0020 S4）。

        会话存储不表达「同一会话切换因果头」：修订既不能 ``load``（会带上被编辑
        的消息），也不能 ``fork``（只服务新建分支会话）。因此按冻结标记读取公开
        历史前缀；标记不可用即显式失败，不猜历史（R21）。
        """

        source = self._history_source
        if source is None:
            return ()
        return tuple(
            await source.run_history(
                run_id=session_id,
                cutoff_message_id=cutoff_message_id,
                source_message_id=source_message_id,
            )
        )

    async def _seeded_conversation(self, session_id: str) -> Conversation:
        """按公开历史一次性播种本会话（旧会话首回合 / 父会话不可 fork 的回退）。"""

        return Conversation(conversation_id=session_id, messages=list(await self._seed_history(session_id)))

    async def _prepare_conversation(
        self,
        session_id: str,
        *,
        created: bool,
        cutoff_message_id: str | None,
        source_message_id: str | None,
    ) -> tuple[Conversation | None, tuple[ModelMessage, ...]]:
        """加载、fork 或播种本回合原生会话（ADR-0020 S4 收口）。

        - 新会话：空会话作为一次性起点（未接线存储时保持 ``None``）；
        - 同会话修订（``cutoff`` / ``source`` 标记）：存储不表达因果头切换，按
          公开历史读取前缀（唯一标记读取点）；
        - 未接线会话存储：保持旧 ``message_history`` 行为（会话为 ``None``）；
        - 既有会话（含已 fork 分支的后续回合）：``store.load`` 命中即以 store 为正本；
        - 分支会话首回合：按冻结来源 ``store.fork`` 共享父会话条目；父会话无
          store 记录或无映射（旧会话）时回退公开历史一次性播种；
        - 未命中 store 的旧会话：按公开历史一次性播种（不双写、不迁移旧表）。
        """

        store = self._conversation_store
        if created:
            return (None if store is None else Conversation(conversation_id=session_id)), ()
        if cutoff_message_id is not None or source_message_id is not None:
            return None, await self._revision_history(
                session_id,
                cutoff_message_id=cutoff_message_id,
                source_message_id=source_message_id,
            )
        if store is None:
            return None, await self._seed_history(session_id)
        loaded = await store.load_conversation(
            session_id,
            scope=self._user_scope,
            limit=CONVERSATION_HISTORY_LIMIT,
        )
        if loaded is not None:
            # 既有会话（含已 fork 的分支会话后续回合）以 store 为正本，不重复 fork。
            return loaded, ()
        origin = await store.read_branch_origin(user_scope=self._user_scope, session_id=session_id)
        if origin is not None:
            forked = await store.fork_conversation(
                origin.parent_session_id,
                scope=self._user_scope,
                new_conversation_id=session_id,
                cutoff_message_id=origin.causal_cutoff_message_id,
                source_message_id=origin.source_message_id,
            )
            if forked is not None:
                return forked, ()
            # 父会话无 store 记录或无映射：按公开历史一次性播种（旧语义不变）。
        return await self._seeded_conversation(session_id), ()

    async def _resolve_preferred_connection(self, session_id: str, model_connection_id: str | None) -> str | None:
        """解析本回合首选模型连接：显式选择即写入会话键，否则沿用既有会话值。

        - 显式 ``model_connection_id``：未注入会话模型存储即显式失败（不得静默
          丢弃用户选择，R21）；写入成功返回该值；
        - ``None``：已注入存储则读取该会话既有值（恢复会话沿用上次选择），
          未注入即 ``None``（继承默认）；
        - 端口异常（含 ``CancelledError``）原样传播，不吞（R2）。
        """

        if model_connection_id is not None:
            store = self._session_models
            if store is None:
                raise AgentServiceError(
                    AgentErrorCode.CONFIG_UNAVAILABLE,
                    "session model store not wired",
                    self._user_scope,
                )
            await store.write(session_id, model_connection_id)
            return model_connection_id
        if self._session_models is None:
            return None
        return await self._session_models.read(session_id)

    async def _start_execute_question(
        self,
        session_id: str,
        *,
        expected_revision: int,
        manifest: CanonicalJson,
        question: str,
        preferred_connection_id: str | None = None,
        revise_source_message_id: str | None = None,
        revise_causal_cutoff_message_id: str | None = None,
        history_messages: tuple[ModelMessage, ...] = (),
        conversation: Conversation | None = None,
    ) -> MainTurnIntakeResult:
        """执行模式首问：受理（不自动派发）→ 主回合产出计划 → 显式派发。

        任何一步不可得都返回结构化 ``PLAN_UNAVAILABLE``（cause 参数），零派发：
        未接主回合、模型失败、无步骤/非法步骤均不投递，不把空计划冒充已启动。
        计划回合沿用本会话的首选连接（``preferred_connection_id``），与讨论/计划
        路径共享同一模型解析链。``CancelledError`` 原样传播（R2）。
        """

        result = await self._accept(
            session_id,
            expected_revision=expected_revision,
            manifest=manifest,
            revise_source_message_id=revise_source_message_id,
            revise_causal_cutoff_message_id=revise_causal_cutoff_message_id,
        )
        runner = self._main_turn
        if runner is None:
            return replace(result, dispatch=self._plan_unavailable(result, cause="main_turn_not_wired"))
        if derive_frozen_selection_policy(manifest) is None:
            # 角色缺失/歧义（策略未知）：无派发准入判据，先如实零派发（不耗模型、不猜授权）。
            # 已选定角色但未勾选 Skill/MCP 是已核准空能力，不在此拦截（纯分析可执行）。
            return replace(result, dispatch=self._plan_unavailable(result, cause="role_policy_missing"))
        identity = self._main_turn_identity(session_id, result.receipt, manifest=manifest)
        clarification_answers: tuple[ClarificationAnswerFact, ...] = ()
        try:
            clarification_answers = await self._consume_clarification(session_id)
            turn_outcome = await runner.run(
                MainTurnRequest(
                    identity=identity,
                    mode=Mode.PLAN,
                    prompt_text=question,
                    clarification_answers=clarification_answers,
                    preferred_connection_id=preferred_connection_id,
                    history_messages=history_messages,
                    conversation=conversation,
                    prompt_message_id=result.prompt_message_id,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 模型/计划端口失败：如实零派发，不伪造已启动
            await self._restore_clarification(session_id, clarification_answers)
            logger.warning(
                "[MainTurn] execute first-question plan generation failed, zero dispatch (execution=%s): %s",
                result.receipt.execution_id,
                DataSanitizer.sanitize_error(exc),
            )
            return replace(result, dispatch=self._plan_unavailable(result, cause=_plan_failure_cause(exc)))
        if getattr(turn_outcome, "clarification", None) is not None:
            # 澄清：用户答复前零派发；不把「等待澄清」判成计划失败。
            decision_id = await self._save_clarification(
                session_id=session_id,
                identity=identity,
                outcome=turn_outcome,
            )
            return replace(result, main_turn=turn_outcome, clarification_decision_id=decision_id)
        reference = turn_outcome.plan_reference
        if reference is None:
            return replace(result, dispatch=self._plan_unavailable(result, cause="plan_not_produced"))
        dispatcher = self._dispatcher
        if dispatcher is None:
            return replace(result, plan_reference=reference)
        outcome = await dispatcher.dispatch(result.receipt, user_scope=self._user_scope, mode=Mode.EXECUTE)
        return replace(result, dispatch=outcome, plan_reference=reference)

    def _plan_unavailable(self, result: MainTurnIntakeResult, *, cause: str) -> DispatchOutcome:
        """执行模式首问的零派发事实（原因码 + cause 参数，供 UI 按码 i18n）。"""

        return zero_dispatch(
            result.receipt.execution_id,
            result.receipt.workflow_id,
            PLAN_UNAVAILABLE,
            params=(("cause", cause),),
        )

    async def _consume_clarification(self, session_id: str) -> tuple[ClarificationAnswerFact, ...]:
        """取走本会话未消费的澄清问答（只注入一次；读取失败不阻断新问题）。

        未接线消费端口或无已答项即空集；读取失败只记录脱敏原因并照常受理新
        问题（不伪造「已澄清」，也不因此拒绝新问题）。
        """

        consume = getattr(self._facade, "consume_clarification", None)
        if not callable(consume):
            return ()
        typed_consume = cast(Callable[..., Any], consume)
        try:
            return tuple(await typed_consume(user_scope=self._user_scope, session_id=session_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[MainTurn] clarification answers unavailable; continuing without them (session=%s): %s",
                session_id,
                DataSanitizer.sanitize_error(exc),
            )
            return ()

    async def _restore_clarification(self, session_id: str, facts: tuple[ClarificationAnswerFact, ...]) -> None:
        """补偿还原本轮已消费的澄清答复（仅非空时；失败只记录脱敏原因）。

        还原失败不掩盖原始异常（调用方仍按原异常/零派发处理），也不伪造
        「已还原」；``CancelledError`` 依 R2 原样上抛。
        """

        if not facts:
            return
        restore = getattr(self._facade, "restore_clarification_consumption", None)
        if not callable(restore):
            logger.warning(
                "[MainTurn] clarification restore port not wired; answers stay consumed (session=%s)", session_id
            )
            return
        typed_restore = cast(Callable[..., Any], restore)
        try:
            await typed_restore(
                user_scope=self._user_scope,
                session_id=session_id,
                decision_ids=tuple(fact.decision_id for fact in facts),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[MainTurn] clarification restore failed; answers stay consumed (session=%s): %s",
                session_id,
                DataSanitizer.sanitize_error(exc),
            )

    async def _save_clarification(
        self, *, session_id: str, identity: LoopIdentity, outcome: MainTurnOutcome
    ) -> str | None:
        """把澄清提案落成待答复决定；返回决定身份（未澄清/未接线为 ``None``）。"""

        decision = getattr(outcome, "clarification", None)
        if decision is None:
            return None
        saver = getattr(self._facade, "save_clarification_decision", None)
        if not callable(saver):
            logger.warning("[MainTurn] clarification decision port not wired; decision not persisted")
            return None
        question_text = decision.text
        if not isinstance(question_text, str) or not question_text:
            return None
        options = decision.options
        impact = decision.impact
        typed_saver = cast(Callable[..., Any], saver)
        fact = await typed_saver(
            SaveClarificationDecisionRequest(
                user_scope=self._user_scope,
                session_id=session_id,
                execution_id=identity.execution_id,
                node_id=identity.node_id,
                question_text=question_text,
                options=options,
                impact=impact,
                expires_at=_clarification_expiry(),
                questions=decision.questions,
            )
        )
        return fact.decision_id

    def _main_turn_identity(
        self,
        session_id: str,
        receipt: SubmissionReceipt,
        *,
        manifest: CanonicalJson,
    ) -> LoopIdentity:
        """由受理事实派生回合身份（digest 缺失时取冻结 manifest 摘要，不造假）。

        输入版直接消费回执承载的权威 ``input_revision``（受理事务内实际落库值）：
        新受理恒为 1、同执行排队修订为 2、3…；不得用会话草稿版 ``+1`` 派生——
        草稿版是元数据 CAS 令牌，与执行输入版无关（D7-03）。
        """

        digest = receipt.intent_digest
        if not is_digest(digest):
            digest = hashlib.sha256(manifest.encode("utf-8")).hexdigest()
        return LoopIdentity(
            user_scope=self._user_scope,
            session_id=session_id,
            execution_id=receipt.execution_id,
            round_id=derive_round_id(
                user_scope=self._user_scope,
                execution_id=receipt.execution_id,
                workflow_id=receipt.workflow_id,
            ),
            node_id="root",
            input_revision=receipt.input_revision,
            actual_input_digest=digest,
            actual_model_ref=MAIN_TURN_MODEL_REF,
        )

    async def start_plan(
        self, reference: PlanReference, *, session_id: str, expected_revision: int
    ) -> MainTurnIntakeResult:
        """开始已审计划：复制源请求冻结输入，只改执行模式并追加计划引用。"""

        if not isinstance(reference, PlanReference):
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "invalid plan reference", self._user_scope)
        source_manifest = await self._manifest_reader.read_authoritative_manifest(
            user_scope=self._user_scope,
            execution_id=reference.execution_id,
        )
        if source_manifest is None:
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN,
                "confirmed plan input unavailable",
                f"{self._user_scope}/{reference.execution_id}",
            )
        manifest = self._manifest_object(source_manifest)
        text = _frozen_section(manifest).get("text")
        if not isinstance(text, str) or not text.strip():
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN,
                "confirmed plan request text unavailable",
                f"{self._user_scope}/{reference.execution_id}",
            )
        started = dict(manifest)
        section: dict[str, Any]
        shared = started.get("shared")
        if shared is not None:
            if not isinstance(shared, dict):
                raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "frozen shared section invalid", self._user_scope)
            section = dict(shared)
            started["shared"] = section
        else:
            section = started
        section["mode"] = Mode.EXECUTE.value
        section[PLAN_REFERENCE_KEY] = {
            "execution_id": reference.execution_id,
            "plan_revision": reference.plan_revision,
        }
        payload = json_doc(started)
        return await self._submit(
            session_id,
            expected_revision=expected_revision,
            manifest=payload,
            mode=Mode.EXECUTE,
            text=text,
            purpose=self._purpose_from(manifest),
            plan_reference=reference,
        )

    async def _submit(
        self,
        session_id: str,
        *,
        expected_revision: int,
        manifest: CanonicalJson,
        mode: Mode | None = None,
        text: str | None = None,
        purpose: Purpose | None = None,
        plan_reference: PlanReference | None = None,
        revise_source_message_id: str | None = None,
        revise_causal_cutoff_message_id: str | None = None,
    ) -> MainTurnIntakeResult:
        request, command = self._build_request(
            session_id,
            expected_revision=expected_revision,
            manifest=manifest,
            mode=mode,
            text=text,
            purpose=purpose,
            revise_source_message_id=revise_source_message_id,
            revise_causal_cutoff_message_id=revise_causal_cutoff_message_id,
        )
        outcome = await self._facade.submit_and_dispatch(request, command=command)
        receipt = getattr(outcome, "receipt", None)
        if not isinstance(receipt, SubmissionReceipt):
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "submission receipt unavailable",
                self._user_scope,
            )
        dispatch = getattr(outcome, "dispatch", None)
        return MainTurnIntakeResult(
            session_id=session_id,
            receipt=receipt,
            dispatch=dispatch if isinstance(dispatch, DispatchOutcome) else None,
            plan_reference=plan_reference,
            prompt_message_id=derive_accept_identity(request).message_id,
        )

    async def _accept(
        self,
        session_id: str,
        *,
        expected_revision: int,
        manifest: CanonicalJson,
        revise_source_message_id: str | None = None,
        revise_causal_cutoff_message_id: str | None = None,
    ) -> MainTurnIntakeResult:
        """受理落定但不自动派发（执行模式首问先产出计划，再由本入口显式派发）。"""

        request, command = self._build_request(
            session_id,
            expected_revision=expected_revision,
            manifest=manifest,
            revise_source_message_id=revise_source_message_id,
            revise_causal_cutoff_message_id=revise_causal_cutoff_message_id,
        )
        receipt = await self._facade.accept(request, command=command)
        if not isinstance(receipt, SubmissionReceipt):
            raise AgentServiceError(
                AgentErrorCode.PERSISTENCE_UNAVAILABLE,
                "submission receipt unavailable",
                self._user_scope,
            )
        return MainTurnIntakeResult(
            session_id=session_id,
            receipt=receipt,
            dispatch=None,
            prompt_message_id=derive_accept_identity(request).message_id,
        )

    def _build_request(
        self,
        session_id: str,
        *,
        expected_revision: int,
        manifest: CanonicalJson,
        mode: Mode | None = None,
        text: str | None = None,
        purpose: Purpose | None = None,
        revise_source_message_id: str | None = None,
        revise_causal_cutoff_message_id: str | None = None,
    ) -> tuple[AcceptRequest, CommandRef]:
        """由冻结 manifest 构造受理请求与命令引用（幂等键逐请求唯一）。

        ``revise_*`` 非空时以修订声明受理：因果头在同一受理事务内切到源消息
        之前的前缀，原消息不被覆盖；缺省为普通新意图。
        """

        decoded = self._manifest_object(manifest)
        frozen_mode = mode or self._mode_from(decoded)
        frozen_purpose = purpose or self._purpose_from(decoded)
        body = text if text is not None else decoded.get("text")
        if not isinstance(body, str) or not body.strip():
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "request text unavailable", self._user_scope)
        intent = uuid.uuid4().hex
        request = AcceptRequest(
            user_scope=self._user_scope,
            session_id=session_id,
            source_module=self._source_module,
            business_request_id=f"intent-{intent}",
            client_command_id=f"ui-{intent}",
            expected_revision=expected_revision,
            node_id=f"node-{intent}",
            workflow_id=f"workflow-{intent}",
            mode=frozen_mode,
            purpose=frozen_purpose,
            text=body,
            manifest_payload=manifest,
            source_display_name=self._source_display_name,
            revise_source_message_id=revise_source_message_id,
            revise_causal_cutoff_message_id=revise_causal_cutoff_message_id,
        )
        command = CommandRef(
            user_scope=self._user_scope,
            source_module=self._source_module,
            business_request_id=request.business_request_id,
            command_id=request.client_command_id,
            expected_revision=request.expected_revision,
        )
        return request, command

    def _base_manifest(
        self,
        *,
        text: str,
        mode: Mode,
        purpose: Purpose,
        role_prompt_refs: Sequence[tuple[str, str]] = (),
        role_prompt_snapshots: Sequence[Mapping[str, str]] = (),
        skill_refs: Sequence[tuple[str, str]] = (),
        mcp_selection: Sequence[MCPServiceIdentity] = (),
        deep_review: bool = False,
        source_refs: Sequence[SourceVersionRef] = (),
    ) -> CanonicalJson:
        """首问冻结 manifest（仅写入调用方显式手选集合；能力来源据此 fail-closed）。

        首问用途固定为概念用途：研究用途/数据窗口在草稿/业务对象入口按 F20 冻结，
        本入口不替用户决定研究截止日。执行模式额外冻结 ``plan_source=auto``：首问
        计划由主回合产出并经严格校验保存，派发侧只读取该已保存计划版。
        ``mcp_selection`` 为空表示未选择（不解释为全部允许，§6 默认拒绝）；非空时
        按服务身份排序冻结并写入规范摘要 ``mcp_scope_digest``，供能力策略派生
        ``mcp_scope:<digest>``。``role_prompt_snapshots`` 为受理时捕获的内置角色
        正文快照（版本 + 正文），叶执行据此还原受理时 Prompt，不读改后的设置值。
        ``deep_review`` 仅显式开启时写入共享段（缺省不写 = 未开启），叶按冻结值
        决定是否多一轮自查，不把「未选择」猜测为开启。``source_refs`` 为调用方显式
        准备好的资料引用（草稿/业务对象入口），按用户选择顺序原序冻结、不排序；
        非法引用显式拒绝，不静默丢弃。
        """

        for index, ref in enumerate(source_refs):
            if not isinstance(ref, SourceVersionRef):
                raise AgentServiceError(
                    AgentErrorCode.INPUT_INVALID,
                    f"source_refs[{index}] must be a SourceVersionRef",
                    self._user_scope,
                )

        selected = {identity.stable_key(): identity for identity in mcp_selection}
        ordered = tuple(selected[key] for key in sorted(selected))
        digest: str | None = None
        if ordered:
            canonical = json.dumps(
                [encode_mcp_service_identity(identity) for identity in ordered],
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            digest = sha256_hex(canonical.encode("utf-8"))
        manifest: dict[str, Any] = {
            "schema_version": 1,
            "text": text,
            "mode": mode.value,
            "purpose": purpose.value,
            "cutoff": None,
            "source_refs": [encode_source_version_ref(ref) for ref in source_refs],
            "visible_history_message_ids": [],
            "visible_history_artifact_refs": [],
            "role_prompt_refs": [[role_id, revision] for role_id, revision in role_prompt_refs],
            "skill_refs": [[skill_id, revision] for skill_id, revision in skill_refs],
            "mcp_selection": [encode_mcp_service_identity(identity) for identity in ordered],
            "mcp_scope_digest": digest,
            "output_requirements": {},
        }
        if deep_review:
            manifest[DEEP_REVIEW_KEY] = True
        if role_prompt_snapshots:
            manifest["role_prompt_snapshots"] = [
                {"role_id": item["role_id"], "version": item["version"], "text": item["text"]}
                for item in role_prompt_snapshots
            ]
        if mode is Mode.EXECUTE:
            manifest[PLAN_SOURCE_KEY] = PLAN_SOURCE_AUTO
        return json_doc(manifest)

    def _manifest_object(self, payload: str) -> dict[str, Any]:
        return _manifest_object(payload)

    @staticmethod
    def _mode_from(manifest: Mapping[str, Any]) -> Mode:
        raw = _frozen_section(manifest).get("mode")
        if not isinstance(raw, str):
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "frozen manifest mode unavailable", "")
        try:
            return Mode(raw)
        except ValueError as exc:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "frozen manifest mode invalid", "") from exc

    @staticmethod
    def _purpose_from(manifest: Mapping[str, Any]) -> Purpose:
        raw = _frozen_section(manifest).get("purpose")
        if not isinstance(raw, str):
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "frozen manifest purpose unavailable", "")
        try:
            return Purpose(raw)
        except ValueError as exc:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "frozen manifest purpose invalid", "") from exc

    @staticmethod
    def _title(text: str, title: str | None) -> str:
        """会话标题：用户给定优先；否则用脱敏后的首问摘要（不调模型、不含附件正文）。"""

        if isinstance(title, str) and title.strip():
            return title.strip()
        compact = " ".join(text.split())
        summary = DataSanitizer.sanitize_dict({"title": compact[:40]})["title"]
        return summary or "新研究"
