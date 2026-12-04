"""研究观察面板·待处理事项子视图（必要决定卡 / 跨会话待处理概览）。

只读事实 + 显式回调（草稿变更/提交/重试投递）；不 import VM、不拼装服务请求。
"""

from __future__ import annotations

from collections.abc import Callable

import flet as ft

from core.agent_types import LEAF_CLARIFICATION_DECISION_KIND
from ui.i18n import I18n
from ui.theme import AppColors, AppStyles
from ui.viewmodels.research_observer_view_model import (
    PENDING_SCOPE_ALL,
    PENDING_STAGES,
    PendingAnswerView,
    PendingDecision,
    ResearchObserverState,
)
from ui.views.research_observer_widgets import hint_text, section_title

#: 跨会话待处理阶段分组标题（记录/交付/消费）。
_PENDING_STAGE_KEYS = {
    "answer": "agent_research_pending_answer",
    "delivery": "agent_research_pending_delivery",
    "consumption": "agent_research_pending_consumption",
}


def _build_leaf_question_controls(
    decision: PendingDecision,
    state: ResearchObserverState,
    *,
    on_option_toggle: Callable[[str, str, str], None],
    on_question_draft_change: Callable[[str, str, str], None],
) -> list[ft.Control]:
    """叶内追问逐题控件：单选 RadioGroup / 多选 Checkbox + 自定义文本（互斥）。"""

    rows: list[ft.Control] = []
    for question in decision.questions:
        rows.append(
            ft.Text(
                f"{question.header}: {question.question}",
                size=AppStyles.FONT_SIZE_BODY_SM,
                weight=ft.FontWeight.BOLD,
                color=AppColors.TEXT_PRIMARY,
            )
        )
        selected = state.selected_options(decision.decision_id, question.header)
        if question.options:
            if question.multi_select:
                rows.extend(
                    ft.Checkbox(
                        label=option,
                        value=option in selected,
                        on_change=lambda _e, d=decision.decision_id, h=question.header, o=option: on_option_toggle(
                            d, h, o
                        ),
                    )
                    for option in question.options
                )
            else:
                rows.append(
                    ft.RadioGroup(
                        value=selected[0] if selected else None,
                        content=ft.Column(
                            [ft.Radio(value=option, label=option) for option in question.options],
                            spacing=AppStyles.SPACING_XS,
                        ),
                        on_change=lambda e, d=decision.decision_id, h=question.header: on_option_toggle(
                            d, h, e.control.value or ""
                        ),
                    )
                )
        rows.append(
            ft.TextField(
                key=f"agent_research_question_{decision.decision_id}_{question.header}",
                value=state.question_draft_for(decision.decision_id, question.header),
                label=I18n.get("agent_research_leaf_custom_label"),
                hint_text=I18n.get("agent_research_answer_hint"),
                multiline=True,
                min_lines=1,
                max_lines=3,
                text_size=AppStyles.FONT_SIZE_BODY_SM,
                on_change=lambda e, d=decision.decision_id, h=question.header: on_question_draft_change(
                    d, h, e.control.value or ""
                ),
            )
        )
    return rows


