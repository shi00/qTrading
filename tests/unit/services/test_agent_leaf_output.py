"""叶强类型研究成果模型与输出方式选择（K-M2-3 / A-3）。

覆盖：

- ``LeafResearchReport`` 必填/缺省字段与 ``goal_met`` 取值域；
- 支持工具调用的连接用 ``ToolOutput``（固定工具名），显式不支持时回落
  ``PromptedOutput``（同一模型），未声明按未知处理（默认工具输出）；
- ``goal_met`` → 成果 ``goal_coverage`` 的确定性映射（不臆造 full）。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from pydantic_ai import PromptedOutput, ToolOutput

from services.agent_service.leaf_output import (
    LEAF_OUTPUT_TOOL_NAME,
    GOAL_MET_TO_COVERAGE,
    LeafEvidenceCitation,
    LeafResearchReport,
    build_leaf_output_type,
    goal_coverage_for,
)

pytestmark = pytest.mark.unit


def _report(**overrides: object) -> LeafResearchReport:
    values: dict[str, object] = {
        "summary": "核心结论",
        "key_points": ["要点一"],
        "body_markdown": "# 正文\n\n完整研报",
    }
    values.update(overrides)
    return LeafResearchReport.model_validate(values)


class TestLeafResearchReport:
    def test_defaults_are_explicit_empty_and_partial(self) -> None:
        report = _report()

        assert report.object_rows == []
        assert report.citations == []
        assert report.missing_fields == []
        assert report.limitations == []
        assert report.goal_met == "partial"

    @pytest.mark.parametrize("goal_met", ["full", "partial", "insufficient_data"])
    def test_goal_met_accepts_three_values(self, goal_met: str) -> None:
        assert _report(goal_met=goal_met).goal_met == goal_met

    def test_rejects_unknown_goal_met(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            _report(goal_met="done")

        assert "goal_met" in str(exc_info.value)

    def test_citation_requires_source_and_excerpt(self) -> None:
        report = _report(citations=[{"source_id": "src-1", "excerpt": "支撑原文"}])

        assert report.citations == [LeafEvidenceCitation(source_id="src-1", excerpt="支撑原文")]


class TestBuildLeafOutputType:
    def test_declared_tool_support_uses_output_tool(self) -> None:
        spec = build_leaf_output_type({"supports_tools": True})

        assert isinstance(spec, ToolOutput)
        assert spec.output is LeafResearchReport
        assert spec.name == LEAF_OUTPUT_TOOL_NAME

    def test_unsupported_tool_calls_fall_back_to_prompted_output(self) -> None:
        spec = build_leaf_output_type({"supports_tools": False})

        assert isinstance(spec, PromptedOutput)
        assert spec.outputs is LeafResearchReport

    @pytest.mark.parametrize("profile", [None, {}, {"context_window": 8192}])
    def test_undeclared_capability_defaults_to_output_tool(self, profile: dict[str, object] | None) -> None:
        assert isinstance(build_leaf_output_type(profile), ToolOutput)


class TestGoalCoverageMapping:
    def test_mapping_is_total_and_conservative(self) -> None:
        assert GOAL_MET_TO_COVERAGE == {"full": "full", "partial": "partial", "insufficient_data": "none"}
        for goal_met, coverage in GOAL_MET_TO_COVERAGE.items():
            assert goal_coverage_for(goal_met) == coverage
