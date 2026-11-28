"""研究边界与压缩能力的生产装配点（I65 / D7-02 / S3）。

生产消费方：:func:`services.agent_service.leaf_agent.run_leaf_agent` 构造
pydantic-ai ``Agent`` 时把 :func:`build_leaf_request_capabilities` 的产物装入
``capabilities``，严格按 ``2.77.0`` 真实钩子序正交装配（禁用源零外发 + 窗口守窗 +
原生压缩），不再保留自研压缩器或包装能力。

本模块只做装配与事实读取，不授权（授权仍在派发点按最新事实核定）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

from pydantic_ai.capabilities import AbstractCapability, FileUnderstanding, PrepareTools
from pydantic_ai.messages import ToolCallPart
from pydantic_ai_harness.compaction import (
    ClampOversizedMessages,
    ClearToolResults,
    CompactOnRequest,
    DeduplicateFileReads,
    PruneToolResults,
    SlidingWindowCompaction,
    TieredCompaction,
)

from core.agent_types import AgentErrorCode, AgentServiceError, Mode
from core.model_management_types import ExecutionSnapshot
from core.prompt_base import RESEARCH_SUMMARY_INSTRUCTIONS_DEFAULT, RESEARCH_SUMMARY_PROMPT_DEFAULT
from services.agent_service.capabilities import (
    ContextWindowGate,
    OverflowCompactionBridge,
    ResearchAdmissionGuard,
    ResearchBoundaryPolicy,
    build_summarizing_compaction,
    is_valid_summary_prompt,
)
from services.ai_service.token_budget import OUTPUT_RESERVE_TOKENS

logger = logging.getLogger(__name__)

__all__ = [
    "BOUNDARY_HOST_WIRED",
    "DaoResearchBoundaryPolicyProvider",
    "ResearchBoundaryRunScope",
    "build_leaf_boundary",
    "build_leaf_request_capabilities",
    "build_research_boundary",
    "resolve_leaf_context_window",
    "resolve_leaf_context_windows",
    "resolve_leaf_tokenizer_model",
]

#: 边界能力是否已有生产宿主（叶 Agent）消费；生产宿主见模块说明。
BOUNDARY_HOST_WIRED: Final[bool] = True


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
    """``DeduplicateFileReads`` 的文件键：同一次读取（工具 + 路径/句柄）只保留最新。

    只覆盖读文件/读工具结果族的参数键；无法识别即 ``None``（不去重，不猜测）。
    """

    if call.tool_name not in {"read_file", "read_tool_result", "grep_tool_result"}:
        return None
    try:
        args = call.args_as_dict()
    except (TypeError, ValueError):
        return None
    key = args.get("path") or args.get("file_path") or args.get("handle")
    if not isinstance(key, str) or not key:
        return None
    return f"{call.tool_name}:{key}"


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
) -> tuple[AbstractCapability[Any], ...]:
    """叶请求能力按 ``2.77.0`` 真实钩子序装配（S3；不造包装类）。

    1. ``prepare_tools``：原生 ``PrepareTools`` 按 ``Mode`` 过滤 + 原生
       ``PruneToolResults()``；
    2. ``before_model_request``：:class:`ResearchAdmissionGuard`（禁用源零外发 + 窗口
       已知校验）→ 仅当 ``strictest_window`` 已知时挂原生 ``TieredCompaction``
       （显式整数 ``target_tokens``，杜绝 ``DEFAULT_CONTEXT_WINDOW``）+
       ``ClampOversizedMessages`` + ``CompactOnRequest``；
    3. ``prepare_model_request`` + ``get_wrapper_model``：原生 ``FileUnderstanding``
       直挂 → :class:`ContextWindowGate`（请求压缩 + 最终载荷终审守窗）；
    4. ``compact_history``：:class:`OverflowCompactionBridge` 委托原生
       ``SummarizingCompaction``。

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
    ]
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
    gate = ContextWindowGate(
        window_tokens=strictest,
        output_reserve_tokens=OUTPUT_RESERVE_TOKENS,
        tokenizer_model=tokenizer_model,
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
    }
    capabilities.extend(
        [
            FileUnderstanding(model),
            TieredCompaction(
                [
                    DeduplicateFileReads(file_key=_file_read_key),
                    ClearToolResults(),
                    build_summarizing_compaction(
                        model=None, max_tokens=target_tokens, keep_messages=summary_keep_messages, **summary_kwargs
                    ),
                    SlidingWindowCompaction(receipts=True),
                ],
                target_tokens=target_tokens,
            ),
            ClampOversizedMessages(max_part_tokens=max(target_tokens // 4, 1)),
            CompactOnRequest(
                build_summarizing_compaction(
                    model=None, max_tokens=target_tokens, keep_messages=summary_keep_messages, **summary_kwargs
                )
            ),
            gate,
            OverflowCompactionBridge(
                keep_tokens=max(target_tokens // 8, 1),
                keep_messages=summary_keep_messages,
                **summary_kwargs,
            ),
        ]
    )
    return tuple(capabilities)
