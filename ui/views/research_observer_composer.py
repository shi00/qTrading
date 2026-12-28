"""研究观察面板·首问输入区（composer / 计划预览 / 主回合直答）。

本模块只渲染首问相关状态并转发显式回调：不 import VM、不拼装服务请求。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import flet as ft

from ui.components.model_management_panel import format_cny_amount
from ui.i18n import I18n
from ui.pubsub_topics import TOPIC_NAVIGATE
from ui.theme import AppColors, AppStyles
from ui.viewmodels.research_observer_view_model import (
    COMPOSER_MODES,
    BUDGET_ESTIMATED,
    CostUsageView,
    DispatchReasonView,
    DurationSegment,
    PlanStepView,
    ResearchMaterialView,
    ResearchObserverState,
)
from ui.views.research_observer_widgets import (
    assistant_markdown,
    error_text,
    hint_text,
    section_card,
    section_title,
)


@dataclass(frozen=True)
class PlanEditHandlers:
    """计划内联编辑的视图回调（命令经组合根注入，视图不 import VM）。"""

    on_begin_edit: Callable[[], None]
    on_content_change: Callable[[int, str], None]
    on_depends_change: Callable[[int, str], None]
    on_add_step: Callable[[], None]
    on_remove_step: Callable[[int], None]
    on_save: Callable[[], Awaitable[None]]
    on_cancel: Callable[[], None]


#: 零派发原因码 → i18n key（未知码回落通用「未派发」文案，不丢原因）。
_DISPATCH_REASON_KEYS: dict[str, str] = {
    "not_wired": "agent_research_dispatch_reason_not_wired",
    "dispatch_closed": "agent_research_dispatch_reason_dispatch_closed",
    "plan_unavailable": "agent_research_dispatch_reason_plan_unavailable",
    "plan_invalid": "agent_research_dispatch_reason_plan_invalid",
    "plan_admission_unconfigured": "agent_research_dispatch_reason_plan_admission_unconfigured",
    "capability_policy_unavailable": "agent_research_dispatch_reason_capability_policy_unavailable",
    "binding_identity_unavailable": "agent_research_dispatch_reason_binding_identity_unavailable",
    "binding_identity_mismatch": "agent_research_dispatch_reason_binding_identity_mismatch",
    "mode_research_disabled": "agent_research_dispatch_reason_mode_research_disabled",
    "not_committed": "agent_research_dispatch_reason_not_committed",
    "submit_failed": "agent_research_dispatch_reason_submit_failed",
}

#: 首问模式文案（三值；直答不是第四模式）。
_MODE_LABEL_KEYS = {
    "discuss": "agent_research_mode_discuss",
    "plan": "agent_research_mode_plan",
    "execute": "agent_research_mode_execute",
}


def _ignore_text_pair(_first: str, _second: str) -> None:
    return None


def _ignore_text(_value: str) -> None:
    """缺省回调（未传入 MCP 范围回调时不绑定动作）。"""


def _ignore_click() -> None:
    """缺省回调（未传入选择/刷新回调时不绑定动作）。"""


def dispatch_reason_text(reason: DispatchReasonView) -> str:
    """按结构化原因码渲染文案；参数以 ``name=value`` 附注（不做自由文本拼接）。"""

    key = _DISPATCH_REASON_KEYS.get(reason.code, "agent_research_dispatch_zero")
    text = I18n.get(key)
    if reason.params:
        detail = ", ".join(f"{name}={value}" for name, value in reason.params)
        text = I18n.get("agent_research_dispatch_reason_detail_fmt").format(reason=text, detail=detail)
    return text


def _get_page() -> ft.Page | None:
    """当前页面引用（无页面上下文时返回 None，供事件回调安全降级）。"""

    try:
        return ft.context.page
    except RuntimeError:
        return None


def open_research_settings() -> None:
    """深链到「设置 → AI 大脑」（研究配置卡所在子页）。

    与 home_view/task_center_view 同一 ``TOPIC_NAVIGATE`` 协议；发送在事件回调
    中执行（不在渲染期），无页面上下文时静默忽略，不影响零派发原因展示。
    """

    page = _get_page()
    pubsub = getattr(page, "pubsub", None)
    if pubsub is not None:
        pubsub.send_all_on_topic(TOPIC_NAVIGATE, "settings:ai")


def _dispatch_reason_control(reason: DispatchReasonView) -> ft.Control:
    """零派发原因 + 门闩关闭时的配置页引导入口（其它原因不追加入口）。"""

    children: list[ft.Control] = [
        ft.Text(dispatch_reason_text(reason), size=AppStyles.FONT_SIZE_CAPTION, color=AppColors.TEXT_HINT)
    ]
    if reason.code == "dispatch_closed":
        children.append(
            ft.TextButton(
                key="agent_research_open_research_settings",
                content=ft.Text(
                    I18n.get("agent_research_open_research_settings"),
                    size=AppStyles.FONT_SIZE_CAPTION,
                ),
                icon=ft.Icons.SETTINGS,
                on_click=lambda _e: open_research_settings(),
            )
        )
    return ft.Column(children, spacing=AppStyles.SPACING_XS)


def build_mcp_scope(state: ResearchObserverState, on_toggle: Callable[[str], None]) -> list[ft.Control]:
    """研究侧 MCP 范围：本次允许的服务子集（空选择 = 不使用 MCP，不解释为全部）。"""

    rows: list[ft.Control] = [
        section_title("agent_research_mcp_scope"),
        hint_text("agent_research_mcp_scope_hint"),
    ]
    if state.mcp_scope_error_key:
        rows.append(
            ft.Text(
                I18n.get(state.mcp_scope_error_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
        return rows
    if not state.mcp_scope_options:
        rows.append(hint_text("agent_research_mcp_scope_empty"))
        return rows
    for identity_key, label in state.mcp_scope_options:
        rows.append(
            ft.Checkbox(
                label=label,
                value=identity_key in state.mcp_scope_selected,
                disabled=state.composer_pending,
                on_change=lambda _e, key=identity_key: on_toggle(key),
            )
        )
    return rows


def _option_text(label: str, model: str, suffix_key: str | None) -> str:
    """连接选项文案：名称 + 模型 + 显式状态后缀（生效/拒绝原因，不隐藏非法项）。"""

    base = f"{label}（{model}）" if model else label
    return f"{base} · {I18n.get(suffix_key)}" if suffix_key else base


def build_model_selection(
    state: ResearchObserverState,
    *,
    on_select_model: Callable[[str], None] = _ignore_text,
    on_select_role: Callable[[str], None] = _ignore_text,
    on_toggle_deep_review: Callable[[], None] = _ignore_click,
    show_deep_review: bool = False,
) -> ft.Control:
    """工具栏：研究场景模型连接 + 研究角色（选择随首问冻结，非法选择显式拒绝）。

    ``show_deep_review`` 仅生产 Composer 收起栏传入；旧首问卡不渲染该开关，避免
    与既有「空 MCP 目录不得出现默认勾选」契约混淆。
    """

    rows: list[ft.Control] = [
        section_title("agent_research_model_selection_title"),
        hint_text("agent_research_model_selection_hint"),
    ]
    if not state.model_selection_available:
        rows.append(hint_text("agent_research_model_selection_unavailable"))
    elif not state.model_options:
        rows.append(hint_text("agent_research_model_selection_empty"))
    else:
        model_value = state.model_selection if state.model_option(state.model_selection) is not None else None
        dropdown_options = [
            ft.dropdown.Option(
                key=option.connection_id,
                text=_option_text(
                    option.display_name,
                    option.model,
                    option.reject_key
                    or (
                        "agent_research_model_selection_effective"
                        if option.effective
                        else "agent_research_model_selection_fallback"
                    ),
                ),
                disabled=not option.eligible,
            )
            for option in state.model_options
        ]
        rows.append(
            ft.Dropdown(
                key="agent_research_model_select",
                value=model_value,
                options=dropdown_options,
                label=I18n.get("agent_research_model_label"),
                text_size=AppStyles.FONT_SIZE_CAPTION,
                disabled=state.composer_pending,
                on_select=lambda e: on_select_model(e.control.value or ""),
            )
        )
    if state.model_selection_error_key:
        rows.append(
            ft.Text(
                I18n.get(state.model_selection_error_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
    if state.model_selection_frozen is not None:
        frozen = state.model_option(state.model_selection_frozen)
        effective = next((option for option in state.model_options if option.effective), None)
        if frozen is not None and not frozen.effective and effective is not None:
            frozen_text = I18n.get("agent_research_model_frozen_fallback_fmt").format(
                model=frozen.display_name, effective=effective.display_name
            )
        else:
            frozen_text = I18n.get("agent_research_model_frozen_fmt").format(
                model=frozen.display_name if frozen is not None else state.model_selection_frozen
            )
        rows.append(
            ft.Text(
                frozen_text,
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            )
        )
    if state.role_options:
        role_value = state.role_selection if state.role_option(state.role_selection) is not None else None
        rows.append(
            ft.Dropdown(
                key="agent_research_role_select",
                value=role_value,
                options=[
                    ft.dropdown.Option(
                        key=option.role_key,
                        text=_option_text(option.display_name or I18n.get(option.name_key), "", option.reject_key),
                        disabled=not option.eligible,
                    )
                    for option in state.role_options
                ],
                label=I18n.get("agent_research_role_label"),
                text_size=AppStyles.FONT_SIZE_CAPTION,
                disabled=state.composer_pending,
                on_select=lambda e: on_select_role(e.control.value or ""),
            )
        )
    if state.role_selection_error_key:
        rows.append(
            ft.Text(
                I18n.get(state.role_selection_error_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
    if state.role_selection_frozen is not None:
        rows.append(
            ft.Text(
                I18n.get("agent_research_role_frozen_fmt").format(role=state.role_selection_frozen),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            )
        )
    if show_deep_review:
        rows.append(
            ft.Checkbox(
                key="agent_research_deep_review_toggle",
                label=I18n.get("agent_research_deep_review_toggle"),
                value=state.deep_review_enabled,
                disabled=state.composer_pending,
                on_change=lambda _e: on_toggle_deep_review(),
            )
        )
        rows.append(hint_text("agent_research_deep_review_hint"))
        if state.deep_review_frozen:
            rows.append(
                ft.Text(
                    I18n.get("agent_research_deep_review_frozen"),
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.TEXT_HINT,
                )
            )
    return ft.Column(rows, spacing=AppStyles.SPACING_XS)


#: 压缩原因码 → i18n key（未知码回落「原因未知」，不丢压缩事实）。
_COMPACTION_REASON_KEYS: dict[str, str] = {
    "threshold": "agent_research_compaction_reason_threshold",
    "context_overflow": "agent_research_compaction_reason_context_overflow",
    "manual": "agent_research_compaction_reason_manual",
    "cache_expiry": "agent_research_compaction_reason_cache_expiry",
    "model_requested": "agent_research_compaction_reason_model_requested",
    "model_switch": "agent_research_compaction_reason_model_switch",
}


def build_skill_selection(
    state: ResearchObserverState,
    *,
    on_toggle_role_skill: Callable[[str, str], None] = lambda _skill_id, _version: None,
) -> ft.Control:
    """当前角色已授权的 Skill 多选（只渲染授权项，手选随首问冻结）。"""

    rows: list[ft.Control] = [section_title("agent_research_skill_title")]
    if state.skill_scope_error_key:
        rows.append(
            ft.Text(
                I18n.get(state.skill_scope_error_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.WARNING,
            )
        )
    elif not state.skill_options:
        rows.append(hint_text("agent_research_skill_empty"))
    else:
        selected = set(state.skill_selection)
        for option in state.skill_options:
            rows.append(
                ft.Checkbox(
                    key=f"agent_research_skill_{option.skill_id}_{option.version}",
                    label=I18n.get("agent_research_skill_option_fmt").format(
                        name=option.display_name, version=option.version
                    ),
                    value=option.key in selected,
                    disabled=state.composer_pending,
                    on_change=lambda _e, skill_id=option.skill_id, version=option.version: on_toggle_role_skill(
                        skill_id, version
                    ),
                )
            )
    if state.skill_selection_frozen:
        rows.append(
            ft.Text(
                I18n.get("agent_research_skill_frozen_fmt").format(count=len(state.skill_selection_frozen)),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            )
        )
    return ft.Column(rows, spacing=AppStyles.SPACING_XS)


def build_thinking_summary(state: ResearchObserverState) -> ft.Control | None:
    """折叠态思考摘要（仅临时展示通道；无摘要时不渲染）。"""

    if not state.stream_thinking_summary:
        return None
    return ft.ExpansionTile(
        key="agent_research_thinking_summary",
        title=ft.Text(I18n.get("agent_research_thinking_summary_title"), size=AppStyles.FONT_SIZE_CAPTION),
        controls=[
            ft.Text(
                state.stream_thinking_summary,
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            )
        ],
        expanded=False,
        maintain_state=False,
    )


def build_compaction_notice(state: ResearchObserverState) -> ft.Control | None:
    """上下文压缩的临时提示（仅展示：原因 + 压缩前/后消息数；结束态显示完成）。"""

    kind = state.stream_compaction_kind
    if kind not in ("compaction_start", "compaction_end"):
        return None
    before = state.stream_compaction_messages_before
    if kind == "compaction_start":
        reason = I18n.get(
            _COMPACTION_REASON_KEYS.get(
                state.stream_compaction_reason or "", "agent_research_compaction_reason_unknown"
            )
        )
        messages = str(before) if before is not None else I18n.get("model_usage_unknown")
        text = I18n.get("agent_research_compaction_started_fmt").format(reason=reason, messages=messages)
    else:
        # 0.79 起 ``CompactionRecord`` 同时给出压缩前后条数：有后值就展示「12 → 8」，
        # 缺失时退回仅前值，不臆造后值（R21）。
        after = state.stream_compaction_messages_after
        if after is not None:
            messages = f"{before} → {after}" if before is not None else str(after)
        else:
            messages = str(before) if before is not None else I18n.get("model_usage_unknown")
        text = I18n.get("agent_research_compaction_finished_fmt").format(messages=messages)
    return ft.Text(
        text,
        key="agent_research_compaction_notice",
        size=AppStyles.FONT_SIZE_CAPTION,
        color=AppColors.TEXT_HINT,
    )


def build_budget_rows(state: ResearchObserverState) -> list[ft.Control]:
    """发送前预算：可估算给金额与单位，不可估显式未计价/未知（不填 0，R21）。"""

    budget = state.budget
    if budget is None:
        return [hint_text("agent_research_budget_unknown")]
    if budget.state == BUDGET_ESTIMATED and budget.amount_cny is not None:
        basis = ""
        if budget.basis_key:
            basis = I18n.get(budget.basis_key).format(
                input=budget.input_tokens if budget.input_tokens is not None else I18n.get("model_usage_unknown"),
                output=budget.output_reserve_tokens
                if budget.output_reserve_tokens is not None
                else I18n.get("model_usage_unknown"),
            )
        return [
            ft.Text(
                I18n.get("agent_research_budget_estimated_fmt").format(
                    amount=format_cny_amount(budget.amount_cny),
                    unit=I18n.get(budget.unit_key),
                    basis=basis,
                ),
                key="agent_research_budget_estimated",
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_SECONDARY,
            )
        ]
    return [hint_text(budget.state_key)]


def _cost_rows(label_key: str, view: CostUsageView | None) -> list[ft.Control]:
    """费用行：状态文案 + 已知金额（未计价/预留/未知不显示伪零）。"""

    if view is None:
        return []
    value = format_cny_amount(view.known_cny) if view.state in ("known", "partial") else ""
    text = I18n.get(label_key).format(value=I18n.get(view.state_key))
    if value:
        text = f"{text} {value}"
    if view.truncated:
        text = f"{text} {I18n.get('agent_research_usage_truncated')}"
    return [
        ft.Text(
            text,
            size=AppStyles.FONT_SIZE_CAPTION,
            color=AppColors.TEXT_SECONDARY,
        )
    ]


def _duration_text(segment: DurationSegment) -> str:
    """单段耗时：有来源给毫秒，缺来源显式未知（不使用 0 冒充），并标注来源字段。"""

    if segment.value_ms is not None:
        value = I18n.get("agent_research_duration_value_fmt").format(ms=segment.value_ms)
    else:
        value = I18n.get(segment.unknown_key or "agent_research_duration_unknown")
    return I18n.get("agent_research_duration_row_source_fmt").format(
        label=I18n.get(segment.label_key),
        value=value,
        source=I18n.get(segment.source_key),
    )


def build_usage_rows(state: ResearchObserverState) -> list[ft.Control]:
    """本轮/累计费用 + 五段耗时（只读投影；缺段与未结算显式未知）。"""

    if state.usage_round is None and state.usage_cumulative is None and not state.durations:
        return []
    rows: list[ft.Control] = [section_title("agent_research_usage_title")]
    rows.extend(_cost_rows("agent_research_usage_round_fmt", state.usage_round))
    rows.extend(_cost_rows("agent_research_usage_cumulative_fmt", state.usage_cumulative))
    if state.usage_error_key:
        rows.append(
            ft.Text(
                I18n.get(state.usage_error_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
    if state.durations:
        rows.append(section_title("agent_research_duration_title"))
        for segment in state.durations:
            rows.append(
                ft.Text(
                    _duration_text(segment),
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.TEXT_HINT,
                )
            )
    return rows


def _preflight_size_text(material: ResearchMaterialView) -> str:
    """资料大小文案（缺失如实「未知」，不用 0 或当前值填充，R21）。"""

    if material.byte_size is None and material.codepoints is None:
        return I18n.get("agent_research_preflight_unknown")
    codepoints = (
        material.codepoints if material.codepoints is not None else I18n.get("agent_research_preflight_unknown")
    )
    return I18n.get("agent_research_materials_item_counts_fmt").format(
        codepoints=codepoints,
        bytes=I18n.get("agent_research_preflight_unknown")
        if material.byte_size is None
        else I18n.get("agent_research_materials_bytes_b_fmt").format(value=material.byte_size),
    )


def build_preflight_card(
    state: ResearchObserverState,
    *,
    on_confirm: Callable[[], None],
    on_cancel: Callable[[], None],
) -> ft.Control | None:
    """携带本地资料时的发前外发确认卡（就地展示，不弹窗、不静默发送）。

    展示目标连接、用途、资料清单与大小/时点、预算估算与有效期。确认只覆盖本次
    发送；逐派发资料许可仍由执行期决定逐次核权（不落跨轮总许可）。
    """

    if not state.preflight_pending:
        return None
    option = state.model_option(state.model_selection)
    target = (
        f"{option.display_name} / {option.model}"
        if option is not None
        else I18n.get("agent_research_preflight_default_target")
    )
    unknown = I18n.get("agent_research_preflight_unknown")
    rows: list[ft.Control] = [
        section_title("agent_research_preflight_title"),
        ft.Text(
            I18n.get("agent_research_preflight_target_fmt").format(target=target),
            size=AppStyles.FONT_SIZE_CAPTION,
            color=AppColors.TEXT_SECONDARY,
        ),
        ft.Text(
            I18n.get("agent_research_preflight_purpose_fmt").format(
                purpose=I18n.get("agent_research_preflight_purpose_concept")
            ),
            size=AppStyles.FONT_SIZE_CAPTION,
            color=AppColors.TEXT_SECONDARY,
        ),
        ft.Text(
            I18n.get("agent_research_preflight_materials_title"),
            size=AppStyles.FONT_SIZE_BODY_SM,
            weight=ft.FontWeight.W_500,
        ),
    ]
    for material in state.preflight_materials:
        rows.append(
            ft.Text(
                I18n.get("agent_research_preflight_material_fmt").format(
                    kind=I18n.get(material.kind_key),
                    name=material.display_name,
                    size=_preflight_size_text(material),
                    content_at=material.content_at or unknown,
                ),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_PRIMARY,
            )
        )
    draft_sources = len(state.session_draft.sources) if state.session_draft is not None else 0
    if draft_sources:
        rows.append(
            ft.Text(
                I18n.get("agent_research_preflight_draft_sources_fmt").format(count=draft_sources),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_SECONDARY,
            )
        )
    rows.extend(build_budget_rows(state))
    rows.append(
        ft.Text(
            I18n.get("agent_research_preflight_validity"),
            size=AppStyles.FONT_SIZE_CAPTION,
            color=AppColors.TEXT_HINT,
        )
    )
    if state.preflight_error_key:
        rows.append(
            ft.Text(
                I18n.get(state.preflight_error_key).format(code=state.preflight_error_code or ""),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
    rows.append(
        ft.Row(
            [
                ft.FilledButton(
                    key="agent_research_preflight_confirm",
                    content=ft.Text(I18n.get("agent_research_preflight_confirm"), size=AppStyles.FONT_SIZE_CAPTION),
                    on_click=lambda _e: on_confirm(),
                ),
                ft.TextButton(
                    key="agent_research_preflight_cancel",
                    content=ft.Text(I18n.get("agent_research_preflight_cancel"), size=AppStyles.FONT_SIZE_CAPTION),
                    on_click=lambda _e: on_cancel(),
                ),
            ],
            spacing=AppStyles.SPACING_XS,
        )
    )
    return section_card(rows)


def _build_composer_input(
    state: ResearchObserverState,
    *,
    on_composer_text: Callable[[str], None],
    on_send: Callable[[], None],
) -> ft.TextField:
    """共享 Composer 输入框（Enter 发送 / Shift+Enter 换行，IME 组合态安全）。

    Flet 1.2 起 ``shift_enter=True`` 在 IME 组合态（如中文拼音选词）下不误触发
    ``on_submit``（1.1 系列存在选词 Enter 误发送，故此前未开启）。提交门控：

    ① ``composer_available`` / ``composer_pending`` / ``preflight_pending`` 为真时
       忽略 Enter——出站预检待确认期间禁止用 Enter 绕过预检直接重发；
    ② 优先取事件控件最新值并补一次同步，规避「快速打字紧接 Enter」时
       ``on_change`` 尾字未落定的竞态。
    """

    def _handle_submit(e: ft.ControlEvent) -> None:
        if not state.composer_available or state.composer_pending or state.preflight_pending:
            return
        control = getattr(e, "control", None)
        raw = getattr(control, "value", None)
        latest = str(raw if raw is not None else state.composer_text)
        if latest != state.composer_text:
            on_composer_text(latest)
        if latest.strip():
            on_send()

    return ft.TextField(
        # 输入态跟随首问草稿本身，而不是面板位置。
        key="agent_research_composer_input",
        value=state.composer_text,
        label=I18n.get("agent_research_composer_label"),
        hint_text=I18n.get("agent_research_composer_hint"),
        multiline=True,
        shift_enter=True,  # Flet 1.2 起 IME 组合态 Enter 安全；Enter 提交 / Shift+Enter 换行
        min_lines=1,
        max_lines=4,
        text_size=AppStyles.FONT_SIZE_BODY_SM,
        disabled=not state.composer_available or state.composer_pending,
        on_change=lambda e: on_composer_text(e.control.value or ""),
        on_submit=_handle_submit,
    )


def build_composer(
    state: ResearchObserverState,
    *,
    on_composer_text: Callable[[str], None],
    on_composer_mode: Callable[[str], None],
    on_send: Callable[[], None],
    on_toggle_mcp_scope: Callable[[str], None] = _ignore_text,
    on_select_model: Callable[[str], None] = _ignore_text,
    on_select_role: Callable[[str], None] = _ignore_text,
    on_confirm_preflight: Callable[[], None] = _ignore_click,
    on_cancel_preflight: Callable[[], None] = _ignore_click,
) -> ft.Control:
    """首问输入区：正文 + 模式 + 发送（发送只经注入回调，组件不拼装服务请求）。

    讨论/计划同样经受理落库；执行零派发时由 ``last_dispatch_reason`` 如实展示
    原因（不把「未派发」显示成「已启动」）。
    """

    rows: list[ft.Control] = [section_title("agent_research_composer")]
    rows.append(build_model_selection(state, on_select_model=on_select_model, on_select_role=on_select_role))
    if not state.composer_available:
        rows.append(hint_text("agent_research_composer_unavailable"))
    rows.append(_build_composer_input(state, on_composer_text=on_composer_text, on_send=on_send))
    mode_row: list[ft.Control] = []
    for mode in COMPOSER_MODES:
        selected = state.composer_mode == mode
        button_cls = ft.FilledButton if selected else ft.OutlinedButton
        mode_row.append(
            button_cls(
                content=ft.Text(
                    I18n.get(_MODE_LABEL_KEYS[mode]),
                    size=AppStyles.FONT_SIZE_CAPTION,
                ),
                disabled=not state.composer_available or state.composer_pending,
                on_click=lambda _e, value=mode: on_composer_mode(value),
            )
        )
    rows.append(ft.Row(mode_row, spacing=AppStyles.SPACING_XS, wrap=True))
    if state.mcp_scope_available:
        rows.extend(build_mcp_scope(state, on_toggle_mcp_scope))
    rows.extend(build_budget_rows(state))
    preflight = build_preflight_card(state, on_confirm=on_confirm_preflight, on_cancel=on_cancel_preflight)
    if preflight is not None:
        rows.append(preflight)
    send_label = "agent_research_sending" if state.composer_pending else "agent_research_send"
    rows.append(
        ft.Row(
            [
                ft.FilledButton(
                    content=ft.Text(I18n.get(send_label), size=AppStyles.FONT_SIZE_BODY_SM),
                    disabled=not state.composer_available or state.composer_pending,
                    on_click=lambda _e: on_send(),
                )
            ],
            alignment=ft.MainAxisAlignment.END,
        )
    )
    if state.composer_error_key:
        rows.append(
            ft.Text(
                I18n.get(state.composer_error_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
    if state.last_dispatch_reason:
        rows.append(_dispatch_reason_control(state.last_dispatch_reason))
    compaction_notice = build_compaction_notice(state)
    if compaction_notice is not None:
        rows.append(compaction_notice)
    rows.extend(build_usage_rows(state))
    return section_card(rows)


def build_composer_dock(
    state: ResearchObserverState,
    *,
    on_composer_text: Callable[[str], None],
    on_composer_mode: Callable[[str], None],
    on_send: Callable[[], None],
    on_toggle_mcp_scope: Callable[[str], None] = _ignore_text,
    on_select_model: Callable[[str], None] = _ignore_text,
    on_select_role: Callable[[str], None] = _ignore_text,
    on_toggle_deep_review: Callable[[], None] = _ignore_click,
    on_toggle_role_skill: Callable[[str, str], None] = _ignore_text_pair,
    options_expanded: bool = False,
    on_toggle_options: Callable[[], None] = _ignore_click,
    on_toggle_compact: Callable[[], None] = _ignore_click,
    on_compact_focus_change: Callable[[str], None] = _ignore_text,
    extra_options: list[ft.Control] | None = None,
    on_confirm_preflight: Callable[[], None] = _ignore_click,
    on_cancel_preflight: Callable[[], None] = _ignore_click,
) -> ft.Container:
    """底部固定 Composer：输入 + 模式切换 + 发送，低频参数收纳到折叠工具条。

    与 ``build_composer`` 的差异仅在布局：常用路径（输入/模式/发送）常驻，
    模型选择 / MCP 范围 / 预算与费用默认折叠，避免窄观察层被低频区块撑满。
    """

    rows: list[ft.Control] = []
    if not state.composer_available:
        rows.append(hint_text("agent_research_composer_unavailable"))
    rows.append(_build_composer_input(state, on_composer_text=on_composer_text, on_send=on_send))
    preflight = build_preflight_card(state, on_confirm=on_confirm_preflight, on_cancel=on_cancel_preflight)
    if preflight is not None:
        rows.append(preflight)
    mode_row: list[ft.Control] = []
    for mode in COMPOSER_MODES:
        selected = state.composer_mode == mode
        button_cls = ft.FilledButton if selected else ft.OutlinedButton
        mode_row.append(
            button_cls(
                content=ft.Text(
                    I18n.get(_MODE_LABEL_KEYS[mode]),
                    size=AppStyles.FONT_SIZE_CAPTION,
                ),
                disabled=not state.composer_available or state.composer_pending,
                on_click=lambda _e, value=mode: on_composer_mode(value),
            )
        )
    send_label = "agent_research_sending" if state.composer_pending else "agent_research_send"
    rows.append(
        ft.Row(
            [
                *mode_row,
                ft.Container(expand=True),
                ft.IconButton(
                    icon=ft.Icons.EXPAND_LESS if options_expanded else ft.Icons.TUNE,
                    icon_size=AppStyles.FONT_SIZE_TITLE,
                    tooltip=I18n.get("agent_research_composer_options"),
                    on_click=lambda _e: on_toggle_options(),
                ),
                ft.FilledButton(
                    content=ft.Text(I18n.get(send_label), size=AppStyles.FONT_SIZE_BODY_SM),
                    disabled=not state.composer_available or state.composer_pending,
                    on_click=lambda _e: on_send(),
                ),
            ],
            spacing=AppStyles.SPACING_XS,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
    )
    rows.append(
        ft.Checkbox(
            key="agent_research_compact_toggle",
            label=I18n.get("agent_research_compact_next"),
            value=state.composer_compact_next,
            disabled=not state.composer_available or state.composer_pending,
            on_change=lambda _e: on_toggle_compact(),
        )
    )
    if state.composer_compact_next:
        rows.append(
            ft.TextField(
                key="agent_research_compact_focus",
                value=state.composer_compact_focus,
                label=I18n.get("agent_research_compact_focus"),
                hint_text=I18n.get("agent_research_compact_focus_hint"),
                text_size=AppStyles.FONT_SIZE_BODY_SM,
                disabled=not state.composer_available or state.composer_pending,
                on_change=lambda e: on_compact_focus_change(e.control.value or ""),
            )
        )
    if state.composer_error_key:
        rows.append(
            ft.Text(
                I18n.get(state.composer_error_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
    if state.last_dispatch_reason:
        rows.append(_dispatch_reason_control(state.last_dispatch_reason))
    thinking_summary = build_thinking_summary(state)
    if thinking_summary is not None:
        rows.append(thinking_summary)
    compaction_notice = build_compaction_notice(state)
    if compaction_notice is not None:
        rows.append(compaction_notice)
    if options_expanded:
        rows.append(
            build_model_selection(
                state,
                on_select_model=on_select_model,
                on_select_role=on_select_role,
                on_toggle_deep_review=on_toggle_deep_review,
                show_deep_review=True,
            )
        )
        rows.append(build_skill_selection(state, on_toggle_role_skill=on_toggle_role_skill))
        if extra_options:
            rows.extend(extra_options)
        if state.mcp_scope_available:
            rows.extend(build_mcp_scope(state, on_toggle_mcp_scope))
        rows.extend(build_budget_rows(state))
        rows.extend(build_usage_rows(state))
    return ft.Container(
        content=ft.Column(rows, spacing=AppStyles.SPACING_XS),
        padding=AppStyles.SPACING_SM,
        bgcolor=AppColors.SURFACE,
        border=ft.Border(top=ft.BorderSide(1, AppColors.BORDER)),
    )


def build_answer_preview(state: ResearchObserverState) -> ft.Control:
    """主回合直答展示：只显示真实产出，不占位、不伪装已取数。"""

    return section_card(
        [
            section_title("agent_research_answer_preview"),
            assistant_markdown(state.last_answer_text),
        ]
    )


def build_plan_preview(
    state: ResearchObserverState,
    *,
    on_start_plan: Callable[[], None],
    edit_handlers: PlanEditHandlers | None = None,
) -> ft.Control | None:
    """计划预览与「开始这份计划」：无计划引用时不显示启动入口（不猜最新计划）。

    ``edit_handlers`` 提供时渲染「编辑计划」入口：用户可改正文/依赖、增删步骤，
    保存走 CAS 并由 VM 如实报冲突；编辑中隐藏启动入口，避免保存前启动旧计划。
    """

    if not (state.plan_steps or state.plan_pending or state.plan_error_key or state.plan_reference):
        return None
    rows: list[ft.Control] = [section_title("agent_research_plan_preview")]
    if state.plan_pending:
        rows.append(ft.ProgressRing(width=16, height=16, stroke_width=2))
    if state.plan_error_key:
        rows.append(
            ft.Text(
                I18n.get(state.plan_error_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
    if state.plan_edit_error_key:
        rows.append(error_text(I18n.get(state.plan_edit_error_key)))
    if state.plan_edit_error_code:
        rows.append(error_text(I18n.get("agent_research_error_fmt").format(code=state.plan_edit_error_code)))
    if state.plan_editing and edit_handlers is not None:

        async def _save_plan_edit(_e: ft.ControlEvent | None = None) -> None:
            await edit_handlers.on_save()

        for index, step in enumerate(state.plan_edit_steps):
            rows.append(
                ft.Column(
                    [
                        ft.TextField(
                            key=f"agent_research_plan_edit_content_{index}",
                            value=step.content,
                            label=I18n.get("agent_research_plan_edit_content"),
                            multiline=True,
                            min_lines=1,
                            max_lines=3,
                            text_size=AppStyles.FONT_SIZE_BODY_SM,
                            disabled=state.plan_save_pending,
                            on_change=lambda e, i=index: edit_handlers.on_content_change(i, e.control.value or ""),
                        ),
                        ft.Row(
                            [
                                ft.TextField(
                                    key=f"agent_research_plan_edit_depends_{index}",
                                    value=step.depends_text,
                                    label=I18n.get("agent_research_plan_edit_depends"),
                                    hint_text=I18n.get("agent_research_plan_edit_depends_hint"),
                                    text_size=AppStyles.FONT_SIZE_CAPTION,
                                    disabled=state.plan_save_pending,
                                    on_change=lambda e, i=index: edit_handlers.on_depends_change(
                                        i, e.control.value or ""
                                    ),
                                ),
                                ft.IconButton(
                                    icon=ft.Icons.DELETE_OUTLINE,
                                    icon_size=AppStyles.FONT_SIZE_TITLE,
                                    tooltip=I18n.get("agent_research_plan_edit_remove"),
                                    disabled=state.plan_save_pending,
                                    on_click=lambda _e, i=index: edit_handlers.on_remove_step(i),
                                ),
                            ],
                            spacing=AppStyles.SPACING_XS,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                    ],
                    spacing=AppStyles.SPACING_XS,
                )
            )
        rows.append(
            ft.Row(
                [
                    ft.TextButton(
                        content=ft.Text(I18n.get("agent_research_plan_edit_add"), size=AppStyles.FONT_SIZE_CAPTION),
                        icon=ft.Icons.ADD,
                        disabled=state.plan_save_pending,
                        on_click=lambda _e: edit_handlers.on_add_step(),
                    ),
                    ft.FilledButton(
                        content=ft.Text(I18n.get("agent_research_plan_edit_save"), size=AppStyles.FONT_SIZE_BODY_SM),
                        disabled=state.plan_save_pending,
                        on_click=_save_plan_edit,
                    ),
                    ft.TextButton(
                        content=ft.Text(I18n.get("agent_research_plan_edit_cancel"), size=AppStyles.FONT_SIZE_CAPTION),
                        disabled=state.plan_save_pending,
                        on_click=lambda _e: edit_handlers.on_cancel(),
                    ),
                ],
                spacing=AppStyles.SPACING_XS,
                alignment=ft.MainAxisAlignment.END,
            )
        )
        return section_card(rows)
    if not state.plan_steps and not state.plan_pending:
        rows.append(hint_text("agent_research_plan_empty"))
    for index, step in enumerate(state.plan_steps, start=1):
        rows.append(_build_plan_step_row(index, step))
    if state.plan_reference is not None:
        buttons: list[ft.Control] = []
        if state.plan_steps and edit_handlers is not None:
            buttons.append(
                ft.TextButton(
                    content=ft.Text(I18n.get("agent_research_plan_edit_begin"), size=AppStyles.FONT_SIZE_CAPTION),
                    icon=ft.Icons.EDIT_NOTE,
                    disabled=state.plan_pending,
                    on_click=lambda _e: edit_handlers.on_begin_edit(),
                )
            )
        buttons.append(
            ft.FilledButton(
                content=ft.Text(I18n.get("agent_research_start_plan"), size=AppStyles.FONT_SIZE_BODY_SM),
                disabled=state.composer_pending,
                on_click=lambda _e: on_start_plan(),
            )
        )
        rows.append(ft.Row(buttons, spacing=AppStyles.SPACING_XS, alignment=ft.MainAxisAlignment.END))
    return section_card(rows)


def _build_plan_step_row(index: int, step: PlanStepView) -> ft.Control:
    """单个计划步骤：序号 + 正文 + 显式依赖（无依赖不补默认）。"""

    rows: list[ft.Control] = [
        ft.Text(
            f"{index}. {step.content}",
            size=AppStyles.FONT_SIZE_BODY_SM,
            color=AppColors.TEXT_PRIMARY,
        )
    ]
    if step.depends_on:
        rows.append(
            ft.Text(
                I18n.get("agent_research_plan_depends_fmt").format(depends=", ".join(step.depends_on)),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            )
        )
    return ft.Column(rows, spacing=AppStyles.SPACING_XS)
