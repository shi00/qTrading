"""主回合生产模型端口（F01/F03/F16/F21；复用受治理模型调用链）。

设计边界：

- **原生 Agent，无自研外层循环**：主回合直接运行原生 ``pydantic_ai.Agent``——
  其工具循环由原生 Agent 承担；讨论模式挂已准入只读工具 + 原生
  ``AskUser(answerer=None)``，计划模式挂原生 ``Planning(PlanProposalStore,
  enable_subtasks=True)`` + ``AskUser(answerer=None)``。
- **无阻塞两回合澄清**：``AskUser(answerer=None)`` 使 ``Agent.run`` 以
  ``DeferredToolRequests`` 结束；本模块把它投影为既有 ``ClarificationProposal``，
  再由 ``MainTurnRunner``/受理入口落成 ``SaveClarificationDecisionRequest``
  （兼容 ``consume_clarification``），不阻塞当前回合。
- **不另造推理链**：复用 ``agent_research`` 场景路由（``resolve_executor``）与
  既有 ``GatewayModel`` 聊天回合桥；授权/预算/账本仍由执行器与模型桥承担。
- **零研究动作**：回合 Agent 不注册研究工具，也不提供委派端口——讨论/计划按
  构造上不可能产生取数、检索、MCP 研究调用或叶派发。组合根可注入**内部**跨会话
  记忆/历史召回能力（``extra_capabilities``）：只读本地持久化历史与记忆，不触达
  任何外部数据源，不属于研究动作。
- **fail-closed**：场景路由不可用、携带未许可资料、或模型输出为空/非法时抛
  类型化错误并零外发；``CancelledError`` 原样传播（R2）。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Final, Protocol

from pydantic_ai import Agent, CompactionOptions, Conversation, DeferredToolRequests, UsageLimits
from pydantic_ai_harness.ask_user import AskUser, AskUserRequest
from pydantic_ai_harness.deny_unanswered import DenyUnanswered
from pydantic_ai_harness.planning import Planning, PlanStore
from pydantic_ai_harness.wrap_up_at_limits import wrapped_up_by

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    LeafQuestionSpec,
    Mode,
    redacted_user_id,
    stable_id,
)
from services.agent_service.builtin_read_tools import BuiltinReadScope
from services.agent_service.capability_wiring import (
    build_main_turn_capabilities,
    resolve_leaf_tool_support,
    resolve_prompt_cache_settings,
)

#: 主回合模型请求上限（对齐旧 ``ExecutionLoop`` 的 24 回合上限）。
MAIN_TURN_MAX_REQUESTS: Final[int] = 24
#: 主回合工具调用上限（对齐旧 ``ExecutionLoop`` 的 20 次工具调用上限）。
MAIN_TURN_MAX_TOOL_CALLS: Final[int] = 20
from services.agent_service.leaf_runtime import (
    AGENT_RESEARCH_SCENARIO_ID,
    AGENT_TOOL_SCHEMA_VERSION,
    model_profile_for_connection,
)
from services.agent_service.main_turn import (
    ClarificationProposal,
    GovernedTurnResult,
    LoopRunState,
    MainTurnRequest,
)
from services.agent_service.research_budget import research_cost_limit_usd
from services.agent_service.stream_events import (
    SessionStreamEvent,
    SessionStreamHub,
    build_sdk_event_stream_handler,
)
from utils.sanitizers import DataSanitizer

__all__ = ["build_governed_turn_factory", "run_governed_turn"]

logger = logging.getLogger(__name__)

MAIN_TURN_AGENT_NAME: Final[str] = "qtrading-main-turn"


class _ResolvedRoute(Protocol):
    @property
    def executor(self) -> Any: ...

    @property
    def snapshot(self) -> Any: ...

    @property
    def total_timeout_seconds(self) -> float: ...


class RouteResolver(Protocol):
    """场景路由解析契约（测试注入替身；生产走 ``_resolve_route``）。

    调用契约：零参调用（``preferred_connection_id is None``）与关键字调用
    ``preferred_connection_id=...`` 均必须成立——会话/角色模型选择须作用于本次
    路由解析，不可静默丢弃。
    """

    def __call__(self, *, preferred_connection_id: str | None = None) -> Awaitable[_ResolvedRoute | None]: ...


#: 模型桥工厂（测试注入替身；生产为 ``GatewayModel``）。
ModelFactory = Callable[..., Any]
#: 单次原生 Agent 运行（测试注入替身；默认构造并运行原生 ``pydantic_ai.Agent``）。
AgentInvoker = Callable[..., Awaitable[Any]]
#: 主回合展示流回调（仅观察语义；不参与执行与结算）。
StreamEventHandler = Callable[[SessionStreamEvent], object]


_DISCUSS_INSTRUCTIONS: Final[str] = (
    "你是本地投研桌面应用的讨论助手。只依据用户问题与回合提示中已提供的资料直接回答；"
    "本次不取数、不检索、不调用任何外部服务，不得声称已取数或已执行研究。"
    "资料不足时明确说明缺少什么，不编造数据或结论。"
    "问题本身不明确时调用 ask_user 工具提出一个带候选选项的澄清问题，不要用猜测代替提问。"
)
_PLAN_INSTRUCTIONS: Final[str] = (
    "你是本地投研桌面应用的规划助手。把用户问题拆成用户可阅读、可确认的计划步骤，"
    "用 write_plan 工具写入计划；本次只产出计划，不取数、不检索、不调用任何外部服务，"
    "不执行任何步骤。每个步骤必须给出唯一 id、可读 content，并以 depends_on 引用已存在的"
    "步骤 id；步骤之间应可独立理解，不要输出代码或工具调用。"
    "问题本身不明确时调用 ask_user 工具提出一个带候选选项的澄清问题，不要用假设的计划代替提问。"
)


def _turn_prompt(request: MainTurnRequest) -> str:
    if not isinstance(request.mode, Mode):
        raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "invalid turn mode", request.identity.execution_id)
    prompt = request.prompt_text
    if request.clarification_answers:
        # 上一轮澄清的答复只在本轮注入一次（由受理入口消费，不重复取）。
        clarified = "\n".join(
            f"用户已澄清：{fact.question_text} → {fact.answer_text}" for fact in request.clarification_answers
        )
        prompt = f"{prompt}\n\n已澄清信息（以此为准）：\n{clarified}"
    return prompt


async def _resolve_route(preferred_connection_id: str | None = None) -> _ResolvedRoute | None:
    """解析 ``agent_research`` 场景路由；首选连接非空时收窄候选。

    ``None`` 时保持原样调用 ``resolve_executor(scenario_id)``（行为不变）；非
    ``None`` 时透传首选连接，首选不可用由 ``resolve_executor`` 显式抛错。
    """

    from services.ai_service.scenario_dispatch import resolve_executor

    if preferred_connection_id is None:
        return await resolve_executor(AGENT_RESEARCH_SCENARIO_ID)
    return await resolve_executor(AGENT_RESEARCH_SCENARIO_ID, preferred_connection_id=preferred_connection_id)


def _filter_read_tools(request: MainTurnRequest, read_tools: Sequence[Any] | None) -> tuple[Any, ...]:
    """按请求冻结的只读工具白名单过滤；空集表示本回合不挂任何只读工具。"""

    allowed = request.read_tool_names
    return tuple(tool for tool in (read_tools or ()) if getattr(tool, "name", None) in allowed)


def _build_agent(
    model: Any,
    *,
    request: MainTurnRequest,
    plan_store: PlanStore | None,
    read_tools: Sequence[Any] | None,
    unattended: bool = False,
    base_capabilities: Sequence[Any] | None = None,
    extra_capabilities: Sequence[Any] | None = None,
    tool_support: bool | None = None,
) -> Agent[Any, Any]:
    """按模式装配原生 Agent：讨论 = 只读工具 + AskUser；计划 = Planning + AskUser。

    ``base_capabilities`` 为主回合通用能力栈（容错 / Thinking / C7 / 守窗），在模式
    能力之后、组合根注入项之前追加；``unattended`` 为无 UI 场景预留装配位，额外挂
    原生 ``DenyUnanswered``：无人可答的提问/审批在输出阶段即被拒绝，不产出无人消费
    的 ``DeferredToolRequests``。当前生产 S04 夜间预测不经 Agent 主回合，待后续叶级/
    夜间 Agent 入口接入时启用。

    ``tool_support`` 为冻结连接证据里的函数工具能力（``False`` 即显式不支持，
    ``None``/``True`` 按支持处理，R21）：2.81.0 起 ``supports_tools=False`` 对任何
    非空函数工具出站前直抛 ``ModelFeatureUnsupportedError(feature='function_tools')``
    （BRK-02）。计划模式必须依赖函数工具（Planning），前置拒绝并引导换连接；讨论
    模式降级为纯对话（不挂任何函数工具能力），用户照常讨论。
    """

    if request.mode is Mode.PLAN:
        if tool_support is False:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE,
                "plan mode requires a model supporting function tools, zero model dispatch: "
                "switch to a tool-capable connection",
                request.identity.execution_id,
            )
        if plan_store is None:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE,
                "plan store not wired, zero model dispatch",
                request.identity.execution_id,
            )
        capabilities: list[Any] = [
            Planning(
                store=plan_store,
                enable_subtasks=True,
                tools=sorted(request.plan_tool_names) if request.plan_tool_names else None,
            ),
            AskUser(answerer=None),
        ]
        instructions = _PLAN_INSTRUCTIONS
        tools: Sequence[Any] = ()
    elif tool_support is False:
        # 讨论模式纯对话降级（BRK-02）：不挂只读工具 / AskUser / 记忆 / 历史召回。
        capabilities = []
        instructions = _DISCUSS_INSTRUCTIONS
        tools = ()
    else:
        capabilities = [AskUser(answerer=None)]
        instructions = _DISCUSS_INSTRUCTIONS
        tools = _filter_read_tools(request, read_tools)
    # 主回合通用能力栈（零研究动作，只做容错 / 护栏 / 守窗）。
    if base_capabilities:
        capabilities.extend(base_capabilities)
    # 组合根注入的内部能力（跨会话记忆/历史召回）；不新增外部取数或委派。
    if extra_capabilities and tool_support is not False:
        capabilities.extend(extra_capabilities)
    if unattended and tool_support is not False:
        # 原生拒答优先于提问：无人值守运行不阻塞、不留下悬空提问。
        capabilities.insert(0, DenyUnanswered())
    return Agent(
        model,
        name=MAIN_TURN_AGENT_NAME,
        output_type=[str, DeferredToolRequests],
        defer_model_check=True,
        retries=0,
        deps_type=BuiltinReadScope,
        instructions=instructions,
        tools=tools,
        capabilities=capabilities,
        # 与叶同口径的工具并发上限：防并行读库打满本地 PG 连接池/拖卡 UI。
        max_tool_concurrency=4,
    )


def _turn_deadline(total_timeout: Any, execution_id: str) -> float:
    """按冻结路由总时限换算单调时钟绝对期限；缺失/非法即零外发（R21）。"""

    if (
        isinstance(total_timeout, bool)
        or not isinstance(total_timeout, int | float)
        or not math.isfinite(float(total_timeout))
        or float(total_timeout) <= 0
    ):
        raise AgentServiceError(
            AgentErrorCode.CONFIG_UNAVAILABLE,
            f"{AGENT_RESEARCH_SCENARIO_ID} route total_timeout_seconds missing or invalid, zero model dispatch",
            execution_id,
        )
    return asyncio.get_running_loop().time() + float(total_timeout)


def _remaining_turn_timeout(deadline: float, execution_id: str) -> float:
    """绝对期限剩余秒数（桥层与 SDK 同源）；耗尽即不再发起模型请求。"""

    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise AgentServiceError(
            AgentErrorCode.OPERATION_UNKNOWN,
            "main turn deadline exhausted, zero further model dispatch",
            execution_id,
        )
    return remaining


async def _invoke_agent(
    model: Any,
    *,
    request: MainTurnRequest,
    plan_store: PlanStore | None = None,
    read_tools: Sequence[Any] | None = None,
    unattended: bool = False,
    base_capabilities: Sequence[Any] | None = None,
    deadline: float | None = None,
    base_model_settings: Mapping[str, Any] | None = None,
    extra_capabilities: Sequence[Any] | None = None,
    on_event: StreamEventHandler | None = None,
    conversation_out: list[Conversation] | None = None,
    tool_support: bool | None = None,
) -> Any:
    """受治理单次原生 Agent 运行：无研究工具、无委派，固定指令与输出。

    ``conversation_out`` 由调用方提供时，成功运行的原生会话（含用量/暂停态）追加
    其中（ADR-0020 S2：主回合保存以 store 为正本；失败/超限路径不追加）。
    """

    agent = _build_agent(
        model,
        request=request,
        plan_store=plan_store,
        read_tools=read_tools,
        unattended=unattended,
        base_capabilities=base_capabilities,
        extra_capabilities=extra_capabilities,
        tool_support=tool_support,
    )
    run_kwargs: dict[str, Any] = {
        # 与旧 ExecutionLoop 的 LoopLimits 对齐：模型请求 24 次、工具调用 20 次后显式失败。
        # C-2：研究配置了单次费用上限时同源叠加（美元），未配置为 None（不限制）。
        "usage_limits": UsageLimits(
            request_limit=MAIN_TURN_MAX_REQUESTS,
            tool_calls_limit=MAIN_TURN_MAX_TOOL_CALLS,
            cost_limit=research_cost_limit_usd(),
        ),
        # 受理时冻结的前序上下文：以 store 为正本时传会话（含用量/修订/暂停态），
        # 否则沿用历史文本（两者互斥，ADR-0020 S2）。
        # A-5a：受控只读工具按本次执行身份取资料/标的，模型不可指定归属。
        "deps": BuiltinReadScope(user_scope=request.identity.user_scope, execution_id=request.identity.execution_id),
        # OPT-06：原生 ``user_id`` 只收不可逆脱敏标识（R9：不把明文用户域交给
        # 模型请求归属/审计视图）。
        "user_id": redacted_user_id(request.identity.user_scope),
    }
    if request.conversation is not None:
        run_kwargs["conversation"] = request.conversation
    else:
        run_kwargs["message_history"] = list(request.history_messages)
    # ERR-05：提示缓存基础设置无条件成形（默认 {"cache": True}），期限剩余秒数
    # 只追加同一 dict——不得把缓存开关放进 `if deadline is not None:` 条件块内。
    model_settings: dict[str, Any] = dict(base_model_settings or {})
    if deadline is not None:
        # 桥层 model_settings 与 SDK 运行期限同取冻结绝对期限的剩余秒数（§3.1-1）。
        timeout = _remaining_turn_timeout(deadline, request.identity.execution_id)
        model_settings["timeout"] = timeout
        run_kwargs["timeout"] = timeout
    if model_settings:
        run_kwargs["model_settings"] = model_settings
    if on_event is not None:
        # 显式 event_stream_handler 驱动 SDK 走 request_stream（F-02）：主回合
        # 增量文本/工具/压缩事件实时透出。
        run_kwargs["event_stream_handler"] = build_sdk_event_stream_handler(on_event)
    else:
        # 非流式（无订阅者）也挂同一个处理器：只落缓存健康日志，不让
        # ``WarnOnCacheBusts`` 结构化事件无人消费而断档（BUG-06b）。
        run_kwargs["event_stream_handler"] = build_sdk_event_stream_handler()
    if request.compact:
        # B-3：用户显式要求本轮前整理上下文；有无保留重点都走原生压缩入口。
        if request.compact_focus:
            run_kwargs["compact"] = CompactionOptions(focus=request.compact_focus.strip())
        else:
            run_kwargs["compact"] = True
    result = await agent.run(_turn_prompt(request), **run_kwargs)
    if request.mode is Mode.PLAN and wrapped_up_by(result.new_messages()) == "timeout":
        # 期限收尾会把生成过程从中截断，计划可能只写了一半：不得当作完整
        # ``PLANNED`` 落库（R21）。预算/轮次收尾是上游要求模型「先给最终答复」，
        # 计划完整性另由 ``_confirmed_plan_revision`` 校验，不在此一刀切拒绝，
        # 以免完整计划被误判失败。只看本回合新消息，历史收尾帧不得污染后续回合。
        raise AgentServiceError(
            AgentErrorCode.OPERATION_UNKNOWN,
            "main turn plan truncated by run timeout",
            request.identity.execution_id,
        )
    if conversation_out is not None:
        # 成功运行的原生会话交回调用方保存（含 ``deferred_tool_requests`` 暂停态）。
        conversation = getattr(result, "conversation", None)
        if isinstance(conversation, Conversation):
            conversation_out.append(conversation)
    return result.output


async def _confirmed_plan_revision(plan_store: PlanStore | None, execution_id: str) -> int:
    """读回已确认计划版：必须同时存在非空计划项与递增 revision（空计划不算确认，R21）。"""
    if plan_store is None:
        raise AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "plan store not wired", execution_id)
    items = await plan_store.get_items()
    revision = getattr(plan_store, "revision", 0)
    if not items or not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise AgentServiceError(AgentErrorCode.OPERATION_UNKNOWN, "empty plan steps", execution_id)
    return revision


def _clarification_from_deferred(output: DeferredToolRequests, execution_id: str) -> ClarificationProposal:
    """``AskUser`` 的 ``DeferredToolRequests`` → 既有澄清提案（无阻塞两回合澄清）。

    逐题保留原生 ``AskUser`` 的结构（header/正文/候选/是否多选）：多问题场景合并
    可读文本，但每题候选不再被压平丢弃；仅单问题时顶层 ``options`` 同步保留该题
    候选（兼容旧消费者），多问题时顶层 ``options`` 为空以避免无歧义合并。不猜测
    未给出的影响说明（``impact`` 为空），问题结构非法即类型化拒绝。
    """

    texts: list[str] = []
    questions: list[LeafQuestionSpec] = []
    seen_headers: set[str] = set()
    for call in output.calls:
        if output.kind(call.tool_call_id) != "question":
            continue
        try:
            ask_request = AskUserRequest.from_tool_call(call)
        except (TypeError, ValueError) as exc:
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN,
                f"invalid clarification question: {type(exc).__name__}",
                execution_id,
            ) from exc
        for question in ask_request.questions:
            texts.append(f"{question.header}: {question.question}" if question.header else question.question)
            # 多调用携带同名 header 时加稳定序号，避免 UI 逐题选择状态互相覆盖。
            header = question.header
            suffix = 2
            while header in seen_headers:
                header = f"{question.header} ({suffix})"
                suffix += 1
            seen_headers.add(header)
            questions.append(
                LeafQuestionSpec(
                    header=header,
                    question=question.question,
                    options=tuple(option.label for option in question.options if option.label),
                    multi_select=question.multi_select,
                )
            )
    if not questions:
        raise AgentServiceError(
            AgentErrorCode.OPERATION_UNKNOWN,
            "clarification deferred without questions",
            execution_id,
        )
    if len(questions) == 1:
        only = questions[0]
        return ClarificationProposal(text=texts[0], options=only.options, questions=(only,))
    return ClarificationProposal(
        text="\n".join(texts),
        options=(),
        impact="",
        questions=tuple(questions),
    )


async def run_governed_turn(
    request: MainTurnRequest,
    *,
    plan_store: PlanStore | None = None,
    read_tools: Sequence[Any] | None = None,
    resolve_route: RouteResolver = _resolve_route,
    build_model: ModelFactory | None = None,
    invoke_agent: AgentInvoker = _invoke_agent,
    unattended: bool = False,
    extra_capabilities: Sequence[Any] | None = None,
    on_event: StreamEventHandler | None = None,
) -> GovernedTurnResult:
    """一次主回合的受治理原生 Agent 调用（讨论/计划零研究动作，fail-closed）。

    生效模型选择唯一取受理入口冻结在 ``request.preferred_connection_id`` 上的值
    （``None`` 即继承场景路由默认顺序），避免双来源覆盖导致选择被静默忽略。
    """

    identity = request.identity
    effective_connection_id = request.preferred_connection_id
    if request.source_refs:
        # 主回合没有资料许可通道：携带资料即零外发（不放行未许可发送）。
        raise AgentServiceError(
            AgentErrorCode.CONFIG_UNAVAILABLE,
            "attached sources require data consent, zero model dispatch",
            identity.execution_id,
        )
    if request.mode is Mode.PLAN and plan_store is None:
        # 计划模式没有计划存储：原生 Planning 无处落版，零模型派发。
        raise AgentServiceError(
            AgentErrorCode.CONFIG_UNAVAILABLE,
            "plan store not wired, zero model dispatch",
            identity.execution_id,
        )
    route = (
        await resolve_route()
        if effective_connection_id is None
        else await resolve_route(preferred_connection_id=effective_connection_id)
    )
    if route is None:
        raise AgentServiceError(
            AgentErrorCode.CONFIG_UNAVAILABLE,
            "agent_research route unavailable, zero model dispatch",
            identity.execution_id,
        )
    deadline = _turn_deadline(route.total_timeout_seconds, identity.execution_id)
    binding: dict[str, Any] = {
        "scenario_id": AGENT_RESEARCH_SCENARIO_ID,
        "task_id": identity.node_id,
    }
    factory: ModelFactory = build_model if build_model is not None else _default_model_factory
    model = factory(
        route.executor,
        binding,
        route.snapshot,
        tool_schema_version=AGENT_TOOL_SCHEMA_VERSION,
        call_identity=stable_id(
            "main_turn",
            [identity.user_scope, identity.execution_id, identity.round_id, identity.node_id],
        ),
        # §3.1-3：主回合同样按冻结连接证据显式注入 Profile（窗口/视觉/内联系统提示）
        profile=model_profile_for_connection(route.snapshot, effective_connection_id),
        # 原生内部子请求（摘要压缩等）不带 timeout 时共享同一冻结绝对期限的剩余秒数。
        default_timeout_provider=lambda: _remaining_turn_timeout(deadline, identity.execution_id),
    )
    # ERR-11a：能力栈依赖已绑定模型（FileUnderstanding 需按模型 Profile 展开附件），
    # 必须先建模型再建能力栈，不能拿不到模型就静默跳过。
    # BRK-02：冻结连接证据的函数工具能力（False 才降级/拒绝；未声明按支持处理）
    # 必须先解析：能力栈据此裁剪隐藏函数工具（WorkLog / ResetCompaction）。
    tool_support = resolve_leaf_tool_support(
        route.snapshot,
        scenario_id=AGENT_RESEARCH_SCENARIO_ID,
        connection_id=effective_connection_id,
    )
    base_capabilities = build_main_turn_capabilities(
        route.snapshot,
        scenario_id=AGENT_RESEARCH_SCENARIO_ID,
        model=model,
        connection_id=effective_connection_id,
        supports_tools=tool_support is not False,
    )
    conversation_out: list[Conversation] = []
    try:
        invoke_kwargs: dict[str, Any] = {
            "request": request,
            "plan_store": plan_store,
            "read_tools": read_tools,
            "unattended": unattended,
            "base_capabilities": base_capabilities,
            "deadline": deadline,
            "tool_support": tool_support,
            # ERR-05：缓存开关由连接证据决定（默认开启，连接级显式关闭时为 {}）。
            "base_model_settings": resolve_prompt_cache_settings(
                route.snapshot,
                scenario_id=AGENT_RESEARCH_SCENARIO_ID,
                connection_id=effective_connection_id,
            ),
        }
        if extra_capabilities:
            # 仅在确有额外能力时透传，保持既有 invoke_agent 替身签名兼容。
            invoke_kwargs["extra_capabilities"] = extra_capabilities
        if on_event is not None:
            # 仅确有展示订阅通道时透传展示回调；无订阅者时 invoke_agent 仍挂
            # 只落缓存健康日志的处理器（BUG-06b），不影响替身签名兼容。
            invoke_kwargs["on_event"] = on_event
        # ADR-0020 S2：原生会话由运行成功路径交回，随结果返回给保存方。
        invoke_kwargs["conversation_out"] = conversation_out
        output = await invoke_agent(model, **invoke_kwargs)
    except asyncio.CancelledError:
        raise
    except AgentServiceError:
        raise
    except Exception as exc:
        # ADR-0020 S2 策略：异常路径不保存半截会话（整轮回滚，R21）；仅成功运行
        # 的原生会话随结果交回保存方，不把未完成回合冒充已持久化。
        logger.warning(
            "[MainTurnModel] governed turn failed, no fabricated answer (execution=%s): %s",
            identity.execution_id,
            DataSanitizer.sanitize_error(exc),
        )
        raise AgentServiceError(
            AgentErrorCode.OPERATION_UNKNOWN,
            f"main turn model failed: {type(exc).__name__}",
            identity.execution_id,
        ) from exc
    conversation = conversation_out[0] if conversation_out else None
    if isinstance(output, DeferredToolRequests):
        return GovernedTurnResult(
            state=LoopRunState.CLARIFIED,
            clarification=_clarification_from_deferred(output, identity.execution_id),
            conversation=conversation,
        )
    if not isinstance(output, str) or not output.strip():
        raise AgentServiceError(AgentErrorCode.OPERATION_UNKNOWN, "empty main turn answer", identity.execution_id)
    if request.mode is Mode.PLAN:
        await _confirmed_plan_revision(plan_store, identity.execution_id)
        return GovernedTurnResult(state=LoopRunState.PLANNED, text=output, conversation=conversation)
    return GovernedTurnResult(state=LoopRunState.ANSWERED, text=output, conversation=conversation)


def _default_model_factory(*args: Any, **kwargs: Any) -> Any:
    from services.agent_service.model import GatewayModel

    return GatewayModel(*args, **kwargs)


def build_governed_turn_factory(
    *,
    resolve_route: RouteResolver = _resolve_route,
    build_model: ModelFactory | None = None,
    invoke_agent: AgentInvoker = _invoke_agent,
    unattended: bool = False,
    extra_capabilities: Callable[[MainTurnRequest], Sequence[Any]] | None = None,
    stream_hub: SessionStreamHub | None = None,
) -> Callable[[MainTurnRequest, PlanStore | None, Sequence[Any] | None], Callable[[], Any]]:
    """生产主回合端口工厂：组合根注入后，每次回合按请求执行原生 Agent 调用。

    ``extra_capabilities`` 按请求解析内部能力（组合根用于注入跨会话记忆/历史召回）；
    缺省不追加，行为与之前一致。``stream_hub`` 注入后本次回合的展示事件实时
    发布到会话通道（仅展示，不落库、不参与结算）。
    """

    def _factory(
        request: MainTurnRequest,
        plan_store: PlanStore | None,
        read_tools: Sequence[Any] | None,
    ) -> Callable[[], Any]:
        async def _turn() -> GovernedTurnResult:
            resolved_extra = tuple(extra_capabilities(request)) if extra_capabilities is not None else ()
            on_event: StreamEventHandler | None = None
            if stream_hub is not None:
                hub = stream_hub
                identity = request.identity

                def _publish(event: SessionStreamEvent) -> None:
                    hub.publish(
                        identity.session_id,
                        replace(
                            event,
                            execution_id=identity.execution_id,
                            node_id=identity.node_id,
                            source="main_turn",
                        ),
                    )

                on_event = _publish
            return await run_governed_turn(
                request,
                plan_store=plan_store,
                read_tools=read_tools,
                resolve_route=resolve_route,
                build_model=build_model,
                invoke_agent=invoke_agent,
                unattended=unattended,
                extra_capabilities=resolved_extra,
                on_event=on_event,
            )

        return _turn

    return _factory
