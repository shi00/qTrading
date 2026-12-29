"""叶 Agent 主体（DD §3.5 / §10.1 / §10.3；SQ-02）。

职责：把一次叶执行从「冻结模型桥 + 叶上下文」推进为「已可靠保存的成果 + 终态事实」。

- **单次运行、无工具**：本分片只构造 pydantic-ai ``Agent``（``defer_model_check=True``、
  ``retries=0``、空工具集）并执行一次 ``run``；工具循环 / DeferredToolRequests 续跑
  属独立分片，空工具集是合法形态（子角色空工具集仍为空）；
- **成果即已保存版本**：``ResearchResult`` 不是模型流末块——本模块把最终文本经
  既有 ``AgentDao.save_research_result`` 单事务保存，只有保存确认（
  ``final_output_saved=True``）才返回 ``complete``；
- **边界消费**：``ResearchAdmissionGuard`` 与原生压缩/窗口能力按 2.77.0 钩子序装入 Agent ``capabilities``，每次模型请求前按
  最新来源事实与上下文窗口判定（I65 的生产消费方）；窗口取真实授权连接，其余
  候选窗口取最严者，并预留输出 token；
- **角色 Prompt 单一来源**：叶指令 = 设置页已保存的「子研究角色」默认正文 + 用户
  追加（运行装配时一次解析并冻结），不保留与本设置无关的内置指令旁路；自定义角色
  按冻结的 ``(role_id, role_version)`` 定义取正文，不回落预置正文；
- **不伪造**：输入指纹 / 归属事实 / 实际模型名 / 非空文本任一不可得即如实失败
  （R21）；``CancelledError`` 原样传播（R2）。

不在本模块：DAG 准入、工具授权、摘要压缩、账本结算、UI。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import shutil
import sys
import tempfile
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, Protocol, cast

from pydantic_ai import Agent, RunContext, ToolOutput, UnexpectedModelBehavior
from pydantic_ai.agent import EventStreamHandler
from pydantic_ai.capabilities import AbstractCapability, HandleDeferredToolCalls, ToolSearch
from pydantic_ai.durable_exec.dbos import DBOSDurability, StepConfig
from pydantic_ai.exceptions import (
    IncompleteToolCall,
    ModelFeatureUnsupportedError,
    ModelRequestRejectedError,
    OutputRetriesExceeded,
    OutputTokenLimitExceeded,
    RunTimedOut,
    ToolRetriesExceeded,
)
from pydantic_ai.messages import ModelResponse
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits
from pydantic_ai_harness.ask_user import AskUser, AskUserRequest, AskUserResponse
from pydantic_ai_harness.wrap_up_at_limits import wrapped_up_by

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    ArtifactReadQuery,
    LeafQuestionSpec,
    Mode,
    ResearchResult,
    ResearchResultDraft,
    RoleDefinition,
    SaveLeafQuestionDecisionRequest,
    decode_json_doc,
    is_digest,
    json_doc,
    redacted_user_id,
)
from core.model_management_types import ModelTurnProtocolError
from services.agent_service.builtin_read_tools import (
    BUILTIN_READ_TOOL_NAMES,
    BuiltinReadScope,
    build_builtin_read_tools,
)
from services.agent_service.capability_wiring import (
    build_leaf_request_capabilities,
    resolve_leaf_thinking_policy,
    resolve_prompt_cache_settings,
)
from services.agent_service.skills import ManagedSkillStore, SkillManifest, SkillVersionRef
from services.agent_service.guardrail_wiring import (
    build_artifact_scanner,
    build_leaf_guardrails,
    build_prompt_injection_auditor,
)
from services.agent_service.leaf_output import LeafResearchReport, build_leaf_output_type, goal_coverage_for
from services.agent_service.leaf_runtime import (
    AGENT_RESEARCH_SCENARIO_ID,
    LeafAgentRunner,
    LeafBudgetWrapUp,
    LeafDeadlineExhaustedError,
    LeafDeadlineUnavailableError,
    LeafExecutionContext,
    LeafModelBinding,
    extend_current_leaf_budget,
    leaf_call_identity,
    require_leaf_turn_timeout,
    set_current_leaf_budget,
)
from services.agent_service.model import GatewayModel, ModelTurnRefusedError
from services.agent_service.research_budget import research_cost_limit_usd
from services.agent_service.research_verification import EvidenceCollector, ResearchVerification
from services.agent_service.roles import RoleCatalogService
from services.agent_service.stream_events import SessionStreamEvent, build_sdk_event_stream_handler
from services.agent_service.tool_search import apply_deferred_tool_loading, zh_aware_tool_search
from services.agent_service.tool_runtime import MAX_TOOL_ROUNDS, ToolRunScope, ToolRuntimeFactory
from services.agent_service.workflows import NodeOutcome
from utils.config.llm import (
    get_agent_research_summary_enabled,
    get_agent_research_summary_keep_messages,
    get_agent_research_summary_prompt,
)

logger = logging.getLogger(__name__)

__all__ = [
    "DEEP_REVIEW_KEY",
    "LEAF_AGENT_NAME",
    "LEAF_ATTRIBUTION_UNAVAILABLE",
    "LEAF_BINDING_REVISION_STALE",
    "LEAF_BINDING_REVISION_UNAVAILABLE",
    "LEAF_DEADLINE_EXHAUSTED",
    "LEAF_EMPTY_RESULT",
    "LEAF_FAILURE_GUIDANCE_KEYS",
    "LEAF_INPUT_DIGEST_MISSING",
    "LEAF_MODEL_FAILED",
    "LEAF_MODEL_FEATURE_UNSUPPORTED",
    "LEAF_MODEL_PROTOCOL_FAILED",
    "LEAF_MODEL_REFUSED",
    "LEAF_MODEL_REF_UNAVAILABLE",
    "LEAF_MODEL_REQUEST_REJECTED",
    "LEAF_MODEL_TRUNCATED",
    "LEAF_OUTPUT_RETRIES_EXCEEDED",
    "LEAF_POLICY_DENIED",
    "LEAF_PREDECESSOR_ARTIFACT_UNAVAILABLE",
    "LEAF_RESULT_KIND",
    "LEAF_RESULT_SAVE_FAILED",
    "LEAF_RESULT_SAVE_UNCONFIRMED",
    "LEAF_ROLE_PROMPT_KEY",
    "LEAF_ROLE_PROMPT_UNAVAILABLE",
    "LEAF_SKILL_UNAVAILABLE",
    "LEAF_TIMEOUT_UNAVAILABLE",
    "LEAF_TOOL_BUDGET_EXCEEDED",
    "LEAF_TOOL_RESULT_NOT_SAVED",
    "LEAF_TOOL_RETRIES_EXCEEDED",
    "LEAF_TOOL_SETUP_FAILED",
    "LEAF_WRAPPED_UP_BY_LIMIT",
    "DaoLeafAttributionReader",
    "DaoLeafResultStore",
    "FrozenDeepReviewProvider",
    "FrozenSkillProvider",
    "FrozenSkillSession",
    "LeafAgentDeps",
    "LeafAttributionFacts",
    "LeafEventHandler",
    "LeafResultStore",
    "LeafStreamEvent",
    "RolePromptIdentity",
    "RolePromptReader",
    "build_frozen_deep_review_provider",
    "build_frozen_skill_provider",
    "build_leaf_agent_runner",
    "build_leaf_ask_user",
    "leaf_failure_guidance_key",
    "run_leaf_agent",
]

#: 叶 Agent 名称（设计 §10.1 固定装配名）。
LEAF_AGENT_NAME: Final[str] = "qtrading_research"
#: 叶成果类别（研究答复，不冒充股票 final/candidate；按角色映射属后续分片）。
LEAF_RESULT_KIND: Final[str] = "explanation"

#: 外部非结构化文本的内置只读工具（新闻 / 用户研报资料）：注入审计的固定覆盖面。
_EXTERNAL_TEXT_BUILTIN_TOOLS: Final[frozenset[str]] = frozenset({"read_scoped_news", "read_prepared_source"})

#: 叶消费的设置页研究角色键：叶是「子研究角色」（默认正文 + 用户追加的唯一来源）。
LEAF_ROLE_PROMPT_KEY: Final[str] = "sub"

#: C2 会诊预算：每次叶执行至多一次会诊调用（原生 Advisor 预算）。
# NOTE(lazy): 会诊次数以装配常量为上限. ceiling: 每次叶执行至多 1 次会诊调用. upgrade: 冻结 manifest 增加 advisor_max_uses 时改读 manifest.
ADVISOR_MAX_USES: Final[int] = 1

#: 失败码（NodeOutcome.error_code；稳定前缀 ``leaf_*``）。
LEAF_INPUT_DIGEST_MISSING: Final[str] = "leaf_input_digest_missing"
LEAF_ATTRIBUTION_UNAVAILABLE: Final[str] = "leaf_attribution_unavailable"
LEAF_BINDING_REVISION_UNAVAILABLE: Final[str] = "leaf_binding_revision_unavailable"
LEAF_BINDING_REVISION_STALE: Final[str] = "leaf_binding_revision_stale"
LEAF_PREDECESSOR_ARTIFACT_UNAVAILABLE: Final[str] = "leaf_predecessor_artifact_unavailable"
LEAF_MODEL_REF_UNAVAILABLE: Final[str] = "leaf_model_ref_unavailable"
LEAF_EMPTY_RESULT: Final[str] = "leaf_empty_result"
LEAF_MODEL_FAILED: Final[str] = "leaf_model_failed"
LEAF_POLICY_DENIED: Final[str] = "leaf_policy_denied"
LEAF_RESULT_SAVE_FAILED: Final[str] = "leaf_result_save_failed"
#: 保存确认丢失且按原成果身份无法证明已保存（未知，不固化失败，R21）。
LEAF_RESULT_SAVE_UNCONFIRMED: Final[str] = "leaf_result_save_unconfirmed"
LEAF_ROLE_PROMPT_UNAVAILABLE: Final[str] = "leaf_role_prompt_unavailable"
LEAF_SKILL_UNAVAILABLE: Final[str] = "leaf_skill_unavailable"
LEAF_TOOL_SETUP_FAILED: Final[str] = "leaf_tool_setup_failed"
LEAF_TOOL_BUDGET_EXCEEDED: Final[str] = "tool_budget_exceeded"
LEAF_TOOL_RESULT_NOT_SAVED: Final[str] = "tool_result_not_saved"
#: 绑定期限不可核验 / 已耗尽（不发起任何模型外发，不用默认预算兜底）。
LEAF_TIMEOUT_UNAVAILABLE: Final[str] = "leaf_timeout_unavailable"
LEAF_DEADLINE_EXHAUSTED: Final[str] = "leaf_deadline_exhausted"
#: 桥层协议事实失败（如截断流无 finish 确认 / 收尾未核）：不保存成果（R21）。
LEAF_MODEL_PROTOCOL_FAILED: Final[str] = "leaf_model_protocol_failed"
#: 输出被截断（输出 token 上限 / 工具调用未闭合）：不保存半截成果（R21）。
LEAF_MODEL_TRUNCATED: Final[str] = "leaf_model_truncated"
#: 请求被提供方拒绝（非内容拒绝，如上下文超窗未能在本轮压缩挽救）。
LEAF_MODEL_REQUEST_REJECTED: Final[str] = "leaf_model_request_rejected"
#: 冻结连接/模型不支持请求所需特性（如 native 结构化输出），请求未外发（2.78.0 #14983）。
LEAF_MODEL_FEATURE_UNSUPPORTED: Final[str] = "leaf_model_feature_unsupported"
#: 提供方确定内容拒绝（完成的模型回合，Executor 已 halt 且保住用量）：与协议 /
#: 普通模型失败分类不同，不保存成果；拒绝原文不进入终态 / 日志（R9/R21）。
LEAF_MODEL_REFUSED: Final[str] = "leaf_model_refused"
#: 工具调用重试耗尽（模型反复传错参 / 调不存在或不可用工具）：与输出校验重试区分，
#: UI 据此引导检查工具参数或换工具能力更强的模型。
LEAF_TOOL_RETRIES_EXCEEDED: Final[str] = "leaf_tool_retries_exceeded"
#: 输出重试耗尽（成果未过结构 / 引用校验）：引导检查资料完整度或换更强推理模型。
LEAF_OUTPUT_RETRIES_EXCEEDED: Final[str] = "leaf_output_retries_exceeded"
#: 预算将尽由 ``WrapUpAtLimits`` 收尾（成果可保存但**未完成**：partial + 缺口，
#: 不伪造成 complete，R21）。
LEAF_WRAPPED_UP_BY_LIMIT: Final[str] = "leaf_wrapped_up_by_limit"

#: 失败错误码 → i18n 处置文案键（UI 据此按当前 locale 渲染可执行修复引导）。
#: 仅收录「用户可自行处置」的两类重试耗尽错误码（2.84.0 拆分的价值即在此）；
#: 其余错误码属运行期/提供方故障，不引导用户改参数，故不入表（缺省返回 ``None``）。
LEAF_FAILURE_GUIDANCE_KEYS: Final[Mapping[str, str]] = {
    LEAF_TOOL_RETRIES_EXCEEDED: "agent_failure_tool_retries_exceeded",
    LEAF_OUTPUT_RETRIES_EXCEEDED: "agent_failure_output_retries_exceeded",
}


def leaf_failure_guidance_key(error_code: str | None) -> str | None:
    """失败错误码 → i18n 处置文案键；无可执行引导时返回 ``None``（不伪造文案）。"""
    if error_code is None:
        return None
    return LEAF_FAILURE_GUIDANCE_KEYS.get(error_code)


#: 叶内澄清等待上限（秒）：与叶剩余期限取小，避免追问吃光整轮预算。
LEAF_ASK_USER_MAX_TIMEOUT_SECONDS: Final[float] = 300.0
#: 预算收尾的时间余量：绑定剩余期限的 10%，封顶 15 秒（给 partial 抢救留窗口）。
LEAF_WRAP_UP_MARGIN_RATIO: Final[float] = 0.1
LEAF_WRAP_UP_MARGIN_MAX_SECONDS: Final[float] = 15.0
#: 叶内澄清的影响说明（人答侧展示的固定业务语义，不含内部身份）。
LEAF_QUESTION_IMPACT: Final[str] = (
    "叶研究在运行中需要用户澄清；答复将决定该叶的后续研究范围与产出，不改变其他已保存成果或其他叶的已冻结结论。"
)


#: 叶模型回合公开事件的受治理类别（不含思考、工具参数、供应商载荷）。
LeafStreamEventKind = Literal[
    "text_delta",
    "thinking_summary",
    "tool_call",
    "tool_result",
    "compaction_start",
    "compaction_end",
    "finish",
    "reset",
]


@dataclass(frozen=True, slots=True)
class LeafStreamEvent:
    """叶模型回合的受治理公开事件。

    只承载展示所需事实：``text_delta`` 为最终将被保存的正文分片，``tool_name``
    仅为已公开的工具名；``reset`` 表示同一请求步骤的新 attempt 取代旧 attempt，
    消费方应先清空旧临时文本。``session_id``/``execution_id``/``node_id`` 仅用于
    会话级展示路由；不含模型调用身份 / attempt / 工具参数 / 思考内容 / 供应商载荷。
    """

    kind: LeafStreamEventKind
    sequence: int
    text_delta: str | None = None
    tool_name: str | None = None
    #: 压缩事件：原因码 + 压缩前/后消息数（缺失为 None，不填 0 冒充已知）。
    compaction_reason: str | None = None
    #: 压缩处理器名（仅 ``compaction_end`` 有值）。
    compaction_handler: str | None = None
    messages_before: int | None = None
    messages_after: int | None = None
    tokens_before: int | None = None
    session_id: str | None = None
    execution_id: str | None = None
    node_id: str | None = None


#: 事件回调（可返回可等待对象，消费方 await 透传背压；异常被隔离，不影响成果）。
LeafEventHandler = Callable[[LeafStreamEvent], object]


@dataclass(frozen=True, slots=True)
class RolePromptIdentity:
    """一次叶请求冻结的角色 Prompt 身份：合成正文 + 已保存版本（缺省为默认版本）。

    正文按设置页同一合同合成（默认只读正文 + 用户追加），在运行装配时**一次性**
    解析并冻结进 ``Agent(instructions=...)``，不在回合间重读设置。
    """

    text: str
    version: str


#: 角色 Prompt 读取端口（生产读设置页已保存的默认+追加；测试可注入替身）。
RolePromptReader = Callable[[str], RolePromptIdentity]

#: 受理冻结的 manifest 中角色 Prompt 引用/正文快照键（比较组取 ``shared`` 段）。
_ROLE_PROMPT_REFS_KEY: Final = "role_prompt_refs"
_ROLE_PROMPT_SNAPSHOTS_KEY: Final = "role_prompt_snapshots"
#: 深度复核开关在冻结 manifest 中的共享段键（与受理侧写入键一致；缺省 = 未开启）。
DEEP_REVIEW_KEY: Final[str] = "deep_review"
#: Skill 版本引用在冻结 manifest 中的键（[[skill_id, version], ...]）。
_SKILL_REFS_KEY: Final[str] = "skill_refs"


@dataclass(frozen=True, slots=True)
class _FrozenRolePromptRef:
    """受理冻结的角色 Prompt 引用：版本必填，正文快照可缺（旧/比较 manifest）。"""

    version: str
    identity: RolePromptIdentity | None


#: 冻结角色 Prompt 提供者：只读受理时冻结的 manifest，返回冻结正文身份。
#: 缺失/版本不一致即抛错（由调用方收敛为 ``LEAF_ROLE_PROMPT_UNAVAILABLE``，零外发）。
FrozenRolePromptProvider = Callable[[LeafExecutionContext], Awaitable[RolePromptIdentity]]


def _manifest_section(manifest: Mapping[str, Any]) -> Mapping[str, Any]:
    """冻结输入段：比较组 manifest 取 ``shared``，普通 manifest 取顶层。"""

    shared = manifest.get("shared")
    return shared if isinstance(shared, Mapping) else manifest


def _frozen_role_prompt_ref(manifest_payload: str, role_key: str) -> _FrozenRolePromptRef:
    """从冻结 manifest 取该角色的 ``(version, 正文快照)``；缺失即显式失败。"""

    try:
        manifest = decode_json_doc(manifest_payload)
    except Exception as exc:  # 非规范字节按不可用处理，不猜语义（R21）
        raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "frozen manifest unreadable", role_key) from exc
    if not isinstance(manifest, Mapping):
        raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "frozen manifest not an object", role_key)
    section = _manifest_section(manifest)

    versions: list[str] = []
    refs = section.get(_ROLE_PROMPT_REFS_KEY)
    if isinstance(refs, list):
        for item in refs:
            if (
                isinstance(item, (list, tuple))
                and len(item) == 2
                and item[0] == role_key
                and isinstance(item[1], str)
                and item[1].strip()
            ):
                versions.append(item[1])
    if len(versions) != 1:
        raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "frozen role prompt ref missing", role_key)
    version = versions[0]

    snapshots = section.get(_ROLE_PROMPT_SNAPSHOTS_KEY)
    matches = (
        [item for item in snapshots if isinstance(item, Mapping) and item.get("role_id") == role_key]
        if isinstance(snapshots, list)
        else []
    )
    if len(matches) > 1:
        raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "frozen role prompt snapshot ambiguous", role_key)
    if not matches:
        return _FrozenRolePromptRef(version=version, identity=None)
    snapshot = matches[0]
    text = snapshot.get("text")
    snapshot_version = snapshot.get("version")
    if snapshot_version != version or not isinstance(text, str) or not text.strip():
        raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "frozen role prompt snapshot invalid", role_key)
    return _FrozenRolePromptRef(version=version, identity=RolePromptIdentity(text=text, version=version))


def build_frozen_role_prompt_provider(
    dao: Any | None, *, role_catalog: RoleCatalogService | None = None
) -> FrozenRolePromptProvider:
    """生产冻结角色 Prompt 来源：只读受理时冻结的权威 manifest（不读运行期设置冒充）。

    - 内置角色有正文快照（受理时写入）：直接使用快照正文与冻结版本；
    - 内置角色无正文快照（旧 manifest / 比较组 manifest）：读当前设置值，但**必须**
      与冻结版本一致，否则显式失败——不以改后的正文冒充受理时快照；
    - 自定义角色：经 ``role_catalog.resolve`` 取当前定义，按冻结 ``role_version``
      校验（停用/版本漂移/缺失均显式失败）；未接线 ``role_catalog`` 时 fail-closed。
    """

    async def _provide(context: LeafExecutionContext) -> RolePromptIdentity:
        role_key = context.node.role_key
        source = _resolve_agent_dao(dao)
        if source is None:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE, "role prompt snapshot source unavailable", role_key
            )
        facts = await source.read_leaf_dispatch_facts(context.execution_id, context.round_id)
        manifest = await source.read_authoritative_manifest(
            user_scope=facts.user_scope, execution_id=context.execution_id
        )
        if not isinstance(manifest, str) or not manifest:
            raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "frozen manifest unavailable", role_key)
        ref = _frozen_role_prompt_ref(manifest, role_key)
        from utils.config.llm import RESEARCH_ROLE_KEYS

        if role_key in RESEARCH_ROLE_KEYS:
            # 正文快照只对内置角色成立；无快照时读设置值并核对冻结版本。
            if ref.identity is not None:
                return ref.identity
            from utils.thread_pool import TaskType, ThreadPoolManager

            current = await ThreadPoolManager().run_async(TaskType.IO, _read_saved_role_prompt, role_key)
            if current.version != ref.version:
                raise AgentServiceError(
                    AgentErrorCode.CONFIG_UNAVAILABLE,
                    f"role prompt version changed after acceptance: {current.version} != {ref.version}",
                    role_key,
                )
            return RolePromptIdentity(text=current.text, version=ref.version)

        # 自定义角色：冻结定义来自角色目录（async-native 读取，不套线程池）。
        if role_catalog is None:
            raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "role catalog unavailable", role_key)
        definition = await role_catalog.resolve(role_key)
        if definition is None:
            raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "custom role definition missing", role_key)
        return _read_saved_role_prompt(role_key, definition=definition, expected_version=ref.version)

    return _provide


#: 冻结深度复核开关提供者：只读受理时冻结的 manifest，返回是否多一轮自查。
FrozenDeepReviewProvider = Callable[["LeafExecutionContext", "LeafAttributionFacts"], Awaitable[bool]]


def _frozen_deep_review(manifest_payload: str) -> bool:
    """从冻结 manifest 解析深度复核开关。

    缺省键 = 未开启（旧 manifest 向后兼容）；显式 ``true`` 才开启；非布尔值视为
    不可核验，按未开启处理并记录类型（fail-closed：不因损坏载荷多花一轮费用）。
    """

    try:
        manifest = decode_json_doc(manifest_payload)
    except Exception:  # 非规范字节按不可用处理，不猜语义（R21）
        logger.warning("[LeafAgent] frozen manifest unreadable for deep review; treating as disabled")
        return False
    if not isinstance(manifest, Mapping):
        logger.warning("[LeafAgent] frozen manifest not an object for deep review; treating as disabled")
        return False
    value = _manifest_section(manifest).get(DEEP_REVIEW_KEY)
    if value is None:
        return False
    if not isinstance(value, bool):
        logger.warning("[LeafAgent] frozen deep review flag is not a bool; treating as disabled")
        return False
    return value


def build_frozen_deep_review_provider(dao: Any | None) -> FrozenDeepReviewProvider:
    """生产冻结深度复核来源：只读受理时冻结的权威 manifest（不读运行期设置冒充）。

    读取失败由 :func:`run_leaf_agent` 收敛为「未开启」并告警；生产路径上角色
    Prompt 同一 manifest 不可读也会显式失败，故不会以默认设置继续。
    """

    async def _provide(context: LeafExecutionContext, facts: LeafAttributionFacts) -> bool:
        source = _resolve_agent_dao(dao)
        if source is None:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE, "frozen manifest source unavailable", context.node.role_key
            )
        manifest = await source.read_authoritative_manifest(
            user_scope=facts.user_scope, execution_id=context.execution_id
        )
        if not isinstance(manifest, str) or not manifest:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE, "frozen manifest unavailable", context.node.role_key
            )
        return _frozen_deep_review(manifest)

    return _provide


@dataclass(slots=True)
class FrozenSkillSession:
    """已核验冻结 Skill 的原生能力与临时只读视图（运行结束即清理）。"""

    capability: Any
    view_root: Path
    names: tuple[str, ...]

    async def aclose(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.view_root, True)


#: 冻结 Skill 能力提供者：只读 manifest 的 ``skill_refs``，核验后装配原生 ``Skills``。
FrozenSkillProvider = Callable[["LeafExecutionContext", "LeafAttributionFacts"], Awaitable[FrozenSkillSession | None]]


def _frozen_skill_refs(manifest_payload: str) -> tuple[SkillVersionRef, ...]:
    """解析冻结 manifest 的 Skill 版本引用；格式不自洽即抛错（不猜、不降级）。"""

    manifest = decode_json_doc(manifest_payload)
    if not isinstance(manifest, Mapping):
        raise ValueError("frozen manifest is not an object")
    raw = _manifest_section(manifest).get(_SKILL_REFS_KEY)
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("frozen skill_refs is not a list")
    refs: list[SkillVersionRef] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("frozen skill ref is not [skill_id, version]")
        skill_id, version = item
        if not isinstance(skill_id, str) or not skill_id:
            raise ValueError("frozen skill id is invalid")
        if isinstance(version, bool) or not isinstance(version, (str, int)):
            raise ValueError("frozen skill version is invalid")
        try:
            ref = SkillVersionRef(skill_id=skill_id, version=int(version))
        except (TypeError, ValueError) as exc:
            raise ValueError("frozen skill version is invalid") from exc
        refs.append(ref)
    if len({ref.stable_key() for ref in refs}) != len(refs):
        raise ValueError("frozen skill refs contain duplicates")
    return tuple(refs)


def _materialize_skill_session(store: ManagedSkillStore, refs: Sequence[SkillVersionRef]) -> FrozenSkillSession:
    """核验每个冻结版本并生成只读视图，供原生 ``Skills`` 按技能名发现。

    ``ManagedSkillStore`` 目录名是稳定 hash + 版本号，而原生 API 要求技能目录名
    等于 frontmatter ``name``；故在系统临时目录生成仅含已核验 ``SKILL.md`` 的
    只读视图（运行结束删除），不修改 store 布局。
    """

    verified: list[tuple[Path, SkillManifest]] = [store.read_verified_version(ref) for ref in refs]
    names = [manifest.name for _, manifest in verified]
    if len(set(names)) != len(names):
        raise ValueError("frozen skills contain duplicate names")
    # OPT-03a：第三方导入的 ``SKILL.md`` 属不可信文本。原生 ``Skills(scanner=...)``
    # 命中威胁时只发 ``UserWarning`` 并**静默剔除**该技能，这会违背本项目「受理
    # manifest 冻结的技能缺任一即零外发失败」契约，故先逐份显式扫描，命中即
    # fail-closed（上层映射 ``LEAF_SKILL_UNAVAILABLE``），绝不静默少挂一个技能。
    scanner = build_artifact_scanner()
    for directory, manifest in verified:
        scan = scanner.scan((directory / "SKILL.md").read_text(encoding="utf-8"), source=manifest.name)
        if scan.flagged:
            raise ValueError(f"frozen skill flagged by artifact scanner: {manifest.name}")
    view_root = Path(tempfile.mkdtemp(prefix="qtrading-skill-view-"))
    try:
        for directory, manifest in verified:
            target = view_root / manifest.name
            target.mkdir()
            shutil.copyfile(directory / "SKILL.md", target / "SKILL.md")
        from pydantic_ai.workspaces import (
            AuthorityWorkspace,
            LocalWorkspaceBackend,
            WindowsWorkspaceBackend,
            Workspace,
        )
        from pydantic_ai_harness.skills import Skills

        # 原生 LocalWorkspaceBackend 在 POSIX 才允许；Windows 桌面使用官方 Windows 实现。
        backend = WindowsWorkspaceBackend(view_root) if sys.platform == "win32" else LocalWorkspaceBackend(view_root)
        # OPT-03a：第三方技能目录标为 ``'user'`` 权威——框架把技能目录与正文包进
        # ``<pyai:data>`` 数据帧发送（``load_skill`` 正文只做用户文件归属的数据块），
        # 绝不冒充系统/操作者指令（F12 协议级闭环）。
        capability = Skills(
            ".",
            include=set(names),
            workspace=AuthorityWorkspace(Workspace(backend), authority="user"),
            scanner=scanner,
            missing_directories="error",
            duplicate_names="error",
            unknown_names="error",
            read_files=False,
        )
    except BaseException:
        shutil.rmtree(view_root, ignore_errors=True)
        raise
    return FrozenSkillSession(capability=capability, view_root=view_root, names=tuple(names))


def build_frozen_skill_provider(dao: Any | None, store: ManagedSkillStore | None) -> FrozenSkillProvider:
    """生产冻结 Skill 来源：读受理 manifest → digest 核验 → 原生 Skills（失败零外发）。"""

    async def _provide(context: LeafExecutionContext, facts: LeafAttributionFacts) -> FrozenSkillSession | None:
        source = _resolve_agent_dao(dao)
        if source is None:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE, "frozen manifest source unavailable", context.node.role_key
            )
        manifest = await source.read_authoritative_manifest(
            user_scope=facts.user_scope, execution_id=context.execution_id
        )
        if not isinstance(manifest, str) or not manifest:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE, "frozen manifest unavailable", context.node.role_key
            )
        refs = _frozen_skill_refs(manifest)
        if not refs:
            return None
        if store is None:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE, "managed skill store unavailable", context.node.role_key
            )
        session = await asyncio.to_thread(_materialize_skill_session, store, refs)
        try:
            # 原生目录发现/解析前置核验：不可加载即失败，不把问题留到外发之后。
            await session.capability.load()
        except BaseException:
            await session.aclose()
            raise
        return session

    return _provide


def _read_saved_role_prompt(
    role_key: str,
    *,
    definition: RoleDefinition | None = None,
    expected_version: str | None = None,
) -> RolePromptIdentity:
    """读角色 Prompt：预置角色读设置页保存值，自定义角色取冻结定义正文。

    预置角色（``main`` / ``sub``）走原逻辑：默认正文 + 用户追加，缺键按默认，
    不伪造内容。自定义角色必须传入冻结定义 ``definition``，且状态为 ``active``、
    版本与 ``expected_version``（调用方冻结的 ``role_version``，若可拿到）一致，
    否则按 ``CONFIG_UNAVAILABLE`` 显式失败——不回落预置正文、不读设置页。

    追加中的占位符（如 ``{company}``）在叶内**不**替换：叶没有对应真实取数上下文，
    替换即伪造取值；设置页的变量预览仅用于核对。
    """

    from utils.config.llm import RESEARCH_ROLE_KEYS, read_research_role_prompt

    if role_key not in RESEARCH_ROLE_KEYS:
        if definition is None:
            raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "custom role definition missing", role_key)
        identity = f"{role_key}@{definition.role_version}"
        if definition.status != "active":
            raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "custom role definition not active", identity)
        if expected_version is not None and definition.role_version != expected_version:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE, "custom role definition version mismatch", identity
            )
        if definition.role_id != role_key:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE,
                f"custom role definition role_id mismatch: {role_key} vs {definition.role_id}",
                identity,
            )
        return RolePromptIdentity(text=definition.prompt_body, version=definition.role_version)

    text, version = read_research_role_prompt(role_key)
    return RolePromptIdentity(text=text, version=version)


@dataclass(frozen=True, slots=True)
class LeafAgentDeps:
    """叶运行的纯引用依赖（边界能力经 ``RunContext.deps`` 取 user_scope/execution_id）。

    ``unknown_operation_refs`` 为工具派发后「后效未知」的 operation 收集器（I15）：
    由真实工具函数写入、叶终态汇总时读取；不重试、不把未知伪装成失败/成功。
    """

    user_scope: str
    execution_id: str
    session_id: str
    round_id: str
    node_id: str
    unknown_operation_refs: list[str] = field(default_factory=list, compare=False, repr=False)
    #: A-5a/C-1：本轮成功只读工具产出的证据文本（护栏据此允许引用工具结果）。
    evidence: EvidenceCollector = field(default_factory=EvidenceCollector, compare=False, repr=False)
    #: OPT-03b：外部非结构化文本工具命中的注入嫌疑标记（稳定、去重前原样收集），
    #: 终态落 ``data_warnings``（R21：已知不可信信号不得在持久化边界丢弃）。
    security_warnings: list[str] = field(default_factory=list, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class LeafAttributionFacts:
    """叶成果的权威归属事实（来自 ``AgentDao.read_leaf_dispatch_facts``）。"""

    user_scope: str
    session_id: str
    input_revision: int


class LeafAttributionReader(Protocol):
    """归属事实只读端口（生产为 ``AgentDao``）。"""

    async def read(self, execution_id: str, round_id: str) -> LeafAttributionFacts: ...


class LeafResultStore(Protocol):
    """成果可靠保存端口（生产为 ``AgentDao.save_research_result``）。"""

    async def save_research_result(self, draft: ResearchResultDraft) -> ResearchResult: ...


class DaoLeafAttributionReader:
    """``AgentDao.read_leaf_dispatch_facts`` 的端口适配（不新增 DAO 方法）。"""

    def __init__(self, dao: Any) -> None:
        self._dao = dao

    async def read(self, execution_id: str, round_id: str) -> LeafAttributionFacts:
        facts = await self._dao.read_leaf_dispatch_facts(execution_id, round_id)
        return LeafAttributionFacts(
            user_scope=facts.user_scope,
            session_id=facts.session_id,
            input_revision=int(facts.input_revision),
        )


class DaoLeafResultStore:
    """``AgentDao.save_research_result`` 的端口适配（保存事实由 DAO 核定）。"""

    def __init__(self, dao: Any) -> None:
        self._dao = dao

    async def save_research_result(self, draft: ResearchResultDraft) -> ResearchResult:
        return cast(ResearchResult, await self._dao.save_research_result(draft))


def _leaf_instructions(context: LeafExecutionContext, prompt: RolePromptIdentity) -> str:
    """叶指令：设置页已保存的角色 Prompt（默认 + 追加）+ 本节点冻结身份。

    不再使用与本设置无关的内置指令旁路：角色正文/追加只从单一来源（设置页保存值）
    读取，并在运行装配时冻结；节点身份（role_key / target）只补充本节点事实。
    """

    return f"{prompt.text}\n节点角色：{context.node.role_key}；节点目标：{context.node.target}"


async def _resolve_role_prompt(
    context: LeafExecutionContext,
    reader: RolePromptReader | None,
    frozen_provider: FrozenRolePromptProvider | None,
) -> RolePromptIdentity:
    """按节点冻结角色解析并冻结本次运行的 Prompt（同步配置读取经 IO 线程池，R16）。

    优先级：显式 ``reader``（装配/测试注入）→ 受理冻结 manifest 提供者 → 末路
    读设置页。生产 ``build_leaf_agent_runner`` 总会接线冻结提供者；末路仅为
    ``run_leaf_agent`` 直调（测试/排障）保留，缺失或版本不一致时显式失败，
    不静默降级为子角色正文。
    """

    role_key = context.node.role_key
    if reader is not None:
        return reader(role_key)
    if frozen_provider is not None:
        return await frozen_provider(context)
    from utils.thread_pool import TaskType, ThreadPoolManager

    return await ThreadPoolManager().run_async(TaskType.IO, _read_saved_role_prompt, role_key)


def _leaf_prompt(context: LeafExecutionContext, predecessor_summaries: tuple[str, ...] = ()) -> str:
    """叶用户提示：节点目标 + 已核定前置成果摘要（不注入未获历史或无关会话）。"""

    prompt = f"请完成研究节点目标：{context.node.target}"
    if predecessor_summaries:
        prompt += "\n\n已核定的前置成果摘要：\n" + "\n".join(predecessor_summaries)
    return prompt


def _split_artifact_ref(artifact_ref: str) -> tuple[str, int]:
    """``artifact_id@version`` → 精确身份；形状不符即拒绝（不猜版本）。"""

    artifact_id, _, version_text = artifact_ref.partition("@")
    if not artifact_id or not version_text.isdigit():
        raise ValueError("predecessor artifact ref is not 'artifact_id@version'")
    return artifact_id, int(version_text)


async def _read_predecessor_artifacts(
    dao: Any, context: LeafExecutionContext, facts: LeafAttributionFacts
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """读取并核对本轮前置成果（同名轮次/同输入版/有可交接内容）。

    任一前置不可读、跨执行/轮次/会话、输入版不一致，或既无 ``summary`` /
    ``key_points`` 又无可读正文即抛错——叶零外发（不以后继无前置成果的猜测继续，
    R21）。返回 ``(引用表, 摘要表)``。

    交接优先级（A-3）：``summary`` + 载荷 ``key_points``；两者都缺失的存量旧成果
    有界回退正文前 :data:`PREDECESSOR_BODY_FALLBACK_CHARS` 字并显式标注截断。
    只交摘要/要点（正文为空或不可读）的上游成果对下游仍可用，不因正文缺失误判
    整叶不可用。
    """

    refs: list[str] = []
    summaries: list[str] = []
    for node_id, artifact_ref in context.predecessor_artifacts:
        artifact_id, artifact_version = _split_artifact_ref(artifact_ref)
        read = await dao.read_artifact(
            ArtifactReadQuery(
                artifact_id=artifact_id,
                artifact_version=artifact_version,
                execution_id=context.execution_id,
                round_id=context.round_id,
            ),
            user_scope=facts.user_scope,
        )
        summary_available = isinstance(getattr(read, "summary", None), str) and bool(read.summary)
        key_points_available = bool(_predecessor_key_points(getattr(read, "result_payload", None)))
        if (
            read.session_id != facts.session_id
            or read.execution_id != context.execution_id
            or read.round_id != context.round_id
            or read.input_revision != facts.input_revision
            or (not read.body_available and not (summary_available or key_points_available))
        ):
            raise ValueError(f"predecessor artifact unavailable for node {node_id}")
        refs.append(artifact_ref)
        summaries.extend(_predecessor_summary_lines(node_id, read))
    return tuple(refs), tuple(summaries)


#: 旧成果（无 ``summary`` / ``key_points``）正文回退上限：有界，且须标注截断。
PREDECESSOR_BODY_FALLBACK_CHARS: Final[int] = 1500


def _predecessor_key_points(result_payload: object) -> tuple[str, ...]:
    """从成果载荷 ``output.key_points`` 取上游要点（坏载荷按无要点处理，不臆造）。"""

    if not isinstance(result_payload, str):
        return ()
    try:
        payload = decode_json_doc(result_payload)
    except ValueError:
        return ()
    if not isinstance(payload, dict):
        return ()
    output = payload.get("output")
    if not isinstance(output, dict):
        return ()
    raw = output.get("key_points")
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in raw if isinstance(item, str) and item)


def _predecessor_summary_lines(node_id: str, read: Any) -> tuple[str, ...]:
    """单个前置成果的交接文本：摘要 + 要点，旧成果有界回退正文（标注截断）。"""

    lines: list[str] = []
    summary = getattr(read, "summary", None)
    if isinstance(summary, str) and summary:
        lines.append(f"[{node_id}] {summary}")
    key_points = _predecessor_key_points(getattr(read, "result_payload", None))
    if key_points:
        lines.append(f"[{node_id}] 关键要点：" + "；".join(key_points))
    if lines:
        return tuple(lines)
    body = getattr(read, "body_text", None)
    if not isinstance(body, str):
        body = ""
    excerpt = body[:PREDECESSOR_BODY_FALLBACK_CHARS]
    truncated = len(body) > PREDECESSOR_BODY_FALLBACK_CHARS or getattr(read, "next_cursor", None) is not None
    suffix = f"（正文已截断，仅前 {PREDECESSOR_BODY_FALLBACK_CHARS} 字）" if truncated else ""
    return (f"[{node_id}] {excerpt}{suffix}",)


def _actual_model_ref(result: Any) -> str | None:
    """从运行消息中取真实模型名（最后一个非空 ``ModelResponse.model_name``）。"""

    for message in reversed(result.all_messages()):
        if not isinstance(message, ModelResponse):
            continue
        model_name = message.model_name
        if isinstance(model_name, str) and model_name:
            return model_name
    return None


def _final_response_complete(result: Any) -> bool:
    """最终 ``ModelResponse`` 是否声明 ``state == 'complete'``（B6 / R21）。

    流早退（``incomplete``）/ 取消（``interrupted``）/ 挂起（``suspended``）不得
    当作完成回合落库半截成果；无 ``ModelResponse`` 亦视为未确认完成。
    """

    for message in reversed(result.all_messages()):
        if isinstance(message, ModelResponse):
            return getattr(message, "state", None) == "complete"
    return False


def _leaf_usage_limits() -> UsageLimits:
    """叶运行预算（2.77.0 #14154）：子运行请求计入同一限制，故预留描述子请求配额。

    C-2：设置页配置了「单次研究费用上限」时叠加美元 ``cost_limit``；未配置为
    ``None``（不限制），由 ``WrapUpAtLimits`` 在逼近上限时要求模型先收尾。
    """

    return UsageLimits(
        request_limit=MAX_TOOL_ROUNDS + 4,
        tool_calls_limit=MAX_TOOL_ROUNDS,
        cost_limit=research_cost_limit_usd(),
    )


def _leaf_wrap_up_timeout_margin(binding: LeafModelBinding) -> float:
    """收尾余量：绑定剩余期限的 10%，封顶 15s；期限不可核验/已耗尽取 0（不提前收尾）。

    由 ``LeafBudgetWrapUp`` 逐请求消费：剩余期限进入该余量即把请求变成最后一次，
    抢救 ``partial`` 成果。2.80.0 起摘要与收尾请求提前计入预算，余量须按真实期限
    给出，避免收尾机会被摘要请求吃光（ERR-11e）。
    """

    try:
        remaining = require_leaf_turn_timeout(binding)
    except (LeafDeadlineUnavailableError, LeafDeadlineExhaustedError):
        return 0.0
    return min(LEAF_WRAP_UP_MARGIN_MAX_SECONDS, remaining * LEAF_WRAP_UP_MARGIN_RATIO)


def _authorized_connection_id(binding: LeafModelBinding) -> str | None:
    """冻结绑定里的真实授权连接（资料许可绑定的 connection_id）；无则 ``None``。"""

    consent = binding.binding.get("data_consent")
    if not isinstance(consent, Mapping):
        return None
    value = consent.get("connection_id")
    return value if isinstance(value, str) and value else None


def _leaf_model_supports_tools(profile: Mapping[str, Any] | None) -> bool:
    """冻结 Profile 是否显式声明函数工具能力（未声明按支持处理，与输出方式同源）。"""

    return not (isinstance(profile, Mapping) and profile.get("supports_tools") is False)


def _event_stream_handler(
    on_event: LeafEventHandler | None,
    *,
    session_id: str | None,
    execution_id: str,
    node_id: str,
) -> EventStreamHandler[LeafAgentDeps]:
    """公开事件回调装配：与主回合共用 ``SdkStreamProjector``（单一映射事实源）。

    回调只具观察语义：失败不得改变模型回合与成果事实；异常隔离与
    ``CancelledError`` 传播由共享处理器承担（R2）。被重试取代的旧 attempt 分片
    丢弃、新 attempt 首帧发 ``reset``、输出工具（``tool_kind='output'``）与普通
    工具隔离、压缩前后条数，均复用共享投影规则，不再在本模块重复实现。
    事件同时携带会话/执行/节点路由事实（仅展示，不参与执行与结算）。
    ``on_event`` 为 ``None``（UI 未订阅）时仍挂同一个处理器：只落缓存健康日志，
    保证 ``WarnOnCacheBusts`` 事件不断档（BUG-06b）。
    """

    sequence = 0

    def _route(event: SessionStreamEvent) -> object:
        nonlocal sequence
        if on_event is None:
            return None
        sequence += 1
        return on_event(
            LeafStreamEvent(
                kind=cast(LeafStreamEventKind, event.kind),
                sequence=sequence,
                text_delta=event.text_delta,
                tool_name=event.tool_name,
                compaction_reason=event.compaction_reason,
                compaction_handler=event.compaction_handler,
                messages_before=event.messages_before,
                messages_after=event.messages_after,
                tokens_before=event.tokens_before,
                session_id=session_id,
                execution_id=execution_id,
                node_id=node_id,
            )
        )

    return build_sdk_event_stream_handler(_route)


def _failed(context: LeafExecutionContext, code: str) -> NodeOutcome:
    """叶失败终态（不写成果、不伪造 complete）。"""

    return NodeOutcome(node_id=context.node.node_id, state="failed", error_code=code)


def _is_confirmed_result(saved: object, draft: ResearchResultDraft) -> bool:
    """保存确认：已保存成果须报告 ``final_output_saved`` 且身份与本叶草稿逐项一致。

    身份核对按原成果稳定身份（同用户域/执行/轮/节点/输入版/输入指纹），避免把
    他叶成果或旧输入版的成果当成本叶成果（R21）。
    """

    return (
        isinstance(saved, ResearchResult)
        and saved.final_output_saved is True
        and saved.user_scope == draft.user_scope
        and saved.execution_id == draft.execution_id
        and saved.round_id == draft.round_id
        and saved.node_id == draft.node_id
        and saved.input_revision == draft.input_revision
        and saved.actual_input_digest == draft.actual_input_digest
    )


async def _lookup_saved_result(store: LeafResultStore, draft: ResearchResultDraft) -> ResearchResult | None:
    """提交确认丢失后按原成果身份查回（同身份同摘要幂等重放，零新版本）。

    ``save_research_result`` 以 ``(user_scope, execution, round, node, result_kind)``
    派生稳定成果身份并按 ``result_digest`` 幂等：原事务已提交时返回原成果版本
    （不新增版本、不重复写事件）；原事务确未提交时补写本次成果（仍只有一行，
    不产生重复成果）。以同一 draft 重放即「按原成果身份查回」，不重跑模型。
    返回 ``None`` = 无法证明（重放再次异常或返回未确认/身份不符）。
    """

    try:
        saved = await store.save_research_result(draft)
    except asyncio.CancelledError:
        raise
    except AgentServiceError as e:
        logger.warning(
            "[LeafAgent] research result identity lookup rejected: %s (execution=%s node=%s)",
            e.code.value,
            draft.execution_id,
            draft.node_id,
        )
        return None
    except Exception as e:
        logger.warning(
            "[LeafAgent] research result identity lookup failed: %s (execution=%s node=%s)",
            type(e).__name__,
            draft.execution_id,
            draft.node_id,
        )
        return None
    if not _is_confirmed_result(saved, draft):
        return None
    return saved


def _resolve_agent_dao(dao: Any | None) -> Any | None:
    """未显式注入时惰性取共享 ``CacheManager().agent_dao``（不新建引擎）。"""

    if dao is not None:
        return dao
    from data.cache.cache_manager import CacheManager

    return getattr(CacheManager(), "agent_dao", None)


class LeafQuestionDecisionWriter(Protocol):
    """叶内追问决定写入端口（生产实现为 ``AgentDao``；测试注入替身）。"""

    async def save_leaf_question_decision(self, request: SaveLeafQuestionDecisionRequest) -> Any: ...


def _leaf_question_text(request: AskUserRequest) -> str:
    """把原生问题投影为可落库纯文本（头部 + 正文 + 选项），不裁剪语义。"""

    lines: list[str] = []
    for question in request.questions:
        lines.append(f"{question.header}: {question.question}")
        options = " / ".join(option.label for option in question.options)
        if options:
            lines.append(f"  可选: {options}")
    return "\n".join(lines)


def _leaf_token_answerer(
    dao: LeafQuestionDecisionWriter, binding: LeafModelBinding
) -> Callable[[RunContext[LeafAgentDeps], AskUserRequest, str], Coroutine[Any, Any, AskUserResponse | None]]:
    """C1 令牌答主：落库叶内追问并返回 ``None``，由 ``deliver_answer`` 唤醒等待者。

    作用域一律取 ``RunContext.deps``（缺失即 fail-closed，不猜归属）；有效期取
    ``min(5 分钟, 叶剩余期限)``，与 ``AskUser.timeout`` 同源，避免悬空提问超出叶预算。
    """

    async def answerer(ctx: RunContext[LeafAgentDeps], request: AskUserRequest, token: str) -> AskUserResponse | None:
        deps = getattr(ctx, "deps", None)
        user_scope = getattr(deps, "user_scope", None)
        session_id = getattr(deps, "session_id", None)
        execution_id = getattr(deps, "execution_id", None)
        round_id = getattr(deps, "round_id", None)
        node_id = getattr(deps, "node_id", None)
        if not (
            isinstance(user_scope, str)
            and user_scope
            and isinstance(session_id, str)
            and session_id
            and isinstance(execution_id, str)
            and execution_id
            and isinstance(round_id, str)
            and round_id
            and isinstance(node_id, str)
            and node_id
        ):
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID,
                "leaf question scope unavailable",
                "leaf_question",
            )
        ttl = min(LEAF_ASK_USER_MAX_TIMEOUT_SECONDS, require_leaf_turn_timeout(binding))
        # 等用户澄清不是叶计算时间：发令牌即按本次等待的上界（TTL）顺延预算，答复早到
        # 只是少顺延（保守上界，不缩短既有预算）；重放时时钟重新按冻结期限建立。
        extend_current_leaf_budget(ttl)
        expires_at = (datetime.now(UTC) + timedelta(seconds=ttl)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        await dao.save_leaf_question_decision(
            SaveLeafQuestionDecisionRequest(
                user_scope=user_scope,
                session_id=session_id,
                execution_id=execution_id,
                round_id=round_id,
                node_id=node_id,
                decision_id=request.id,
                question_text=_leaf_question_text(request),
                impact=LEAF_QUESTION_IMPACT,
                resume_token=token,
                expires_at=expires_at,
                questions=tuple(
                    LeafQuestionSpec(
                        header=question.header,
                        question=question.question,
                        options=tuple(option.label for option in question.options),
                        multi_select=bool(question.multi_select),
                    )
                    for question in request.questions
                ),
            )
        )
        logger.debug(
            "[LeafAgent] leaf question recorded (decision=%s execution=%s node=%s)",
            request.id,
            execution_id,
            node_id,
        )
        return None

    return answerer


def build_leaf_ask_user(dao: LeafQuestionDecisionWriter, binding: LeafModelBinding) -> AskUser[LeafAgentDeps]:
    """装配叶内澄清：原生 ``AskUser`` + 令牌答主，等待上限取叶剩余期限。

    Raises:
        LeafDeadlineUnavailableError / LeafDeadlineExhaustedError: 期限不可核验或
            已耗尽（调用方按既有失败码收敛，零模型外发）。
    """

    timeout = min(LEAF_ASK_USER_MAX_TIMEOUT_SECONDS, require_leaf_turn_timeout(binding))
    # 原生 ``TokenAnswerer`` 的返回注解是 ``types.CoroutineType``；异步函数在运行期
    # 满足该协议（SDK 按「3 个必填位置参数」识别令牌形态），仅在类型层收敛一次。
    answerer = cast(Any, _leaf_token_answerer(dao, binding))
    return AskUser(answerer=answerer, timeout=timeout)


async def run_leaf_agent(
    model: GatewayModel,
    context: LeafExecutionContext,
    binding: LeafModelBinding,
    *,
    dao: Any,
    result_kind: str = LEAF_RESULT_KIND,
    tool_runtime_factory: ToolRuntimeFactory | None = None,
    builtin_read_provider: Any | None = None,
    role_prompt_reader: RolePromptReader | None = None,
    frozen_role_prompt_provider: FrozenRolePromptProvider | None = None,
    on_event: LeafEventHandler | None = None,
    deep_review: bool = False,
    frozen_deep_review_provider: FrozenDeepReviewProvider | None = None,
    frozen_skill_provider: FrozenSkillProvider | None = None,
    memory_services: Any | None = None,
) -> NodeOutcome:
    """执行一次叶 Agent 回合并保存成果；失败如实返回 ``failed``（R21）。

    ``tool_runtime_factory=None`` 保持无工具单轮（第 2 项已验证行为）；显式注入时
    在归属事实可知后构造 runtime，并走 Deferred 工具循环。``role_prompt_reader``
    与 ``frozen_role_prompt_provider`` 缺省时读设置页已保存的角色 Prompt
    （默认正文 + 追加），读不到即失败不放行；生产装配接线前者为受理冻结 manifest。
    ``frozen_deep_review_provider`` 提供受理时冻结的深度复核开关，不可核验即按
    未开启处理（不因损坏载荷额外外发自查回合）。

    期限：每个模型回合的 ``ModelSettings['timeout']`` 由模型桥逐请求从绑定预算
    （``require_leaf_turn_timeout``，人答等待经预算时钟顺延）派生，叶不设 run 级
    timeout；剩余期限进入收尾余量时 ``LeafBudgetWrapUp`` 把该次请求变成最后一次，
    抢救已有的 ``partial`` 成果。期限不可核验 / 已耗尽即零外发失败，不以默认预算
    继续（R21）。
    ``on_event`` 为受治理公开事件回调（观察语义，异常隔离）；提供时经 SDK 真实
    流路径驱动，截断（无 finish 确认）或收尾未核按协议失败收敛，不保存成果。
    """

    digest = context.input_digest
    if digest is None or not is_digest(digest):
        logger.warning(
            "[LeafAgent] input digest missing, leaf fails without save (execution=%s round=%s node=%s)",
            context.execution_id,
            context.round_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_INPUT_DIGEST_MISSING)

    try:
        require_leaf_turn_timeout(binding)
    except LeafDeadlineUnavailableError:
        logger.warning(
            "[LeafAgent] binding deadline unavailable, leaf fails without outbound (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_TIMEOUT_UNAVAILABLE)
    except LeafDeadlineExhaustedError:
        logger.warning(
            "[LeafAgent] binding deadline exhausted, leaf fails without outbound (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_DEADLINE_EXHAUSTED)

    try:
        role_prompt = await _resolve_role_prompt(context, role_prompt_reader, frozen_role_prompt_provider)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(
            "[LeafAgent] role prompt unavailable: %s (execution=%s round=%s node=%s)",
            type(e).__name__,
            context.execution_id,
            context.round_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_ROLE_PROMPT_UNAVAILABLE)
    if not role_prompt.text.strip():
        logger.warning(
            "[LeafAgent] role prompt empty, leaf fails without outbound (execution=%s round=%s node=%s)",
            context.execution_id,
            context.round_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_ROLE_PROMPT_UNAVAILABLE)
    logger.debug(
        "[LeafAgent] role prompt frozen (role=%s version=%s execution=%s node=%s)",
        context.node.role_key,
        role_prompt.version,
        context.execution_id,
        context.node.node_id,
    )

    try:
        facts = await DaoLeafAttributionReader(dao).read(context.execution_id, context.round_id)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(
            "[LeafAgent] attribution facts unavailable: %s (execution=%s round=%s node=%s)",
            type(e).__name__,
            context.execution_id,
            context.round_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_ATTRIBUTION_UNAVAILABLE)

    # 应用轮次核对：父冻结的输入版必须与权威事实一致（不一致 = 旧载荷/错轮次）。
    if context.input_revision is None:
        logger.warning(
            "[LeafAgent] binding input revision missing, leaf fails without outbound (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_BINDING_REVISION_UNAVAILABLE)
    if facts.input_revision != context.input_revision:
        logger.warning(
            "[LeafAgent] binding input revision stale, leaf fails without outbound (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_BINDING_REVISION_STALE)

    if frozen_deep_review_provider is not None:
        # 深度复核开关随首问冻结：只认受理时写入的 manifest 值，不被运行期设置改写。
        try:
            deep_review = await frozen_deep_review_provider(context, facts)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # 不可核验时按未开启处理（fail-closed：不因损坏载荷多外发一轮自查）。
            logger.warning(
                "[LeafAgent] frozen deep review unavailable, treating as disabled: %s (execution=%s node=%s)",
                type(e).__name__,
                context.execution_id,
                context.node.node_id,
            )
            deep_review = False

    skill_session: FrozenSkillSession | None = None
    if frozen_skill_provider is not None:
        # 冻结 Skill：只认受理时选中的版本；digest/目录不可核验即零外发失败。
        try:
            skill_session = await frozen_skill_provider(context, facts)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "[LeafAgent] frozen skills unavailable, leaf fails without outbound: %s (execution=%s node=%s)",
                type(e).__name__,
                context.execution_id,
                context.node.node_id,
            )
            return _failed(context, LEAF_SKILL_UNAVAILABLE)

    try:
        parent_artifact_refs, predecessor_summaries = await _read_predecessor_artifacts(dao, context, facts)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(
            "[LeafAgent] predecessor artifacts unavailable: %s (execution=%s node=%s)",
            type(e).__name__,
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_PREDECESSOR_ARTIFACT_UNAVAILABLE)

    scope = ToolRunScope(
        user_scope=facts.user_scope,
        session_id=facts.session_id,
        execution_id=context.execution_id,
        round_id=context.round_id,
        node_id=context.node.node_id,
    )
    tool_runtime = None
    if tool_runtime_factory is not None:
        try:
            candidate = tool_runtime_factory(scope)
            # 多服务装配需读取冻结 manifest，工厂可为协程；单服务/测试替身保持同步。
            tool_runtime = await candidate if inspect.isawaitable(candidate) else candidate
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "[LeafAgent] tool runtime setup failed: %s (execution=%s node=%s)",
                type(e).__name__,
                context.execution_id,
                context.node.node_id,
            )
            return _failed(context, LEAF_TOOL_SETUP_FAILED)
    # BRK-02：2.81.0 起 ``supports_tools=False`` 对任何非空函数工具出站前直抛
    # ``ModelFeatureUnsupportedError(feature='function_tools')``。显式勾选 MCP 服务
    # 即需要函数工具，此处零外发失败并引导换连接；未勾选时按纯文本资料模式运行。
    supports_tools = _leaf_model_supports_tools(binding.profile)
    if not supports_tools and tool_runtime is not None:
        logger.warning(
            "[LeafAgent] function tools unsupported by model profile but MCP services selected, "
            "zero outbound (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_FEATURE_UNSUPPORTED)
    if not supports_tools and (
        context.node.source_refs or set(context.node.capabilities) & set(BUILTIN_READ_TOOL_NAMES)
    ):
        # 无工具叶的用户提示只含节点目标与前置摘要，**不含任何资料正文**：剥掉内置
        # 只读工具强跑携带资料/要求查数的节点等于让模型盲写幻觉（R21/R24），零外发。
        logger.warning(
            "[LeafAgent] node needs scoped reads but model profile lacks function tools, "
            "zero outbound (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_FEATURE_UNSUPPORTED)
    mcp_tools = tool_runtime.build_tools() if (tool_runtime is not None and supports_tools) else ()
    # A-5c：MCP 工具 >12 时延迟加载超出部分；无频次遥测时按只读优先 + 名称确定性保留。
    mcp_tools, deferred_loading = apply_deferred_tool_loading(mcp_tools) if supports_tools else (mcp_tools, False)
    tools = mcp_tools
    if supports_tools and builtin_read_provider is not None:
        # A-5a：受控只读资料/标的工具（只读注解；标的范围与 PIT 截止日由提供者逐调用强制）。
        tools = (*build_builtin_read_tools(builtin_read_provider, mode=Mode.EXECUTE), *tools)
    # 长上下文压缩与窗口守门：严格按 2.77.0 真实钩子序正交装配（S3）。
    capabilities: tuple[AbstractCapability[Any], ...] = build_leaf_request_capabilities(
        dao,
        snapshot=binding.snapshot,
        scenario_id=AGENT_RESEARCH_SCENARIO_ID,
        connection_id=_authorized_connection_id(binding),
        model=model,
        summary_enabled=get_agent_research_summary_enabled(),
        summary_keep_messages=get_agent_research_summary_keep_messages(),
        summary_prompt=get_agent_research_summary_prompt(),
        thinking_policy=resolve_leaf_thinking_policy(
            binding.snapshot,
            scenario_id=AGENT_RESEARCH_SCENARIO_ID,
            connection_id=_authorized_connection_id(binding),
        ),
        tool_budget_total=MAX_TOOL_ROUNDS,
        supports_tools=supports_tools,
    )
    # BUG-01：叶不设 run 级 timeout，时间将尽时的收尾由预算时钟驱动（逐请求判定）。
    capabilities = (
        *capabilities,
        LeafBudgetWrapUp(binding=binding, margin_seconds=_leaf_wrap_up_timeout_margin(binding)),
    )
    if deferred_loading:
        # 延迟工具必须能被发现：中英混合检索函数替换默认 keywords_search。
        capabilities = (*capabilities, ToolSearch(strategy=zh_aware_tool_search))
    if supports_tools and tool_runtime is not None:
        # 原生审批闭环：工具声明 requires_approval，模型回合产出审批请求后由
        # handler 逐调用等待人答；批准后 SDK 执行真实工具并经元数据交接。
        capabilities = (*capabilities, HandleDeferredToolCalls(tool_runtime.handle_deferred_tool_calls))
    if supports_tools:
        try:
            # C1 叶内澄清：模型可向用户追问，答复经 deliver_answer → 原生 external event 唤醒。
            capabilities = (*capabilities, build_leaf_ask_user(dao, binding))
        except (LeafDeadlineUnavailableError, LeafDeadlineExhaustedError) as e:
            code = LEAF_TIMEOUT_UNAVAILABLE if isinstance(e, LeafDeadlineUnavailableError) else LEAF_DEADLINE_EXHAUSTED
            logger.warning(
                "[LeafAgent] leaf deadline unavailable for ask_user (%s; execution=%s node=%s)",
                code,
                context.execution_id,
                context.node.node_id,
            )
            return _failed(context, code)
    # C7 三层防注入：工具参数审查 + 成果输出清理（可选深度复核，缺省关闭）。
    capabilities = (*capabilities, *build_leaf_guardrails(deep_review=deep_review))
    # C3 跨会话记忆与历史召回：能力按用户域隔离；服务未接线即不挂（不伪造）。
    # BRK-02：这些能力都注册函数工具，``supports_tools=False`` 时整体不挂。
    if supports_tools and memory_services is not None:
        capabilities = (*capabilities, *memory_services.capabilities(facts.user_scope))
    if supports_tools and skill_session is not None:
        capabilities = (*capabilities, skill_session.capability)
    # C2 快慢模型会诊：仅在冻结绑定显式给出会诊连接时挂载（独立连接 + 独立 15 键
    # 资料上下文，执行器逐次原样 T-04 核权）；构建失败不挂载、不伪造第二个模型。
    if supports_tools and binding.advisor is not None:
        try:
            from services.agent_service.advisor_wiring import build_advisor, resolve_advisor_connection
            from services.agent_service.leaf_runtime import build_gateway_model

            advisor_model = build_gateway_model(
                context,
                binding.advisor,
                dao=dao,
                call_identity=f"{leaf_call_identity(context)}:advisor",
            )
            capabilities = (
                *capabilities,
                *build_advisor(
                    binding.snapshot,
                    scenario_id=AGENT_RESEARCH_SCENARIO_ID,
                    advisor_model=advisor_model,
                    max_uses=ADVISOR_MAX_USES,
                    # OPT-04：按会诊连接冻结的 adapter_options 决定提示缓存。
                    # 默认开（helper 返回 {"cache": True}）；连接显式关闭时返回 {}，
                    # 此时传 False（只删不增），不把「禁用」误当「未声明」交给供应商默认。
                    caching=resolve_prompt_cache_settings(
                        binding.snapshot,
                        scenario_id=AGENT_RESEARCH_SCENARIO_ID,
                        connection_id=resolve_advisor_connection(
                            binding.snapshot, scenario_id=AGENT_RESEARCH_SCENARIO_ID
                        ),
                    ).get("cache", False),
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "[LeafAgent] advisor wiring unavailable, not mounted: %s (execution=%s node=%s)",
                type(e).__name__,
                context.execution_id,
                context.node.node_id,
            )
    deps = LeafAgentDeps(
        user_scope=facts.user_scope,
        execution_id=context.execution_id,
        session_id=facts.session_id,
        round_id=context.round_id,
        node_id=context.node.node_id,
    )
    # C-1：引用闭包 = 冻结来源 ∪ 本轮工具证据；正文可经受控只读提供者读取。
    # input_revision 透传冻结输入修订，避免读到后续修订登记的来源（R24 邻域）。
    read_scope = BuiltinReadScope(
        user_scope=facts.user_scope,
        execution_id=context.execution_id,
        input_revision=facts.input_revision,
    )
    source_text_loader: Callable[[str], Awaitable[str | None]] | None = None
    reader = getattr(builtin_read_provider, "read_source_text", None)
    if callable(reader):

        async def _load_source_text(source_id: str) -> str | None:
            result = reader(read_scope, source_id)
            value = await result if inspect.isawaitable(result) else result
            return value if isinstance(value, str) else None

        source_text_loader = _load_source_text
    verifier = ResearchVerification(
        allowed_source_ids=frozenset(ref.source_id for ref in context.node.source_refs),
        evidence=deps.evidence,
        source_text=source_text_loader,
    )
    capabilities = (*capabilities, verifier.state_capability(), verifier.guardrail())
    if supports_tools and tools:
        # OPT-03b：外部非结构化文本（新闻 / 用户研报 / 第三方 MCP 结果）挂原生审计
        # 模式注入防护——命中只记稳定标记 + 脱敏日志，不剔除结果（不误杀正常研报），
        # 标记随成果落 ``data_warnings`` 供人工复核（R21）。
        security_warnings = deps.security_warnings

        def _record_injection_suspect(ctx: Any, call: Any, verdict: Any) -> None:
            marker = f"tool_injection_suspect:{call.tool_name}"
            if marker not in security_warnings:
                security_warnings.append(marker)
            # R9：只记工具名 / 风险级别 / 命中类别数，不落命中正文或模式片段。
            logger.warning(
                "[LeafAgent] external tool result flagged as prompt injection "
                "(tool=%s risk=%s detections=%d execution=%s node=%s)",
                call.tool_name,
                getattr(verdict, "risk_level", "unknown"),
                len(getattr(verdict, "detections", ()) or ()),
                context.execution_id,
                context.node.node_id,
            )

        # 覆盖面只取「外部非结构化文本」工具：新闻 / 用户研报资料 + 全部第三方 MCP
        # 工具；内置结构化只读工具（行情、财报、标的概览）不进审计，避免结构化数据
        # 里出现的普通文字被误判成注入而污染 ``data_warnings``。
        external_tool_names = tuple(
            tool.name
            for tool in tools
            if tool in mcp_tools or getattr(tool, "name", None) in _EXTERNAL_TEXT_BUILTIN_TOOLS
        )
        auditor = build_prompt_injection_auditor(tools=external_tool_names, on_detection=_record_injection_suspect)
        if auditor is not None:
            capabilities = (*capabilities, auditor)

    base_model_settings = resolve_prompt_cache_settings(
        binding.snapshot,
        scenario_id=AGENT_RESEARCH_SCENARIO_ID,
        connection_id=_authorized_connection_id(binding),
    )

    def _turn_model_settings() -> ModelSettings:
        """本回合设置：提示缓存默认开启（ERR-05）。

        不在这里写死 ``timeout``：模型桥每次请求经 ``default_timeout_provider``
        读取预算时钟剩余秒数，逐轮收紧并吸收人答/审批顺延（BUG-01 / ADR-0022 D2）。
        """

        return ModelSettings(**base_model_settings)

    # 无论 UI 是否订阅都挂事件流处理器：无订阅者时只落缓存健康日志（BUG-06b）。
    event_stream_handler = _event_stream_handler(
        on_event,
        session_id=facts.session_id,
        execution_id=context.execution_id,
        node_id=context.node.node_id,
    )
    # 持久执行：叶在 workflow 代码内运行，模型请求 / MCP IO 记为 DBOS step，工具审批、
    # 叶内追问与外部等待经持久事件跨进程恢复（ADR-0022）。事件流必须**能力级**绑定：
    # run 级 handler 在持久执行下只能等每个模型请求结束后重放事件，UI 会失去逐片流式。
    capabilities = (
        *capabilities,
        # OPT-02：模型回合 step 设为可抢占——恢复时被中断的模型调用直接取消重做，
        # 不必等旧调用自然结束；成果落库仍由外层 workflow 记录保证幂等。
        DBOSDurability(
            event_stream_handler=event_stream_handler,
            model_step_config=StepConfig(preemptible=True),
        ),
    )
    output_spec = build_leaf_output_type(binding.profile)

    async def _run_once(output_type: Any) -> Any:
        agent: Agent[LeafAgentDeps, Any] = Agent(
            model,
            name=LEAF_AGENT_NAME,
            deps_type=LeafAgentDeps,
            output_type=output_type,
            defer_model_check=True,
            retries=1,
            instructions=_leaf_instructions(context, role_prompt),
            tools=tools,
            capabilities=capabilities,
            # 多股并行读库时限制并发，避免打满本地内置 PG 异步连接池/拖卡桌面 UI。
            max_tool_concurrency=4,
        )
        settings = _turn_model_settings()
        # 不传 run 级 ``timeout`` / ``event_stream_handler``：期限由每回合
        # ``model_settings['timeout']`` 给出（人答等待经预算时钟顺延，外层总时限会把
        # 等人的时间算成模型超时），事件流由 ``DBOSDurability`` 能力承载。
        run = agent.run(
            _leaf_prompt(context, predecessor_summaries),
            deps=deps,
            model_settings=settings,
            usage_limits=_leaf_usage_limits(),
            # OPT-06：原生 ``user_id`` 只收不可逆脱敏标识（R9：不把明文用户域写入
            # 模型请求归属/持久会话元数据）。
            user_id=redacted_user_id(deps.user_scope),
        )
        if binding.budget is None:
            return await run
        # 预算时钟只在本次运行期间可见：工具审批 / 追问等待按实测时长顺延预算。
        with set_current_leaf_budget(binding.budget):
            return await run

    try:
        try:
            result = await _run_once(output_spec)
        except ModelFeatureUnsupportedError as e:
            # 连接不支持输出工具（请求未外发，2.78.0 #14983）：回落文本内 JSON
            # 的 ``PromptedOutput`` 重试一次；仍不支持则由外层如实失败（零保存）。
            if getattr(e, "feature", None) != "tool_output" or not isinstance(output_spec, ToolOutput):
                raise
            logger.warning(
                "[LeafAgent] tool output unsupported by model profile, retrying with prompted output "
                "(execution=%s node=%s)",
                context.execution_id,
                context.node.node_id,
            )
            output_spec = build_leaf_output_type({"supports_tools": False})
            result = await _run_once(output_spec)
        unknown_operation_refs = tuple(deps.unknown_operation_refs)
    except asyncio.CancelledError:
        raise
    except (LeafDeadlineUnavailableError, LeafDeadlineExhaustedError) as e:
        code = LEAF_TIMEOUT_UNAVAILABLE if isinstance(e, LeafDeadlineUnavailableError) else LEAF_DEADLINE_EXHAUSTED
        logger.warning(
            "[LeafAgent] leaf deadline guard tripped: %s (execution=%s node=%s)",
            code,
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, code)
    except RunTimedOut:
        logger.warning(
            "[LeafAgent] leaf run timed out at frozen deadline (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_DEADLINE_EXHAUSTED)
    except ModelTurnProtocolError as e:
        logger.warning(
            "[LeafAgent] leaf model turn protocol failure: %s (execution=%s node=%s)",
            e.code,
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_PROTOCOL_FAILED)
    except ModelTurnRefusedError:
        # 确定拒绝（完成的模型回合）：与协议 / 普通失败区分；拒绝原文只留在
        # 异常 body，不写入日志 / 终态（R9/R21），用量已由 Executor 落账
        logger.warning(
            "[LeafAgent] leaf model turn refused by provider policy (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_REFUSED)
    except (IncompleteToolCall, OutputTokenLimitExceeded):
        # 截断类失败（B7 / R21）：输出预算耗尽或工具调用未闭合，半截内容不得
        # 当作成果（不保存、不伪造 complete）。
        logger.warning(
            "[LeafAgent] leaf model output truncated (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_TRUNCATED)
    except ModelFeatureUnsupportedError:
        # 模型不支持请求所需特性（2.78.0 #14983）：请求未外发，与「提供方拒收」
        # 分类不同，便于 UI 引导换连接，而不是笼统报请求被拒。
        logger.warning(
            "[LeafAgent] leaf model feature unsupported (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_FEATURE_UNSUPPORTED)
    except ModelRequestRejectedError:
        # 请求被提供方拒绝（非内容拒绝；如超窗后压缩未能挽救）：如实失败。
        logger.warning(
            "[LeafAgent] leaf model request rejected (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_REQUEST_REJECTED)
    except AgentServiceError as e:
        if e.code is AgentErrorCode.BUDGET_BLOCKED:
            code = LEAF_TOOL_BUDGET_EXCEEDED
        elif e.code is AgentErrorCode.OPERATION_UNKNOWN and e.sanitized_message == "tool_result_not_saved":
            code = LEAF_TOOL_RESULT_NOT_SAVED
        else:
            code = LEAF_POLICY_DENIED if e.code is AgentErrorCode.POLICY_DENIED else f"leaf_{e.code.value}"
        logger.warning(
            "[LeafAgent] leaf model turn denied/failed: %s (execution=%s node=%s)",
            e.code.value,
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, code)
    except ToolRetriesExceeded as e:
        # R9：``last_cause='unknown_tool'`` 时 ``e.tool_name`` 是模型编造的不可信文本，
        # 日志只记原因与重试上限，不落臆造工具名（只记固定占位）。
        tool_label = "<model-invented>" if e.last_cause == "unknown_tool" else e.tool_name
        logger.warning(
            "[LeafAgent] tool retries exhausted (cause=%s tool=%s max_retries=%s execution=%s node=%s)",
            e.last_cause,
            tool_label,
            e.max_retries,
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_TOOL_RETRIES_EXCEEDED)
    except OutputRetriesExceeded as e:
        # 输出重试耗尽（成果未过结构 / 引用校验）：与工具重试分开，UI 指引不同。
        logger.warning(
            "[LeafAgent] output retries exhausted (cause=%s max_retries=%s execution=%s node=%s)",
            e.last_cause,
            e.max_retries,
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_OUTPUT_RETRIES_EXCEEDED)
    except UnexpectedModelBehavior as e:
        logger.warning(
            "[LeafAgent] leaf model turn failed: %s (execution=%s node=%s)",
            type(e).__name__,
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_FAILED)
    finally:
        if skill_session is not None:
            await skill_session.aclose()

    text = ""
    report: LeafResearchReport | None = None
    if isinstance(result.output, LeafResearchReport):
        report = result.output
        text = report.body_markdown
    if report is None:
        # 强类型输出不可得：不把裸文本 / 其它对象冒充成果（R21）。
        logger.warning(
            "[LeafAgent] typed research report unavailable, leaf fails without save (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_PROTOCOL_FAILED)
    if not (text.strip() or report.summary.strip() or report.key_points):
        logger.warning(
            "[LeafAgent] empty final report, leaf fails without save (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_EMPTY_RESULT)
    model_ref = _actual_model_ref(result)
    if model_ref is None:
        logger.warning(
            "[LeafAgent] actual model name unavailable, leaf fails without save (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_REF_UNAVAILABLE)
    if not _final_response_complete(result):
        # B6 / R21：流早退等未完成回合不得落库为「已完成」成果。
        logger.warning(
            "[LeafAgent] final model response incomplete, leaf fails without save (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_PROTOCOL_FAILED)

    # 预算将尽收尾（``WrapUpAtLimits``，2.79 原生语义）：成果可保存，但**未完成**，
    # 落库与终态都必须如实标 ``partial``，不得把「已知不完整」伪装成 ``complete``
    # （R21）。只看本回合新消息，避免历史里的收尾帧污染后续回合。
    wrap_up_limit = wrapped_up_by(result.new_messages())

    try:
        object_rows = tuple(json_doc(row, allow_finite_floats=True) for row in report.object_rows)
    except ValueError:
        # 结构化行不符合规范 JSON（如非有限数）：强类型输出事实不成立，零保存。
        logger.warning(
            "[LeafAgent] report object_rows are not canonical JSON, leaf fails without save (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_MODEL_PROTOCOL_FAILED)
    # 证据引用 → 证据链接：来源身份去重保序；引用原文由正文承载（不重复存）。
    evidence_links = tuple(dict.fromkeys(citation.source_id for citation in report.citations if citation.source_id))
    # C-1：按冻结来源/工具证据逐条核验引用，并把来源可得性、核验状态与单位告警如实落库。
    verification = (await verifier.evaluate(report)).fields
    goal_coverage = goal_coverage_for(report.goal_met)
    if wrap_up_limit is not None and goal_coverage == "full":
        # 预算收尾时目标不可能真正完成：覆盖度与执行状态一致降为 partial（R21）。
        goal_coverage = "partial"

    draft = ResearchResultDraft(
        user_scope=facts.user_scope,
        session_id=facts.session_id,
        execution_id=context.execution_id,
        round_id=context.round_id,
        node_id=context.node.node_id,
        input_revision=facts.input_revision,
        actual_input_digest=digest,
        actual_model_ref=model_ref,
        result_kind=result_kind,
        summary=report.summary if report.summary.strip() else None,
        key_points=tuple(item for item in report.key_points if item.strip()),
        body_text=text if text.strip() else None,
        structured_fields=None,
        object_rows=object_rows,
        evidence_links=evidence_links,
        source_available_state=verification.source_available_state,
        coverage=None,
        missing_fields=tuple(item for item in report.missing_fields if item.strip()),
        failed_signal_dates=(),
        # R21/BT-03：可信度元数据必须在持久化边界保留——验证缺口 + 外部工具注入
        # 可疑标记（去重保序）一并落库，供成果卡与人工复核展示，不得丢弃。
        data_warnings=tuple(dict.fromkeys((*verification.data_warnings, *deps.security_warnings))),
        limitations=tuple(item for item in report.limitations if item.strip()),
        verification_state=verification.verification_state,
        execution_state="partial" if wrap_up_limit is not None else "complete",
        goal_coverage=goal_coverage,
        convergence_confirmed=False,
        unknown_operation_refs=unknown_operation_refs,
        ledger_refs=(),
        plan_version=None,
        parent_artifact_refs=parent_artifact_refs,
        source_refs=context.node.source_refs,
    )
    store = DaoLeafResultStore(dao)
    try:
        saved: object = await store.save_research_result(draft)
    except asyncio.CancelledError:
        raise
    except AgentServiceError as e:
        # 明确拒绝（执行/轮次/会话不符、清理 fence）：该事务提交前已回滚，成果
        # 确证未保存，如实报失败；不查回、不补写（提交前确证回滚不在丢确认内）。
        logger.warning(
            "[LeafAgent] research result save rejected: %s (execution=%s node=%s)",
            e.code.value,
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_RESULT_SAVE_FAILED)
    except Exception as e:
        # 提交确认丢失（提交可能已生效）：按原成果身份查回，不把未知固化为失败。
        logger.warning(
            "[LeafAgent] research result save confirmation lost: %s (execution=%s node=%s)",
            type(e).__name__,
            context.execution_id,
            context.node.node_id,
        )
        saved = await _lookup_saved_result(store, draft)
        if saved is None:
            logger.warning(
                "[LeafAgent] research result save unconfirmed after identity lookup; leaf keeps unknown "
                "(execution=%s node=%s)",
                context.execution_id,
                context.node.node_id,
            )
            return NodeOutcome(
                node_id=context.node.node_id,
                state="unknown",
                error_code=LEAF_RESULT_SAVE_UNCONFIRMED,
                input_digest=digest,
            )
    if not _is_confirmed_result(saved, draft):
        logger.warning(
            "[LeafAgent] research result save not confirmed (execution=%s node=%s)",
            context.execution_id,
            context.node.node_id,
        )
        return _failed(context, LEAF_RESULT_SAVE_FAILED)
    # 预算将尽收尾：成果已按 ``partial`` 如实落库，终态同样报 ``partial``（缺口
    # 交由下游按未完成处理），不得伪造成 ``complete``（R21）。
    if wrap_up_limit is not None:
        logger.warning(
            "[LeafAgent] leaf wrapped up at budget limit %s (execution=%s node=%s)",
            wrap_up_limit,
            context.execution_id,
            context.node.node_id,
        )
        return NodeOutcome(
            node_id=context.node.node_id,
            state="partial",
            error_code=LEAF_WRAPPED_UP_BY_LIMIT,
            artifact_ref=f"{saved.artifact_id}@{saved.artifact_version}",
            input_digest=digest,
        )
    return NodeOutcome(
        node_id=context.node.node_id,
        state="complete",
        error_code=None,
        artifact_ref=f"{saved.artifact_id}@{saved.artifact_version}",
        input_digest=digest,
    )


def build_leaf_agent_runner(
    dao: Any | None = None,
    *,
    tool_runtime_factory: ToolRuntimeFactory | None = None,
    builtin_read_provider: Any | None = None,
    role_prompt_reader: RolePromptReader | None = None,
    role_catalog: RoleCatalogService | None = None,
    skill_store: ManagedSkillStore | None = None,
    on_event: LeafEventHandler | None = None,
    memory_services: Any | None = None,
) -> LeafAgentRunner:
    """生产叶主体工厂：显式 DAO 优先，缺省惰性取共享 ``CacheManager``。

    ``on_event`` 为装配期注入的公开事件观察者（受治理、异常隔离）；接线前可为
    ``None``，不改变既有行为。
    """

    async def _runner(
        model: GatewayModel,
        context: LeafExecutionContext,
        binding: LeafModelBinding,
    ) -> NodeOutcome:
        try:
            resolved = _resolve_agent_dao(dao)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "[LeafAgent] agent dao unavailable: %s (execution=%s node=%s)",
                type(e).__name__,
                context.execution_id,
                context.node.node_id,
            )
            resolved = None
        if resolved is None:
            logger.warning(
                "[LeafAgent] agent dao unavailable, leaf fails without outbound (execution=%s node=%s)",
                context.execution_id,
                context.node.node_id,
            )
            return _failed(context, LEAF_ATTRIBUTION_UNAVAILABLE)
        # 未显式注入读取端口时，按受理冻结 manifest 解析角色正文（生产默认）。
        frozen_provider = (
            None
            if role_prompt_reader is not None
            else build_frozen_role_prompt_provider(resolved, role_catalog=role_catalog)
        )
        return await run_leaf_agent(
            model,
            context,
            binding,
            dao=resolved,
            tool_runtime_factory=tool_runtime_factory,
            builtin_read_provider=builtin_read_provider,
            role_prompt_reader=role_prompt_reader,
            frozen_role_prompt_provider=frozen_provider,
            on_event=on_event,
            frozen_deep_review_provider=build_frozen_deep_review_provider(resolved),
            frozen_skill_provider=build_frozen_skill_provider(resolved, skill_store),
            memory_services=memory_services,
        )

    return _runner
