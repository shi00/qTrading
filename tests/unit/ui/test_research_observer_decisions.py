"""研究观察面板·决定卡渲染单测（澄清候选/影响按缺失如实渲染）。"""

from __future__ import annotations

import flet as ft
import pytest

from core.agent_types import LeafQuestionSpec
from ui.i18n import I18n
from ui.viewmodels.research_observer_view_model import PendingDecision, ResearchObserverState
from ui.views.research_observer_decisions import build_decision_card

pytestmark = pytest.mark.unit


def _noop_draft(_decision_id: str, _value: str) -> None:
    return None


def _noop_submit(_decision_id: str, _execution_id: str, _round_id: str | None) -> None:
    return None


def _noop_toggle(_decision_id: str, _header: str, _value: str) -> None:
    return None


def _decision(
    *,
    decision_kind: str = "user_choice",
    question_text: str | None = "你关注行业景气还是个股估值？",
    options: tuple[str, ...] = ("行业景气", "个股估值"),
    impact: str | None = "决定后续分析口径",
) -> PendingDecision:
    return PendingDecision(
        decision_id="decision-1",
        execution_id="execution-1",
        round_id=None,
        decision_kind=decision_kind,
        revision=1,
        created_at="2026-01-01T00:00:00.000000Z",
        expires_at=None,
        question_text=question_text,
        options=options,
        impact=impact,
    )


def _texts(decision: PendingDecision) -> list[str]:
    control = build_decision_card(
        decision,
        state=ResearchObserverState(decisions=(decision,)),
        submitting=False,
        on_draft_change=_noop_draft,
        on_submit=_noop_submit,
        on_option_toggle=_noop_toggle,
        on_question_draft_change=_noop_toggle,
    )
    assert isinstance(control, ft.Container)
    column = control.content
    assert isinstance(column, ft.Column)
    return [item.value for item in column.controls if isinstance(item, ft.Text)]


def test_user_choice_card_renders_title_options_and_impact() -> None:
    texts = _texts(_decision())

    assert texts == [
        I18n.get("agent_research_clarification_title"),
        "你关注行业景气还是个股估值？",
        I18n.get("agent_research_clarification_option_fmt").format(option="行业景气"),
        I18n.get("agent_research_clarification_option_fmt").format(option="个股估值"),
        I18n.get("agent_research_clarification_impact").format(impact="决定后续分析口径"),
    ]


def test_user_choice_card_omits_empty_options_and_impact() -> None:
    texts = _texts(_decision(options=(), impact=None))

    assert texts == [
        I18n.get("agent_research_clarification_title"),
        "你关注行业景气还是个股估值？",
    ]


def test_non_clarification_card_keeps_kind_title_and_dedicated_hint() -> None:
    texts = _texts(_decision(decision_kind="tool_permission", options=(), impact=None))

    assert texts == [
        I18n.get("agent_research_decision_fmt").format(kind="tool_permission", revision=1),
        "你关注行业景气还是个股估值？",
        I18n.get("agent_research_decision_dedicated"),
    ]


def test_user_choice_question_card_renders_selectable_controls() -> None:
    """主回合澄清（user_choice）保留逐题结构后同样渲染可点选控件。"""

    decision = PendingDecision(
        decision_id="d-main",
        execution_id="execution-1",
        round_id=None,
        decision_kind="user_choice",
        revision=1,
        created_at="2026-01-01T00:00:00.000000Z",
        expires_at=None,
        question_text="口径: 用哪个？\n范围: 包含哪些？",
        questions=(
            LeafQuestionSpec("口径", "用哪个口径？", ("前复权", "不复权")),
            LeafQuestionSpec("范围", "包含哪些？", ("A", "B", "C"), True),
        ),
    )
    control = build_decision_card(
        decision,
        state=ResearchObserverState(decisions=(decision,)),
        submitting=False,
        on_draft_change=_noop_draft,
        on_submit=_noop_submit,
        on_option_toggle=_noop_toggle,
        on_question_draft_change=_noop_toggle,
    )
    assert isinstance(control, ft.Container)
    column = control.content
    assert isinstance(column, ft.Column)

    radio_groups = [item for item in column.controls if isinstance(item, ft.RadioGroup)]
    assert len(radio_groups) == 1
    assert [option.value for option in radio_groups[0].content.controls] == ["前复权", "不复权"]
    assert [item.label for item in column.controls if isinstance(item, ft.Checkbox)] == ["A", "B", "C"]
    assert len([item for item in column.controls if isinstance(item, ft.TextField)]) == 2


def test_leaf_question_card_renders_single_choice_multi_choice_and_custom_fields() -> None:
    decision = PendingDecision(
        decision_id="d-leaf",
        execution_id="execution-1",
        round_id="r-1",
        decision_kind="leaf_clarification",
        revision=1,
        created_at="2026-01-01T00:00:00.000000Z",
        expires_at=None,
        question_text="口径: 用哪个？\n范围: 包含哪些？",
        questions=(
            LeafQuestionSpec("口径", "用哪个口径？", ("前复权", "不复权")),
            LeafQuestionSpec("范围", "包含哪些？", ("A", "B", "C"), True),
        ),
    )
    control = build_decision_card(
        decision,
        state=ResearchObserverState(decisions=(decision,)),
        submitting=False,
        on_draft_change=_noop_draft,
        on_submit=_noop_submit,
        on_option_toggle=_noop_toggle,
        on_question_draft_change=_noop_toggle,
    )
    assert isinstance(control, ft.Container)
    column = control.content
    assert isinstance(column, ft.Column)

    radio_groups = [item for item in column.controls if isinstance(item, ft.RadioGroup)]
    assert len(radio_groups) == 1
    assert [option.value for option in radio_groups[0].content.controls] == ["前复权", "不复权"]
    assert [item.label for item in column.controls if isinstance(item, ft.Checkbox)] == ["A", "B", "C"]
    text_fields = [item for item in column.controls if isinstance(item, ft.TextField)]
    assert len(text_fields) == 2
    assert all(field.label == I18n.get("agent_research_leaf_custom_label") for field in text_fields)
