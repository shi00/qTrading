"""研究成果引用核验（C-1 / A-6）。

两道防线，职责不同：

- **输出护栏**（:class:`ResearchVerification`）：模型提交成果后，逐条核验
  ``citation.source_id`` 是否属于「本次执行冻结来源」或「本轮成功工具调用产出的
  证据」，并核验 ``excerpt`` 是否是来源正文的归一化子串（含数字全半角/空白归一）。
  可修复问题返回 ``GuardrailResult.retry``；来源正文不可用时不伪装成「已核验」，
  只如实降级（不把不可得当失败）。
- **落库状态**（:func:`compute_verification_fields`）：按已核验/总引用数给出
  ``program_verified`` / ``partial_verified`` / ``unverified``，聚合来源可得性，
  并把「金额/市值等裸数字缺少单位」收集为 ``data_warnings``（R20，只告警不改数）。

研究可用性判定仍由调用方（成果卡/导出）按 ``source_available_state`` 与逐项
来源状态决定；本模块不替用户做「可用/不可用」的最终裁决。
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, cast

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelRequest, ToolReturnPart
from pydantic_ai.tools import RunContext
from pydantic_ai_harness.guardrails import GuardrailResult, OutputGuardrail

from core.agent_types import VerificationState
from services.agent_service.leaf_output import LeafResearchReport

__all__ = [
    "EvidenceCollector",
    "ResearchEvidenceStateCapability",
    "ResearchVerification",
    "VerificationFields",
    "compute_verification_fields",
    "record_tool_evidence",
]

_MAX_RETRY_ITEMS: Final[int] = 6
#: 金额/市值/数量类字段 token（缺少 ``*_unit`` 伴侣列即告警；只告警不换算）。
_AMOUNT_TOKENS: Final[tuple[str, ...]] = (
    "amount",
    "market_cap",
    "total_mv",
    "circ_mv",
    "revenue",
    "income",
    "profit",
    "cash",
    "asset",
    "liabilit",
    "goodwill",
    "vol",
)
_RATIO_TOKENS: Final[tuple[str, ...]] = ("ratio", "yoy", "pct", "margin", "rate", "growth", "score")
_WS_RE: Final[re.Pattern[str]] = re.compile(r"\s+")


@dataclass(slots=True)
class EvidenceCollector:
    """本轮成功工具调用产出的证据文本（evidence_id → 正文/JSON 文本）。

    由真实工具函数在返回 ``state=ok`` 时写入；护栏据此允许模型引用工具结果。
    同一 id 只保留首个版本（重放不覆盖首见事实）。
    """

    items: dict[str, str] = field(default_factory=dict)

    def record(self, evidence_id: str, text: str) -> None:
        if evidence_id and text:
            self.items.setdefault(evidence_id, text)

    @property
    def ids(self) -> frozenset[str]:
        return frozenset(self.items)


#: 持久历史里「可引用工具证据」的 ``state`` 取值：内置只读工具为 ``ok``，
#: MCP 完成结果为 ``completed``，MCP 证据封装（``{"evidence_id": ...}``）不带 ``state``。
_CITABLE_TOOL_STATES: Final[frozenset[str | None]] = frozenset({"ok", "completed", None})


def _evidence_ids_from_messages(messages: Sequence[ModelMessage]) -> set[str]:
    """从持久历史 ``ToolReturnPart`` 确定性提取可引用证据 ID（DBOS 重放零分叉）。

    只解析携带 ``evidence_id`` 的工具返回文本，且只接受
    :data:`_CITABLE_TOOL_STATES` 中的状态；``error``/``failed`` 等失败结果即便带
    ``evidence_id`` 也不进入白名单。结果与历史顺序无关（调用方排序），不使用时钟、
    随机数或 IO，满足 ``get_state()`` 的确定性要求。
    """

    ids: set[str] = set()
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        for part in message.parts:
            if not isinstance(part, ToolReturnPart) or not isinstance(part.content, str):
                continue
            if '"evidence_id"' not in part.content:
                continue
            try:
                decoded = json.loads(part.content)
            except (TypeError, ValueError):
                continue
            if not isinstance(decoded, Mapping):
                continue
            if decoded.get("state") not in _CITABLE_TOOL_STATES:
                continue
            evidence_id = decoded.get("evidence_id")
            if isinstance(evidence_id, str) and evidence_id:
                ids.add(evidence_id)
    return ids


@dataclass(kw_only=True)
class ResearchEvidenceStateCapability(AbstractCapability[Any]):
    """把「可引用来源 / 工具证据 ID 白名单」作为原生能力状态随请求发给模型（OPT-02）。

    痛点：长研究触发压缩后早期工具返回被清空或改写，模型忘记精确 ``evidence_id``
    拼写，提交成果时被 :class:`ResearchVerification` 判 ``source_not_in_context``
    打回并耗尽重试。本能力经 ``get_state()`` 在**每次模型请求前**重算当前白名单：

    - 未变化时框架零新增（不破坏 prompt cache），新增时只发极短 JSON Patch，压缩
      丢弃早期历史后框架自动全量重申，模型不会「忘词」；
    - ``tool_evidence_ids`` 取「内存 ``deps.evidence`` ∪ 持久历史 ``ToolReturnPart``
      重建」的并集：DBOS 重放跳过工具体时内存为空，历史重建仍给出同一份 ID，重放
      不分叉；
    - 值只含确定性 ID 白名单，**不含任何外部新闻/PDF/MCP 原文正文**，故以
      ``'operator'`` 权威（应用自身声音）发送不会把外部不可信正文提升为系统权威
      （R21 白名单语义、R9 不泄露正文）。

    ``get_state()`` 运行在 workflow 代码与每次重放中，只读 ``ctx.deps`` /
    ``ctx.messages``，不读时钟、不取随机数、不做 IO。
    """

    allowed_source_ids: frozenset[str]
    #: 本轮内存证据收集器；``ctx.deps`` 提供同源实例时以其为准（同一运行内一致）。
    evidence: EvidenceCollector | None = None
    id: str | None = "research_evidence_state"

    def get_state(self, ctx: RunContext[Any]) -> Mapping[str, Any]:
        collector = getattr(ctx.deps, "evidence", None)
        if not isinstance(collector, EvidenceCollector):
            collector = self.evidence
        memory_ids = collector.ids if collector is not None else frozenset()
        tool_ids = sorted(memory_ids | _evidence_ids_from_messages(getattr(ctx, "messages", ())))
        return {
            "citable_evidence_registry": {
                "frozen_source_ids": sorted(self.allowed_source_ids),
                "tool_evidence_ids": tool_ids,
            }
        }


@dataclass(frozen=True, slots=True)
class VerificationFields:
    """落库所需的核验字段（全部为如实值，未知不填业务合法值）。"""

    verification_state: str
    source_available_state: str
    data_warnings: tuple[str, ...]
    verified: int
    total: int


def _normalize(text: str) -> str:
    return _WS_RE.sub("", unicodedata.normalize("NFKC", text)).casefold()


def _naked_amount_warnings(rows: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    warnings: list[str] = []
    for index, row in enumerate(rows):
        for key, value in row.items():
            if isinstance(value, bool) or not isinstance(value, int | float):
                continue
            lowered = key.lower()
            if any(token in lowered for token in _RATIO_TOKENS):
                continue
            if not any(token in lowered for token in _AMOUNT_TOKENS):
                continue
            if f"{key}_unit" in row or f"{lowered}_unit" in row:
                continue
            warnings.append(f"object_rows[{index}].{key}:missing_unit")
    return tuple(warnings)


def compute_verification_fields(
    *,
    verified: int,
    total: int,
    source_unavailable: bool,
    data_warnings: Sequence[str],
) -> VerificationFields:
    """核验计数 → 持久化状态；可修复问题不把已有核验降成 unverified。"""

    if total <= 0 or verified <= 0:
        state = VerificationState.UNVERIFIED.value
    elif verified < total:
        state = VerificationState.PARTIAL_VERIFIED.value
    else:
        state = VerificationState.PROGRAM_VERIFIED.value
    if source_unavailable:
        source_state = "partial" if verified > 0 else "unavailable"
    elif total > 0:
        source_state = "ready"
    else:
        source_state = "unknown"
    return VerificationFields(
        verification_state=state,
        source_available_state=source_state,
        data_warnings=tuple(data_warnings),
        verified=verified,
        total=total,
    )


@dataclass(frozen=True, slots=True)
class ResearchVerification:
    """逐叶引用核验器：冻结来源闭包 + 本轮工具证据 + 来源正文读取端口。"""

    allowed_source_ids: frozenset[str]
    evidence: EvidenceCollector
    #: 读取已准备来源正文（None 表示不可得/未准备；不得伪造空正文）。
    source_text: Callable[[str], Awaitable[str | None]] | None = None

    def guardrail(self) -> OutputGuardrail[Any]:
        async def _guard(report: Any) -> GuardrailResult:
            if not isinstance(report, LeafResearchReport):
                return GuardrailResult.allow()
            return await self._guard_output(report)

        # harness 同时支持 (ctx, output) / (output) 两种签名；运行时按参数个数自适应，
        # 静态类型只声明了前者，故此处收敛为 Any（语义不变）。
        return OutputGuardrail(guard=cast(Any, _guard), id="research_verification")

    def state_capability(self) -> ResearchEvidenceStateCapability:
        """与本核验器同源的白名单能力状态（压缩后模型仍记得精确 ``evidence_id``）。"""

        return ResearchEvidenceStateCapability(
            allowed_source_ids=self.allowed_source_ids,
            evidence=self.evidence,
        )

    async def _guard_output(self, report: LeafResearchReport) -> GuardrailResult:
        outcome = await self.evaluate(report)
        if outcome.retryable_problems:
            allowed = sorted(self.allowed_source_ids)[:10]
            detail = ", ".join(outcome.retryable_problems[:_MAX_RETRY_ITEMS])
            hint = f"仅可引用本次冻结来源或工具证据：{allowed}" if allowed else "本次运行没有可引用来源"
            return GuardrailResult.retry(f"引用核验未通过（{detail}）。{hint}")
        return GuardrailResult.allow()

    async def evaluate(self, report: LeafResearchReport) -> _VerificationOutcome:
        """确定性回溯：仅「捏造不存在的 source_id」可重试；原文不命中只记 partial + 提醒。

        原文/数值交叉校验按方案 C-1「记录核验通过率」处理——模型转述、PDF 抽取差异
        属于正常表达偏差，重试无法确定性修复，重试反而会让整叶因引用格式失败而丢成果。
        """

        allowed = self.allowed_source_ids | self.evidence.ids
        verified = 0
        retryable: list[str] = []
        citation_warnings: list[str] = []
        source_unavailable = False
        for index, citation in enumerate(report.citations):
            source_id = citation.source_id.strip()
            if source_id not in allowed:
                retryable.append(f"citations[{index}]:source_not_in_context")
                continue
            body = self.evidence.items.get(source_id)
            if body is None and self.source_text is not None:
                body = await self.source_text(source_id)
            excerpt = _normalize(citation.excerpt)
            if not excerpt:
                citation_warnings.append(f"citations[{index}]:excerpt_missing")
                continue
            if body is None:
                # 来源存在但正文不可得：不把「无法核验」伪装成「核验通过」。
                source_unavailable = True
                citation_warnings.append(f"citations[{index}]:source_unavailable")
                continue
            if excerpt in _normalize(body):
                verified += 1
            else:
                citation_warnings.append(f"citations[{index}]:excerpt_not_found")
        fields = compute_verification_fields(
            verified=verified,
            total=len(report.citations),
            source_unavailable=source_unavailable,
            data_warnings=(*_naked_amount_warnings(report.object_rows), *citation_warnings),
        )
        return _VerificationOutcome(fields=fields, retryable_problems=tuple(retryable))


@dataclass(frozen=True, slots=True)
class _VerificationOutcome:
    fields: VerificationFields
    retryable_problems: tuple[str, ...]


def record_tool_evidence(ctx: RunContext[Any], payload: str) -> None:
    """工具返回 JSON 文本时登记证据（仅 ``state=ok`` 且携带 ``evidence_id``）。"""

    deps = getattr(ctx, "deps", None)
    collector = getattr(deps, "evidence", None)
    if not isinstance(collector, EvidenceCollector):
        return
    try:
        decoded = json.loads(payload)
    except (TypeError, ValueError):
        return
    if not isinstance(decoded, Mapping) or decoded.get("state") != "ok":
        return
    evidence_id = decoded.get("evidence_id")
    if isinstance(evidence_id, str) and evidence_id:
        collector.record(evidence_id, payload)
