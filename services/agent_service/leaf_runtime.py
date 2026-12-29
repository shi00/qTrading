"""叶运行链装配（R2-I01）：叶 runner 安装 + GatewayModel 工厂注入。

本模块只做**组装期接线**：

- 叶 runner 登记到 :class:`~services.agent_service.workflows.LeafRuntimeRegistry`
  （未安装时 ``require`` 明确拒绝，不以占位执行器冒充真实叶执行）；
- 模型桥经 :func:`build_gateway_model` 构造：``call_identity`` 固定取叶 workflow
  稳定身份（:func:`~services.agent_service.workflows.leaf_workflow_id`），回合调用号
  再由 :func:`~services.agent_service.model.derive_model_call_id` 确定性派生
  （R2-I41：恢复重放复得同一 ``model_call_id``，不新造随机身份）；
- 模型绑定解析 / 叶 Agent 执行以可注入端口表达：生产默认解析 ``agent_research``
  场景路由（未配置路由即显式失败、不静默换模型），叶 Agent 主体由
  :mod:`services.agent_service.leaf_agent` 提供（真实 pydantic-ai ``Agent`` 单次
  运行 + 成果可靠保存 + 边界能力消费）；
  ``unavailable_leaf_agent`` 仅作显式「未接线、零外发」替身保留。

不在本模块：DAG 准入校验（派发前 ``validate_plan_spec_proposal``）、叶成果落库、
主会话/UI 研究界面。
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final, Protocol, cast

from core.agent_types import DataConsentBinding, DataConsentState
from core.model_management_types import ExecutionSnapshot
from dbos import DBOS
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering
from pydantic_ai.messages import ModelRequest, OperatorSource, OperatorText
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.settings import ModelSettings, ToolOrOutput
from pydantic_ai.tools import RunContext
from pydantic_ai_harness.compaction import (
    CompactOnRequest,
    FallbackCompaction,
)
from pydantic_ai_harness.wrap_up_at_limits import DEFAULT_WRAP_UP_PROMPT, WrapUpPart

from services.agent_service.capability_wiring import (
    resolve_leaf_context_windows,
    resolve_leaf_image_profile,
    resolve_leaf_tool_support,
)
from services.agent_service.comparison import (
    ComparisonLaneParameters,
    FrozenComparisonGroup,
    decode_comparison_manifest,
    require_lane_parameters,
)
from services.agent_service.data_consent import (
    LEAF_DATA_CONSENT_REQUIRED,
    consent_payload_covers_dispatch,
    data_consent_wait_token,
    ensure_pending_data_consent,
    is_data_consent_usable,
    wait_for_data_consent_approval,
)
from services.agent_service.model import ChatTurnExecutor, GatewayModel, derive_model_call_id
from services.agent_service.roles import RoleCatalogService
from services.agent_service.skills import ManagedSkillStore
from services.agent_service.stream_events import SessionStreamHub, session_event_from_stream
from services.agent_service.tool_runtime import ToolRuntimeFactory
from services.agent_service.workflows import (
    ActualInputBinder,
    ActualInputBinderRegistry,
    ActualInputBinding,
    LeafExecutionContext,
    LeafIdentity,
    LeafRunner,
    LeafRuntimeRegistry,
    LeafTicketGate,
    LeafTicketGateRegistry,
    LeafTicketLease,
    NodeOutcome,
    leaf_ticket_slot_id,
    leaf_workflow_id,
)

logger = logging.getLogger(__name__)

#: 研究叶所属模型场景（模型配置路由键；未启用/无候选即 fail-closed 零模型外发）。
AGENT_RESEARCH_SCENARIO_ID: Final[str] = "agent_research"

#: 叶执行错误码：装配默认叶 Agent 尚未接线（不伪造成功/空成果）。
LEAF_AGENT_UNAVAILABLE: Final[str] = "leaf_agent_unavailable"

# NOTE(lazy): 工具 schema 版本以装配常量承载. ceiling: 当前工具 schema 只有 v1，无独立版本来源. upgrade: 工具 schema 版本化落地（MCP/Skill schema 自带版本）时改从来源读取.
AGENT_TOOL_SCHEMA_VERSION: Final[str] = "v1"


@dataclass(frozen=True, slots=True)
class LeafModelBinding:
    """一次叶执行的冻结模型绑定（执行器 + 派发时点快照 + 受理绑定 + 绝对期限）。

    ``deadline`` 为按单调时钟记的**绝对期限**（秒），取自派发侧冻结路由的
    ``total_timeout_seconds``（``now + total``）：同一次叶执行的每个模型回合都
    由它派生剩余预算，贯穿适配器期限、消费背压与收尾，不另造默认值（R21）。
    """

    executor: ChatTurnExecutor
    snapshot: ExecutionSnapshot
    binding: Mapping[str, Any]
    deadline: float
    tool_schema_version: str = AGENT_TOOL_SCHEMA_VERSION
    profile: ModelProfile | None = None
    #: C2 附加会诊连接绑定（快照收窄到会诊连接 + 其独立 15 键资料上下文）；
    #: ``None`` = 未声明 / 未授权 / 比较路冻结，不挂载会诊（零外发）。
    advisor: LeafModelBinding | None = None
    #: 运行期预算时钟（装配时创建，可吸收人答/审批等待）；携带时优先于 ``deadline``。
    budget: LeafBudgetClock | None = None


class LeafDeadlineUnavailableError(RuntimeError):
    """绑定未携带可核验的绝对期限（缺失 / 非有限数 / 非正）——叶零外发（R21）。"""


class LeafDeadlineExhaustedError(RuntimeError):
    """冻结绝对期限已耗尽——叶不再发起任何模型外发。"""


class LeafBudgetClock:
    """叶预算时钟：冻结绝对期限 + 外部等待补偿（人答/审批不占模型预算）。

    叶执行已在 workflow 代码内运行：模型桥、工具审批与叶内追问都从这一时钟取
    剩余预算。工具审批、叶内追问属于「等人」而非「算」，其流逝时间不应吃模型
    预算，故每段等待结束后按**实测** elapsed 顺延绝对期限。``extend`` 只放宽不
    缩短，且拒绝非有限 / 非正数：不以臆造数值延长预算（R21）。
    """

    __slots__ = ("_deadline",)

    def __init__(self, deadline: float) -> None:
        self._deadline = float(deadline)

    @property
    def deadline(self) -> float:
        """当前绝对期限（单调时钟秒；只随 :meth:`extend` 单调增大）。"""

        return self._deadline

    def remaining(self) -> float:
        """本回合可用剩余秒数（期限不可核验 / 已耗尽分别抛稳定异常）。"""

        return _require_remaining(self._deadline)

    def extend(self, seconds: float) -> None:
        """按实测外部等待时长顺延期限。

        Raises:
            ValueError: ``seconds`` 非有限数或非正（不猜默认补偿值）。
        """

        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, int | float)
            or not math.isfinite(float(seconds))
            or float(seconds) <= 0
        ):
            raise ValueError("leaf budget extension must be a finite positive number of seconds")
        self._deadline += float(seconds)


#: 当前叶运行的预算时钟（工具审批 / 追问等待据此顺延；叶外调用为空）。
_current_leaf_budget: ContextVar[LeafBudgetClock | None] = ContextVar("leaf_budget_clock", default=None)


@contextmanager
def set_current_leaf_budget(clock: LeafBudgetClock) -> Iterator[None]:
    """在本次叶运行期间公开预算时钟（工具审批 / 追问等待据此顺延）。"""

    token = _current_leaf_budget.set(clock)
    try:
        yield
    finally:
        _current_leaf_budget.reset(token)


def extend_current_leaf_budget(seconds: float) -> None:
    """把一段实测外部等待顺延进当前叶预算（未处于叶运行上下文或时长为 0 即无操作）。"""

    clock = _current_leaf_budget.get()
    if clock is not None and seconds > 0:
        clock.extend(seconds)


def current_leaf_budget() -> LeafBudgetClock | None:
    """当前叶运行的预算时钟（不在叶运行上下文时为 ``None``）。"""

    return _current_leaf_budget.get()


def _require_remaining(deadline: float) -> float:
    """按绝对期限算剩余秒数（期限事实不可核验 / 已耗尽分别抛稳定异常）。"""

    if (
        isinstance(deadline, bool)
        or not isinstance(deadline, int | float)
        or not math.isfinite(float(deadline))
        or float(deadline) <= 0
    ):
        raise LeafDeadlineUnavailableError("leaf model binding has no verified absolute deadline")
    remaining = float(deadline) - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise LeafDeadlineExhaustedError("leaf absolute deadline exhausted (no further outbound)")
    return remaining


def require_leaf_turn_timeout(binding: LeafModelBinding) -> float:
    """本回合可用剩余秒数（同一冻结绝对期限派生，不做默认回退）。

    桥层要求 ``ModelSettings['timeout']`` 为正数（缺失即协议失败），因此叶必须
    交出真实剩余预算；携带运行期 :class:`LeafBudgetClock` 时以时钟为准（可吸收
    人答等待），否则退回绑定 ``deadline``。绑定期限不可核验与已耗尽分别以稳定
    异常表达，调用方据此如实失败（R21：不以臆造默认预算继续外发）。

    Raises:
        LeafDeadlineUnavailableError: 期限缺失 / 非有限数 / 非正（装配事实不成立）。
        LeafDeadlineExhaustedError: 期限已耗尽。
    """

    budget = binding.budget
    if budget is not None:
        return budget.remaining()
    return _require_remaining(binding.deadline)


def _in_workflow_code() -> bool:
    """当前是否在 DBOS workflow 代码内执行（而非 step 内部或普通调用）。

    workflow 代码在崩溃重放时会重新执行；step 结果则从持久 journal 读回。因此只有
    workflow 代码内才必须把「读活体时钟」的判定外移到 step。
    """

    return DBOS.workflow_id is not None and DBOS.step_id is None


@DBOS.step(name="agent_leaf_budget_wrap_up_check")
async def _check_leaf_budget_wrap_up_step(deadline: float, margin_seconds: float) -> bool:
    """把「本轮是否进入超时收尾」固化为 durable step（重放直接读录制值）。

    只接收可 PORTABLE 序列化的纯 ``float``；活体单调时钟只在本 step 体内读取一次，
    其结果被 DBOS 录制，重放时不再重新计算，消除「同一轮判定翻转」的重放分叉
    （LIVE-04）。预算时钟存在时以时钟为准（吸收人答/审批等待），否则退回绑定期限。
    """

    clock = current_leaf_budget()
    try:
        remaining = clock.remaining() if clock is not None else _require_remaining(deadline)
    except (LeafDeadlineUnavailableError, LeafDeadlineExhaustedError):
        return False
    return remaining <= margin_seconds


@dataclass(kw_only=True)
class LeafBudgetWrapUp(AbstractCapability[Any]):
    """剩余期限进入收尾余量时把本次请求变成最后一次（抢救 ``partial`` 成果）。

    ADR-0022 D2 的叶预算时钟（:class:`LeafBudgetClock`）吸收人答/审批等待，因此叶
    不设 run 级 ``timeout=``，原生 ``WrapUpAtLimits`` 的时间收尾分支永远为假
    （BUG-01）。本能力按同一时钟逐请求判断：``remaining <= margin_seconds`` 且本轮
    仍注册函数工具时，注入请求级 ``WrapUpPart(limit='timeout')`` 并只保留输出工具
    （``ToolOrOutput(function_tools=[])``），让模型交出 ``submit_research_report``
    结构化成果；叶据 ``wrapped_up_by`` 落 ``execution_state='partial'``，而不是撞
    硬超时丢失全部研究结果。工具定义本身保留，宽前缀提示缓存仍可命中。

    ``margin_seconds`` 由装配侧按冻结剩余期限的 10%、封顶 15s 给出（与
    ``_leaf_wrap_up_timeout_margin`` 同源）。期限不可核验/已耗尽时不在此兜底：
    模型桥的默认超时提供者以同一稳定异常 fail-closed（R21）。
    """

    binding: LeafModelBinding
    margin_seconds: float
    prompt: str = DEFAULT_WRAP_UP_PROMPT
    id: str | None = "leaf_budget_wrap_up"

    def __post_init__(self) -> None:
        if isinstance(self.margin_seconds, bool) or not isinstance(self.margin_seconds, int | float):
            raise ValueError("margin_seconds must be a finite non-negative number of seconds")
        if not math.isfinite(float(self.margin_seconds)) or float(self.margin_seconds) < 0:
            raise ValueError("margin_seconds must be a finite non-negative number of seconds")
        if not self.prompt.strip():
            raise ValueError("prompt must be non-empty text")

    def get_ordering(self) -> CapabilityOrdering:
        """包在仍在 ``before_model_request`` 发请求的压缩能力之内（与原生 ``WrapUpAtLimits`` 同序）。

        摘要类压缩（``SummarizingCompaction`` / ``RelevanceCompaction`` /
        ``TieredCompaction`` / ``ResetCompaction``）自 2.81.0 起只在 ``compact_history``
        运行，不再参与请求前排序，故只保留仍在该钩子发请求的兜底链与主动压缩。

        收尾请求一旦计费即消耗预算：先让压缩发生，再由收尾判断「这一步是不是
        最后一次」，否则压缩前的长请求也可能被算进收尾余量（重复收尾或预算误判）。
        """

        return CapabilityOrdering(wrapped_by=[FallbackCompaction, CompactOnRequest])

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        # provider-resume 回合以挂起的 ModelResponse 结尾，下一请求会接在其前继续；
        # 此时把请求标成「最后一次」会截断续接（与原生 WrapUpAtLimits 同判据）。
        messages = request_context.messages
        if not messages or not isinstance(messages[-1], ModelRequest):
            return request_context
        # 无函数工具时模型本就没有下一步动作可省，注入收尾指令只会把完整成果误标 partial。
        if not request_context.model_request_parameters.function_tools:
            return request_context
        if _in_workflow_code():
            # LIVE-04：DBOS workflow 代码内禁止裸读活体单调时钟（重放时同一轮判定可能
            # 翻转，改变历史与 tool_choice）。判定改由 durable step 固化为录制值。
            due = await _check_leaf_budget_wrap_up_step(float(self.binding.deadline), float(self.margin_seconds))
        else:
            try:
                due = require_leaf_turn_timeout(self.binding) <= self.margin_seconds
            except (LeafDeadlineUnavailableError, LeafDeadlineExhaustedError):
                # 期限不可核验/已耗尽：由模型桥按同一事实零外发失败，这里不猜预算。
                return request_context
        if not due:
            return request_context
        ctx.enqueue(
            WrapUpPart(content=OperatorText(self.prompt), source=OperatorSource(), scope="request", limit="timeout")
        )
        settings = ModelSettings(**(request_context.model_settings or {}))
        # 有输出工具时只保留它们（结构化成果仍能交出）；纯文本输出则整体禁工具。
        settings["tool_choice"] = (
            ToolOrOutput(function_tools=[]) if request_context.model_request_parameters.output_tools else "none"
        )
        return replace(request_context, model_settings=settings)


#: 叶身份 → 冻结模型绑定（生产实现按场景路由解析；不可用即抛错，零模型外发）。
ModelBindingResolver = Callable[[LeafExecutionContext], Awaitable[LeafModelBinding]]

#: 叶 Agent 主体：给定模型桥、叶上下文与冻结绑定产出叶终态事实（成果落库在其中）。
LeafAgentRunner = Callable[[GatewayModel, LeafExecutionContext, LeafModelBinding], Awaitable[NodeOutcome]]

#: 叶资料许可提供者（I43）：返回该叶 15 键冻结资料上下文；``None`` = 无有效许可
#: （无决定行 / pending / 已过期 / 已撤销均不构成可派发许可）。
DataConsentProvider = Callable[[LeafExecutionContext], Awaitable[Mapping[str, Any] | None]]

#: 叶资料许可申请生产者（F-06-2b）：无有效许可时创建/复用 pending 决定，
#: 供用户在决定中心审批；本身不产生任何模型外发。返回落库后的绑定（未接线
#: 或复用既有决定时同样返回绑定），调用方据此决定是否挂起等待人审。
DataConsentProducer = Callable[[LeafExecutionContext, LeafModelBinding], Awaitable[DataConsentBinding | None]]

#: 会话/角色模型选择提供者：返回受理时冻结的首选连接；``None`` = 继承场景路由默认。
#: 仅用于非比较执行——比较路以独立冻结连接为最高优先级，不被当前会话选择覆盖。
PreferredConnectionProvider = Callable[[LeafExecutionContext], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class FrozenLaneBinding:
    """叶所属比较路的冻结绑定（运行期只许用该连接，禁按当前设置重解析）。"""

    group_ref: str
    lane_ref: str
    parameters: ComparisonLaneParameters


#: 比较路冻结参数提供者：非比较执行返回 ``None``；读不到即抛错（零外发）。
LaneFreezeProvider = Callable[[LeafExecutionContext], Awaitable[FrozenLaneBinding | None]]


@dataclass(frozen=True, slots=True)
class LeafRuntimeWiring:
    """叶运行链装配参数（组合根可注入替身；缺省走生产默认）。"""

    model_binding: ModelBindingResolver
    agent_runner: LeafAgentRunner
    #: I43：资料许可逐 attempt 核权的决策来源（缺省不接线 = 无许可即拒绝）。
    data_consent_provider: DataConsentProvider | None = None
    #: F-06-2b：无有效许可时创建/复用 pending 资料许可申请（缺省不接线 = 零决定）。
    data_consent_producer: DataConsentProducer | None = None
    #: 工具 runtime 工厂（缺省 ``None`` = 零工具；MCP 管理器未装配前不伪造已接线）。
    tool_runtime_factory: ToolRuntimeFactory | None = None
    #: 父实际输入绑定器（缺省不接线 = 父零叶派发；建立真实应用轮次）。
    actual_input_binder: ActualInputBinder | None = None
    #: 叶资源票据门（缺省不接线 = 父零叶派发；树级额度闭环）。
    leaf_ticket_gate: LeafTicketGate | None = None
    #: 共享 DAO（逐回合模型/工具额度计数用；缺省不计数——生产必须提供）。
    dao: Any | None = None


#: 逐回合出口额度计数的 DAO 最小面（生产为 ``AgentDao``）。
class _UsageDao(Protocol):
    async def admit_usage(self, request: Any) -> Any: ...

    async def read_leaf_dispatch_facts(self, execution_id: str, round_id: str) -> Any: ...


class AdmissionCountingExecutor:
    """模型回合执行器包装：每次真实调用前先经 ``admit_usage`` 计数（R2-I33）。

    记账失败（``BUDGET_BLOCKED`` 等）原样传播，被拒回合不发起模型外发；用户域
    在首次调用时从权威叶派发事实读取并缓存（不信任载荷自报）。
    """

    def __init__(self, executor: ChatTurnExecutor, *, dao: _UsageDao, execution_id: str, round_id: str) -> None:
        self._executor = executor
        self._dao = dao
        self._execution_id = execution_id
        self._round_id = round_id
        self._user_scope: str | None = None

    async def _require_user_scope(self) -> str:
        if self._user_scope is None:
            facts = await self._dao.read_leaf_dispatch_facts(self._execution_id, self._round_id)
            self._user_scope = str(facts.user_scope)
        return self._user_scope

    async def execute_chat_turn(
        self, request: Any, snapshot: Any, *, binding: Mapping[str, Any], on_event: Any = None
    ) -> Any:
        from core.agent_types import UsageAdmissionRequest

        user_scope = await self._require_user_scope()
        await self._dao.admit_usage(
            UsageAdmissionRequest(user_scope=user_scope, execution_id=self._execution_id, model_attempts=1)
        )
        return await self._executor.execute_chat_turn(request, snapshot, binding=binding, on_event=on_event)


def _require_bind_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"actual input binding request field '{name}' must be non-empty text")
    return value


def build_actual_input_binder(dao: Any) -> ActualInputBinder:
    """DAO 适配的父实际输入绑定器：建立应用轮次并冻结每叶身份与输入版。

    ``round_id`` 必须等于按 ``user_scope+execution+workflow`` 派生的轮次身份；
    回执输入版必须等于派发侧冻结的期望版（CAS 由 DAO 行锁保证）。任一不符即
    抛错 → 父零叶派发（不伪造轮次）。
    """

    async def _binder(request: dict[str, Any]) -> dict[str, Any]:
        from core.agent_types import BindActualInputRequest, derive_round_id

        user_scope = _require_bind_text(request.get("user_scope"), "user_scope")
        session_id = _require_bind_text(request.get("session_id"), "session_id")
        execution_id = _require_bind_text(request.get("execution_id"), "execution_id")
        round_id = _require_bind_text(request.get("round_id"), "round_id")
        plan_digest = _require_bind_text(request.get("plan_digest"), "plan_digest")
        workflow_id = _require_bind_text(request.get("workflow_id"), "workflow_id")
        workflow_code_version = _require_bind_text(request.get("workflow_code_version"), "workflow_code_version")
        run_epoch = request.get("run_epoch")
        expected_input_revision = request.get("expected_input_revision")
        if not isinstance(run_epoch, int) or isinstance(run_epoch, bool) or run_epoch < 1:
            raise ValueError("actual input binding request 'run_epoch' must be a positive int")
        if (
            not isinstance(expected_input_revision, int)
            or isinstance(expected_input_revision, bool)
            or expected_input_revision < 1
        ):
            raise ValueError("actual input binding request 'expected_input_revision' must be a positive int")
        derived = derive_round_id(user_scope=user_scope, execution_id=execution_id, workflow_id=workflow_id)
        if derived != round_id:
            raise ValueError("actual input binding round identity does not match workflow identity")
        raw_digests = request.get("input_digests")
        if not isinstance(raw_digests, Mapping) or not raw_digests:
            raise ValueError("actual input binding request 'input_digests' must be a non-empty map")
        input_digests = {str(node_id): str(digest) for node_id, digest in raw_digests.items()}
        receipt = await dao.bind_actual_input(
            BindActualInputRequest(
                user_scope=user_scope,
                session_id=session_id,
                execution_id=execution_id,
                node_id=min(input_digests),
                workflow_id=workflow_id,
                workflow_code_version=workflow_code_version,
                run_epoch=run_epoch,
                expected_input_revision=expected_input_revision,
                frozen_manifest=_require_bind_text(request.get("frozen_manifest"), "frozen_manifest"),
                actual_input=_require_bind_text(request.get("actual_input"), "actual_input"),
            )
        )
        if receipt.round_id != round_id:
            raise ValueError("bound round id does not match dispatched round")
        if receipt.input_revision != expected_input_revision:
            raise ValueError("bound input revision does not match dispatched revision")
        facts = await dao.read_leaf_dispatch_facts(execution_id, round_id)
        if int(facts.input_revision) != int(receipt.input_revision):
            raise ValueError("leaf dispatch facts input revision does not match binding")
        return ActualInputBinding(
            execution_id=execution_id,
            round_id=round_id,
            plan_digest=plan_digest,
            input_revision=int(receipt.input_revision),
            owner_epoch=int(facts.owner_epoch),
            leaves=tuple(
                LeafIdentity(
                    node_id=node_id,
                    leaf_id=leaf_workflow_id(execution_id=execution_id, round_id=round_id, node_id=node_id),
                    input_digest=digest,
                )
                for node_id, digest in sorted(input_digests.items())
            ),
        ).to_wire()

    return _binder


class DaoLeafTicketGate:
    """``AgentDao.claim_resource``/``release_resource`` 的票据门适配。"""

    def __init__(self, dao: Any) -> None:
        self._dao = dao

    async def claim(self, *, execution_id: str, round_id: str, node_id: str) -> LeafTicketLease | None:
        from core.agent_types import ResourceClaimRequest, ResourceSlotKind

        facts = await self._dao.read_leaf_dispatch_facts(execution_id, round_id)
        ticket = await self._dao.claim_resource(
            ResourceClaimRequest(
                user_scope=facts.user_scope,
                slot_id=leaf_ticket_slot_id(execution_id, round_id, node_id),
                slot_kind=ResourceSlotKind.LEAF,
                execution_id=execution_id,
                node_id=node_id,
                round_id=round_id,
                owner_epoch=int(facts.owner_epoch),
                operation_refs=None,
            )
        )
        return LeafTicketLease(
            slot_id=ticket.slot_id,
            user_scope=facts.user_scope,
            execution_id=execution_id,
            node_id=node_id,
            owner_epoch=int(ticket.owner_epoch),
        )

    async def release(self, lease: LeafTicketLease, *, exit_verified: bool) -> None:
        from core.agent_types import ResourceReleaseRequest

        await self._dao.release_resource(
            ResourceReleaseRequest(
                user_scope=lease.user_scope,
                slot_id=lease.slot_id,
                execution_id=lease.execution_id,
                node_id=lease.node_id,
                owner_epoch=lease.owner_epoch,
                exit_verified=exit_verified,
            )
        )


def build_leaf_ticket_gate(dao: Any) -> LeafTicketGate:
    """DAO 适配的叶票据门（树级额度闭环）。"""

    return DaoLeafTicketGate(dao)


def _dispatchable_authority(
    authority: Any | None,
    *,
    facts: Any,
    context: LeafExecutionContext,
) -> Any | None:
    """校验决定作用域/轮归属/摘要并仅返回「已批准且未过期」的权威绑定。

    轮归属必须严格等于本次叶执行的 ``round_id``（检视 M19 单轮隔离）：跨轮绑定
    会被 ``claim_data_consent`` 的轮归属核验以 ``operation_scope_mismatch`` 拒收，
    故此处不容忍跨轮复用。作用域/轮归属不一致 / 摘要不自洽 → 抛错（装配期
    fail-closed，零外发）；pending / 撤销 / 过期 → ``None``（交申请生产者）。
    """

    from core.agent_types import DataConsentState, data_consent_source_scope_digest

    if authority is None:
        return None
    binding = authority.binding
    if (
        binding.user_scope != facts.user_scope
        or binding.execution_id != context.execution_id
        or binding.round_id != context.round_id
    ):
        raise ValueError("data consent binding scope does not match leaf execution")
    if data_consent_source_scope_digest(binding.source_selections) != binding.source_scope_digest:
        raise ValueError("data consent source scope digest does not match source selections")
    if binding.state is not DataConsentState.APPROVED or not is_data_consent_usable(binding, datetime.now(UTC)):
        return None
    return authority


async def resolve_leaf_data_consent(
    context: LeafExecutionContext, *, dao: Any | None = None
) -> Mapping[str, Any] | None:
    """生产默认资料许可提供者（I43）：按 execution/round/node 读权威决定。

    只认**当前轮**（``execution_id + round_id + node_id``）的决定，不跨轮复用旧轮
    批准（检视 M19 单轮隔离）：旧轮绑定被 ``claim_data_consent`` 的轮归属核验以
    ``operation_scope_mismatch`` 拒收，复用只会让重试叶在许可有效期内反复失败。
    无决定行 / 决定尚为 pending / 已过期或已撤销 → ``None``（装配侧写入
    ``require_data_consent``，执行器零外发拒绝；由申请生产者按当前轮事实创建
    本轮待批决定）。
    决定行不可读 / 作用域或轮归属不一致 / 摘要不自洽 → 抛错（装配期 fail-closed，
    零外发）。
    返回值恰为执行器 ``data_consent`` 契约的 15 键（不含 ``attempt_id``）；
    ``operation_id`` 为叶首回合派生身份占位——真实 operation 身份在执行器逐次
    取 ``model_call_id`` 覆盖（一模型调用一 operation）。
    """

    agent_dao = dao
    if agent_dao is None:
        # lazy-import：CacheManager 依赖全量 DAO 注册链，仅资料许可路径需要。
        from data.cache.cache_manager import CacheManager

        agent_dao = getattr(CacheManager(), "agent_dao", None)
    if agent_dao is None:
        raise RuntimeError("agent dao unavailable (zero model dispatch)")

    from core.agent_types import DATA_CONSENT_ROLE_PRIMARY
    from services.ai_service.scenario_executor import DATA_CONSENT_BINDING_KEYS

    facts = await agent_dao.read_leaf_dispatch_facts(context.execution_id, context.round_id)
    current = await agent_dao.read_authoritative_data_consent(
        execution_id=context.execution_id,
        round_id=context.round_id,
        node_id=context.node.node_id,
    )
    chosen = _dispatchable_authority(current, facts=facts, context=context)
    if chosen is None:
        # 单轮隔离（检视 M19）：新轮（含重试轮）不复用其他轮次的批准——旧轮绑定会被
        # claim_data_consent 的轮归属核验以 operation_scope_mismatch 拒收；本轮无
        # 可派发决定即交申请生产者按当前冻结事实创建本轮待批决定。
        return None
    binding = chosen.binding
    payload: dict[str, Any] = {
        "user_scope": binding.user_scope,
        "operation_id": derive_model_call_id(leaf_call_identity(context), 0),
        "consent_id": chosen.consent_id,
        "expected_consent_revision": binding.consent_revision,
        "connection_id": binding.connection_authorization_ref.connection_id,
        "connection_revision": binding.connection_revision,
        "security_revision": binding.security_revision,
        "credential_version": binding.credential_version,
        "purpose": binding.purpose,
        "target_fingerprint": binding.target_fingerprint,
        "scope_version": binding.scope_version,
        "source_selections": binding.source_selections,
        "source_scope_digest": binding.source_scope_digest,
        "owner_epoch": facts.owner_epoch,
        "run_epoch": facts.run_epoch,
    }
    missing = [key for key in DATA_CONSENT_BINDING_KEYS if key not in payload]
    if missing:
        raise ValueError(f"data consent context missing keys: {', '.join(missing)}")
    if not binding.connection_authorizations:
        return payload
    # C2：多连接许可 → 额外产出装配专用表（主连接 + 每个附加连接各自的 15 键
    # 上下文）；真实外发仍逐次按对应连接的 15 键经执行器原样 T-04 核权。
    connection_consents: list[dict[str, Any]] = [{"role": DATA_CONSENT_ROLE_PRIMARY, "consent": payload}]
    for authorization in binding.connection_authorizations:
        connection_consents.append(
            {
                "role": authorization.role,
                "consent": {
                    **payload,
                    "connection_id": authorization.connection_id,
                    "connection_revision": authorization.connection_revision,
                    "security_revision": authorization.security_revision,
                    "credential_version": authorization.credential_version,
                    "target_fingerprint": authorization.target_fingerprint,
                    "purpose": authorization.purpose,
                    "scope_version": authorization.scope_version,
                },
            }
        )
    return {**payload, "connection_consents": tuple(connection_consents)}


#: 装配专用键：多连接资料上下文表（执行器只消费 15 键，不接收该键）。
_CONNECTION_CONSENTS_KEY: Final = "connection_consents"


def _validate_consent_context(raw: Mapping[str, Any], *, field_path: str) -> None:
    """校验单个 15 键资料上下文：源项类型 + 摘要新鲜重算（不含额外键判定）。"""

    from core.agent_types import DataConsentSourceItem, data_consent_source_scope_digest
    from services.ai_service.scenario_executor import DATA_CONSENT_BINDING_KEYS

    missing = sorted(set(DATA_CONSENT_BINDING_KEYS) - set(raw))
    if missing:
        raise ValueError(f"data consent {field_path} missing keys: {', '.join(missing)}")
    selections = raw["source_selections"]
    if not isinstance(selections, tuple) or any(not isinstance(item, DataConsentSourceItem) for item in selections):
        raise ValueError(f"data consent {field_path} 'source_selections' must be a tuple of DataConsentSourceItem")
    if data_consent_source_scope_digest(selections) != raw["source_scope_digest"]:
        raise ValueError(f"data consent {field_path} 'source_scope_digest' does not match source selections")


def _validated_data_consent_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    """校验装配侧资料上下文（I43）：15 键闭合 + 源项类型 + 摘要新鲜重算。

    C2：多连接许可时额外允许装配专用键 ``connection_consents``（主连接 + 每个
    附加连接各自的 15 键上下文）；嵌套逐项闭合校验（恰 ``role``/``consent``、
    role 非空、consent 恰 15 键、connection_id 互异、primary 项与主上下文一致）。
    执行器仍只接收 15 键主上下文（见 :func:`resolve_agent_model_binding`）。
    """

    from core.agent_types import DATA_CONSENT_ROLE_PRIMARY
    from services.ai_service.scenario_executor import DATA_CONSENT_BINDING_KEYS

    expected = set(DATA_CONSENT_BINDING_KEYS)
    keys = set(raw)
    missing = sorted(expected - keys)
    extra = sorted(keys - expected - {_CONNECTION_CONSENTS_KEY})
    if missing or extra:
        raise ValueError(f"data consent keys mismatch (missing={missing}, extra={extra})")
    _validate_consent_context(raw, field_path="primary")
    connection_consents = raw.get(_CONNECTION_CONSENTS_KEY)
    if connection_consents is None:
        return dict(raw)
    if not isinstance(connection_consents, tuple):
        raise ValueError("data consent 'connection_consents' must be a tuple")
    if not connection_consents:
        raise ValueError("data consent 'connection_consents' must not be empty")
    seen_connection_ids: set[str] = set()
    primary_connection_id = raw["connection_id"]
    for index, item in enumerate(connection_consents):
        if not isinstance(item, Mapping) or set(item) != {"role", "consent"}:
            raise ValueError(f"data consent 'connection_consents[{index}]' must have exactly role and consent")
        role = item["role"]
        if not isinstance(role, str) or not role:
            raise ValueError(f"data consent 'connection_consents[{index}].role' must be non-empty text")
        consent = item["consent"]
        if not isinstance(consent, Mapping):
            raise ValueError(f"data consent 'connection_consents[{index}].consent' must be a mapping")
        if set(consent) != expected:
            mismatch = sorted(set(consent) - expected | expected - set(consent))
            raise ValueError(f"data consent 'connection_consents[{index}].consent' keys mismatch: {mismatch}")
        _validate_consent_context(consent, field_path=f"connection_consents[{index}].consent")
        connection_id = consent["connection_id"]
        if connection_id in seen_connection_ids:
            raise ValueError(f"data consent 'connection_consents[{index}].connection_id' must be unique")
        seen_connection_ids.add(connection_id)
        if role == DATA_CONSENT_ROLE_PRIMARY:
            if connection_id != primary_connection_id:
                raise ValueError("data consent primary connection_consents must match primary context")
            for key in expected:
                if consent[key] != raw[key]:
                    raise ValueError(f"data consent primary connection_consents['{key}'] diverges from primary context")
        elif connection_id == primary_connection_id:
            raise ValueError("data consent non-primary connection_consents must not reuse primary connection")
    return dict(raw)


async def resolve_comparison_lane_freeze(
    context: LeafExecutionContext, *, dao: Any | None = None
) -> FrozenLaneBinding | None:
    """读叶所属比较路的冻结参数（非比较执行返回 ``None``；读不到即抛错）。

    只用持久事实：执行摘要给出 ``group_ref``/``lane_ref``，组共同 manifest 给出
    该路冻结连接（ID/版本/目标指纹/用途/范围版本）。组/路引用存在但 manifest
    不可读、不含该路或参数不全 → 抛错（调用方零模型外发，不回退当前
    ``agent_research`` 场景路由另选连接）。
    """

    from core.agent_types import decode_json_doc

    agent_dao = dao
    if agent_dao is None:
        # lazy-import：CacheManager 依赖全量 DAO 注册链，仅比较路绑定需要。
        from data.cache.cache_manager import CacheManager

        agent_dao = getattr(CacheManager(), "agent_dao", None)
    if agent_dao is None:
        raise RuntimeError("agent dao unavailable (zero model dispatch)")
    facts = await agent_dao.read_leaf_dispatch_facts(context.execution_id, context.round_id)
    snapshot = await agent_dao.get_execution_snapshot(context.execution_id, user_scope=facts.user_scope, limit=1)
    summary = snapshot.execution
    group_ref = getattr(summary, "comparison_group_ref", None)
    if group_ref is None:
        return None
    lane_ref = getattr(summary, "comparison_lane_ref", None)
    if not isinstance(lane_ref, str) or lane_ref == "":
        raise ValueError("comparison group execution is missing its lane ref (zero model dispatch)")
    payload = await agent_dao.read_comparison_manifest(user_scope=facts.user_scope, group_ref=group_ref)
    if payload is None:
        raise ValueError("comparison group manifest unavailable (zero model dispatch)")
    group: FrozenComparisonGroup = decode_comparison_manifest(decode_json_doc(payload))
    parameters = require_lane_parameters(group, lane_ref)
    return FrozenLaneBinding(group_ref=group.group_ref, lane_ref=parameters.lane_ref, parameters=parameters)


def _pinned_snapshot(snapshot: ExecutionSnapshot, parameters: ComparisonLaneParameters) -> ExecutionSnapshot:
    """把执行快照收窄到本路冻结连接（只留该候选；缺失/目标变化即 fail-closed）。

    不按当前场景路由顺序另选连接：路线里没有该连接、或该连接的目标指纹已与受理
    时冻结值不同（用户改过连接）→ 抛错，调用方零模型外发。
    """

    from services.ai_service.scenario_dispatch import build_route_snapshot

    pinned: list[Mapping[str, Any]] = []
    for route in snapshot.routes:
        matches = [
            candidate
            for candidate in route.get("candidates", ())
            if isinstance(candidate, Mapping) and str(candidate.get("connection_id")) == parameters.connection_id
        ]
        if not matches:
            continue
        candidate = matches[0]
        fingerprint = candidate.get("target_fingerprint")
        if fingerprint is not None and str(fingerprint) != parameters.target_fingerprint:
            raise RuntimeError("comparison lane connection target changed since acceptance (zero model dispatch)")
        pinned.append(
            build_route_snapshot(
                route,
                scenario_id=str(route.get("scenario_id") or AGENT_RESEARCH_SCENARIO_ID),
                candidates=({**dict(candidate), "candidate_index": 0},),
            )
        )
    if not pinned:
        raise RuntimeError("comparison lane frozen connection is unavailable (zero model dispatch)")
    return replace(snapshot, routes=tuple(pinned))


def _require_consent_connection(payload: Mapping[str, Any], parameters: ComparisonLaneParameters) -> None:
    """资料许可的实际连接必须等于本路冻结连接（M15：运行期只核不换）。"""

    connection_id = payload.get("connection_id")
    connection_revision = payload.get("connection_revision")
    if connection_id != parameters.connection_id:
        raise ValueError("comparison lane data consent connection does not match frozen lane (zero model dispatch)")
    if (
        isinstance(connection_revision, bool)
        or not isinstance(connection_revision, int)
        or connection_revision != parameters.connection_revision
    ):
        raise ValueError(
            "comparison lane data consent connection revision does not match frozen lane (zero model dispatch)"
        )


def _resolve_advisor_model_binding(
    context: LeafExecutionContext,
    *,
    snapshot: ExecutionSnapshot,
    deadline: float,
    executor: Any,
    validated_consent: Mapping[str, Any],
) -> LeafModelBinding | None:
    """装配会诊连接绑定（C2）：未声明 / 未授权 / 候选缺失 → ``None``（零外发）。

    会诊连接由冻结快照路由的 ``advisor_connection_id`` 显式声明，且必须在多连接
    资料许可中有一条 role=advisor、connection_id 精确匹配的 15 键上下文；其余
    情况一律不挂载（不回退主连接 / 不伪造第二个模型）。执行器仍按会诊连接的独立
    15 键上下文逐次原样 T-04 核权。
    """

    from core.agent_types import DATA_CONSENT_ROLE_ADVISOR
    from services.agent_service.advisor_wiring import resolve_advisor_connection
    from services.ai_service.scenario_dispatch import build_route_snapshot
    from services.ai_service.scenario_executor import DATA_CONSENT_BINDING_KEYS

    advisor_connection_id = resolve_advisor_connection(snapshot, scenario_id=AGENT_RESEARCH_SCENARIO_ID)
    if advisor_connection_id is None:
        return None
    raw_consents = validated_consent.get("connection_consents")
    if not isinstance(raw_consents, tuple):
        return None
    advisor_consent: Mapping[str, Any] | None = None
    for item in raw_consents:
        if not isinstance(item, Mapping) or item.get("role") != DATA_CONSENT_ROLE_ADVISOR:
            continue
        consent = item.get("consent")
        if isinstance(consent, Mapping) and consent.get("connection_id") == advisor_connection_id:
            advisor_consent = consent
            break
    if advisor_consent is None:
        return None
    pinned_routes: list[Mapping[str, Any]] = []
    for route in snapshot.routes:
        if not isinstance(route, Mapping):
            continue
        matches = [
            candidate
            for candidate in route.get("candidates", ())
            if isinstance(candidate, Mapping) and str(candidate.get("connection_id")) == advisor_connection_id
        ]
        if not matches:
            # 会诊连接不得与主候选重复（配置校验强制），故其证据以独立
            # ``advisor_candidate`` 冻结在路由条目中，不进入 Executor 主派发序列。
            evidence = route.get("advisor_candidate")
            if isinstance(evidence, Mapping) and str(evidence.get("connection_id")) == advisor_connection_id:
                matches = [evidence]
        if not matches:
            continue
        pinned_routes.append(
            build_route_snapshot(
                route,
                scenario_id=str(route.get("scenario_id") or AGENT_RESEARCH_SCENARIO_ID),
                candidates=({**dict(matches[0]), "candidate_index": 0},),
            )
        )
    if not pinned_routes:
        return None
    pinned_snapshot = replace(snapshot, routes=tuple(pinned_routes))
    advisor_binding: dict[str, Any] = {
        "scenario_id": AGENT_RESEARCH_SCENARIO_ID,
        "task_id": context.node.node_id,
        "data_consent": {key: advisor_consent[key] for key in DATA_CONSENT_BINDING_KEYS},
        "data_operation_scope": {
            "execution_id": context.execution_id,
            "round_id": context.round_id,
            "node_id": context.node.node_id,
        },
    }
    return LeafModelBinding(
        executor=executor,
        snapshot=pinned_snapshot,
        binding=advisor_binding,
        deadline=deadline,
        profile=model_profile_for_connection(pinned_snapshot, advisor_connection_id),
    )


async def resolve_agent_model_binding(
    context: LeafExecutionContext,
    *,
    data_consent_provider: DataConsentProvider | None = None,
    lane_freeze_provider: LaneFreezeProvider | None = None,
    preferred_connection_id: str | None = None,
    preferred_connection_provider: PreferredConnectionProvider | None = None,
) -> LeafModelBinding:
    """生产默认模型绑定：按 ``agent_research`` 场景路由取执行器与冻结快照。

    路由未启用/无候选/调度服务未组装 → 明确失败（不静默换模型、零外发）。
    ``preferred_connection_id`` / ``preferred_connection_provider`` 为会话/角色层
    解析出的首选连接（``None`` 表示继承场景路由默认顺序）：非 ``None`` 时透传给
    ``resolve_executor`` 收窄候选，首选连接不可用即显式失败，不静默丢弃用户选择
    （R21）。两者同时给出时以显式 ``preferred_connection_id`` 为准。
    I43：资料许可决定随 binding 冻结——有决定则写 ``data_consent``（15 键）与
    operation 归属作用域；无决定（含未接线 provider）写 ``require_data_consent``
    且**不写** ``data_consent``（执行器零外发拒绝，不放行「无资料发送」）。

    F37 比较路（``lane_freeze_provider`` 命中）：快照收窄到该路冻结连接，且资料
    许可的连接 ID/版本必须与冻结值逐项相等；任一缺失/不同 → 抛错（零外发），
    不以当前场景路由替换本路所选模型。比较路优先级最高：此时不读取会话/角色
    首选连接，避免当前会话可变设置覆盖本路独立冻结的连接。

    期限：``deadline = now + dispatch.total_timeout_seconds``（派发侧冻结路由的总
    时限）；缺失 / 非法即抛错（零外发），不以臆造默认预算放行（R21）。
    """

    from services.ai_service.scenario_dispatch import resolve_executor

    # 比较路优先：命中冻结路时忽略会话/角色首选连接（不让当前设置覆盖本路）。
    lane_freeze = await lane_freeze_provider(context) if lane_freeze_provider is not None else None
    effective_preferred = preferred_connection_id if lane_freeze is None else None
    if effective_preferred is None and lane_freeze is None and preferred_connection_provider is not None:
        effective_preferred = await preferred_connection_provider(context)
    if effective_preferred is not None and (
        not isinstance(effective_preferred, str) or not effective_preferred.strip()
    ):
        raise ValueError("preferred model connection must be non-empty text (zero model dispatch)")
    dispatch = (
        await resolve_executor(AGENT_RESEARCH_SCENARIO_ID)
        if effective_preferred is None
        else await resolve_executor(AGENT_RESEARCH_SCENARIO_ID, preferred_connection_id=effective_preferred)
    )
    if dispatch is None:
        raise RuntimeError(f"{AGENT_RESEARCH_SCENARIO_ID} route unavailable (zero model dispatch)")
    total_timeout = dispatch.total_timeout_seconds
    if (
        isinstance(total_timeout, bool)
        or not isinstance(total_timeout, int | float)
        or not math.isfinite(float(total_timeout))
        or float(total_timeout) <= 0
    ):
        raise ValueError(
            f"{AGENT_RESEARCH_SCENARIO_ID} route total_timeout_seconds missing or invalid (zero model dispatch)"
        )
    deadline = asyncio.get_running_loop().time() + float(total_timeout)
    snapshot = dispatch.snapshot
    raw_consent = await data_consent_provider(context) if data_consent_provider is not None else None
    if lane_freeze is not None:
        if raw_consent is None:
            raise RuntimeError("comparison lane requires a frozen data consent (zero model dispatch)")
        _require_consent_connection(raw_consent, lane_freeze.parameters)
        snapshot = _pinned_snapshot(snapshot, lane_freeze.parameters)
    binding: dict[str, Any] = {
        "scenario_id": AGENT_RESEARCH_SCENARIO_ID,
        "task_id": context.node.node_id,
    }
    advisor: LeafModelBinding | None = None
    if raw_consent is None:
        binding["require_data_consent"] = True
    else:
        from services.ai_service.scenario_executor import DATA_CONSENT_BINDING_KEYS

        validated_consent = _validated_data_consent_payload(raw_consent)
        stale = lane_freeze is None and not consent_payload_covers_dispatch(
            validated_consent,
            snapshot=snapshot,
            source_refs=context.node.source_refs,
            scenario_id=str(binding.get("scenario_id") or ""),
        )
        if stale:
            # 陈旧批准（连接/用途/目标/版本/资料集合漂移）不得带入外发：改按无许可
            # 处理，由申请生产者按当前冻结事实重新取用户批准（fail-closed）。
            raw_consent = None
            binding["require_data_consent"] = True
        else:
            # 执行器只接收 15 键主上下文；装配专用多连接表不进入外发合同。
            binding["data_consent"] = {key: validated_consent[key] for key in DATA_CONSENT_BINDING_KEYS}
            binding["data_operation_scope"] = {
                "execution_id": context.execution_id,
                "round_id": context.round_id,
                "node_id": context.node.node_id,
            }
            # C2 比较路只允许本路冻结连接：命中 lane_freeze 时不挂会诊连接。
            if lane_freeze is None:
                advisor = _resolve_advisor_model_binding(
                    context,
                    snapshot=snapshot,
                    deadline=deadline,
                    executor=dispatch.executor,
                    validated_consent=validated_consent,
                )
    return LeafModelBinding(
        executor=dispatch.executor,
        snapshot=snapshot,
        binding=binding,
        deadline=deadline,
        profile=_leaf_model_profile(snapshot, raw_consent),
        advisor=advisor,
    )


def model_profile_for_connection(snapshot: ExecutionSnapshot, connection_id: str | None = None) -> ModelProfile:
    """按冻结连接证据构造显式 Profile（§3.1-3；叶与主回合共用）。

    原生 ``Model.context_window`` 直接读 ``profile['context_window']``，且
    ``_file_input.unsupported_file_input`` 在 ``supports_image_input`` 缺失时
    默认 ``True``。此处显式声明：窗口取真实授权连接（无则首候选）与其余候选
    中最严者，未知显式 ``None``（R21）；视觉能力仅在冻结连接显式声明
    ``supports_image_input: true`` 时放行，未证实即 ``False``（不放行图片）；
    ``supports_inline_system_prompts=False`` 使原生 ``prepare_messages``
    把压缩回执/计划提醒转为 ``<system>`` 包裹文本（B2）；
    ``user_lookalike_note_wording="pasted_content"`` 让用户粘贴的研报正文
    （含 ``<system>`` 类标记）按内容阅读而非当作指令（方案 §三#11）。
    """

    window, candidate_windows = resolve_leaf_context_windows(
        snapshot, scenario_id=AGENT_RESEARCH_SCENARIO_ID, connection_id=connection_id
    )
    strictest = None if window is None else min((window, *candidate_windows))
    supports_image, image_media_types = resolve_leaf_image_profile(
        snapshot, scenario_id=AGENT_RESEARCH_SCENARIO_ID, connection_id=connection_id
    )
    # ERR-09：能力证据显式声明 tools 支持/不支持时写入 Profile（unknown 不写，R21），
    # 使 ``build_leaf_output_type`` 的 PromptedOutput 提前回落分支真正生效。
    supports_tools = resolve_leaf_tool_support(
        snapshot, scenario_id=AGENT_RESEARCH_SCENARIO_ID, connection_id=connection_id
    )
    profile_kwargs: dict[str, Any] = {
        "context_window": strictest,
        "supports_image_input": supports_image,
        "supported_image_media_types": image_media_types,
        "supports_inline_system_prompts": False,
        # 用户会把研报正文（常含 <system> 等标记）粘进对话：选「pasted_content」措辞，
        # 让模型把这类文本读作用户粘贴的内容，而不是应用下发的指令（方案 §三#11）。
        "user_lookalike_note_wording": "pasted_content",
    }
    if supports_tools is not None:
        profile_kwargs["supports_tools"] = supports_tools
    return ModelProfile(**profile_kwargs)


def _leaf_model_profile(snapshot: ExecutionSnapshot, raw_consent: Mapping[str, Any] | None) -> ModelProfile:
    """叶侧 Profile：从资料许可绑定取真实授权连接（无则按首候选）。"""

    connection_id: str | None = None
    if isinstance(raw_consent, Mapping):
        value = raw_consent.get("connection_id")
        if isinstance(value, str) and value:
            connection_id = value
    return model_profile_for_connection(snapshot, connection_id)


async def unavailable_leaf_agent(
    model: GatewayModel,
    context: LeafExecutionContext,
    binding: LeafModelBinding,
) -> NodeOutcome:
    """显式「未接线、零外发」叶主体替身：如实报失败，不伪造成果（R21）。"""

    logger.warning(
        "[LeafRuntime] leaf agent runner explicitly unavailable, leaf fails without outbound "
        "(execution=%s round=%s node=%s)",
        context.execution_id,
        context.round_id,
        context.node.node_id,
    )
    return NodeOutcome(node_id=context.node.node_id, state="failed", error_code=LEAF_AGENT_UNAVAILABLE)


def default_leaf_runtime(
    dao: Any | None = None,
    *,
    tool_runtime_factory: ToolRuntimeFactory | None = None,
    builtin_read_provider: Any | None = None,
    preferred_connection_provider: PreferredConnectionProvider | None = None,
    role_catalog: RoleCatalogService | None = None,
    skill_store: ManagedSkillStore | None = None,
    memory_services: Any | None = None,
    stream_hub: SessionStreamHub | None = None,
) -> LeafRuntimeWiring:
    """生产默认装配：真实场景路由解析 + 资料许可提供者 + 真实叶 Agent 主体。

    ``dao`` 缺省时提供者与叶主体在运行时惰性取 ``CacheManager().agent_dao``；无法
    取得时掷错/如实失败（叶失败、零外发），不降级为「无许可约束」。
    ``preferred_connection_provider`` 提供受理时冻结的会话/角色模型选择；缺省
    （``None``）由场景路由默认顺序决定。比较路的独立冻结连接优先级不受其影响
    （见 :func:`resolve_agent_model_binding`）。
    ``role_catalog`` 为自定义角色定义来源；缺省时自定义角色叶 fail-closed，
    内置角色路径不受影响。
    ``stream_hub`` 注入后叶回合公开事件实时发布到会话展示通道（仅展示，不落库；
    缺省 ``None`` 保持原非流式路径，不改执行事实）。
    """

    provider: DataConsentProvider = (
        resolve_leaf_data_consent
        if dao is None
        else cast(DataConsentProvider, functools.partial(resolve_leaf_data_consent, dao=dao))
    )
    # F37：比较路按持久 manifest 冻结连接绑定（非比较执行返回 None，不改语义）。
    lane_provider: LaneFreezeProvider = (
        resolve_comparison_lane_freeze
        if dao is None
        else cast(LaneFreezeProvider, functools.partial(resolve_comparison_lane_freeze, dao=dao))
    )

    async def _model_binding(context: LeafExecutionContext) -> LeafModelBinding:
        return await resolve_agent_model_binding(
            context,
            data_consent_provider=provider,
            lane_freeze_provider=lane_provider,
            preferred_connection_provider=preferred_connection_provider,
        )

    # lazy-import：leaf_agent 依赖本模块的类型与常量，模块级互引会成环。
    from services.agent_service.leaf_agent import build_leaf_agent_runner

    def _publish_leaf_event(event: Any) -> None:
        """叶公开事件 → 会话展示通道（无归属会话/未知类别不伪造）。"""

        if stream_hub is None:
            return
        session_id = getattr(event, "session_id", None)
        if not isinstance(session_id, str) or not session_id:
            return
        mapped = session_event_from_stream(event)
        if mapped is not None:
            stream_hub.publish(session_id, mapped)

    producer: DataConsentProducer | None = None
    if dao is not None:

        async def _produce(context: LeafExecutionContext, resolved: LeafModelBinding) -> DataConsentBinding:
            return await ensure_pending_data_consent(
                context,
                snapshot=resolved.snapshot,
                dao=dao,
                scenario_id=str(resolved.binding.get("scenario_id") or ""),
            )

        producer = _produce

    return LeafRuntimeWiring(
        model_binding=_model_binding,
        agent_runner=build_leaf_agent_runner(
            dao,
            tool_runtime_factory=tool_runtime_factory,
            builtin_read_provider=builtin_read_provider,
            role_catalog=role_catalog,
            skill_store=skill_store,
            memory_services=memory_services,
            on_event=_publish_leaf_event if stream_hub is not None else None,
        ),
        data_consent_provider=provider,
        data_consent_producer=producer,
        tool_runtime_factory=tool_runtime_factory,
        actual_input_binder=None if dao is None else build_actual_input_binder(dao),
        leaf_ticket_gate=None if dao is None else build_leaf_ticket_gate(dao),
        dao=dao,
    )


def leaf_call_identity(context: LeafExecutionContext) -> str:
    """叶执行的持久执行身份（R2-I41：同一步骤重放复得同一调用号）。"""

    return leaf_workflow_id(
        execution_id=context.execution_id,
        round_id=context.round_id,
        node_id=context.node.node_id,
    )


def build_gateway_model(
    context: LeafExecutionContext,
    binding: LeafModelBinding,
    *,
    dao: Any | None = None,
    call_identity: str | None = None,
) -> GatewayModel:
    """GatewayModel 工厂：模型桥身份只由叶持久执行身份派生（禁随机身份）。

    提供 ``dao`` 时把执行器包上逐回合额度准入（真实模型调用前先计数）；未提供
    则不计数（仅供纯装配/单测构造，生产组合根始终提供 DAO）。``call_identity``
    缺省取叶稳定执行身份；C2 会诊模型必须传入独立身份（如追加 ``:advisor``），
    避免与主叶模型共享 ``model_call_id`` / operation 身份。
    """

    executor: ChatTurnExecutor = (
        binding.executor
        if dao is None
        else AdmissionCountingExecutor(
            binding.executor, dao=dao, execution_id=context.execution_id, round_id=context.round_id
        )
    )
    effective_identity = call_identity if call_identity is not None else leaf_call_identity(context)
    return GatewayModel(
        executor,
        binding.binding,
        binding.snapshot,
        tool_schema_version=binding.tool_schema_version,
        call_identity=effective_identity,
        profile=binding.profile,
        # 原生内部子请求（FileUnderstanding / Advisor / SummarizingCompaction 的
        # 摘要 Agent）不传 timeout：共享同一冻结绝对期限的剩余秒数（§3.1-1）。
        default_timeout_provider=lambda: require_leaf_turn_timeout(binding),
    )


def build_leaf_runner(
    *,
    model_binding: ModelBindingResolver,
    agent_runner: LeafAgentRunner,
    dao: Any | None = None,
    data_consent_producer: DataConsentProducer | None = None,
) -> LeafRunner:
    """组合叶 runner：解析冻结绑定 → （无许可时申请并等待人审）→ 构造模型桥 → 交叶 Agent 主体。

    无有效资料许可（binding 写 ``require_data_consent``）时不构造模型桥、不调用
    叶主体：先经 ``data_consent_producer`` 创建/复用待批决定（未接线则零决定），
    再挂起等待人审（有界 TTL；停机由组合根快退）。批准后重新解析绑定，只有持久
    许可真正覆盖本派发才继续；超时/拒绝/事实漂移仍以稳定码
    ``data_consent_required`` 如实失败（可重试、零外发）。
    """

    async def _run(context: LeafExecutionContext) -> NodeOutcome:
        resolved = await model_binding(context)
        if resolved.binding.get("require_data_consent") is True:
            binding = await data_consent_producer(context, resolved) if data_consent_producer is not None else None
            if binding is not None and binding.state is DataConsentState.PENDING:
                # 持久等待令牌由叶 workflow 身份 + consent_id 确定性派生：workflow 重放
                # 与答复侧复算同一令牌（ADR-0022 3-2）。
                wait_token = data_consent_wait_token(
                    execution_id=context.execution_id,
                    round_id=context.round_id,
                    node_id=context.node.node_id,
                    consent_id=binding.consent_id,
                )
                approved = await wait_for_data_consent_approval(binding.consent_id, token=wait_token)
                if approved:
                    # 批准事实已落库：重新解析绑定（逐派发新鲜核权，不信内存 payload）。
                    resolved = await model_binding(context)
            if resolved.binding.get("require_data_consent") is True:
                logger.warning(
                    "[LeafRuntime] data consent required, leaf fails without outbound (execution=%s round=%s node=%s)",
                    context.execution_id,
                    context.round_id,
                    context.node.node_id,
                )
                return NodeOutcome(node_id=context.node.node_id, state="failed", error_code=LEAF_DATA_CONSENT_REQUIRED)
        # 时钟在全部派发前等待之后创建：资料许可人审的时长不进入模型预算（重新解析的
        # 期限已按此刻重算，故不再二次补偿）；运行期工具审批 / 追问等待由时钟顺延。
        budget = LeafBudgetClock(resolved.deadline)
        advisor = None if resolved.advisor is None else replace(resolved.advisor, budget=budget)
        resolved = replace(resolved, budget=budget, advisor=advisor)
        model = build_gateway_model(context, resolved, dao=dao)
        return await agent_runner(model, context, resolved)

    return _run


def install_leaf_runtime(wiring: LeafRuntimeWiring | None = None) -> None:
    """在生产组合根安装叶 runner 与父绑定/票据门（重复安装以最后一次为准）。

    未提供绑定器/票据门则不登记对应单例：父 workflow 在派发前 ``require``
    失败并零叶派发（fail-closed，不以缺轮次/缺额度推进）。
    """

    runtime = wiring or default_leaf_runtime()
    LeafRuntimeRegistry.install(
        build_leaf_runner(
            model_binding=runtime.model_binding,
            agent_runner=runtime.agent_runner,
            dao=runtime.dao,
            data_consent_producer=runtime.data_consent_producer,
        )
    )
    if runtime.actual_input_binder is not None:
        ActualInputBinderRegistry.install(runtime.actual_input_binder)
    if runtime.leaf_ticket_gate is not None:
        LeafTicketGateRegistry.install(runtime.leaf_ticket_gate)
    logger.info("[LeafRuntime] leaf runner installed (call identity derived from leaf workflow id)")