def build_decision_card(
    decision: PendingDecision,
    *,
    state: ResearchObserverState,
    submitting: bool,
    on_draft_change: Callable[[str, str], None],
    on_submit: Callable[[str, str, str | None], None],
    on_option_toggle: Callable[[str, str, str], None],
    on_question_draft_change: Callable[[str, str, str], None],
) -> ft.Control:
    """单个必要决定的阅读卡（授权类只读，不给提交入口）。"""

    is_clarification = decision.decision_kind in ("user_choice", LEAF_CLARIFICATION_DECISION_KIND)
    title_key = "agent_research_clarification_title" if is_clarification else "agent_research_decision_fmt"
    if is_clarification:
        title = I18n.get(title_key)
    else:
        title = I18n.get(title_key).format(kind=decision.decision_kind, revision=decision.revision)
    rows: list[ft.Control] = [
        ft.Text(
            title,
            size=AppStyles.FONT_SIZE_BODY_SM,
            weight=ft.FontWeight.BOLD,
            color=AppColors.TEXT_PRIMARY,
        )
    ]
    if decision.question_text and not decision.questions:
        rows.append(
            ft.Text(
                decision.question_text,
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_PRIMARY,
            )
        )
    if is_clarification and decision.options and not decision.questions:
        for option in decision.options:
            rows.append(
                ft.Text(
                    I18n.get("agent_research_clarification_option_fmt").format(option=option),
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.TEXT_PRIMARY,
                )
            )
    if is_clarification and decision.impact is not None:
        rows.append(
            ft.Text(
                I18n.get("agent_research_clarification_impact").format(impact=decision.impact),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            )
        )
    if decision.expires_at is not None:
        rows.append(
            ft.Text(
                I18n.get("agent_research_decision_expires_fmt").format(expires_at=decision.expires_at),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            )
        )
    if decision.answerable:
        if decision.questions:
            rows.extend(
                _build_leaf_question_controls(
                    decision,
                    state,
                    on_option_toggle=on_option_toggle,
                    on_question_draft_change=on_question_draft_change,
                )
            )
        else:
            rows.append(
                ft.TextField(
                    # 输入态（含未上屏的输入法组合串与光标/选区）跟随决定归属，而不是
                    # 列表位置：决定列表增删后同位置控件不再是同一张卡。
                    key=f"agent_research_answer_{decision.decision_id}",
                    value=state.draft_for(decision.decision_id),
                    label=I18n.get("agent_research_answer_label"),
                    hint_text=I18n.get("agent_research_answer_hint"),
                    multiline=True,
                    min_lines=2,
                    max_lines=4,
                    text_size=AppStyles.FONT_SIZE_BODY_SM,
                    on_change=lambda e, decision_id=decision.decision_id: on_draft_change(
                        decision_id,
                        e.control.value or "",
                    ),
                )
            )
        rows.append(
            ft.TextButton(
                content=ft.Text(
                    I18n.get("agent_research_submitting") if submitting else I18n.get("agent_research_submit"),
                    size=AppStyles.FONT_SIZE_BODY_SM,
                ),
                disabled=submitting,
                on_click=lambda _e, d=decision: on_submit(d.decision_id, d.execution_id, d.round_id),
            )
        )
    else:
        rows.append(hint_text("agent_research_decision_dedicated"))
    return ft.Container(
        content=ft.Column(rows, spacing=AppStyles.SPACING_XS),
        padding=AppStyles.SPACING_SM,
        bgcolor=AppColors.BACKGROUND,
        border_radius=4,
        border=ft.Border.all(1, AppColors.BORDER),
    )


def build_pending_row(item: PendingAnswerView, *, on_retry_delivery: Callable[[str], None]) -> ft.Control:
    """跨会话待处理项（记录/交付/消费）：只读事实 + 未投递项的可重试入口。"""

    rows: list[ft.Control] = [
        ft.Text(
            I18n.get("agent_research_pending_item_fmt").format(
                session=item.session_title or I18n.get("agent_research_pending_unknown_session"),
                kind=item.decision_kind,
                revision=item.revision,
            ),
            size=AppStyles.FONT_SIZE_BODY_SM,
            color=AppColors.TEXT_PRIMARY,
        )
    ]
    if item.question_text:
        rows.append(
            ft.Text(
                item.question_text,
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_PRIMARY,
            )
        )
    states: list[str] = []
    if item.delivery_state is not None:
        states.append(I18n.get("agent_research_delivery_state_fmt").format(state=item.delivery_state))
    if item.consumption_state is not None:
        states.append(I18n.get("agent_research_consumption_state_fmt").format(state=item.consumption_state))
    if states:
        rows.append(ft.Text(" · ".join(states), size=AppStyles.FONT_SIZE_CAPTION, color=AppColors.TEXT_HINT))
    if item.retryable_delivery:
        rows.append(
            ft.TextButton(
                content=ft.Text(I18n.get("agent_research_delivery_retry"), size=AppStyles.FONT_SIZE_BODY_SM),
                on_click=lambda _e, decision_id=item.decision_id: on_retry_delivery(decision_id),
            )
        )
    return ft.Container(
        content=ft.Column(rows, spacing=AppStyles.SPACING_XS),
        padding=AppStyles.SPACING_SM,
        bgcolor=AppColors.BACKGROUND,
        border_radius=4,
        border=ft.Border.all(1, AppColors.BORDER),
    )


