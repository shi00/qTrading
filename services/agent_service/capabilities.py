"""Harness 计划 / 摘要 / 边界适配（DD §10.3；HANDOFF §7.3，E-04）。

本模块只做「应用 DAO ↔ Harness 能力」的适配：

- :class:`PlanProposalStore` 实现 ``pydantic_ai_harness.planning.PlanStore``
  六方法，绑定 execution 与 plan_revision，以预期版 CAS 追加不可变提案；
  它只存提案，不改已派发图，也不是第二任务状态机；
- 后续分片在此追加 ``Planning`` / ``SummarizingCompaction`` / ``ResearchAdmissionGuard``
  装配（E-04-4）。

不在此处校验 DAG/角色/20 叶：那是派发前 ``validate_plan_spec_proposal`` 的职责。
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from string import Formatter
from typing import Any, Protocol, cast

from pydantic_ai.capabilities import (
    AbstractCapability,
    CapabilityOrdering,
    CompactionRequest,
    CompactionResult,
    FileUnderstanding,
)
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import (
    BinaryContent,
    CompactionPart,
    DataCapabilityPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryPromptPart,
    SystemPromptPart,
    TextContent,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestContext, sendable_request_parts
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.tools import RunContext
from pydantic_ai_harness.compaction import SummarizingCompaction
from pydantic_ai_harness.planning import PlanItem, Planning, PlanStore, TaskStatus

from core.agent_types import AgentErrorCode, AgentServiceError, Mode, PlanItemSnapshot, PlanProposal
from core.prompt_base import (
    RESEARCH_SUMMARY_INCREMENTAL_INSTRUCTION,
    RESEARCH_SUMMARY_INSTRUCTIONS_DEFAULT,
    RESEARCH_SUMMARY_PROMPT_DEFAULT,
)

logger = logging.getLogger(__name__)


class PlanProposalDao(Protocol):
    """计划提案持久化端口（生产为 ``AgentDao``；测试可注入替身）。"""

    async def read_plan_proposal(
        self, *, user_scope: str, execution_id: str, plan_revision: int
    ) -> PlanProposal | None: ...

    async def save_plan_proposal(
        self,
        *,
        user_scope: str,
        execution_id: str,
        expected_revision: int,
        items: Sequence[PlanItemSnapshot],
    ) -> PlanProposal: ...


@dataclass(frozen=True, slots=True)
class PlanStoreBinding:
    """计划提案存储绑定：用户域 + 执行 + 起始计划版（0 = 尚无提案）。"""

    user_scope: str
    execution_id: str
    plan_revision: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.user_scope, str) or not self.user_scope:
            raise ValueError("plan store binding requires a non-empty user_scope")
        if not isinstance(self.execution_id, str) or not self.execution_id:
            raise ValueError("plan store binding requires a non-empty execution_id")
        if isinstance(self.plan_revision, bool) or not isinstance(self.plan_revision, int) or self.plan_revision < 0:
            raise ValueError("plan store binding requires plan_revision >= 0")


def _to_snapshot(item: object) -> PlanItemSnapshot:
    """Harness ``PlanItem`` → 冻结快照（越界形态明确拒绝，不静默丢弃字段）。"""

    if not isinstance(item, PlanItem):
        raise ValueError("plan item must be a pydantic_ai_harness PlanItem")
    status = item.status
    if not isinstance(status, TaskStatus):
        raise ValueError("plan item status must be a harness TaskStatus")
    depends_on = item.depends_on
    if not isinstance(depends_on, list) or any(not isinstance(dependency, str) for dependency in depends_on):
        raise ValueError("plan item depends_on must be a list of strings")
    if not isinstance(item.id, str) or not item.id:
        raise ValueError("plan item id must be non-empty text")
    if not isinstance(item.content, str):
        raise ValueError("plan item content must be text")
    if not isinstance(item.active_form, str):
        raise ValueError("plan item active_form must be text")
    if item.parent_id is not None and not isinstance(item.parent_id, str):
        raise ValueError("plan item parent_id must be text or None")
    return PlanItemSnapshot(
        id=item.id,
        content=item.content,
        status=status.value,
        active_form=item.active_form,
        parent_id=item.parent_id,
        depends_on=tuple(depends_on),
    )


def _to_plan_item(snapshot: PlanItemSnapshot) -> PlanItem:
    """冻结快照 → 独立 Harness ``PlanItem``（每次新建，不别名 store 状态）。"""

    return PlanItem(
        id=snapshot.id,
        content=snapshot.content,
        status=TaskStatus(snapshot.status),
        active_form=snapshot.active_form,
        parent_id=snapshot.parent_id,
        depends_on=list(snapshot.depends_on),
    )


class PlanProposalStore:
    """``PlanStore`` 六方法的应用 DAO 实现（绑定 execution + plan_revision）。

    读固定为当前绑定 revision（无提案 → 空）；写以**读取内容时的基线版**作
    ``expected_revision`` CAS 推进，成功后绑定 revision 同步前进。因此旧内容
    不可能配上较新的 CAS：同一实例上的并发增量编辑，先提交者成功，另一方以
    基线版 CAS 明确冲突（``REVISION_CONFLICT``），不会双成功而丢掉先提交者的
    步骤。冲突原样上抛：不静默重试、不覆盖他人新版本；冲突后绑定版不前移
    （不静默接受他人版本），调用方须以最新版重建 store 再重试。
    """

    def __init__(self, dao: PlanProposalDao, binding: PlanStoreBinding) -> None:
        self._dao = dao
        self._binding = binding
        self._revision = binding.plan_revision

    @property
    def binding(self) -> PlanStoreBinding:
        return self._binding

    @property
    def revision(self) -> int:
        """当前绑定的计划版（写入成功后前进）。"""

        return self._revision

    async def _read_items(self) -> tuple[int, list[PlanItem]]:
        """读绑定版并返回（内容基线版号, 步骤）；基线版号须随写入一起 CAS。"""

        baseline = self._revision
        if baseline == 0:
            return baseline, []
        proposal = await self._dao.read_plan_proposal(
            user_scope=self._binding.user_scope,
            execution_id=self._binding.execution_id,
            plan_revision=baseline,
        )
        if proposal is None:
            return baseline, []
        return baseline, [_to_plan_item(item) for item in proposal.items]

    async def _write(self, items: Sequence[PlanItemSnapshot], *, baseline_revision: int) -> PlanProposal:
        proposal = await self._dao.save_plan_proposal(
            user_scope=self._binding.user_scope,
            execution_id=self._binding.execution_id,
            expected_revision=baseline_revision,
            items=tuple(items),
        )
        self._revision = proposal.plan_revision
        return proposal

    async def get_items(self) -> list[PlanItem]:
        """返回当前绑定版的全部步骤（脱离副本，不别名 store 状态）。"""

        _, items = await self._read_items()
        return items

    async def set_items(self, items: list[PlanItem]) -> None:
        """整表替换（同内容不增版；空列表是合法计划）。"""

        await self._write([_to_snapshot(item) for item in items], baseline_revision=self._revision)

    async def get_item(self, item_id: str) -> PlanItem | None:
        """按 id 取一个步骤；不存在返回 ``None``。"""

        for item in await self.get_items():
            if item.id == item_id:
                return item
        return None

    async def add_item(self, item: PlanItem) -> PlanItem:
        """追加步骤；id 已存在抛 ``ValueError``（harness 契约，零 DB 写）。"""

        snapshot = _to_snapshot(item)
        baseline, current = await self._read_items()
        if any(existing.id == snapshot.id for existing in current):
            raise ValueError(f"A step with id {snapshot.id!r} is already in this plan.")
        await self._write([_to_snapshot(existing) for existing in current] + [snapshot], baseline_revision=baseline)
        return _to_plan_item(snapshot)

    async def update_item(
        self,
        item_id: str,
        *,
        content: str | None = None,
        status: TaskStatus | None = None,
        active_form: str | None = None,
        parent_id: str | None = None,
        depends_on: list[str] | None = None,
    ) -> PlanItem | None:
        """按非 ``None`` 字段更新步骤；不存在返回 ``None``（零 DB 写）。"""

        baseline, current = await self._read_items()
        for index, existing in enumerate(current):
            if existing.id != item_id:
                continue
            updated = existing.model_copy(deep=True)
            if content is not None:
                updated.content = content
            if status is not None:
                updated.status = status
            if active_form is not None:
                updated.active_form = active_form
            if parent_id is not None:
                updated.parent_id = parent_id
            if depends_on is not None:
                updated.depends_on = list(depends_on)
            snapshots = [_to_snapshot(item) for item in current]
            snapshots[index] = _to_snapshot(updated)
            await self._write(snapshots, baseline_revision=baseline)
            return _to_plan_item(_to_snapshot(updated))
        return None

    async def remove_item(self, item_id: str) -> bool:
        """删除步骤；不存在返回 ``False``（零 DB 写）。"""

        baseline, current = await self._read_items()
        kept = [item for item in current if item.id != item_id]
        if len(kept) == len(current):
            return False
        await self._write([_to_snapshot(item) for item in kept], baseline_revision=baseline)
        return True


def build_plan_store(dao: PlanProposalDao, binding: PlanStoreBinding) -> PlanProposalStore:
    """装配计划提案 store（生产由运行装配以受理的 execution/plan_revision 调用）。"""

    return PlanProposalStore(dao, binding)


# ---------------------------------------------------------------------------
# Planning 装配（HANDOFF §7.3；DD §10.3）
# ---------------------------------------------------------------------------


def resolve_plan_store(ctx: RunContext[Any]) -> PlanStore:
    """默认 store 解析器：从运行 deps 取已绑定的 store。

    不提供进程级隐式 store：deps 未暴露 ``plan_store`` 即报错，避免把不同
    execution 的计划串到同一份内存状态上。
    """

    deps = getattr(ctx, "deps", None)
    store = getattr(deps, "plan_store", None)
    if store is None:
        raise ValueError("agent run deps must expose plan_store to use Planning")
    return cast(PlanStore, store)


def build_planning_capability(
    *,
    tools: Sequence[str] | None = None,
    enable_subtasks: bool = True,
    store_resolver: Callable[[RunContext[Any]], PlanStore] | None = None,
) -> Planning[Any]:
    """装配 ``Planning``（计划在工具结果中以 ``<plan_reminder>`` 回显）。

    - ``store_resolver`` 缺省为 :func:`resolve_plan_store`（deps.plan_store）；
    - ``tools`` 为工具白名单（``None`` 注册全部）；
    - ``enable_subtasks`` 默认开启（子任务/依赖工具与 ``blocked`` 状态）。
    """

    return Planning(
        store_resolver=store_resolver or resolve_plan_store,
        tools=tools,
        enable_subtasks=enable_subtasks,
    )


# ---------------------------------------------------------------------------
# 摘要压缩装配（DD §10.3「SummarizingCompaction」）
# ---------------------------------------------------------------------------


def is_valid_summary_prompt(prompt: str) -> bool:
    """摘要 Prompt 必须只含 ``{messages}`` 一个替换字段（harness 同规则，先验不静默放过）。"""

    try:
        fields = {name for _, name, _, _ in Formatter().parse(prompt) if name is not None}
        prompt.format(messages="transcript")
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False
    return fields == {"messages"}


def build_summarizing_compaction(
    *,
    model: Model | str | None = None,
    max_tokens: int,
    keep_messages: int,
    summary_prompt: str = RESEARCH_SUMMARY_PROMPT_DEFAULT,
    instructions: str = RESEARCH_SUMMARY_INSTRUCTIONS_DEFAULT,
    incremental_instruction: str = RESEARCH_SUMMARY_INCREMENTAL_INSTRUCTION,
    max_summary_tokens: int | None = None,
    summary_window_tokens: int | None = None,
    summary_output_reserve_tokens: int = 0,
    tokenizer_model: str | None = None,
    supports_image_input: bool = False,
    summarization_capabilities: Sequence[AbstractCapability[Any]] = (),
) -> SummarizingCompaction[Any]:
    """装配摘要压缩，摘要出口与主轮同一绑定模型（summary 一账）。

    - ``model`` 只接受 ``None``：摘要必须继承被压缩那次运行自己的 ``ctx.model``
      （已绑定 GatewayModel），从而共用同一 executor/Recorder 账本、模型调用号
      与治理。传入模型实例会绑定到构造时那一次运行的身份——同一能力被主会话与
      子任务共用时，摘要会顶着主会话的账户与序号写子任务历史（跨角色混账）；
      传入模型 id 字符串则由 harness 自行构造未治理模型（脱离账本/权限/窗口
      治理）。两种形态都在此显式拒绝，不由上层装配兜底；
    - ``summary_prompt``/``instructions``：项目摘要资产（``core.prompt_base``），
      替代 S3 前自研压缩器的内置 prompt；自定义值必须只含 ``{messages}``，否则
      装配期显式拒绝（不把无效模板外发到摘要模型）；
    - ``summary_window_tokens`` 给定时附加 :class:`SummaryRequestWindowGuard`：
      摘要请求按被压缩运行同一连接窗口预检，超窗在**外发前**拒绝（替代旧
      ``summarize_segment_within_window`` 的守窗，fail-closed）；
    - ``retries=0``：空摘要/模仿工具调用等失败不回退重试，直接显式失败（异常
      向被压缩的运行传播，依赖摘要的继续被阻断，不会带着旧历史静默续跑）；
    - ``receipts=True``：摘要写入后在历史里留确定性回执（被摘要消息数/估算
      token/摘要模型族/持久句柄），随历史一起（由运行装配持久化时）保留，供恢复
      后辨认「此前记忆是二手的」；摘要部件自身还带 harness 写入的 ``created_at``
      元数据；
    - ``summarization_capabilities``：额外挂到摘要 Agent 的能力（摘要 Agent 独立
      运行，外层叶 Agent 的能力不会到达）。生产装配在此注入
      ``DBOSDurability``，使摘要模型请求成为同一 workflow 的 DBOS step——崩溃
      重放读取已记录的摘要结果，不重复调用摘要模型（ADR-0022）；
    - ``tool_return_max_chars=None``：工具返回原文进入摘要，不静默截断；
    - ``incremental=True`` 显式冻结（摘要增量化而非摘要的摘要）；
    - **触发权已上交**：2.81.0 起压缩策略不再自行判定「何时压缩」（``max_tokens`` /
      ``preserve_first_user_message`` 已从 ``SummarizingCompaction`` 移除，传入即
      ``TypeError``）。何时压缩由装配侧核心 ``CompactionThreshold`` 或
      ``compact=`` / ``ctx.request_compaction()`` 决定；``max_tokens`` 参数在此仅作为
      「摘要输出上限的推导预算」（``max_summary_tokens`` 缺省值），不再下发给策略。

    残余（依赖上层装配，未在此伪造）：① 来源键级谱系——历史部件当前不携带
    ``source_id``/``version`` 身份，摘要无法登记逐源来源，也无法在摘要层剔除
    被禁用来源；需上层在工具返回/用户消息上补源身份后，经
    ``summarization_capabilities`` 注入过滤器；② 持久化与恢复闭环——摘要写入
    ``ctx.messages`` 后能否跨重启恢复，取决于运行装配是否持久化完整历史并原样
    回灌；本装配不另建摘要存储。
    """

    if model is not None:
        raise ValueError(
            "model must be None: the summary must inherit the run's bound GatewayModel "
            "(an explicit model instance pins another run's identity; a model id builds an ungoverned model)"
        )
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
        raise ValueError("max_tokens must be a positive int")
    if isinstance(keep_messages, bool) or not isinstance(keep_messages, int) or keep_messages < 0:
        raise ValueError("keep_messages must be an int >= 0")
    if not isinstance(summary_prompt, str) or not is_valid_summary_prompt(summary_prompt):
        raise ValueError("summary_prompt must contain a `{messages}` placeholder and no other replacement field")
    if not isinstance(instructions, str) or not instructions.strip():
        raise ValueError("instructions must be non-empty text")
    if not isinstance(incremental_instruction, str) or not incremental_instruction.strip():
        raise ValueError("incremental_instruction must be non-empty text")
    if max_summary_tokens is None:
        # 摘要输出上限：不超过窗口预算的 1/4，且硬顶 4096 防摘要自身膨胀（ERR-05 配套）。
        max_summary_tokens = min(max(max_tokens // 4, 1), 4096)
    elif isinstance(max_summary_tokens, bool) or not isinstance(max_summary_tokens, int) or max_summary_tokens < 1:
        raise ValueError("max_summary_tokens must be a positive int or None")
    if not isinstance(supports_image_input, bool):
        raise ValueError("supports_image_input must be a bool")
    if summary_window_tokens is not None and (
        isinstance(summary_window_tokens, bool)
        or not isinstance(summary_window_tokens, int)
        or summary_window_tokens < 1
    ):
        raise ValueError("summary_window_tokens must be a positive int or None")
    if (
        isinstance(summary_output_reserve_tokens, bool)
        or not isinstance(summary_output_reserve_tokens, int)
        or summary_output_reserve_tokens < 0
    ):
        raise ValueError("summary_output_reserve_tokens must be a non-negative int")
    summary_capabilities: tuple[AbstractCapability[Any], ...] = tuple(summarization_capabilities)
    if summary_window_tokens is not None:
        summary_capabilities = (
            SummaryRequestWindowGuard(
                window_tokens=summary_window_tokens,
                output_reserve_tokens=summary_output_reserve_tokens,
                tokenizer_model=tokenizer_model,
                supports_image_input=supports_image_input,
            ),
            *summary_capabilities,
        )
    return SummarizingCompaction(
        model=None,
        max_summary_tokens=max_summary_tokens,
        keep_messages=keep_messages,
        summary_prompt=summary_prompt,
        instructions=instructions,
        incremental_instruction=incremental_instruction,
        summarization_capabilities=cast(Any, summary_capabilities),
        retries=0,
        tool_return_max_chars=None,
        receipts=True,
        incremental=True,
    )


# ---------------------------------------------------------------------------
# ResearchAdmissionGuard（DD §10.3：禁来源、窗口已知；模式裁剪与超窗压缩已下沉原生钩子）
# ---------------------------------------------------------------------------

SourceKey = tuple[str, str]


@dataclass(frozen=True, slots=True)
class ResearchBoundaryPolicy:
    """一次模型请求前的边界策略（由运行装配按最新事实提供）。

    - ``allowed_tool_names``：当前模式允许暴露的工具名（讨论/计划模式收窄）；
    - ``active_source_keys``：本轮已登记来源 (source_id, version)；
    - ``disabled_source_keys``：当前已禁用的来源键；
    - ``context_window_tokens`` / ``candidate_context_windows``：本候选实际窗口
      与路由内其余候选的可用窗口；判定取所有可用窗口中最严者（I47）。本候选
      窗口未知（``None``）即无法核定，拒绝放行——不能用其它候选窗口替代；
    - ``estimated_input_tokens``：外部估计输入；``None`` 表示外部无法核定——
      由能力按最终请求全输入自测兜底，不用测试字节数代替；
    - ``output_reserve_tokens``：本轮必须为模型输出预留的 token（按真实授权模型
      的响应预算）；窗口门判定的是「输入 + 输出预留」，不把整窗都当作可用输入。
    - ``tokenizer_model``：冻结连接的实际模型引用（``provider/model``），用于按该
      模型的 tokenizer 计数；``None`` 表示无法证明模型，计数只能按保守估算并如实
      标记未核。不得传绑定别名（别名无法对应 tokenizer，等于用默认分词器冒充已核）。
    """

    mode: Mode
    allowed_tool_names: frozenset[str]
    active_source_keys: frozenset[SourceKey]
    disabled_source_keys: frozenset[SourceKey]
    context_window_tokens: int | None
    estimated_input_tokens: int | None
    candidate_context_windows: tuple[int, ...] = ()
    output_reserve_tokens: int = 0
    tokenizer_model: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mode, Mode):
            raise ValueError("research boundary mode must be a core Mode")
        for name in ("context_window_tokens", "estimated_input_tokens"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive int or None")
        tokenizer_model = self.tokenizer_model
        if tokenizer_model is not None and (not isinstance(tokenizer_model, str) or not tokenizer_model):
            raise ValueError("tokenizer_model must be a non-empty text model reference or None")
        reserve = self.output_reserve_tokens
        if isinstance(reserve, bool) or not isinstance(reserve, int) or reserve < 0:
            raise ValueError("output_reserve_tokens must be a non-negative int")
        for value in self.candidate_context_windows:
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("candidate_context_windows entries must be positive ints")
        for key_set_name in ("active_source_keys", "disabled_source_keys"):
            for key in getattr(self, key_set_name):
                if not isinstance(key, tuple) or len(key) != 2:
                    raise ValueError(f"{key_set_name} entries must be (source_id, version) tuples")
                if not all(isinstance(part, str) and part for part in key):
                    raise ValueError(f"{key_set_name} entries must carry non-empty text")

    def strictest_context_window_tokens(self) -> int | None:
        """所有候选可用窗口中最严者；本候选窗口未知 → ``None``（拒绝放行）。"""

        if self.context_window_tokens is None:
            return None
        return min((self.context_window_tokens, *self.candidate_context_windows))


def _contains_binary_content(messages: Sequence[Any]) -> bool:
    """待发消息是否含二进制内容（图片/文件）：文本估算无法计量，须显式不可估。

    递归覆盖 ``2.77.0`` ``DataCapabilityPart``（``CapabilityPart`` 家族，含
    Harness 压缩回执等）：其 ``content`` 可能是 ``BinaryContent`` 或嵌套分型，
    只查一层 ``content`` 会把二进制当作文本估算（R21）。
    """

    def _contains_binary_value(value: Any, depth: int = 0) -> bool:
        if depth > 8:  # 异常深嵌套：保守判为含二进制（拒绝放行，不猜测）
            return True
        if isinstance(value, BinaryContent):
            return True
        if isinstance(value, DataCapabilityPart):
            return _contains_binary_value(getattr(value, "content", None), depth + 1)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return any(_contains_binary_value(item, depth + 1) for item in value)
        content = getattr(value, "content", None)
        if content is not None and content is not value:
            return _contains_binary_value(content, depth + 1)
        return False

    for message in messages:
        for part in getattr(message, "parts", ()):
            if _contains_binary_value(part):
                return True
    return False


#: 可估窗的图片媒体类型（其余二进制仍按不可估拒绝放行）。
_ESTIMABLE_IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg"})
#: 视觉分块参数（与主流视觉模型的分块计价口径一致：512px 分块 × 170 + 85）。
_IMAGE_TILE_PIXELS = 512
_IMAGE_TILE_TOKENS = 170
_IMAGE_BASE_TOKENS = 85


def _collect_binary_contents(messages: Sequence[Any]) -> tuple[list[BinaryContent], bool]:
    """收集待发消息内的二进制内容；嵌套过深返回第二项 ``True``（按不可估处理）。"""

    found: list[BinaryContent] = []
    overflow = False

    def _walk(value: Any, depth: int) -> None:
        nonlocal overflow
        if overflow:
            return
        if depth > 8:
            overflow = True
            return
        if isinstance(value, BinaryContent):
            found.append(value)
            return
        if isinstance(value, DataCapabilityPart):
            _walk(getattr(value, "content", None), depth + 1)
            return
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            for item in value:
                _walk(item, depth + 1)
            return
        content = getattr(value, "content", None)
        if content is not None and content is not value:
            _walk(content, depth + 1)

    for message in messages:
        _walk(getattr(message, "parts", ()), 1)
    return found, overflow


def _estimate_image_tokens(content: BinaryContent) -> int | None:
    """按图片像素分块估算视觉 token；非 PNG/JPEG 或不可解码 → ``None``（不猜）。"""

    if content.media_type not in _ESTIMABLE_IMAGE_MEDIA_TYPES:
        return None
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(content.data)) as image:
            width, height = image.size
    except Exception:
        return None
    if width < 1 or height < 1:
        return None
    tiles_x = -(-width // _IMAGE_TILE_PIXELS)
    tiles_y = -(-height // _IMAGE_TILE_PIXELS)
    return tiles_x * tiles_y * _IMAGE_TILE_TOKENS + _IMAGE_BASE_TOKENS


def _redact_binary_parts(value: Any, depth: int = 0) -> Any:
    """把二进制内容替换为空文本分片，仅用于文本侧 token 估算（不改原消息）。"""

    if depth > 8:
        raise ValueError("binary content nested too deeply")
    if isinstance(value, BinaryContent):
        return TextContent(content="")
    if isinstance(value, DataCapabilityPart):
        return replace(value, content=_redact_binary_parts(getattr(value, "content", None), depth + 1))
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_redact_binary_parts(item, depth + 1) for item in value]
    # part 容器（如 UserPromptPart.content）内的二进制同样需要替换，
    # 否则 base64 仍会进入文本 token 估算，导致窗口被严重高估。
    content = getattr(value, "content", None)
    if content is not None and content is not value:
        return replace(value, content=_redact_binary_parts(content, depth + 1))
    return value


def _project_tool_result_text(content: Any) -> str | None:
    """工具结果内容 → 文本（与出站桥同口径）；无法序列化返回 ``None``（回退全文估算）。"""

    if content is None:
        return ""
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return None


def _project_user_content_text(content: Any) -> str | None:
    """``UserPromptPart.content`` → 文本（按出现顺序 ``\\n`` 合并）；未知分型返回 ``None``。"""

    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes, bytearray)):
        texts: list[str] = []
        for item in content:
            if isinstance(item, str):
                texts.append(item)
            elif isinstance(item, TextContent):
                texts.append(item.content)
            elif isinstance(item, BinaryContent):
                # 二进制已由 _redact_binary_parts 置空文本；此处兜底不把 base64 计入文本。
                texts.append("")
            else:
                return None
        return "\n".join(texts)
    return None


def _project_openai_chat_payload(
    messages: Sequence[ModelMessage],
    parameters: Any,
) -> tuple[list[dict[str, object]], list[dict[str, object]]] | None:
    """待发载荷 → 最小 OpenAI chat ``messages`` / ``tools``（R2-04）。

    只保留真正发给供应商的字段，口径与出站桥 ``build_chat_turn_request`` 一致：
    ``SystemPromptPart`` 进 system、``ThinkingPart`` 不进公开桥（设计 §10.1）、
    ``ToolCallPart`` 进 ``tool_calls``；``part_kind`` / ``timestamp`` / ``usage`` /
    ``model_name`` / ``provider_name`` / ``provider_response_id`` / ``finish_reason``
    等框架元数据一律不投影（它们永不发给 LLM，计入即系统性高估输入 token）。

    任一 part 或内容分型无法忠实投影时返回 ``None``：调用方必须回退全文序列化
    估算。低估会放行超窗请求（比高估危险），因此宁可不精确也不漏算。
    """

    instruction_texts: list[str] = [
        part.content for part in (getattr(parameters, "instruction_parts", None) or ()) if part.content
    ]
    chat_messages: list[dict[str, object]] = []
    for message in messages:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, SystemPromptPart):
                    if part.content:
                        instruction_texts.append(part.content)
                elif isinstance(part, UserPromptPart):
                    text = _project_user_content_text(part.content)
                    if text is None:
                        return None
                    chat_messages.append({"role": "user", "content": text})
                elif isinstance(part, (ToolReturnPart, RetryPromptPart)):
                    text = _project_tool_result_text(part.content)
                    if text is None:
                        return None
                    if part.tool_call_id:
                        chat_messages.append({"role": "tool", "tool_call_id": part.tool_call_id, "content": text})
                    else:
                        # 无 tool_call_id 的重试反馈按用户文本发送（出站桥同口径）。
                        chat_messages.append({"role": "user", "content": text})
                elif isinstance(part, RetryFeedbackPart):
                    text = _project_tool_result_text(part.content)
                    if text is None:
                        return None
                    chat_messages.append({"role": "user", "content": text})
                elif isinstance(part, CompactionPart):
                    if part.provider_name is not None or part.provider_details is not None:
                        return None
                    if not isinstance(part.content, str) or not part.content:
                        return None
                    # 与出站桥同口径：经框架公开 sendable_request_parts 渲染来源标签，
                    # 不手写包装（漏掉框架标签即低估该段文本）。
                    rendered = sendable_request_parts([part])
                    if len(rendered) != 1 or not isinstance(rendered[0], UserPromptPart):
                        return None
                    text = _project_user_content_text(rendered[0].content)
                    if text is None:
                        return None
                    chat_messages.append({"role": "user", "content": text})
                else:
                    return None
        elif isinstance(message, ModelResponse):
            texts: list[str] = []
            tool_calls: list[dict[str, object]] = []
            for part in message.parts:
                if isinstance(part, ThinkingPart):
                    continue
                if isinstance(part, TextPart):
                    texts.append(part.content)
                elif isinstance(part, ToolCallPart):
                    if not part.tool_call_id:
                        return None
                    arguments = part.args
                    if not isinstance(arguments, str):
                        try:
                            arguments = json.dumps(
                                {} if arguments is None else arguments, ensure_ascii=False, sort_keys=True
                            )
                        except (TypeError, ValueError):
                            return None
                    tool_calls.append(
                        {
                            "id": part.tool_call_id,
                            "type": "function",
                            "function": {"name": part.tool_name, "arguments": arguments},
                        }
                    )
                else:
                    return None
            assistant: dict[str, object] = {
                "role": "assistant",
                "content": "\n".join(texts) if texts else None,
            }
            if tool_calls:
                assistant["tool_calls"] = tool_calls
            chat_messages.append(assistant)
        else:
            return None

    if not instruction_texts:
        # 出站桥以 ``instruction_parts`` 为准；仅当本次请求无 instruction parts 时，
        # 历史里记录的 ``ModelRequest.instructions`` 才可能作为回退被发送（保守计入）。
        for message in messages:
            if isinstance(message, ModelRequest) and isinstance(message.instructions, str) and message.instructions:
                instruction_texts.append(message.instructions)
    if instruction_texts:
        chat_messages.insert(0, {"role": "system", "content": "\n".join(instruction_texts)})

    tools: list[dict[str, object]] = [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": tool.parameters_json_schema or {},
            },
        }
        for tool in (*getattr(parameters, "function_tools", ()), *getattr(parameters, "output_tools", ()))
    ]
    return chat_messages, tools


def _estimate_payload_input_tokens(
    messages: Sequence[ModelMessage],
    parameters: Any,
    *,
    tokenizer_model: str | None = None,
    supports_image_input: bool = False,
) -> tuple[int | None, bool]:
    """按最终待发载荷估算输入 token 下限（消息 + 工具 + 指令 + 输出 schema）。

    ``prepare_model_request`` 与本模型 ``request``/``request_stream`` 终审共用同一
    估算口径。优先把载荷投影为最小 OpenAI chat ``messages``/``tools`` 后经
    ``count_messages_tokens`` 按真实 tokenizer 精确计数（R2-04：框架元数据不再
    计入输入 token，多轮工具调用时 15%~35% 的系统性高估随之消除）；不可精确计数
    （模型引用缺失 / 事件循环线程内 litellm 未就绪 / 存在无法投影的分型 / 计数
    异常）时回退全文序列化估算——窗口门控不得从「可判」退化为「不可判」。

    图片（PNG/JPEG）仅在连接显式声明视觉直传时按分块窗口估窗
    （``ceil(w/512) * ceil(h/512) * 170 + 85``），并如实标注未核验；其它二进制、
    未声明视觉或不可解码图片仍返回 ``(None, False)``（拒绝放行，不猜）。
    """

    from pydantic_ai.messages import ModelMessagesTypeAdapter

    from services.ai_service.token_budget import (
        _model_has_verified_encoder,
        count_messages_tokens,
        count_tokens_with_basis,
    )

    image_tokens = 0
    binaries, overflow = _collect_binary_contents(messages)
    if overflow:
        return None, False
    messages_for_text: list[ModelMessage] = list(messages)
    if binaries:
        if not supports_image_input:
            return None, False
        for content in binaries:
            estimate = _estimate_image_tokens(content)
            if estimate is None:
                return None, False
            image_tokens += estimate
        try:
            messages_for_text = [
                replace(message, parts=_redact_binary_parts(getattr(message, "parts", ()))) for message in messages
            ]
        except (TypeError, ValueError):
            return None, False
    output_schema_text = ""
    if parameters.output_object is not None:
        try:
            output_schema_text = json.dumps(
                parameters.output_object.json_schema, ensure_ascii=False, sort_keys=True, default=str
            )
        except (TypeError, ValueError):
            return None, False

    projected = _project_openai_chat_payload(messages_for_text, parameters)
    if projected is None:
        logger.debug("[AgentTokenBudget] payload not projectable to OpenAI chat; using serialized estimate")
    else:
        openai_messages, openai_tools = projected
        exact = count_messages_tokens(openai_messages, tokenizer_model, tools=openai_tools or None)
        if exact is not None and exact > 0:
            total = exact + image_tokens
            # 图片按像素分块估窗，未经真实分词器核验；只有精确计数 + 专用编码器
            # 证据 + 无二进制才可标已核，不得放宽（R21）。
            verified = not binaries and _model_has_verified_encoder(tokenizer_model)
            if output_schema_text:
                schema_count, schema_verified = count_tokens_with_basis(output_schema_text, tokenizer_model)
                total += schema_count
                verified = verified and schema_verified
            return total, verified
        logger.debug(
            "[AgentTokenBudget] chat message token counter unavailable (model=%r); using serialized estimate",
            tokenizer_model,
        )

    try:
        messages_text = ModelMessagesTypeAdapter.dump_json(messages_for_text).decode("utf-8")
        tools_text = json.dumps(
            [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters_json_schema,
                }
                for tool in (*parameters.function_tools, *parameters.output_tools)
            ],
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
    except (TypeError, ValueError):
        return None, False
    instructions_text = "\n".join(part.content for part in (parameters.instruction_parts or []))
    texts = (messages_text, tools_text, output_schema_text, instructions_text)
    total = image_tokens
    # 图片按像素分块估窗，未经真实分词器核验；纯文本才可能计为已核。
    verified = not binaries
    for text in texts:
        count, part_verified = count_tokens_with_basis(text, tokenizer_model)
        total += count
        verified = verified and part_verified
    return total, verified


def _estimate_request_input_tokens(
    request_context: ModelRequestContext,
    *,
    tokenizer_model: str | None = None,
    supports_image_input: bool = False,
) -> tuple[int | None, bool]:
    """按最终待发请求估算输入 token 下限（I47 窗口门，与费用预估同源）。

    覆盖 ``messages`` 全部分型（SDK 确定性序列化）+ ``function_tools`` /
    ``output_tools`` 的 name/description/schema + ``instruction_parts`` +
    ``output_object`` schema。含二进制内容或序列化失败 → ``(None, False)``（不可估，
    拒绝放行，不以正文估算冒充完整输入，R21）。

    ``tokenizer_model`` 为冻结连接的实际模型引用：只有它才对应真实 tokenizer；
    缺失时不得回退到 ``request_context.model.model_name``（叶模型桥的固定别名
    ``qtrading:bound`` 不映射任何 tokenizer，等于用默认分词器冒充已核）。返回值
    第二项如实标注本次计数是否已按该模型 tokenizer 核定。
    """

    return _estimate_payload_input_tokens(
        request_context.messages,
        request_context.model_request_parameters,
        tokenizer_model=tokenizer_model,
        supports_image_input=supports_image_input,
    )


def evaluate_research_boundary(
    policy: ResearchBoundaryPolicy, *, measured_input_tokens: int | None = None
) -> str | None:
    """返回阻断原因；``None`` 表示未触发阻断（不代表授权已通过）。

    ``measured_input_tokens`` 为按最终请求全输入自测的下限；与外部估计取较大者，
    外部低估不能放宽闸门（I47）。窗口取所有候选可用窗口中最严者；比较的是
    「输入下限 + 输出预留」与窗口，预留为 0 只表示调用方未声明输出预算，不代表
    整窗可用作输入。
    """

    if policy.active_source_keys & policy.disabled_source_keys:
        return "source_disabled"
    estimates = [
        estimate for estimate in (policy.estimated_input_tokens, measured_input_tokens) if estimate is not None
    ]
    window = policy.strictest_context_window_tokens()
    if window is None or not estimates:
        return "window_unknown"
    if max(estimates) + policy.output_reserve_tokens > window:
        return "context_window_exceeded"
    return None


def _boundary_denied(message: str) -> AgentServiceError:
    return AgentServiceError(AgentErrorCode.POLICY_DENIED, message, "research_boundary")


@dataclass(kw_only=True)
class SummaryRequestWindowGuard(AbstractCapability[Any]):
    """摘要请求的窗口守门（替代旧 ``summarize_segment_within_window``，fail-closed）。

    ``SummarizingCompaction`` 会为「待摘要片段 + 摘要指令 + 输出 schema」另发一次
    模型请求；该请求若不守窗，会带着超窗载荷外发。本能力经
    ``SummarizingCompaction.summarization_capabilities`` 挂到摘要 Agent，在
    ``prepare_model_request`` 按同一最终载荷口径预检：不可估或超窗即
    ``POLICY_DENIED``，**不发出**超窗摘要请求。

    ``output_reserve_tokens`` 为摘要输出预留（调用方传主轮同一 ``OUTPUT_RESERVE_TOKENS``）。
    """

    window_tokens: int
    output_reserve_tokens: int = 0
    tokenizer_model: str | None = None
    supports_image_input: bool = False
    id: str | None = "summary_window_guard"

    def __post_init__(self) -> None:
        if isinstance(self.window_tokens, bool) or not isinstance(self.window_tokens, int) or self.window_tokens < 1:
            raise ValueError("window_tokens must be a positive int")
        if (
            isinstance(self.output_reserve_tokens, bool)
            or not isinstance(self.output_reserve_tokens, int)
            or self.output_reserve_tokens < 0
        ):
            raise ValueError("output_reserve_tokens must be a non-negative int")
        if self.tokenizer_model is not None and (not isinstance(self.tokenizer_model, str) or not self.tokenizer_model):
            raise ValueError("tokenizer_model must be a non-empty text model reference or None")
        if not isinstance(self.supports_image_input, bool):
            raise ValueError("supports_image_input must be a bool")

    async def prepare_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        measured, measured_verified = _estimate_request_input_tokens(
            request_context,
            tokenizer_model=self.tokenizer_model,
            supports_image_input=self.supports_image_input,
        )
        if measured is None:
            # 以 harness 的「摘要失败」信号（UnexpectedModelBehavior）中止本次摘要，而不是
            # 让超窗/不可估载荷外发：TieredCompaction 内的 FallbackCompaction 会按链降级到
            # 零成本滑窗层，桥接器则放弃本次压缩并由最终窗口终审拒绝外发（fail-closed）。
            raise UnexpectedModelBehavior(
                "summary request input size unestimable (binary or unencodable input); refusing to summarize"
            )
        if not measured_verified:
            logger.warning(
                "[SummaryRequestWindowGuard] summary token count is an estimate (no verified tokenizer: model=%r)",
                self.tokenizer_model,
            )
        if measured + self.output_reserve_tokens > self.window_tokens:
            raise UnexpectedModelBehavior(
                f"summary request exceeds its model window: measured={measured} "
                f"+output_reserve={self.output_reserve_tokens} window={self.window_tokens}"
            )
        return request_context


@dataclass(kw_only=True)
class ResearchAdmissionGuard(AbstractCapability[Any]):
    """模型请求前的安全准入守卫（禁用来源零外发 + 窗口事实可核定）。

    只做阻断，不授权：真实授权仍在派发点按最新事实二次核定；策略由
    ``policy_provider`` 每次请求新鲜取得（异步，可回读 DAO）。不修改
    ``messages``/持久历史，不捕获 ``CancelledError``（R2）。

    ``2.77.0`` 钩子序下窗口超限不再由本守卫阻断（否则压缩永远无法挽救，[D7-02]）：
    超窗由 :class:`ContextWindowGate` 在 ``prepare_model_request`` 请求压缩、并在
    最终 ``get_wrapper_model`` 载荷上终审守窗。工具按模式裁剪由原生 ``PrepareTools``
    承担，本守卫不再筛工具。
    """

    policy_provider: Callable[[RunContext[Any]], Awaitable[ResearchBoundaryPolicy]]
    id: str | None = "research_admission"

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="outermost")

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        policy = await self.policy_provider(ctx)
        # 不在本钩子估算/拒绝二进制载荷：FileUnderstanding 在 prepare_model_request
        # 更内层执行，此时尚未展开；二进制与不可估输入由 ContextWindowGate 在展开后终审。
        if policy.active_source_keys & policy.disabled_source_keys:
            raise _boundary_denied("source disabled for new dispatch")
        if policy.strictest_context_window_tokens() is None:
            raise _boundary_denied("context window unknown; refusing to guess before dispatch")
        return request_context


def _estimate_messages_tokens(messages: list[ModelMessage], tokenizer_model: str | None) -> tuple[int | None, bool]:
    """按最终待发消息序列估算 token（含二进制即不可估，R21）。"""

    from pydantic_ai.messages import ModelMessagesTypeAdapter

    from services.ai_service.token_budget import count_tokens_with_basis

    if _contains_binary_content(messages):
        return None, False
    try:
        text = ModelMessagesTypeAdapter.dump_json(messages).decode("utf-8")
    except (TypeError, ValueError):
        return None, False
    return count_tokens_with_basis(text, tokenizer_model)


@dataclass(kw_only=True)
class ContextWindowGate(AbstractCapability[Any]):
    """窗口门（D7-02 原生钩子序）：超窗请求压缩，最终载荷终审守窗（零外发）。

    - ``prepare_model_request``：按展开后 ``input + output_reserve`` 测算；超窗且尚可
      切分（``len(messages) > 1``）时**只**调 ``ctx.request_compaction(reason='threshold')``
      并正常返回（不抛 ``RetryModelRequest``，否则会跳过本轮 ``_compact_attempt``）；
      单条消息即超窗时直接 ``POLICY_DENIED``（压缩也无法挽救）；
    - ``get_wrapper_model``：在 ``_compact_attempt`` 之后的最终
      ``request()``/``request_stream()`` 入口对 ``prepare_messages`` 后的完整载荷终审；
      压后仍超窗（或压缩未发生）即 ``POLICY_DENIED``，保证零外发。
    """

    window_tokens: int
    output_reserve_tokens: int
    tokenizer_model: str | None = None
    supports_image_input: bool = False
    id: str | None = "context_window_gate"

    def __post_init__(self) -> None:
        if isinstance(self.window_tokens, bool) or not isinstance(self.window_tokens, int) or self.window_tokens < 1:
            raise ValueError("window_tokens must be a positive int")
        if (
            isinstance(self.output_reserve_tokens, bool)
            or not isinstance(self.output_reserve_tokens, int)
            or self.output_reserve_tokens < 0
        ):
            raise ValueError("output_reserve_tokens must be a non-negative int")
        if self.tokenizer_model is not None and (not isinstance(self.tokenizer_model, str) or not self.tokenizer_model):
            raise ValueError("tokenizer_model must be a non-empty text model reference or None")
        if not isinstance(self.supports_image_input, bool):
            raise ValueError("supports_image_input must be a bool")

    def get_ordering(self) -> CapabilityOrdering:
        # 二进制须先由原生 FileUnderstanding 展开成描述文本，再按展开后载荷计窗。
        # ``requires`` 只校验存在、不排序；用 ``wrapped_by`` 明确 FileUnderstanding 在外层先执行。
        return CapabilityOrdering(wrapped_by=[FileUnderstanding])

    async def prepare_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        measured, measured_verified = _estimate_request_input_tokens(
            request_context,
            tokenizer_model=self.tokenizer_model,
            supports_image_input=self.supports_image_input,
        )
        if measured is None:
            raise _boundary_denied(
                "request input size unestimable (binary or unencodable input); refusing to guess before dispatch"
            )
        if not measured_verified:
            logger.warning(
                "[ContextWindowGate] input token count is an estimate (no verified tokenizer: model=%r)",
                self.tokenizer_model,
            )
        if measured + self.output_reserve_tokens <= self.window_tokens:
            return request_context
        if len(request_context.messages) > 1:
            # 仅请求压缩并正常返回：由 compact_history 装配的摘要桥在本次 attempt 内压缩。
            ctx.request_compaction(reason="threshold")
            return request_context
        raise _boundary_denied(
            f"single message exceeds context window: measured={measured} "
            f"+output_reserve={self.output_reserve_tokens} window={self.window_tokens}"
        )

    def get_wrapper_model(self, model: Model) -> Model:
        return _FinalWindowGuardModel(model, gate=self)

    def enforce_final_payload(self, messages: list[ModelMessage], parameters: Any) -> None:
        """终审：压缩后的完整载荷（消息+工具+指令+schema）仍超窗即拒绝放行，零外发。"""

        measured, measured_verified = _estimate_payload_input_tokens(
            messages,
            parameters,
            tokenizer_model=self.tokenizer_model,
            supports_image_input=self.supports_image_input,
        )
        if measured is None:
            raise _boundary_denied("request payload unestimable (binary or unencodable input); refusing to dispatch")
        if not measured_verified:
            logger.warning(
                "[ContextWindowGate] final payload token count is an estimate (no verified tokenizer: model=%r)",
                self.tokenizer_model,
            )
        if measured + self.output_reserve_tokens > self.window_tokens:
            raise _boundary_denied(
                f"context window exceeded after compaction: measured={measured} "
                f"+output_reserve={self.output_reserve_tokens} window={self.window_tokens}"
            )


class _FinalWindowGuardModel(WrapperModel):
    """最终外发入口的窗口终审（``request``/``request_stream``）。

    框架 ``_agent_graph._prepare_attempt`` 在把请求交给本包装模型**之前**已调用
    ``model.prepare_messages`` 并清理历史（``request_context.messages`` 即最终待发
    消息）。因此这里对传入的 ``messages``/``model_request_parameters`` 直接终审，
    **不再重复** ``prepare_messages``：重复预处理会与框架只预处理一次的口径分叉
    （近期窗口下可能多算或错算），终审必须与真正外发的载荷同口径。
    """

    def __init__(self, wrapped: Model, *, gate: ContextWindowGate) -> None:
        super().__init__(wrapped)
        self._gate = gate

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: Any,
        model_request_parameters: Any,
    ) -> Any:
        self._gate.enforce_final_payload(messages, model_request_parameters)
        return await self.wrapped.request(messages, model_settings, model_request_parameters)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: Any,
        model_request_parameters: Any,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncIterator[Any]:
        self._gate.enforce_final_payload(messages, model_request_parameters)
        async with self.wrapped.request_stream(
            messages, model_settings, model_request_parameters, run_context
        ) as response_stream:
            yield response_stream


def _has_orphan_tool_parts(messages: Sequence[ModelMessage]) -> bool:
    """保留尾部是否含孤立工具部件（返回无调用 / 调用无返回），避免供应商拒收。"""

    pending: set[str] = set()
    for message in messages:
        for part in getattr(message, "parts", ()):
            if isinstance(part, ToolCallPart):
                pending.add(part.tool_call_id)
            elif isinstance(part, ToolReturnPart):
                call_id = part.tool_call_id
                if not call_id or call_id not in pending:
                    return True
                pending.discard(call_id)
    return bool(pending)


@dataclass(kw_only=True)
class OverflowCompactionBridge(AbstractCapability[Any]):
    """``compact_history`` 溢出桥：委托原生 ``SummarizingCompaction`` 生成摘要。

    ``keep_tokens`` 为保留尾部 token 预算（须使 ``protected_tail >= 1``，保护末尾
    尚未被答复的请求）。``CompactionRequest.messages`` 已含 ``FileUnderstanding``
    展开后的描述文本，故摘要不会丢失图/表信息。无切点（未压缩）返回 ``None``，
    交由后续能力或原样发送（不伪造已压缩）。
    """

    keep_tokens: int
    keep_messages: int = 6
    summary_prompt: str = RESEARCH_SUMMARY_PROMPT_DEFAULT
    instructions: str = RESEARCH_SUMMARY_INSTRUCTIONS_DEFAULT
    summary_window_tokens: int | None = None
    summary_output_reserve_tokens: int = 0
    tokenizer_model: str | None = None
    supports_image_input: bool = False
    #: 摘要 Agent 额外能力（生产注入 DBOSDurability：摘要请求成为 durable step）。
    summarization_capabilities: tuple[AbstractCapability[Any], ...] = ()
    id: str | None = "overflow_compaction"

    def __post_init__(self) -> None:
        if isinstance(self.keep_tokens, bool) or not isinstance(self.keep_tokens, int) or self.keep_tokens < 1:
            raise ValueError("keep_tokens must be a positive int")
        if isinstance(self.keep_messages, bool) or not isinstance(self.keep_messages, int) or self.keep_messages < 0:
            raise ValueError("keep_messages must be an int >= 0")

    def get_ordering(self) -> CapabilityOrdering:
        # 压缩钩子按能力序构成回退链：本桥最后兜底，前面的原生策略优先。
        return CapabilityOrdering(position="innermost")

    async def compact_history(self, ctx: RunContext[Any], request: CompactionRequest) -> CompactionResult | None:
        strategy = build_summarizing_compaction(
            model=None,
            max_tokens=self.keep_tokens,
            keep_messages=self.keep_messages,
            summary_prompt=self.summary_prompt,
            instructions=self.instructions,
            summary_window_tokens=self.summary_window_tokens,
            summary_output_reserve_tokens=self.summary_output_reserve_tokens,
            tokenizer_model=self.tokenizer_model,
            supports_image_input=self.supports_image_input,
            summarization_capabilities=self.summarization_capabilities,
        )
        try:
            # 2.81.0：策略不再暴露 ``compact(messages, ctx)``，统一经 ``compact_history``
            # 钩子（同一请求对象进、``CompactionResult`` 出）。
            result = await strategy.compact_history(ctx, request)
        except (ModelAPIError, UnexpectedModelBehavior, UsageLimitExceeded, AgentServiceError) as exc:
            # 摘要请求超窗/不可估被守门拒绝（UnexpectedModelBehavior）、供应商拒发
            # （ModelAPIError）或预算已尽（UsageLimitExceeded，2.80.0 起摘要请求提前
            # 计入 WrapUpAtLimits）：本次压缩放弃，历史原样；后续窗口终审仍会拒绝
            # 外发（fail-closed），不会带超窗载荷继续，也不把整叶炸毁。
            logger.warning("[OverflowCompactionBridge] summary unavailable, skip compaction: %s", exc)
            return None
        if result is None:
            return None
        compacted = list(result.messages)
        if compacted == list(request.messages):
            return None
        if _has_orphan_tool_parts(compacted):
            # 切点拆散工具调用/返回配对：放弃本次压缩（宁可不压也不发供应商必拒的载荷）。
            return None
        part = result.part
        if part is None:
            return None
        return CompactionResult(messages=compacted, part=part, handler="overflow_summarizing")
