"""叶研究成果的强类型输出模型（K-M2-3 / A-3，解决 B-03）。

叶执行不再把「模型最终文本」当成果，而是让模型经原生输出工具提交一份结构化
成果：摘要、关键要点、完整 Markdown 正文、可导出的结构化行、证据引用、缺口与
局限。字段缺失一律用空列表表示（不填业务上合法的具体值，R21）；``goal_met``
缺省 ``partial``，只有模型显式声明 ``full`` 才视为完整覆盖。

输出方式自适应：连接显式声明 ``supports_tools: false`` 时回落
``PromptedOutput``（同一模型、文本内 JSON），其余（含能力未知）使用
``ToolOutput`` 并固定工具名；两者产物都是 :class:`LeafResearchReport`。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final, Literal

from pydantic import BaseModel, Field
from pydantic_ai import PromptedOutput, ToolOutput

__all__ = [
    "GOAL_MET_TO_COVERAGE",
    "LEAF_OUTPUT_TOOL_NAME",
    "LeafEvidenceCitation",
    "LeafResearchReport",
    "build_leaf_output_type",
    "goal_coverage_for",
]

#: 输出工具名（模型提交成果的固定入口；流投影与工具审批据此与普通工具隔离）。
LEAF_OUTPUT_TOOL_NAME: Final[str] = "submit_research_report"


class LeafEvidenceCitation(BaseModel):
    """一条证据引用：来源身份 + 支撑该结论的关键原文/数据片段。"""

    source_id: str
    excerpt: str


class LeafResearchReport(BaseModel):
    """叶研究成果（强类型；保存前映射为 ``ResearchResultDraft`` 内容字段）。"""

    summary: str
    key_points: list[str]
    body_markdown: str
    #: 标的/指标结构化行，直供 CSV/XLSX 导出为可筛选数据表（可为空）。
    object_rows: list[dict[str, str | int | float | None]] = Field(default_factory=list)
    citations: list[LeafEvidenceCitation] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    goal_met: Literal["full", "partial", "insufficient_data"] = "partial"


#: ``goal_met`` → 成果 ``goal_coverage``（``GOAL_COVERAGES`` 值域）的确定性映射。
#: ``insufficient_data`` 对应 ``none``（数据不足不等于部分覆盖，更不得冒充 full）。
GOAL_MET_TO_COVERAGE: Final[Mapping[str, str]] = {
    "full": "full",
    "partial": "partial",
    "insufficient_data": "none",
}


def goal_coverage_for(goal_met: str) -> str:
    """成果目标覆盖：只认已知 ``goal_met``，未知如实回落 ``unknown``。"""

    return GOAL_MET_TO_COVERAGE.get(goal_met, "unknown")


def build_leaf_output_type(
    profile: Mapping[str, Any] | None = None,
) -> ToolOutput[LeafResearchReport] | PromptedOutput[LeafResearchReport]:
    """按冻结连接的 Profile 选择输出方式（能力未知时按支持工具处理）。

    SDK 对 ``output_mode='tool'`` 但 ``supports_tools=False`` 的连接直接抛
    ``ModelFeatureUnsupportedError``；此处依据同一 Profile 事实提前回落
    ``PromptedOutput``，避免零外发失败。
    """

    if isinstance(profile, Mapping) and profile.get("supports_tools") is False:
        return PromptedOutput(LeafResearchReport)
    return ToolOutput(LeafResearchReport, name=LEAF_OUTPUT_TOOL_NAME)