def build_pending_overview(
    state: ResearchObserverState,
    *,
    on_retry_delivery: Callable[[str], None],
) -> ft.Control:
    """跨会话待处理概览（P1-05）：记录/交付/消费三段分列，徽标范围如实标注。

    当前会话的待答复决定已逐卡渲染，本段只补其他会话的待答复项；
    交付/消费阶段三项均列出（含当前会话），保证「已保存未投递」不提前消失。
    """

    scope_key = (
        "agent_research_pending_global"
        if state.pending_scope == PENDING_SCOPE_ALL
        else "agent_research_pending_session_only"
    )
    rows: list[ft.Control] = [
        ft.Row(
            [
                section_title(scope_key),
                ft.Text(
                    I18n.get("agent_research_pending_fmt").format(count=state.pending_count),
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.TEXT_HINT,
                ),
            ],
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
        )
    ]
    for stage in PENDING_STAGES:
        items = state.pending_for(stage)
        if stage == "answer":
            items = tuple(item for item in items if not item.belongs_to(state.session_id))
        if not items:
            continue
        rows.append(
            ft.Text(
                I18n.get(_PENDING_STAGE_KEYS[stage]),
                size=AppStyles.FONT_SIZE_CAPTION,
                weight=ft.FontWeight.BOLD,
                color=AppColors.TEXT_HINT,
            )
        )
        for item in items:
            rows.append(build_pending_row(item, on_retry_delivery=on_retry_delivery))
    if state.pending_items_truncated:
        rows.append(hint_text("agent_research_pending_truncated"))
    return ft.Container(
        content=ft.Column(rows, spacing=AppStyles.SPACING_XS),
        padding=AppStyles.SPACING_SM,
        bgcolor=AppColors.BACKGROUND,
        border_radius=4,
        border=ft.Border.all(1, AppColors.BORDER),
    )


def build_decisions_section(
    state: ResearchObserverState,
    *,
    on_draft_change: Callable[[str, str], None],
    on_submit: Callable[[str, str, str | None], None],
    on_option_toggle: Callable[[str, str, str], None] = lambda *_a: None,
    on_question_draft_change: Callable[[str, str, str], None] = lambda *_a: None,
) -> list[ft.Control]:
    """待处理事项（必要决定逐卡）+ 最近一次答复交付状态。"""

    rows: list[ft.Control] = [section_title("agent_research_decisions")]
    if not state.decisions:
        rows.append(hint_text("agent_research_no_decisions"))
    for decision in state.decisions:
        rows.append(
            build_decision_card(
                decision,
                state=state,
                submitting=state.submitting,
                on_draft_change=on_draft_change,
                on_submit=on_submit,
                on_option_toggle=on_option_toggle,
                on_question_draft_change=on_question_draft_change,
            )
        )
    if state.answer_notice_key:
        rows.append(
            ft.Text(
                I18n.get(state.answer_notice_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            )
        )
    if state.last_answer_delivery_state:
        rows.append(
            ft.Text(
                I18n.get("agent_research_delivery_state_fmt").format(state=state.last_answer_delivery_state),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            )
        )
    if state.last_answer_delivery_reason:
        rows.append(
            ft.Text(
                I18n.get("agent_research_delivery_reason_fmt").format(reason=state.last_answer_delivery_reason),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
    return rows
