"""研究边界与压缩能力的生产装配点（I65 / D7-02 / S3）。

生产消费方：:func:`services.agent_service.leaf_agent.run_leaf_agent` 构造
pydantic-ai ``Agent`` 时把 :func:`build_leaf_request_capabilities` 的产物装入
``capabilities``，严格按 pyproject.toml 锁定版本的真实钩子序正交装配（禁用源零外发 +
窗口守窗 + 原生压缩），不再保留自研压缩器或包装能力。

本模块只做装配与事实读取，不授权（授权仍在派发点按最新事实核定）。

C5 空闲压缩：锁定版本的 ``Agent`` 已暴露 ``compact_history``（用于用户空闲等场景：
对既有消息历史单独发起压缩、不续聊），``Agent.run(compact=True | CompactionOptions)``
亦可在首次模型请求前压缩历史，运行中还可经 ``RunContext.request_compaction`` 请求
压缩；但服务层不持有长期存活的 ``Agent`` 实例，故**不提供** ``compact_session``
（不造假方法）。生产装配的运行中压缩由原生 ``CompactOnRequest`` /
``TieredCompaction`` 及 :class:`OverflowCompactionBridge` 的 ``compact_history``
钩子承担。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, Protocol

from pydantic_ai.capabilities import (
    AbstractCapability,
    CapabilityOrdering,
    CompactionRequest,
    CompactionResult,
    CompactionThreshold,
    FileUnderstanding,
    PrepareTools,
    Thinking,
)
from pydantic_ai.durable_exec.dbos import DBOSDurability
from pydantic_ai.exceptions import FallbackExceptionGroup, ModelAPIError, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import CompactionPart, ModelRequest, ToolCallPart
from pydantic_ai.tools import RunContext
from pydantic_ai_harness.compaction import (
    ClampOversizedMessages,
    ClearToolResults,
    CompactOnRequest,
    DeduplicateFileReads,
    FallbackCompaction,
    InContextCompaction,
    PruneToolResults,
    ResetCompaction,
    ResetNoticePart,
    SlidingWindowCompaction,
    TieredCompaction,
)
from pydantic_ai_harness.adaptive_reasoning import AdaptiveReasoning
from pydantic_ai_harness.announce_current_time import AnnounceCurrentTime
from pydantic_ai_harness.convert_files import ConvertFiles
from pydantic_ai_harness.detect_loops import DetectLoops
from pydantic_ai_harness.label_cross_model_history import LabelCrossModelHistory
from pydantic_ai_harness.repair_tool_arguments import RepairToolArguments
from pydantic_ai_harness.report_remaining_budget import ReportRemainingBudget
from pydantic_ai_harness.report_tool_errors import ReportToolErrors
from pydantic_ai_harness.tool_budgets import ToolBudgets
from pydantic_ai_harness.tool_output_limits import Band, Spill, ToolOutputLimits, Truncate
from pydantic_ai_harness.wrap_up_at_limits import WrapUpAtLimits
from pydantic_ai_harness.warn_on_cache_busts import WarnOnCacheBusts
from pydantic_ai_harness.work_log import InMemoryWorkLogStore, WorkLog

from core.agent_types import AgentErrorCode, AgentServiceError, Mode
from core.model_management_types import (
    CHAT_THINKING_EFFORTS,
    CHAT_THINKING_POLICY_KEYS,
    IMAGE_MIME_TYPES,
    ExecutionSnapshot,
)
from core.prompt_base import RESEARCH_SUMMARY_INSTRUCTIONS_DEFAULT, RESEARCH_SUMMARY_PROMPT_DEFAULT
from services.agent_service.builtin_read_tools import DEFAULT_READ_CHARS, MAX_READ_CHARS
from services.agent_service.capabilities import (
    ContextWindowGate,
    OverflowCompactionBridge,
    ResearchAdmissionGuard,
    ResearchBoundaryPolicy,
    build_summarizing_compaction,
    is_valid_summary_prompt,
)
from services.agent_service.guardrail_wiring import build_output_guardrail, build_tool_argument_guardrail
from services.agent_service.overflow_store import LeafOverflowStore
from services.ai_service.token_budget import OUTPUT_RESERVE_TOKENS

logger = logging.getLogger(__name__)

__all__ = [
    "AGENT_TIMEZONE",
    "BOUNDARY_HOST_WIRED",
    "DaoResearchBoundaryPolicyProvider",
    "MainTurnResetCompactionBridge",
    "ManualInContextCompaction",
    "ResearchBoundaryRunScope",
    "build_agent_resilience_capabilities",
    "build_compaction_capabilities",
    "build_leaf_boundary",
    "build_leaf_request_capabilities",
    "build_main_turn_capabilities",
    "build_research_boundary",
    "resolve_leaf_context_window",
    "resolve_leaf_context_windows",
    "resolve_leaf_image_profile",
    "resolve_leaf_thinking_policy",
    "resolve_leaf_tokenizer_model",
    "resolve_leaf_tool_support",
    "resolve_prompt_cache_settings",
]

#: 边界能力是否已有生产宿主（叶 Agent）消费；生产宿主见模块说明。
BOUNDARY_HOST_WIRED: Final[bool] = True

#: Agent 提示模型的时区（``AnnounceCurrentTime`` 只用日期精度，不引入本地时钟读取）。
AGENT_TIMEZONE: Final[str] = "Asia/Shanghai"
#: 叶内摘要子请求的 durable 步骤名（与叶外层 ``DBOSDurability`` 区分，避免步骤重名）。
LEAF_SUMMARY_DURABILITY_NAME: Final[str] = "leaf_compaction_summary"

#: 工具结果溢出阈值（字符）：达到即落溢出仓并给模型句柄 + 预览。
LEAF_TOOL_OUTPUT_SPILL_CHARS: Final[int] = 8192
#: 溢出后回给模型的预览字符数（头 + 尾）。
LEAF_TOOL_OUTPUT_PREVIEW_CHARS: Final[int] = 8000


def _resolve_frozen_connection(
    snapshot: ExecutionSnapshot, *, scenario_id: str, connection_id: str | None
) -> Mapping[str, Any] | None:
    """按与窗口/思考/缓存一致的连接选择解析冻结连接证据（无则 ``None``）。"""

    candidate_ids, connections = _leaf_route_candidates(snapshot, scenario_id=scenario_id)
    chosen = connection_id or (candidate_ids[0] if candidate_ids else None)
    return connections.get(chosen) if chosen is not None else None


def resolve_leaf_tool_support(
    snapshot: ExecutionSnapshot, *, scenario_id: str, connection_id: str | None = None
) -> bool | None:
    """解析冻结连接的函数工具能力证据 → ``True`` / ``False`` / ``None``（ERR-09）。

    只搬运已保存的能力证据（``capabilities["tools"]["support"]``，来源
    validation / user_declaration）：``supported`` → ``True``、``unsupported`` →
    ``False``、缺失或 ``unknown`` → ``None``（R21：不乐观假定 supports_tools）。
    连接选择与窗口 / 视觉 / 思考 / 缓存同源，保证 Profile 与实际服务连接一致。
    """

    connection = _resolve_frozen_connection(snapshot, scenario_id=scenario_id, connection_id=connection_id)
    if connection is None:
        return None
    capabilities = connection.get("capabilities")
    if not isinstance(capabilities, Mapping):
        return None
    evidence = capabilities.get("tools")
    if not isinstance(evidence, Mapping):
        return None
    support = evidence.get("support")
    if support == "supported":
        return True
    if support == "unsupported":
        return False
    return None


def resolve_prompt_cache_settings(
    snapshot: ExecutionSnapshot, *, scenario_id: str, connection_id: str | None = None
) -> dict[str, Any]:
    """提示缓存基础 ``model_settings``（ERR-05）：默认无条件开启，连接级可显式关闭。

    返回 ``{"cache": True}``；命中连接 ``adapter_options["disable_prompt_cache"] is
    True`` 时返回 ``{}``（显式关闭，不猜默认）。连接解析与窗口/思考档位同一来源
    （``routes[scenario_id].candidates`` → ``connections``），保证缓存开关与实际
    服务连接一致。
    """

    connection = _resolve_frozen_connection(snapshot, scenario_id=scenario_id, connection_id=connection_id)
    adapter_options = connection.get("adapter_options") if connection is not None else None
    if isinstance(adapter_options, Mapping) and adapter_options.get("disable_prompt_cache") is True:
        return {}
    return {"cache": True}


def _format_tool_error(_ctx: Any, info: Any) -> str:
    """工具失败回给模型的最小事实：仅工具名 + 异常类名（R9：不带参数/异常正文）。"""

    return f"工具 {info.name} 调用失败（{type(info.error).__name__}），请调整参数或改用其它工具。"


def build_agent_resilience_capabilities(
    *,
    tool_budget_total: int | None = None,
    wrap_up_before_timeout: bool = True,
    wrap_up_timeout_margin: float = 0.0,
) -> tuple[AbstractCapability[Any], ...]:
    """C8 容错护栏（叶与主回合共用；正交装配，全部为逐调用/逐请求钩子）。

    - ``RepairToolArguments``：参数不合 schema 时让模型修复重试，不直接失败；
    - ``ReportToolErrors``：工具异常按最小事实回给模型（零异常正文外泄，R9）；
    - ``ToolBudgets``：逐运行工具调用总量上限（超限以工具结果拒绝，不中断运行）；
    - ``DetectLoops``：重复/交替调用与重复文本探测（默认 nudge，不抛错）；
    - ``WrapUpAtLimits``：预算将尽时要求模型先给最终答复；``wrap_up_before_timeout``
      控制是否按 ``agent.run(timeout=...)`` 期限提前收尾——叶为 ``True``（抢救
      已有成果落 ``partial``），主回合为 ``False``（截断的计划不得当完整落库，
      由调用方检查 ``wrapped_up_by`` 显式拒绝）；``wrap_up_timeout_margin`` 为
      提前收尾的时刻余量（秒），叶按绑定剩余期限的比例给出，主回合不适用；
    - ``ReportRemainingBudget``：逐请求注入剩余预算（无 spend 限额时不产生内容）；
    - ``AnnounceCurrentTime``：按固定时区注入当前日期（不读本地时钟）；
    - ``LabelCrossModelHistory``：跨模型继承历史显式标注为「非你所写」；
    - ``WarnOnCacheBusts(warn=False)``：提示缓存命中崩塌/未配置按结构化事件流出
      （不裸打控制台），由流投影处理器落日志（ERR-05）。
    """

    return (
        RepairToolArguments(),
        ReportToolErrors(format_error=_format_tool_error),
        ToolBudgets(total=tool_budget_total),
        DetectLoops(),
        WrapUpAtLimits(timeout_margin=wrap_up_timeout_margin if wrap_up_before_timeout else None),
        ReportRemainingBudget(),
        AnnounceCurrentTime(timezone=AGENT_TIMEZONE),
        LabelCrossModelHistory(),
        WarnOnCacheBusts(warn=False),
    )


def _append_thinking_capabilities(
    capabilities: list[AbstractCapability[Any]], thinking_policy: Mapping[str, Any] | None
) -> None:
    """按冻结连接的思考策略挂载原生 ``Thinking`` 与 ``AdaptiveReasoning``。

    ``Thinking`` 负责总开关与 ``thinking_summary``；``AdaptiveReasoning`` 只输出
    逐请求的 ``thinking`` 档位——起跑、工具失败、引用护栏打回重试走 ``deliberate``，
    仅「全部工具结果成功」的续步降为 ``routine``。两者键集不相交（``thinking`` /
    ``thinking_summary``），后挂的 ``AdaptiveReasoning`` 覆盖固定档位而不覆盖摘要，
    满足「动态档位与 ``thinking_summary=True`` 叠加」的硬检查。
    """

    if thinking_policy is None:
        return
    effort = thinking_policy.get("effort")
    capabilities.append(
        Thinking(
            effort=effort if effort is not None else True,
            summary=thinking_policy.get("summary"),
        )
    )
    capabilities.append(
        AdaptiveReasoning(
            deliberate=effort if isinstance(effort, str) else "high",
            routine="low",
        )
    )


def build_main_turn_capabilities(
    snapshot: ExecutionSnapshot,
    *,
    scenario_id: str,
    model: Any,
    connection_id: str | None = None,
) -> tuple[AbstractCapability[Any], ...]:
    """主回合（讨论/计划）能力栈：与叶同源的容错、护栏与守窗装配。

    只追加与具体任务无关的可靠性能力，**不新增研究动作**（主回合仍不注册研究
    工具、不提供委派端口）：

    - C8 容错族（:func:`build_agent_resilience_capabilities`：参数修复 / 工具错误
      最小化 / 环检测 / 预算收尾 / 剩余预算 / 当前日期 / 跨模型历史标注）；
    - ``ConvertFiles``：逐请求把模型 Profile 不支持的栅格图片（含 HEIC/AVIF，经
      ``pillow-heif`` 解码）转成 JPEG/PNG 再外发，历史保留原图；
    - ``FileUnderstanding``：按已绑定模型 Profile 把读不懂的二进制附件展开成描述
      文本（ERR-11a：必须先建模型再建能力栈，不能拿不到模型就跳过）；
    - ``Thinking`` + ``AdaptiveReasoning``：仅在冻结连接显式声明 ``thinking`` 档位时
      挂载；后者按「起跑/失败/打回重试 vs 成功工具结果续步」动态调整档位，不改摘要；
    - C7 护栏：``ToolGuardrail``（工具参数不可见字符审查）+ ``OutputGuardrail``
      （成果文本清理）；
    - 窗口已知时挂 ``WorkLog``（单回合内存日志）+ 压缩分流（自动原因零模型重置 /
      手动原因原生在上下文压缩，ERR-02）+ ``ContextWindowGate``（取路由内最严窗口，
      输入另预留 ``OUTPUT_RESERVE_TOKENS``）；窗口不可知时不挂，由调用方按既有
      fail-closed 语义处理，不猜默认窗口（R21）。
    """

    capabilities: list[AbstractCapability[Any]] = [
        ConvertFiles(),
        FileUnderstanding(model),
        *build_agent_resilience_capabilities(wrap_up_before_timeout=False),
    ]
    thinking_policy = resolve_leaf_thinking_policy(snapshot, scenario_id=scenario_id, connection_id=connection_id)
    _append_thinking_capabilities(capabilities, thinking_policy)
    window, candidate_windows = resolve_leaf_context_windows(
        snapshot, scenario_id=scenario_id, connection_id=connection_id
    )
    if window is not None:
        strictest = min((window, *candidate_windows))
        target_tokens = max(strictest - OUTPUT_RESERVE_TOKENS, 1)
        # 单回合内存日志：随本回合能力栈新建、随回合回收，不跨回合持久化（ADR-0019）。
        work_log = WorkLog(InMemoryWorkLogStore())
        capabilities.append(work_log)
        capabilities.extend(
            build_compaction_capabilities(mode="main_turn", target_tokens=target_tokens, work_log=work_log)
        )
        capabilities.append(
            ContextWindowGate(
                window_tokens=strictest,
                output_reserve_tokens=OUTPUT_RESERVE_TOKENS,
                tokenizer_model=resolve_leaf_tokenizer_model(
                    snapshot, scenario_id=scenario_id, connection_id=connection_id
                ),
                supports_image_input=resolve_leaf_image_profile(
                    snapshot, scenario_id=scenario_id, connection_id=connection_id
                )[0],
            )
        )
    capabilities.extend([build_tool_argument_guardrail(), build_output_guardrail()])
    return tuple(capabilities)


def _build_tool_output_limits() -> ToolOutputLimits[Any]:
    """C5 工具输出溢出：超阈值结果落单叶有界内存仓，失败回落截断。

    每次调用新建 ``LeafOverflowStore``（每叶运行独立），避免不同运行共享溢出
    载荷；``Spill`` 写失败（如单条超上限）由 ``then=Truncate()`` 收口，运行不中断。
    """

    return ToolOutputLimits(
        bands=[
            Band(
                over=LEAF_TOOL_OUTPUT_SPILL_CHARS,
                action=Spill(preview_chars=LEAF_TOOL_OUTPUT_PREVIEW_CHARS, then=Truncate()),
            )
        ],
        store=LeafOverflowStore(),
    )


def resolve_leaf_thinking_policy(
    snapshot: ExecutionSnapshot, *, scenario_id: str, connection_id: str | None = None
) -> Mapping[str, Any] | None:
    """解析冻结连接的思考档位（``connections[chosen].thinking``）。

    连接选择与 :func:`resolve_leaf_context_windows` 完全一致，保证思考档位与窗口 /
    tokenizer 来自同一连接。未声明或字段非法 → ``None``（不启用 ``Thinking``，
    不猜默认档位）；合法值只允许 ``CHAT_THINKING_POLICY_KEYS`` 内的键与
    ``CHAT_THINKING_EFFORTS`` 内的 effort、布尔 summary。
    """

    candidate_ids, connections = _leaf_route_candidates(snapshot, scenario_id=scenario_id)
    if not candidate_ids:
        return None
    chosen = connection_id or candidate_ids[0]
    if chosen not in candidate_ids:
        return None
    connection = connections.get(chosen)
    if connection is None:
        return None
    raw = connection.get("thinking")
    if not isinstance(raw, Mapping):
        return None
    if set(raw) - CHAT_THINKING_POLICY_KEYS:
        logger.warning("[CapabilityWiring] connection thinking policy has unknown keys; ignoring")
        return None
    effort = raw.get("effort")
    summary = raw.get("summary")
    if effort is not None and effort not in CHAT_THINKING_EFFORTS:
        logger.warning("[CapabilityWiring] connection thinking effort unsupported; ignoring")
        return None
    if summary is not None and not isinstance(summary, bool):
        logger.warning("[CapabilityWiring] connection thinking summary is not a bool; ignoring")
        return None
    if effort is None and summary is None:
        return None
    policy: dict[str, Any] = {}
    if effort is not None:
        policy["effort"] = effort
    if summary is not None:
        policy["summary"] = summary
    return policy


@dataclass(frozen=True, slots=True)
class ResearchBoundaryRunScope:
    """一次叶运行的边界作用域（叶 Agent 装配作为 ``RunContext.deps`` 注入）。"""

    user_scope: str
    execution_id: str


class _BoundarySourceReader(Protocol):
    async def read_boundary_source_keys(
        self, *, user_scope: str, execution_id: str
    ) -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]]: ...


@dataclass(frozen=True, slots=True)
class DaoResearchBoundaryPolicyProvider:
    """按运行作用域从 DAO 读取活跃/禁用来源键，产出边界策略。

    ``mode`` / 工具名 / 窗口由装配侧冻结注入；来源键每次请求新鲜读取（不禁用
    缓存假象）。窗口未知（``None``）原样保留，由能力拒绝放行（R21）。
    """

    dao: _BoundarySourceReader
    mode: Mode
    allowed_tool_names: frozenset[str]
    context_window_tokens: int | None
    estimated_input_tokens: int | None = None
    candidate_context_windows: tuple[int, ...] = ()
    #: 输出预留 token（按真实授权模型的响应预算），窗口门比较「输入 + 预留」。
    output_reserve_tokens: int = 0
    #: 冻结连接的实际模型引用（``provider/model``），供输入 token 按该模型 tokenizer
    #: 计数；``None`` 表示无法证明（计数按估算并如实标记未核，R21）。
    tokenizer_model: str | None = None

    async def __call__(self, ctx: Any) -> ResearchBoundaryPolicy:
        deps = getattr(ctx, "deps", None)
        user_scope = getattr(deps, "user_scope", None)
        execution_id = getattr(deps, "execution_id", None)
        if not isinstance(user_scope, str) or not user_scope or not isinstance(execution_id, str) or not execution_id:
            raise AgentServiceError(
                AgentErrorCode.POLICY_DENIED,
                "research boundary scope unavailable; refusing to guess active sources",
                "research_boundary",
            )
        active, disabled = await self.dao.read_boundary_source_keys(user_scope=user_scope, execution_id=execution_id)
        return ResearchBoundaryPolicy(
            mode=self.mode,
            allowed_tool_names=self.allowed_tool_names,
            active_source_keys=active,
            disabled_source_keys=disabled,
            context_window_tokens=self.context_window_tokens,
            estimated_input_tokens=self.estimated_input_tokens,
            candidate_context_windows=self.candidate_context_windows,
            output_reserve_tokens=self.output_reserve_tokens,
            tokenizer_model=self.tokenizer_model,
        )


def build_research_boundary(provider: DaoResearchBoundaryPolicyProvider) -> ResearchAdmissionGuard:
    """叶 Agent 构造处的唯一准入守卫装配入口。"""

    return ResearchAdmissionGuard(policy_provider=provider)


def _leaf_route_candidates(
    snapshot: ExecutionSnapshot, *, scenario_id: str
) -> tuple[tuple[str, ...], dict[str, Mapping[str, Any]]]:
    """场景路由的候选连接序（用户序）+ 连接表；路由/候选缺失即空。

    窗口与 tokenizer 模型必须来自同一次选择：两者共用本解析，避免选到不同连接。
    """

    if not isinstance(scenario_id, str) or not scenario_id:
        return (), {}
    route = next(
        (item for item in snapshot.routes if isinstance(item, Mapping) and item.get("scenario_id") == scenario_id),
        None,
    )
    if route is None:
        return (), {}
    candidates = route.get("candidates")
    if not isinstance(candidates, Sequence) or isinstance(candidates, (str, bytes)) or not candidates:
        return (), {}
    candidate_ids: list[str] = []
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        value = candidate.get("connection_id")
        if isinstance(value, str) and value:
            candidate_ids.append(value)
    if not candidate_ids:
        return (), {}
    connections: dict[str, Mapping[str, Any]] = {}
    for connection in snapshot.connections:
        if not isinstance(connection, Mapping):
            continue
        connection_id = connection.get("connection_id")
        if isinstance(connection_id, str) and connection_id:
            connections.setdefault(connection_id, connection)
    return tuple(candidate_ids), connections


def resolve_leaf_context_windows(
    snapshot: ExecutionSnapshot, *, scenario_id: str, connection_id: str | None = None
) -> tuple[int | None, tuple[int, ...]]:
    """解析叶运行所用连接的上下文窗口与其余候选窗口（D9 / I47）。

    路径：``routes[scenario_id].candidates[*].connection_id`` →
    ``connections[connection_id].context_window``。

    - ``connection_id`` 给定时取该连接（调用方传**真实授权连接**，如资料许可绑定
      的 connection）；缺省取用户序首候选；
    - 返回值首项为选定连接的窗口；第二项为路由内**其余**候选的可用窗口，供
      边界判定取最严者（候选回退不得以更大窗口放行）；
    - 路由/候选/连接/窗口任一缺失或非法 → 首项 ``None``：由能力按「窗口未知
      拒绝放行」处理（R21），不猜默认窗口；``connection_id`` 不在本路由候选内
      同样 ``None``（授权连接与场景路由不一致即无法核定）。
    """

    candidate_ids, connections = _leaf_route_candidates(snapshot, scenario_id=scenario_id)
    if not candidate_ids:
        return None, ()
    chosen = connection_id or candidate_ids[0]
    if chosen not in candidate_ids:
        return None, ()
    windows: dict[str, int] = {}
    for candidate_id in candidate_ids:
        connection = connections.get(candidate_id)
        if connection is None:
            continue
        window = connection.get("context_window")
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            continue
        windows[candidate_id] = window
    return windows.get(chosen), tuple(window for key, window in windows.items() if key != chosen)


def resolve_leaf_tokenizer_model(
    snapshot: ExecutionSnapshot, *, scenario_id: str, connection_id: str | None = None
) -> str | None:
    """解析叶运行所用冻结连接的实际模型引用（``provider/model``，D9 同源）。

    连接选择与 :func:`resolve_leaf_context_windows` 完全一致（同一候选序与同一
    ``connection_id`` 语义），保证「窗口来自哪条连接」与「tokenizer 来自哪条连接」
    不漂移。连接未声明 ``model``、路由/候选/连接缺失或 ``connection_id`` 不在路由
    候选内 → ``None``：调用方只能按估算计数并如实标记未核（R21），不得回退到叶
    模型桥的固定别名或默认分词器。
    """

    candidate_ids, connections = _leaf_route_candidates(snapshot, scenario_id=scenario_id)
    if not candidate_ids:
        return None
    chosen = connection_id or candidate_ids[0]
    if chosen not in candidate_ids:
        return None
    connection = connections.get(chosen)
    if connection is None:
        return None
    raw_model = connection.get("model")
    if not isinstance(raw_model, str) or not raw_model:
        return None
    provider = connection.get("provider")
    if isinstance(provider, str) and provider:
        return f"{provider}/{raw_model}"
    return raw_model


def resolve_leaf_image_profile(
    snapshot: ExecutionSnapshot, *, scenario_id: str, connection_id: str | None = None
) -> tuple[bool, tuple[str, ...]]:
    """解析冻结连接的视觉直传证据 → ``(supports_image_input, media_types)``。

    连接须显式声明 ``supports_image_input: true`` 才放行；未声明/非布尔真即
    ``(False, ())``（未证实不放行，R21）。可接受分型取
    ``IMAGE_MIME_TYPES`` 白名单（桥层无其它分型的直传语义）。连接选择与
    :func:`resolve_leaf_context_windows` 完全一致。
    """

    candidate_ids, connections = _leaf_route_candidates(snapshot, scenario_id=scenario_id)
    if not candidate_ids:
        return False, ()
    chosen = connection_id or candidate_ids[0]
    if chosen not in candidate_ids:
        return False, ()
    connection = connections.get(chosen)
    if connection is None:
        return False, ()
    if connection.get("supports_image_input") is not True:
        return False, ()
    declared = connection.get("supports_image_media_types")
    if isinstance(declared, Sequence) and not isinstance(declared, (str, bytes)):
        accepted = tuple(mime for mime in IMAGE_MIME_TYPES if mime in declared)
    else:
        accepted = ()
    return True, accepted or IMAGE_MIME_TYPES


def resolve_leaf_context_window(snapshot: ExecutionSnapshot, *, scenario_id: str) -> int | None:
    """解析叶运行所用首候选连接的上下文窗口（D9；兼容入口，等价于
    :func:`resolve_leaf_context_windows` 的首项）。"""

    return resolve_leaf_context_windows(snapshot, scenario_id=scenario_id)[0]


def build_leaf_boundary(
    dao: _BoundarySourceReader,
    *,
    snapshot: ExecutionSnapshot,
    scenario_id: str,
    connection_id: str | None = None,
) -> ResearchAdmissionGuard:
    """叶 Agent 的生产准入守卫：执行模式 + 空工具集 + 授权连接窗口 + 输出预留（D9）。

    ``connection_id`` 为派发时冻结的真实授权连接（缺省取首候选）；路由其余候选
    的窗口一并交给守卫取最严者，``OUTPUT_RESERVE_TOKENS`` 从窗口预算中预留，
    不把整窗当可用输入。
    """

    window, candidate_windows = resolve_leaf_context_windows(
        snapshot, scenario_id=scenario_id, connection_id=connection_id
    )
    provider = DaoResearchBoundaryPolicyProvider(
        dao=dao,
        mode=Mode.EXECUTE,
        allowed_tool_names=frozenset(),
        context_window_tokens=window,
        estimated_input_tokens=None,
        candidate_context_windows=candidate_windows,
        output_reserve_tokens=OUTPUT_RESERVE_TOKENS,
        tokenizer_model=resolve_leaf_tokenizer_model(snapshot, scenario_id=scenario_id, connection_id=connection_id),
    )
    return build_research_boundary(provider)


def _mode_tool_filter(mode: Mode, allowed_tool_names: frozenset[str]) -> Any:
    """原生 ``PrepareTools`` 的按模式过滤（执行模式不额外收窄）。"""

    def _prepare(_ctx: Any, tool_defs: list[Any]) -> list[Any]:
        if mode is Mode.EXECUTE:
            return tool_defs
        return [tool for tool in tool_defs if tool.name in allowed_tool_names]

    return _prepare


def _file_read_key(call: ToolCallPart) -> str | None:
    """``DeduplicateFileReads`` 的文件键：同一次读取（工具 + 参数）只保留最新。

    覆盖内置只读业务工具（列表/资料切片/标的 PIT 三件套）与通用读文件/读工具
    结果族；参数一律经 ``args.get`` 读取并校验类型，缺失或畸形返回 ``None``
    （不去重、不猜测、不在压缩期抛 ``KeyError``）。
    """

    try:
        args = call.args_as_dict()
    except (TypeError, ValueError):
        return None

    if call.tool_name == "list_prepared_sources":
        return "list_prepared_sources"

    if call.tool_name == "read_prepared_source":
        source_id = args.get("source_id")
        if not isinstance(source_id, str) or not source_id:
            return None
        offset = args.get("offset", 0)
        # 缺省 limit 必须与工具真实默认值一致：否则「同参不同键」会让去重漏命中。
        limit = args.get("limit", DEFAULT_READ_CHARS)
        if isinstance(offset, bool) or not isinstance(offset, int):
            return None
        if isinstance(limit, bool) or not isinstance(limit, int):
            return None
        # 与工具真实切片归一化保持一致（builtin_read_tools._pick_body_slice）：
        # start=max(0, offset)、size=min(max(1, limit), MAX_READ_CHARS)。
        start = max(0, offset)
        size = min(max(1, limit), MAX_READ_CHARS)
        return f"read_prepared_source:{source_id}:{start}:{size}"

    if call.tool_name in {"read_scoped_stock_overview", "read_scoped_financials", "read_scoped_news"}:
        ts_code = args.get("ts_code")
        as_of = args.get("as_of")
        if not isinstance(ts_code, str) or not ts_code or not isinstance(as_of, str) or not as_of:
            return None
        return f"{call.tool_name}:{ts_code}:{as_of}"

    if call.tool_name not in {"read_file", "read_tool_result", "grep_tool_result"}:
        return None
    key = args.get("path") or args.get("file_path") or args.get("handle")
    if not isinstance(key, str) or not key:
        return None
    return f"{call.tool_name}:{key}"


@dataclass(kw_only=True)
class ManualInContextCompaction(InContextCompaction):
    """仅在用户显式 ``manual`` 请求时做在上下文压缩（2.81.0 语义适配）。

    2.81.0 起压缩策略不再自行判定触发条件：``InContextCompaction`` 不再带
    ``automatic`` 开关，且只拒绝 ``context_overflow``；``TieredCompaction`` 也会
    接受 ``manual``。若不显式约束，用户手动「整理上下文」会先撞上零模型的分层链，
    丢失「会话自身模型 + 热缓存前缀」的原文摘要语义（ADR-0019 / ERR-02）。

    因此本适配器同时声明两件事：

    - 原因门控：仅 ``manual`` 放行，其余原因返回 ``None`` 交给后续能力；
    - 询问顺序：``wraps=[TieredCompaction]`` 保证手动压缩先问在上下文压缩。
    """

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(wraps=[TieredCompaction])

    async def compact_history(self, ctx: RunContext[Any], request: CompactionRequest) -> CompactionResult | None:
        if request.reason != "manual":
            return None
        return await super().compact_history(ctx, request)


@dataclass(kw_only=True)
class MainTurnResetCompactionBridge(AbstractCapability[Any]):
    """ADR-0019 主回合压缩分流（ERR-02）：自动压缩零模型重置，手动压缩交原生 ``InContextCompaction``。

    ``compact_history`` 按能力序询问、首个非 ``None`` 结果生效，本桥因此必须排在
    ``InContextCompaction`` 外层（:meth:`get_ordering`）：

    - ``manual``（用户显式「整理上下文」，可带保留重点）：返回 ``None``，交给原生
      ``InContextCompaction`` 以会话自身模型与热缓存前缀生成「摘要 + 逐字引用」，
      不另建摘要模型、不脱离账本；
    - 其余原因（``threshold`` / ``context_overflow`` / ``cache_expiry`` /
      ``model_requested`` / ``model_switch``）：复用 ADR-0019 的 ``ResetCompaction``
      语义（清空历史 + 指向同一 ``WorkLog`` 的公告），**零模型调用**；压后仍超窗由
      ``ContextWindowGate`` 终审拒绝，不伪造已压缩。

    框架契约要求 ``CompactionResult`` 携带自身 ``part`` 作为最新的压缩边界，故把
    重置公告部件改写为 ``CompactionPart``；保留的用户轮次与尾部工具对原样保留。
    无安全切点（未压缩）返回 ``None``，不伪造已压缩。
    """

    reset: ResetCompaction[Any]
    id: str | None = "main_turn_reset_bridge"

    def get_ordering(self) -> CapabilityOrdering:
        # 先于 InContextCompaction 被询问：自动压缩不消耗模型调用，仅 manual 放行。
        return CapabilityOrdering(wraps=[InContextCompaction])

    async def compact_history(self, ctx: RunContext[Any], request: CompactionRequest) -> CompactionResult | None:
        if request.reason == "manual":
            return None
        # 2.81.0：策略不再暴露 ``compact(messages, ctx)``，复用原生
        # ``ResetCompaction.compact_history`` 的请求语义（含手工触发判定）。
        reset_result = await self.reset.compact_history(ctx, request)
        if reset_result is None:
            return None
        compacted = list(reset_result.messages)
        notice_index = next(
            (
                index
                for index, message in enumerate(compacted)
                if isinstance(message, ModelRequest)
                and any(isinstance(part, ResetNoticePart) for part in message.parts)
            ),
            None,
        )
        if notice_index is None:
            return None
        message = compacted[notice_index]
        assert isinstance(message, ModelRequest)  # 由上面的筛选保证
        notice = next(part for part in message.parts if isinstance(part, ResetNoticePart))
        boundary = CompactionPart(content=str(notice.content))
        messages = list(compacted)
        messages[notice_index] = replace(
            message, parts=[boundary if part is notice else part for part in message.parts]
        )
        return CompactionResult(messages=messages, part=boundary, handler="main_turn_reset")


def _summarizing_fallback_chain(
    *,
    target_tokens: int,
    summary_keep_messages: int,
    summary_kwargs: Mapping[str, Any],
) -> FallbackCompaction[Any]:
    """摘要压缩兜底链：摘要失败（拒发/重试耗尽）时降级零成本滑窗。

    ``TieredCompaction`` 直接调用各 tier 的 ``compact`` 且只按 ``skip_on`` 跳过
    自身触发器异常；把摘要层显式包进 ``FallbackCompaction`` 后，摘要抛出模型类
    异常即按链降级到滑窗，不再让整轮研究因摘要失败而炸毁（C-3.1）。

    ``fallback_on`` 必须显式包含 ``UsageLimitExceeded``：2.80.0 起摘要请求提前
    计入 ``WrapUpAtLimits``，预算将尽时摘要没有请求额度可用而抛该异常，官方
    默认三元组不含它，会让压缩把整叶炸毁（ERR-07）。
    """

    return FallbackCompaction(
        [
            build_summarizing_compaction(
                model=None, max_tokens=target_tokens, keep_messages=summary_keep_messages, **summary_kwargs
            ),
            SlidingWindowCompaction(receipts=True),
        ],
        fallback_on=(ModelAPIError, FallbackExceptionGroup, UnexpectedModelBehavior, UsageLimitExceeded),
    )


CompactionMode = Literal["main_turn", "leaf"]


def build_compaction_capabilities(
    *,
    mode: CompactionMode,
    target_tokens: int,
    work_log: WorkLog | None = None,
    summary_keep_messages: int = 6,
    summary_kwargs: Mapping[str, Any] | None = None,
) -> tuple[AbstractCapability[Any], ...]:
    """压缩栈唯一装配入口（C-3.1）：按 ``mode`` 产出与重构前等价的能力集合。

    列表相对顺序不影响执行（各能力经 ``get_ordering()`` 声明先后）；主/叶差异仅由
    ``mode`` 表达，避免两处内联装配漂移。

    - ``main_turn``（ADR-0019）：``CompactionThreshold``（阈值硬绑定零模型重置桥，
      2.81.0 起策略不再自行判定触发）+ ``MainTurnResetCompactionBridge``（自动压缩
      零模型重置）+ ``ManualInContextCompaction``（仅手动压缩，会话自身模型 + 热缓存
      前缀，ERR-02）+ ``TieredCompaction([ClearToolResults(), SlidingWindowCompaction(receipts=True),
      ResetCompaction(work_log, keep_messages=2)])``——不挂摘要模型层，也不挂
      ``OverflowCompactionBridge``；
    - ``leaf``（C-3.1）：``CompactionThreshold``（阈值绑定四级链，decline 时允许其它
      能力兜底）+ ``TieredCompaction([DeduplicateFileReads,
      ClearToolResults, FallbackCompaction([SummarizingCompaction,
      SlidingWindowCompaction])])`` + ``ClampOversizedMessages`` +
      ``CompactOnRequest``（无参：模型主动请求，压缩由同一四级链承担）+
      ``ManualInContextCompaction`` + ``OverflowCompactionBridge``。

    不猜窗口：``target_tokens`` 由调用方按已知窗口算好后传入；窗口未知时不得调用本
    函数（与两个 builder 的 fail-closed 前置一致，R21）。
    """

    if isinstance(target_tokens, bool) or not isinstance(target_tokens, int) or target_tokens < 1:
        raise ValueError("target_tokens must be an int >= 1")

    if mode == "main_turn":
        if not isinstance(work_log, WorkLog):
            raise ValueError("main_turn compaction requires a WorkLog")
        reset = ResetCompaction(work_log, keep_messages=2)
        bridge = MainTurnResetCompactionBridge(reset=reset)
        return (
            # 2.81.0：压缩策略不再自行判定触发条件，自动阈值改由核心
            # ``CompactionThreshold`` 显式请求；此处把阈值硬绑定到本桥（零模型重置，
            # ADR-0019），保证 threshold 只会走零模型路径，InContextCompaction 只在
            # 用户手动压缩（unscoped）时被询问。
            CompactionThreshold(tokens=target_tokens, capability=bridge, fallback=False),
            # 自动压缩（threshold/context_overflow 等）零模型重置；仅 manual 放行给
            # InContextCompaction，由 get_ordering 的 wraps 约束保证询问顺序。
            bridge,
            ManualInContextCompaction(),
            TieredCompaction(
                [
                    ClearToolResults(),
                    SlidingWindowCompaction(receipts=True),
                    # 只作为最后一级策略：TieredCompaction 直接调 compact()，不触发自身触发器。
                    ResetCompaction(work_log, keep_messages=2),
                ],
                target_tokens=target_tokens,
            ),
        )

    if mode == "leaf":
        if (
            isinstance(summary_keep_messages, bool)
            or not isinstance(summary_keep_messages, int)
            or summary_keep_messages < 0
        ):
            raise ValueError("summary_keep_messages must be an int >= 0")
        if summary_kwargs is None:
            raise ValueError("leaf compaction requires summary_kwargs")
        kwargs: Mapping[str, Any] = summary_kwargs

        def chain() -> FallbackCompaction[Any]:
            return _summarizing_fallback_chain(
                target_tokens=target_tokens,
                summary_keep_messages=summary_keep_messages,
                summary_kwargs=kwargs,
            )

        leaf_tiered = TieredCompaction(
            [
                DeduplicateFileReads(file_key=_file_read_key),
                ClearToolResults(),
                chain(),
            ],
            target_tokens=target_tokens,
        )
        return (
            # 2.81.0：阈值必须显式挂载，否则压缩策略永不运行；绑定到四级链，
            # 由它承接 threshold 自动压缩（decline 时允许其它能力兜底，保留
            # 旧 OverflowCompactionBridge 的溢出语义）。
            CompactionThreshold(tokens=target_tokens, capability=leaf_tiered, fallback=True),
            leaf_tiered,
            ClampOversizedMessages(max_part_tokens=max(target_tokens // 4, 1)),
            CompactOnRequest(),
            # ERR-05/ERR-02：manual/threshold 等自动原因优先用会话自身模型读热缓存前缀
            # 生成「摘要 + 逐字引用」；context_overflow 由 InContextCompaction 显式放行，
            # 落到末尾 OverflowCompactionBridge 的摘要兜底。
            ManualInContextCompaction(),
            OverflowCompactionBridge(
                keep_tokens=max(target_tokens // 8, 1),
                keep_messages=summary_keep_messages,
                **kwargs,
            ),
        )

    raise ValueError(f"unknown compaction mode: {mode!r}")


def build_leaf_request_capabilities(
    dao: _BoundarySourceReader,
    *,
    snapshot: ExecutionSnapshot,
    scenario_id: str,
    connection_id: str | None = None,
    model: Any,
    mode: Mode = Mode.EXECUTE,
    allowed_tool_names: frozenset[str] = frozenset(),
    summary_enabled: bool = True,
    summary_keep_messages: int = 6,
    summary_prompt: str = RESEARCH_SUMMARY_PROMPT_DEFAULT,
    summary_instructions: str = RESEARCH_SUMMARY_INSTRUCTIONS_DEFAULT,
    thinking_policy: Mapping[str, Any] | None = None,
    tool_budget_total: int | None = None,
    wrap_up_timeout_margin: float = 0.0,
) -> tuple[AbstractCapability[Any], ...]:
    """叶请求能力按 pyproject.toml 锁定版本的真实钩子序装配（S3；不造包装类）。

    1. ``prepare_tools``：原生 ``PrepareTools`` 按 ``Mode`` 过滤 + 原生
       ``PruneToolResults()``；
    2. ``before_model_request``：:class:`ResearchAdmissionGuard`（禁用源零外发 + 窗口
       已知校验）→ 仅当 ``strictest_window`` 已知时挂原生 ``TieredCompaction``
       （显式整数 ``target_tokens``，杜绝 ``DEFAULT_CONTEXT_WINDOW``；摘要层包
       ``FallbackCompaction``，模型类异常降级零成本滑窗）+
       ``ClampOversizedMessages`` + ``CompactOnRequest``（同一兜底链）；
    3. ``prepare_model_request`` + ``get_wrapper_model``：原生 ``ConvertFiles``（把
       模型 Profile 不支持的栅格图片转成 JPEG/PNG，``get_ordering()`` 已排在
       ``FileUnderstanding`` 之前）→ 原生 ``FileUnderstanding`` 直挂 →
       :class:`ContextWindowGate`（请求压缩 + 最终载荷终审守窗）；
    4. ``compact_history``：:class:`OverflowCompactionBridge` 委托原生
       ``SummarizingCompaction``。

    另外装配 C8 容错护栏（:func:`build_agent_resilience_capabilities`：参数修复 /
    工具错误最小化 / 工具预算 / 环检测 / 预算收尾 / 剩余预算 / 当前日期 / 跨模型
    历史标注）与 C6 思考控制（``thinking_policy`` 显式给出时才挂 ``Thinking`` +
    ``AdaptiveReasoning`` 动态档位）。

    摘要资产（``summary_prompt``/``summary_instructions``/``summary_keep_messages``）
    由调用方从研究配置注入；``summary_enabled=False`` 时只保留文件理解与窗口门
    （不装配摘要压缩，超窗即由窗口门 fail-closed）。摘要请求自身另按同一连接窗口
    守窗（``SummaryRequestWindowGuard``），替代旧片段守窗。

    窗口不可知时不挂压缩/窗口能力：由准入守卫显式 ``POLICY_DENIED``（R21），
    不猜默认窗口。
    """

    guard = build_leaf_boundary(dao, snapshot=snapshot, scenario_id=scenario_id, connection_id=connection_id)
    capabilities: list[AbstractCapability[Any]] = [
        guard,
        PrepareTools(_mode_tool_filter(mode, allowed_tool_names)),
        PruneToolResults(),
        _build_tool_output_limits(),
        ConvertFiles(),
        *build_agent_resilience_capabilities(
            tool_budget_total=tool_budget_total, wrap_up_timeout_margin=wrap_up_timeout_margin
        ),
    ]
    _append_thinking_capabilities(capabilities, thinking_policy)
    window, candidate_windows = resolve_leaf_context_windows(
        snapshot, scenario_id=scenario_id, connection_id=connection_id
    )
    if window is None:
        return tuple(capabilities)
    strictest = min((window, *candidate_windows))
    target_tokens = max(strictest - OUTPUT_RESERVE_TOKENS, 1)
    if not isinstance(summary_enabled, bool):
        raise ValueError("summary_enabled must be a bool")
    if (
        isinstance(summary_keep_messages, bool)
        or not isinstance(summary_keep_messages, int)
        or summary_keep_messages < 0
    ):
        raise ValueError("summary_keep_messages must be an int >= 0")
    if not isinstance(summary_prompt, str) or not is_valid_summary_prompt(summary_prompt):
        # 用户自定义模板缺少 {messages} 时退回默认资产并告警（不把无效模板外发）。
        logger.warning("[CapabilityWiring] summary prompt lacks a `{messages}` placeholder; using default asset")
        summary_prompt = RESEARCH_SUMMARY_PROMPT_DEFAULT
    if not isinstance(summary_instructions, str) or not summary_instructions.strip():
        raise ValueError("summary_instructions must be non-empty text")
    tokenizer_model = resolve_leaf_tokenizer_model(snapshot, scenario_id=scenario_id, connection_id=connection_id)
    supports_image_input = resolve_leaf_image_profile(snapshot, scenario_id=scenario_id, connection_id=connection_id)[0]
    gate = ContextWindowGate(
        window_tokens=strictest,
        output_reserve_tokens=OUTPUT_RESERVE_TOKENS,
        tokenizer_model=tokenizer_model,
        supports_image_input=supports_image_input,
    )
    if not summary_enabled:
        # 摘要压缩关闭：只保留文件理解与窗口终审，超窗即 fail-closed（不外发）。
        capabilities.extend([FileUnderstanding(model), gate])
        return tuple(capabilities)
    summary_kwargs: dict[str, Any] = {
        "summary_prompt": summary_prompt,
        "instructions": summary_instructions,
        "summary_window_tokens": strictest,
        "summary_output_reserve_tokens": OUTPUT_RESERVE_TOKENS,
        "tokenizer_model": tokenizer_model,
        "supports_image_input": supports_image_input,
        # ADR-0022：摘要 Agent 独立运行，外层叶能力不会到达；在此注入 ``DBOSDurability``
        # 使摘要模型请求成为同一 workflow 的 DBOS step——崩溃重放读取已记录摘要结果，
        # 不重复调用摘要模型（步骤名独立，避免与叶外层模型 step 冲突）。
        "summarization_capabilities": (DBOSDurability(name=LEAF_SUMMARY_DURABILITY_NAME),),
    }
    capabilities.append(FileUnderstanding(model))
    capabilities.extend(
        build_compaction_capabilities(
            mode="leaf",
            target_tokens=target_tokens,
            summary_keep_messages=summary_keep_messages,
            summary_kwargs=summary_kwargs,
        )
    )
    # gate 排在压缩栈之后：ContextWindowGate 走 prepare_model_request（wrapped_by
    # FileUnderstanding），OverflowCompactionBridge 走 compact_history（innermost），
    # 二者钩子与排序维度不重叠，列表相对顺序不影响执行。
    capabilities.append(gate)
    return tuple(capabilities)
