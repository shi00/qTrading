"""研究观察面板（非模态）组合根：会话列表 / 首问 / 主会话 / 成果 / 待处理决定。

分区已按职责拆到同级子视图模块，本文件只做组合与面板框架（标题区/通知/关闭），
便于后续工作流并行编辑不同分区而不互踩：

- ``research_observer_session_list``：会话列表与元数据动作入口（W-14）
- ``research_observer_composer``：首问输入、MCP 范围、计划预览、主回合直答
- ``research_observer_conversation``：主会话消息、执行树、会话草稿卡
- ``research_observer_artifacts``：成果卡/正文按需读取/比较入口占位
- ``research_observer_decisions``：必要决定卡、跨会话待处理概览
- ``research_observer_controls``：执行控制表（暂停/继续/终止/未知结案/重试/撤回）
- ``research_observer_widgets``：分区标题与卡片容器等共享小构件
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import flet as ft

from ui.hooks import use_viewmodel
from ui.i18n import I18n
from ui.theme import AppColors, AppStyles
from ui.viewmodels.research_observer_view_model import ControlActionView, ResearchObserverState
from ui.views.research_observer_artifacts import build_artifacts_section
from ui.views.research_observer_composer import (
    PlanEditHandlers,
    build_answer_preview,
    build_composer_dock,
    build_plan_preview,
    build_usage_rows,
)
from ui.views.research_observer_controls import build_control_section
from ui.views.research_observer_conversation import (
    MessageActionHandlers,
    build_execution_section,
    build_messages_section,
    build_progress_section,
    build_session_draft_card,
    build_session_model_bar,
    build_stream_section,
)
from ui.views.research_observer_decisions import build_decisions_section, build_pending_overview
from ui.views.research_observer_materials import build_materials_section
from ui.views.research_observer_session_list import (
    SessionMenuHandlers,
    build_create_session_dialog,
    build_rename_session_dialog,
    build_session_actions_menu,
    build_session_list,
)

PANEL_WIDTH = 440


def _ignore_text_pair(_first: str, _second: str) -> None:
    return None


def _ignore_text(_value: str) -> None:
    pass


def _ignore_optional_text(_value: str | None) -> None:
    pass


def _ignore_mode(_value: str) -> None:
    pass


def _ignore_click() -> None:
    pass


def _ignore_decision(_decision_id: str) -> None:
    pass


def _ignore_actions(_execution_id: str) -> tuple[ControlActionView, ...]:
    return ()


def _ignore_two_texts(_first: str, _second: str) -> None:
    pass


def _ignore_three_texts(_first: str, _second: str, _third: str) -> None:
    pass


def _ignore_tab(_index: int) -> None:
    pass


def _session_model_text(state: ResearchObserverState) -> str:
    """会话模型胶囊文案：继承 / 当前连接名 / 未知连接原值（不伪装继承）。"""

    if not state.session_model_available:
        return I18n.get("agent_research_session_model_unavailable")
    connection_id = state.session_model_connection_id
    if connection_id is None:
        return I18n.get("agent_research_session_model_inherit")
    option = state.model_option(connection_id)
    return option.display_name if option is not None else connection_id


def _session_dropdown(state: ResearchObserverState, on_open_session: Callable[[str], None]) -> ft.Control:
    """顶部会话下拉：只做切换；新建/改名/置顶等低频动作收在折叠会话管理区。"""

    options = [
        ft.DropdownOption(
            key=item.session_id,
            text=item.title or I18n.get("agent_research_session_untitled"),
        )
        for item in state.sessions
    ]
    if state.session_id is not None and all(item.session_id != state.session_id for item in state.sessions):
        options.insert(
            0,
            ft.DropdownOption(
                key=state.session_id,
                text=state.session_title or state.session_id,
            ),
        )
    return ft.Dropdown(
        key="agent_research_session_select",
        value=state.session_id if state.session_id is not None else None,
        options=options,
        label=I18n.get("agent_research_sessions"),
        dense=True,
        text_size=AppStyles.FONT_SIZE_CAPTION,
        disabled=not state.available or state.sessions_loading or not options,
        on_select=lambda e: on_open_session(e.control.value or ""),
        expand=True,
    )


def _capsule(content: ft.Control) -> ft.Container:
    """顶部胶囊容器（统一边框/内距；颜色字号全部使用设计令牌，R23）。"""

    return ft.Container(
        content=content,
        padding=ft.Padding.symmetric(horizontal=AppStyles.SPACING_XS, vertical=0),
        bgcolor=AppColors.BACKGROUND,
        border_radius=8,
        border=ft.Border.all(1, AppColors.BORDER),
    )


def _build_composer_dock_block(
    state: ResearchObserverState,
    *,
    on_composer_text: Callable[[str], None],
    on_composer_mode: Callable[[str], None],
    on_send: Callable[[], None],
    on_toggle_mcp_scope: Callable[[str], None],
    on_select_model: Callable[[str], None],
    on_select_role: Callable[[str], None],
    on_toggle_deep_review: Callable[[], None],
    on_toggle_role_skill: Callable[[str, str], None],
    on_select_session_model: Callable[[str], None],
    on_clear_session_model: Callable[[], None],
    on_add_materials: Callable[[], None],
    on_remove_material: Callable[[str], None],
    on_select_material_target: Callable[[str | None], None],
    on_add_materials_to_session: Callable[[], None],
    on_transfer_draft: Callable[[], None],
    options_expanded: bool,
    on_toggle_options: Callable[[], None],
    on_confirm_preflight: Callable[[], None] = _ignore_click,
    on_cancel_preflight: Callable[[], None] = _ignore_click,
    on_toggle_compact: Callable[[], None] = _ignore_click,
    on_compact_focus_change: Callable[[str], None] = _ignore_text,
) -> ft.Container:
    """Composer 主体（含会话模型条与资料区），供全量/切片两条渲染路径复用。"""

    return build_composer_dock(
        state,
        on_composer_text=on_composer_text,
        on_composer_mode=on_composer_mode,
        on_send=on_send,
        on_toggle_mcp_scope=on_toggle_mcp_scope,
        on_select_model=on_select_model,
        on_select_role=on_select_role,
        on_toggle_deep_review=on_toggle_deep_review,
        on_toggle_role_skill=on_toggle_role_skill,
        options_expanded=options_expanded,
        on_toggle_options=on_toggle_options,
        on_toggle_compact=on_toggle_compact,
        on_compact_focus_change=on_compact_focus_change,
        extra_options=[
            build_session_model_bar(
                state,
                on_select_model=on_select_session_model,
                on_clear_model=on_clear_session_model,
            ),
            build_materials_section(
                state,
                on_add_click=on_add_materials,
                on_remove=on_remove_material,
                on_select_target=on_select_material_target,
                on_add_to_session=on_add_materials_to_session,
                on_transfer=on_transfer_draft,
            ),
        ],
    )


@ft.component
def ComposerSliceSection(
    slice_vm: Any,
    *,
    on_composer_text: Callable[[str], None],
    on_composer_mode: Callable[[str], None],
    on_send: Callable[[], None],
    on_toggle_mcp_scope: Callable[[str], None],
    on_select_model: Callable[[str], None],
    on_select_role: Callable[[str], None],
    on_toggle_deep_review: Callable[[], None],
    on_toggle_role_skill: Callable[[str, str], None],
    on_select_session_model: Callable[[str], None],
    on_clear_session_model: Callable[[], None],
    on_add_materials: Callable[[], None],
    on_remove_material: Callable[[str], None],
    on_select_material_target: Callable[[str | None], None],
    on_add_materials_to_session: Callable[[], None],
    on_transfer_draft: Callable[[], None],
    options_expanded: bool,
    on_toggle_options: Callable[[], None],
    on_refresh_budget: Callable[[], None],
    on_confirm_preflight: Callable[[], None] = _ignore_click,
    on_cancel_preflight: Callable[[], None] = _ignore_click,
    on_toggle_compact: Callable[[], None] = _ignore_click,
    on_compact_focus_change: Callable[[str], None] = _ignore_text,
) -> ft.Container:
    """只订阅 Composer 切片的子树（输入/预算/模型/资料高频更新不重渲染整层面板）。"""

    ft.use_state(AppColors.get_observable_state)
    state, _ = use_viewmodel(vm=slice_vm)
    # 预算重算的 300ms 防抖与等值跳过由 VM 的 refresh_budget_hint 统一承担，
    # 切片层只按正文/模型变化触发，避免视图层再叠一层防抖（两次防抖叠加延迟）。
    ft.use_effect(
        lambda: on_refresh_budget(),
        dependencies=[state.composer_text, state.model_selection],
    )
    return _build_composer_dock_block(
        state,
        on_composer_text=on_composer_text,
        on_composer_mode=on_composer_mode,
        on_send=on_send,
        on_toggle_mcp_scope=on_toggle_mcp_scope,
        on_select_model=on_select_model,
        on_select_role=on_select_role,
        on_toggle_deep_review=on_toggle_deep_review,
        on_toggle_role_skill=on_toggle_role_skill,
        on_select_session_model=on_select_session_model,
        on_clear_session_model=on_clear_session_model,
        on_add_materials=on_add_materials,
        on_remove_material=on_remove_material,
        on_select_material_target=on_select_material_target,
        on_add_materials_to_session=on_add_materials_to_session,
        on_transfer_draft=on_transfer_draft,
        options_expanded=options_expanded,
        on_toggle_options=on_toggle_options,
        on_confirm_preflight=on_confirm_preflight,
        on_cancel_preflight=on_cancel_preflight,
        on_toggle_compact=on_toggle_compact,
        on_compact_focus_change=on_compact_focus_change,
    )


@ft.component
def StreamSliceSection(slice_vm: Any) -> ft.Control:
    """只订阅流式切片的子树（50ms 增量片段不触发整层面板重渲染）。"""

    ft.use_state(AppColors.get_observable_state)
    state, _ = use_viewmodel(vm=slice_vm)
    return ft.Column(build_stream_section(state), spacing=AppStyles.SPACING_XS)


@ft.component
def UsageSliceSection(slice_vm: Any) -> ft.Control:
    """只订阅执行/费用切片的子树（费用与耗时刷新不触发整层面板重渲染）。"""

    state, _ = use_viewmodel(vm=slice_vm)
    return ft.Column(build_usage_rows(state), spacing=AppStyles.SPACING_XS)


def _build_top_bar(
    state: ResearchObserverState,
    *,
    on_open_session: Callable[[str], None],
    on_refresh: Callable[[], None],
    on_close: Callable[[], None],
    progress_expanded: bool,
    on_toggle_progress: Callable[[], None],
    slices: Any | None = None,
    session_menu: SessionMenuHandlers | None = None,
) -> ft.Container:
    """顶部固定条：会话下拉 + 会话模型胶囊 + 进度胶囊（默认 1 行，可展开费用/耗时）。"""

    session_caption: ft.Control | None = None
    if state.session_id is not None:
        session_caption = ft.Text(
            I18n.get("agent_research_session_fmt").format(title=state.session_title or state.session_id),
            key="agent_research_session_title",
            size=AppStyles.FONT_SIZE_CAPTION,
            color=AppColors.TEXT_HINT,
            max_lines=1,
            overflow=ft.TextOverflow.ELLIPSIS,
        )
    title_column: list[ft.Control] = [
        ft.Text(
            I18n.get("agent_research_title"),
            size=AppStyles.FONT_SIZE_TITLE,
            weight=ft.FontWeight.BOLD,
            color=AppColors.TEXT_PRIMARY,
        )
    ]
    if session_caption is not None:
        title_column.append(session_caption)
    rows: list[ft.Control] = [
        ft.Row(
            [
                ft.Column(title_column, spacing=0, expand=True),
                *([build_session_actions_menu(state, session_menu)] if session_menu is not None else []),
                ft.IconButton(
                    icon=ft.Icons.REFRESH,
                    icon_size=AppStyles.FONT_SIZE_TITLE,
                    tooltip=I18n.get("agent_research_refresh"),
                    on_click=lambda _e: on_refresh(),
                ),
                ft.IconButton(
                    icon=ft.Icons.CLOSE,
                    icon_size=AppStyles.FONT_SIZE_TITLE,
                    tooltip=I18n.get("agent_research_close"),
                    on_click=lambda _e: on_close(),
                ),
            ],
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            spacing=AppStyles.SPACING_SM,
        ),
        ft.Row(
            [
                _session_dropdown(state, on_open_session),
                _capsule(
                    ft.Row(
                        [
                            ft.Icon(ft.Icons.SMART_TOY, size=AppStyles.FONT_SIZE_BODY_SM, color=AppColors.TEXT_HINT),
                            ft.Text(
                                _session_model_text(state),
                                size=AppStyles.FONT_SIZE_CAPTION,
                                color=AppColors.TEXT_PRIMARY,
                                max_lines=1,
                                overflow=ft.TextOverflow.ELLIPSIS,
                            ),
                        ],
                        spacing=AppStyles.SPACING_XS,
                        tight=True,
                    )
                ),
                _capsule(
                    ft.Row(
                        [
                            ft.Icon(ft.Icons.TIMELINE, size=AppStyles.FONT_SIZE_BODY_SM, color=AppColors.TEXT_HINT),
                            ft.Text(
                                I18n.get(state.progress.doing_key),
                                size=AppStyles.FONT_SIZE_CAPTION,
                                color=AppColors.TEXT_PRIMARY,
                                max_lines=1,
                                overflow=ft.TextOverflow.ELLIPSIS,
                            ),
                            ft.IconButton(
                                icon=ft.Icons.EXPAND_LESS if progress_expanded else ft.Icons.EXPAND_MORE,
                                icon_size=AppStyles.FONT_SIZE_BODY_SM,
                                tooltip=I18n.get("agent_research_progress"),
                                on_click=lambda _e: on_toggle_progress(),
                            ),
                        ],
                        spacing=0,
                        tight=True,
                    )
                ),
            ],
            spacing=AppStyles.SPACING_XS,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
    ]
    if progress_expanded:
        usage_rows: ft.Control = (
            ft.Column(build_usage_rows(state), spacing=AppStyles.SPACING_XS)
            if slices is None
            else UsageSliceSection(slices.execution)
        )
        rows.append(
            ft.Column(
                [*build_progress_section(state), usage_rows],
                spacing=AppStyles.SPACING_XS,
            )
        )
    return ft.Container(content=ft.Column(rows, spacing=AppStyles.SPACING_XS))


def _build_conversation_tab(
    state: ResearchObserverState,
    *,
    on_draft_change: Callable[[str, str], None],
    on_submit: Callable[[str, str, str | None], None],
    on_option_toggle: Callable[[str, str, str], None] = _ignore_three_texts,
    on_question_draft_change: Callable[[str, str, str], None] = _ignore_three_texts,
    on_load_draft: Callable[[str, int], None],
    on_start_plan: Callable[[], None],
    message_handlers: MessageActionHandlers | None,
    on_retry_delivery: Callable[[str], None],
    on_open_session: Callable[[str], None],
    on_new_session_title: Callable[[str], None],
    on_create_session: Callable[[], None],
    on_begin_rename: Callable[[str], None],
    on_rename_text: Callable[[str], None],
    on_commit_rename: Callable[[], None],
    on_cancel_rename: Callable[[], None],
    on_pin_session: Callable[[str], None],
    on_archive_session: Callable[[str], None],
    on_send_draft: Callable[[str, int], None] | None = None,
    on_confirm_preflight: Callable[[], None] = _ignore_click,
    on_cancel_preflight: Callable[[], None] = _ignore_click,
    plan_edit_handlers: PlanEditHandlers | None = None,
    slices: Any | None = None,
) -> ft.Column:
    """对话 Tab（默认）：会话管理折叠 + 草稿 + 消息/进度 + 计划/直答 + 待处理决定。"""

    session_id = state.session_id
    rows: list[ft.Control] = [
        ft.ExpansionTile(
            title=ft.Text(
                I18n.get("agent_research_sessions"),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_PRIMARY,
            ),
            controls=[
                build_session_list(
                    state,
                    on_open_session=on_open_session,
                    on_new_session_title=on_new_session_title,
                    on_create_session=on_create_session,
                    on_begin_rename=on_begin_rename,
                    on_rename_text=on_rename_text,
                    on_commit_rename=on_commit_rename,
                    on_cancel_rename=on_cancel_rename,
                    on_pin_session=on_pin_session,
                    on_archive_session=on_archive_session,
                )
            ],
            dense=True,
            maintain_state=True,
        )
    ]
    if session_id is not None and state.session_draft_revision > 0:
        rows.append(
            build_session_draft_card(
                state,
                session_id=session_id,
                on_load_draft=on_load_draft,
                on_send_draft=on_send_draft,
            )
        )
    rows.extend(build_messages_section(state, handlers=message_handlers))
    if slices is not None:
        rows.append(StreamSliceSection(slices.stream))
    preview = build_plan_preview(state, on_start_plan=on_start_plan, edit_handlers=plan_edit_handlers)
    if preview is not None:
        rows.append(preview)
    if state.last_answer_text:
        rows.append(build_answer_preview(state))
    rows.extend(
        build_decisions_section(
            state,
            on_draft_change=on_draft_change,
            on_submit=on_submit,
            on_option_toggle=on_option_toggle,
            on_question_draft_change=on_question_draft_change,
        )
    )
    rows.append(build_pending_overview(state, on_retry_delivery=on_retry_delivery))
    if state.last_updated_at:
        rows.append(
            ft.Text(
                I18n.get("agent_research_last_update_fmt").format(time=state.last_updated_at),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            )
        )
    return ft.Column(rows, spacing=AppStyles.SPACING_SM, scroll=ft.ScrollMode.AUTO, expand=True)


def _build_execution_tab(
    state: ResearchObserverState,
    *,
    on_toggle_execution: Callable[[str], None],
    on_select_execution: Callable[[str | None], None],
    control_actions: Callable[[str], tuple[ControlActionView, ...]],
    on_control_execution: Callable[[str, str], None],
    on_retry_execution: Callable[[str, str], None],
    on_prompt_control_reason: Callable[[str, str], None],
    on_control_reason_change: Callable[[str], None],
    on_control_reason_submit: Callable[[], None],
    on_control_reason_cancel: Callable[[], None],
) -> ft.Column:
    """执行与控制 Tab：子任务树 + 显式控制命令（全部只经注入回调）。"""

    rows = list(
        build_execution_section(
            state,
            on_toggle_execution=on_toggle_execution,
            on_select_execution=on_select_execution,
        )
    )
    rows.extend(
        build_control_section(
            state,
            control_actions=control_actions,
            on_control=on_control_execution,
            on_retry=on_retry_execution,
            on_prompt_reason=on_prompt_control_reason,
            on_reason_change=on_control_reason_change,
            on_reason_submit=on_control_reason_submit,
            on_reason_cancel=on_control_reason_cancel,
        )
    )
    return ft.Column(rows, spacing=AppStyles.SPACING_SM, scroll=ft.ScrollMode.AUTO, expand=True)


def _build_artifacts_tab(
    state: ResearchObserverState,
    *,
    on_load_artifact: Callable[[str, int, str, str], None],
    on_toggle_artifact_selection: Callable[[str], None] | None,
    on_select_all_artifacts: Callable[[], None] | None,
    on_clear_artifact_selection: Callable[[], None] | None,
    on_artifact_format_change: Callable[[str], None] | None,
    on_artifact_target_path_change: Callable[[str], None] | None,
    on_preview_artifact: Callable[[], Awaitable[None]] | None,
    on_copy_artifacts: Callable[[], str | None] | None,
    on_artifact_copy_done: Callable[[], None] | None,
    on_artifact_copy_failed: Callable[[], None] | None,
    on_request_export: Callable[[], Awaitable[None]] | None,
    on_confirm_export: Callable[[], Awaitable[None]] | None,
    on_cancel_export: Callable[[], None] | None,
) -> ft.Column:
    """成果与导出 Tab：成果卡、按需正文读取、选择/复制/导出入口。"""

    rows = build_artifacts_section(
        state,
        on_load_artifact=on_load_artifact,
        on_toggle_artifact_selection=on_toggle_artifact_selection,
        on_select_all_artifacts=on_select_all_artifacts,
        on_clear_artifact_selection=on_clear_artifact_selection,
        on_artifact_format_change=on_artifact_format_change,
        on_artifact_target_path_change=on_artifact_target_path_change,
        on_preview_artifact=on_preview_artifact,
        on_copy_artifacts=on_copy_artifacts,
        on_artifact_copy_done=on_artifact_copy_done,
        on_artifact_copy_failed=on_artifact_copy_failed,
        on_request_export=on_request_export,
        on_confirm_export=on_confirm_export,
        on_cancel_export=on_cancel_export,
    )
    return ft.Column(rows, spacing=AppStyles.SPACING_SM, scroll=ft.ScrollMode.AUTO, expand=True)


def _build_body(
    state: ResearchObserverState,
    *,
    notice: str | None = None,
    on_draft_change: Callable[[str, str], None],
    on_submit: Callable[[str, str, str | None], None],
    on_toggle_execution: Callable[[str], None],
    on_select_execution: Callable[[str | None], None],
    on_load_artifact: Callable[[str, int, str, str], None],
    on_load_draft: Callable[[str, int], None],
    on_composer_text: Callable[[str], None],
    on_composer_mode: Callable[[str], None],
    on_send: Callable[[], None],
    on_start_plan: Callable[[], None],
    on_toggle_compact: Callable[[], None] = _ignore_click,
    on_compact_focus_change: Callable[[str], None] = _ignore_text,
    plan_edit_handlers: PlanEditHandlers | None = None,
    on_send_draft: Callable[[str, int], None] | None = None,
    on_confirm_preflight: Callable[[], None] = _ignore_click,
    on_cancel_preflight: Callable[[], None] = _ignore_click,
    on_retry_delivery: Callable[[str], None] = _ignore_decision,
    on_toggle_mcp_scope: Callable[[str], None] = _ignore_text,
    on_select_model: Callable[[str], None] = _ignore_text,
    on_select_role: Callable[[str], None] = _ignore_text,
    on_toggle_deep_review: Callable[[], None] = _ignore_click,
    on_toggle_role_skill: Callable[[str, str], None] = _ignore_text_pair,
    on_select_session_model: Callable[[str], None] = _ignore_text,
    on_clear_session_model: Callable[[], None] = _ignore_click,
    on_add_materials: Callable[[], None] = _ignore_click,
    on_remove_material: Callable[[str], None] = _ignore_text,
    on_select_material_target: Callable[[str | None], None] = _ignore_optional_text,
    on_add_materials_to_session: Callable[[], None] = _ignore_click,
    on_transfer_draft: Callable[[], None] = _ignore_click,
    on_refresh_budget: Callable[[], None] = _ignore_click,
    on_open_session: Callable[[str], None] = _ignore_text,
    on_new_session_title: Callable[[str], None] = _ignore_text,
    on_create_session: Callable[[], None] = _ignore_click,
    on_begin_rename: Callable[[str], None] = _ignore_text,
    on_rename_text: Callable[[str], None] = _ignore_text,
    on_commit_rename: Callable[[], None] = _ignore_click,
    on_cancel_rename: Callable[[], None] = _ignore_click,
    on_pin_session: Callable[[str], None] = _ignore_text,
    on_archive_session: Callable[[str], None] = _ignore_text,
    control_actions: Callable[[str], tuple[ControlActionView, ...]] = _ignore_actions,
    on_control_execution: Callable[[str, str], None] = _ignore_two_texts,
    on_retry_execution: Callable[[str, str], None] = _ignore_two_texts,
    on_prompt_control_reason: Callable[[str, str], None] = _ignore_two_texts,
    on_control_reason_change: Callable[[str], None] = _ignore_text,
    on_control_reason_submit: Callable[[], None] = _ignore_click,
    on_control_reason_cancel: Callable[[], None] = _ignore_click,
    on_toggle_artifact_selection: Callable[[str], None] | None = None,
    on_select_all_artifacts: Callable[[], None] | None = None,
    on_clear_artifact_selection: Callable[[], None] | None = None,
    on_artifact_format_change: Callable[[str], None] | None = None,
    on_artifact_target_path_change: Callable[[str], None] | None = None,
    on_preview_artifact: Callable[[], Awaitable[None]] | None = None,
    on_copy_artifacts: Callable[[], str | None] | None = None,
    on_artifact_copy_done: Callable[[], None] | None = None,
    on_artifact_copy_failed: Callable[[], None] | None = None,
    on_request_export: Callable[[], Awaitable[None]] | None = None,
    on_confirm_export: Callable[[], Awaitable[None]] | None = None,
    on_cancel_export: Callable[[], None] | None = None,
    message_handlers: MessageActionHandlers | None = None,
    on_option_toggle: Callable[[str, str, str], None] = _ignore_three_texts,
    on_question_draft_change: Callable[[str, str, str], None] = _ignore_three_texts,
    selected_tab: int = 0,
    on_tab_change: Callable[[int], None] = _ignore_tab,
    progress_expanded: bool = False,
    on_toggle_progress: Callable[[], None] = _ignore_click,
    composer_options_expanded: bool = False,
    on_toggle_composer_options: Callable[[], None] = _ignore_click,
    on_refresh: Callable[[], None] = _ignore_click,
    on_close: Callable[[], None] = _ignore_click,
    slices: Any | None = None,
    session_menu: SessionMenuHandlers | None = None,
) -> ft.Column:
    """观察层三段式主体：顶部固定条 / 中部 expand 主区三 Tab / 底部固定 Composer。"""

    if not state.available:
        # 不可用时仍渲染顶部固定条：标题/关闭/刷新必须常驻，否则入口点开后
        # 用户与 E2E 都看不到「研究观察」，等同面板未打开。
        return ft.Column(
            [
                _build_top_bar(
                    state,
                    on_open_session=on_open_session,
                    on_refresh=on_refresh,
                    on_close=on_close,
                    progress_expanded=progress_expanded,
                    on_toggle_progress=on_toggle_progress,
                    slices=slices,
                    session_menu=session_menu,
                ),
                ft.Text(
                    # VM 在「服务存在但运行时就绪探测失败」时可能给出空 key；
                    # 不能因此渲染空白，回退到「未就绪」明确告知用户。
                    I18n.get(state.unavailable_reason_key or "agent_research_not_ready"),
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.TEXT_HINT,
                ),
            ],
            spacing=AppStyles.SPACING_SM,
            expand=True,
        )

    rows: list[ft.Control] = [
        _build_top_bar(
            state,
            on_open_session=on_open_session,
            on_refresh=on_refresh,
            on_close=on_close,
            progress_expanded=progress_expanded,
            on_toggle_progress=on_toggle_progress,
            slices=slices,
            session_menu=session_menu,
        )
    ]
    if notice:
        rows.append(
            ft.Text(
                notice,
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
    if state.loading:
        rows.append(ft.ProgressRing(width=16, height=16, stroke_width=2))
    if state.error_key:
        rows.append(
            ft.Text(
                I18n.get(state.error_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )
    if state.last_error_code:
        rows.append(
            ft.Text(
                I18n.get("agent_research_error_fmt").format(code=state.last_error_code),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.ERROR,
            )
        )

    if slices is not None:
        composer = ComposerSliceSection(
            slices.composer,
            on_composer_text=on_composer_text,
            on_composer_mode=on_composer_mode,
            on_send=on_send,
            on_toggle_mcp_scope=on_toggle_mcp_scope,
            on_select_model=on_select_model,
            on_select_role=on_select_role,
            on_toggle_deep_review=on_toggle_deep_review,
            on_toggle_role_skill=on_toggle_role_skill,
            on_select_session_model=on_select_session_model,
            on_clear_session_model=on_clear_session_model,
            on_add_materials=on_add_materials,
            on_remove_material=on_remove_material,
            on_select_material_target=on_select_material_target,
            on_add_materials_to_session=on_add_materials_to_session,
            on_transfer_draft=on_transfer_draft,
            options_expanded=composer_options_expanded,
            on_toggle_options=on_toggle_composer_options,
            on_refresh_budget=on_refresh_budget,
            on_confirm_preflight=on_confirm_preflight,
            on_cancel_preflight=on_cancel_preflight,
            on_toggle_compact=on_toggle_compact,
            on_compact_focus_change=on_compact_focus_change,
        )
    else:
        composer = _build_composer_dock_block(
            state,
            on_composer_text=on_composer_text,
            on_composer_mode=on_composer_mode,
            on_send=on_send,
            on_toggle_mcp_scope=on_toggle_mcp_scope,
            on_select_model=on_select_model,
            on_select_role=on_select_role,
            on_toggle_deep_review=on_toggle_deep_review,
            on_toggle_role_skill=on_toggle_role_skill,
            on_select_session_model=on_select_session_model,
            on_clear_session_model=on_clear_session_model,
            on_add_materials=on_add_materials,
            on_remove_material=on_remove_material,
            on_select_material_target=on_select_material_target,
            on_add_materials_to_session=on_add_materials_to_session,
            on_transfer_draft=on_transfer_draft,
            options_expanded=composer_options_expanded,
            on_toggle_options=on_toggle_composer_options,
            on_confirm_preflight=on_confirm_preflight,
            on_cancel_preflight=on_cancel_preflight,
            on_toggle_compact=on_toggle_compact,
            on_compact_focus_change=on_compact_focus_change,
        )

    session_id = state.session_id
    if session_id is None:
        if not state.loading:
            rows.append(
                ft.Text(
                    I18n.get("agent_research_no_session"),
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.TEXT_HINT,
                )
            )
        rows.append(ft.Container(expand=True))
        rows.append(composer)
        return ft.Column(rows, spacing=AppStyles.SPACING_SM, expand=True)

    # 不用 ft.TabBarView：其 Flutter 侧是 page-view viewport，要求有界主轴；
    # 观察层处于抽屉布局，若约束传递不到会布局崩溃（NaN 沿父链传染、整层不绘制，
    # 桌面 release 吞掉异常，仅语义树残留局部节点）。与 model_management_panel 一致，
    # 改为 TabBar + 条件渲染当前页，切换由 selected_tab 驱动重渲染。
    tab_pages: list[ft.Control] = [
        _build_conversation_tab(
            state,
            on_draft_change=on_draft_change,
            on_submit=on_submit,
            on_option_toggle=on_option_toggle,
            on_question_draft_change=on_question_draft_change,
            on_load_draft=on_load_draft,
            on_start_plan=on_start_plan,
            on_send_draft=on_send_draft,
            on_confirm_preflight=on_confirm_preflight,
            on_cancel_preflight=on_cancel_preflight,
            plan_edit_handlers=plan_edit_handlers,
            message_handlers=message_handlers,
            on_retry_delivery=on_retry_delivery,
            on_open_session=on_open_session,
            on_new_session_title=on_new_session_title,
            on_create_session=on_create_session,
            on_begin_rename=on_begin_rename,
            on_rename_text=on_rename_text,
            on_commit_rename=on_commit_rename,
            on_cancel_rename=on_cancel_rename,
            on_pin_session=on_pin_session,
            on_archive_session=on_archive_session,
            slices=slices,
        ),
        _build_execution_tab(
            state,
            on_toggle_execution=on_toggle_execution,
            on_select_execution=on_select_execution,
            control_actions=control_actions,
            on_control_execution=on_control_execution,
            on_retry_execution=on_retry_execution,
            on_prompt_control_reason=on_prompt_control_reason,
            on_control_reason_change=on_control_reason_change,
            on_control_reason_submit=on_control_reason_submit,
            on_control_reason_cancel=on_control_reason_cancel,
        ),
        _build_artifacts_tab(
            state,
            on_load_artifact=on_load_artifact,
            on_toggle_artifact_selection=on_toggle_artifact_selection,
            on_select_all_artifacts=on_select_all_artifacts,
            on_clear_artifact_selection=on_clear_artifact_selection,
            on_artifact_format_change=on_artifact_format_change,
            on_artifact_target_path_change=on_artifact_target_path_change,
            on_preview_artifact=on_preview_artifact,
            on_copy_artifacts=on_copy_artifacts,
            on_artifact_copy_done=on_artifact_copy_done,
            on_artifact_copy_failed=on_artifact_copy_failed,
            on_request_export=on_request_export,
            on_confirm_export=on_confirm_export,
            on_cancel_export=on_cancel_export,
        ),
    ]
    safe_index = selected_tab if 0 <= selected_tab < len(tab_pages) else 0
    # 不用 ft.Tabs/TabBarView：前者要求子类型为 TabBarView，抽屉场景下移除后
    # 客户端报类型错误；后者 page-view 在无界主轴下布局崩溃。改为自绘标签栏 +
    # 三页可见栈（仅当前页 visible），切换由 on_tab_change 驱动重渲染。
    tab_labels = (
        I18n.get("agent_research_tab_conversation"),
        I18n.get("agent_research_tab_execution"),
        I18n.get("agent_research_tab_artifacts"),
    )
    tab_header = ft.Row(
        [
            ft.TextButton(
                content=ft.Text(
                    label,
                    size=AppStyles.FONT_SIZE_CAPTION,
                    weight=ft.FontWeight.BOLD if index == safe_index else ft.FontWeight.NORMAL,
                    color=AppColors.TEXT_PRIMARY if index == safe_index else AppColors.TEXT_HINT,
                ),
                on_click=lambda _e, target=index: on_tab_change(target),
            )
            for index, label in enumerate(tab_labels)
        ],
        spacing=AppStyles.SPACING_XS,
    )
    tab_stack = ft.Column(
        expand=True,
        controls=[
            ft.Container(content=page, expand=True, visible=(index == safe_index))
            for index, page in enumerate(tab_pages)
        ],
    )
    rows.append(tab_header)
    rows.append(tab_stack)
    rows.append(composer)
    return ft.Column(rows, spacing=AppStyles.SPACING_SM, expand=True)


@ft.component
def ResearchObserverPanel(
    state: ResearchObserverState,
    notice: str | None,
    on_close: Callable[[], None],
    on_refresh: Callable[[], None],
    on_draft_change: Callable[[str, str], None],
    on_submit: Callable[[str, str, str | None], None],
    on_toggle_execution: Callable[[str], None],
    on_select_execution: Callable[[str | None], None],
    on_load_artifact: Callable[[str, int, str, str], None],
    on_load_draft: Callable[[str, int], None],
    on_send_draft: Callable[[str, int], None] | None = None,
    on_confirm_preflight: Callable[[], None] = _ignore_click,
    on_cancel_preflight: Callable[[], None] = _ignore_click,
    on_composer_text: Callable[[str], None] = _ignore_text,
    on_composer_mode: Callable[[str], None] = _ignore_mode,
    on_send: Callable[[], None] = _ignore_click,
    on_toggle_compact: Callable[[], None] = _ignore_click,
    on_compact_focus_change: Callable[[str], None] = _ignore_text,
    plan_edit_handlers: PlanEditHandlers | None = None,
    on_start_plan: Callable[[], None] = _ignore_click,
    on_retry_delivery: Callable[[str], None] = _ignore_decision,
    on_toggle_mcp_scope: Callable[[str], None] = _ignore_text,
    on_load_mcp_scope: Callable[[], None] = _ignore_click,
    on_select_model: Callable[[str], None] = _ignore_text,
    on_select_role: Callable[[str], None] = _ignore_text,
    on_toggle_deep_review: Callable[[], None] = _ignore_click,
    on_toggle_role_skill: Callable[[str, str], None] = _ignore_text_pair,
    on_select_session_model: Callable[[str], None] = _ignore_text,
    on_clear_session_model: Callable[[], None] = _ignore_click,
    on_add_materials: Callable[[], None] = _ignore_click,
    on_remove_material: Callable[[str], None] = _ignore_text,
    on_select_material_target: Callable[[str | None], None] = _ignore_optional_text,
    on_add_materials_to_session: Callable[[], None] = _ignore_click,
    on_transfer_draft: Callable[[], None] = _ignore_click,
    on_load_model_selection: Callable[[], None] = _ignore_click,
    on_refresh_usage: Callable[[], None] = _ignore_click,
    on_refresh_budget: Callable[[], None] = _ignore_click,
    on_load_sessions: Callable[[], None] = _ignore_click,
    on_open_session: Callable[[str], None] = _ignore_text,
    on_new_session_title: Callable[[str], None] = _ignore_text,
    on_create_session: Callable[[], None] = _ignore_click,
    on_begin_rename: Callable[[str], None] = _ignore_text,
    on_rename_text: Callable[[str], None] = _ignore_text,
    on_commit_rename: Callable[[], None] = _ignore_click,
    on_cancel_rename: Callable[[], None] = _ignore_click,
    on_pin_session: Callable[[str], None] = _ignore_text,
    on_archive_session: Callable[[str], None] = _ignore_text,
    control_actions: Callable[[str], tuple[ControlActionView, ...]] = _ignore_actions,
    on_control_execution: Callable[[str, str], None] = _ignore_two_texts,
    on_retry_execution: Callable[[str, str], None] = _ignore_two_texts,
    on_prompt_control_reason: Callable[[str, str], None] = _ignore_two_texts,
    on_control_reason_change: Callable[[str], None] = _ignore_text,
    on_control_reason_submit: Callable[[], None] = _ignore_click,
    on_control_reason_cancel: Callable[[], None] = _ignore_click,
    on_toggle_artifact_selection: Callable[[str], None] | None = None,
    on_select_all_artifacts: Callable[[], None] | None = None,
    on_clear_artifact_selection: Callable[[], None] | None = None,
    on_artifact_format_change: Callable[[str], None] | None = None,
    on_artifact_target_path_change: Callable[[str], None] | None = None,
    on_preview_artifact: Callable[[], Awaitable[None]] | None = None,
    on_copy_artifacts: Callable[[], str | None] | None = None,
    on_artifact_copy_done: Callable[[], None] | None = None,
    on_artifact_copy_failed: Callable[[], None] | None = None,
    on_request_export: Callable[[], Awaitable[None]] | None = None,
    on_confirm_export: Callable[[], Awaitable[None]] | None = None,
    on_cancel_export: Callable[[], None] | None = None,
    message_handlers: MessageActionHandlers | None = None,
    on_option_toggle: Callable[[str, str, str], None] = _ignore_three_texts,
    on_question_draft_change: Callable[[str, str, str], None] = _ignore_three_texts,
    width: int = PANEL_WIDTH,
    slices: Any | None = None,
) -> ft.Container:
    """非模态研究观察层（右侧公共区；收起只隐藏，不卸载业务页、不清草稿）。"""

    # 纯 UI 局部状态（非业务状态）：当前 Tab / 进度胶囊展开 / Composer 低频参数折叠。
    # 放在组件 hook 内，面板重渲染不重置用户选择。
    tab_index, set_tab_index = ft.use_state(0)
    progress_expanded, set_progress_expanded = ft.use_state(False)
    composer_options_expanded, set_composer_options_expanded = ft.use_state(False)
    ft.use_effect(lambda: on_load_mcp_scope(), dependencies=[])
    ft.use_effect(lambda: on_load_sessions(), dependencies=[])
    # W-12: 模型/角色目录只读加载；会话或选中执行变化时刷新费用与耗时；正文或
    # 模型选择变化时重算发送前预算。F-07：防抖与等值跳过统一由 VM 的
    # refresh_budget_hint 承担，视图层直接触发，不再叠加视图计时器。
    ft.use_effect(lambda: on_load_model_selection(), dependencies=[])
    ft.use_effect(
        lambda: on_refresh_usage(),
        dependencies=[state.session_id, state.selected_execution_id],
    )
    ft.use_effect(
        # 切片路径由 ComposerSliceSection 局部订阅触发，避免同一变化重复提交。
        lambda: on_refresh_budget() if slices is None else None,
        dependencies=[state.composer_text, state.model_selection],
    )

    # 顶栏会话菜单（B-1d）：常用会话动作收进 ⋯ 菜单，输入对话框显隐为纯 UI 局部状态。
    create_dialog_open, set_create_dialog_open = ft.use_state(False)
    rename_dialog_open, set_rename_dialog_open = ft.use_state(False)

    def _open_rename_dialog(session_id: str) -> None:
        on_begin_rename(session_id)
        set_rename_dialog_open(True)

    def _confirm_create() -> None:
        set_create_dialog_open(False)
        on_create_session()

    def _confirm_rename() -> None:
        set_rename_dialog_open(False)
        on_commit_rename()

    def _cancel_rename_dialog() -> None:
        set_rename_dialog_open(False)
        on_cancel_rename()

    session_menu = SessionMenuHandlers(
        on_new=lambda: set_create_dialog_open(True),
        on_rename=_open_rename_dialog,
        on_pin=on_pin_session,
        on_archive=on_archive_session,
        on_manage=lambda: set_tab_index(0),
    )
    ft.use_dialog(
        build_create_session_dialog(
            state,
            on_title_change=on_new_session_title,
            on_confirm=_confirm_create,
            on_cancel=lambda: set_create_dialog_open(False),
        )
        if create_dialog_open
        else None
    )
    ft.use_dialog(
        build_rename_session_dialog(
            state,
            on_text_change=on_rename_text,
            on_confirm=_confirm_rename,
            on_cancel=_cancel_rename_dialog,
        )
        if rename_dialog_open
        else None
    )

    body = _build_body(
        state,
        notice=notice,
        on_draft_change=on_draft_change,
        on_submit=on_submit,
        on_option_toggle=on_option_toggle,
        on_question_draft_change=on_question_draft_change,
        on_toggle_execution=on_toggle_execution,
        on_select_execution=on_select_execution,
        on_load_artifact=on_load_artifact,
        on_load_draft=on_load_draft,
        on_composer_text=on_composer_text,
        on_composer_mode=on_composer_mode,
        on_send=on_send,
        on_toggle_compact=on_toggle_compact,
        on_compact_focus_change=on_compact_focus_change,
        plan_edit_handlers=plan_edit_handlers,
        on_start_plan=on_start_plan,
        on_send_draft=on_send_draft,
        on_confirm_preflight=on_confirm_preflight,
        on_cancel_preflight=on_cancel_preflight,
        on_retry_delivery=on_retry_delivery,
        on_toggle_mcp_scope=on_toggle_mcp_scope,
        on_select_model=on_select_model,
        on_select_role=on_select_role,
        on_toggle_deep_review=on_toggle_deep_review,
        on_toggle_role_skill=on_toggle_role_skill,
        on_select_session_model=on_select_session_model,
        on_clear_session_model=on_clear_session_model,
        on_add_materials=on_add_materials,
        on_remove_material=on_remove_material,
        on_select_material_target=on_select_material_target,
        on_add_materials_to_session=on_add_materials_to_session,
        on_transfer_draft=on_transfer_draft,
        on_refresh_budget=on_refresh_budget,
        on_open_session=on_open_session,
        on_new_session_title=on_new_session_title,
        on_create_session=on_create_session,
        on_begin_rename=on_begin_rename,
        on_rename_text=on_rename_text,
        on_commit_rename=on_commit_rename,
        on_cancel_rename=on_cancel_rename,
        on_pin_session=on_pin_session,
        on_archive_session=on_archive_session,
        control_actions=control_actions,
        on_control_execution=on_control_execution,
        on_retry_execution=on_retry_execution,
        on_prompt_control_reason=on_prompt_control_reason,
        on_control_reason_change=on_control_reason_change,
        on_control_reason_submit=on_control_reason_submit,
        on_control_reason_cancel=on_control_reason_cancel,
        on_toggle_artifact_selection=on_toggle_artifact_selection,
        on_select_all_artifacts=on_select_all_artifacts,
        on_clear_artifact_selection=on_clear_artifact_selection,
        on_artifact_format_change=on_artifact_format_change,
        on_artifact_target_path_change=on_artifact_target_path_change,
        on_preview_artifact=on_preview_artifact,
        on_copy_artifacts=on_copy_artifacts,
        on_artifact_copy_done=on_artifact_copy_done,
        on_artifact_copy_failed=on_artifact_copy_failed,
        on_request_export=on_request_export,
        on_confirm_export=on_confirm_export,
        on_cancel_export=on_cancel_export,
        message_handlers=message_handlers,
        on_refresh=on_refresh,
        on_close=on_close,
        selected_tab=int(tab_index),
        on_tab_change=set_tab_index,
        progress_expanded=bool(progress_expanded),
        on_toggle_progress=lambda: set_progress_expanded(not progress_expanded),
        composer_options_expanded=bool(composer_options_expanded),
        on_toggle_composer_options=lambda: set_composer_options_expanded(not composer_options_expanded),
        slices=slices,
        session_menu=session_menu,
    )
    return ft.Container(
        content=body,
        width=width,
        padding=AppStyles.SPACING_MD,
        bgcolor=AppColors.SURFACE,
        border=ft.Border(left=ft.BorderSide(1, AppColors.BORDER)),
        expand=False,
    )
