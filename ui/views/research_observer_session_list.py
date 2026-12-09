"""研究观察面板·会话列表子视图（标题/时间/状态 + 新建/切换/改名/置顶/归档入口）。

本模块只渲染列表与动作入口并转发显式回调；状态（含输入态）全部来自 VM。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import flet as ft

from ui.i18n import I18n
from ui.theme import AppColors, AppStyles
from ui.viewmodels.research_observer_view_model import ResearchObserverState, SessionListItemView
from ui.views.research_observer_widgets import error_text, hint_text, section_card, section_title


@dataclass(frozen=True)
class SessionMenuHandlers:
    """顶栏会话菜单回调。

    只做转发；当前会话缺失时的拦截在本模块完成，VM 仍对 CAS 可用性做最终校验。
    """

    on_new: Callable[[], None]
    on_rename: Callable[[str], None]
    on_pin: Callable[[str], None]
    on_archive: Callable[[str], None]
    on_manage: Callable[[], None]


def _current_session(state: ResearchObserverState) -> SessionListItemView | None:
    if state.session_id is None:
        return None
    return next((item for item in state.sessions if item.session_id == state.session_id), None)


def build_session_actions_menu(
    state: ResearchObserverState,
    handlers: SessionMenuHandlers,
) -> ft.PopupMenuButton:
    """顶栏 ⋯ 菜单：新建、重命名/置顶/归档当前会话、打开全部会话管理。"""

    def _for_current(action: Callable[[str], None]) -> Callable[[ft.ControlEvent], None]:
        def _on_click(_event: ft.ControlEvent) -> None:
            if state.session_id is not None:
                action(state.session_id)

        return _on_click

    return ft.PopupMenuButton(
        key="agent_research_session_menu",
        icon=ft.Icons.MORE_VERT,
        tooltip=I18n.get("agent_research_session_menu_open"),
        items=[
            ft.PopupMenuItem(
                key="agent_research_session_menu_new",
                content=I18n.get("agent_research_session_new"),
                icon=ft.Icons.ADD,
                on_click=lambda _e: handlers.on_new(),
            ),
            ft.PopupMenuItem(
                key="agent_research_session_menu_rename",
                content=I18n.get("agent_research_session_rename"),
                icon=ft.Icons.EDIT_OUTLINED,
                on_click=_for_current(handlers.on_rename),
            ),
            ft.PopupMenuItem(
                key="agent_research_session_menu_pin",
                content=I18n.get("agent_research_session_pin"),
                icon=ft.Icons.PUSH_PIN,
                on_click=_for_current(handlers.on_pin),
            ),
            ft.PopupMenuItem(
                key="agent_research_session_menu_archive",
                content=I18n.get("agent_research_session_archive"),
                icon=ft.Icons.ARCHIVE_OUTLINED,
                on_click=_for_current(handlers.on_archive),
            ),
            ft.Divider(height=1, color=AppColors.BORDER),
            ft.PopupMenuItem(
                key="agent_research_session_menu_manage",
                content=I18n.get("agent_research_session_manage"),
                icon=ft.Icons.LIST,
                on_click=lambda _e: handlers.on_manage(),
            ),
        ],
    )


def build_create_session_dialog(
    state: ResearchObserverState,
    *,
    on_title_change: Callable[[str], None],
    on_confirm: Callable[[], None],
    on_cancel: Callable[[], None],
) -> ft.AlertDialog:
    """新建会话对话框（标题输入态由 VM 持有，View 只渲染与转发）。"""

    return ft.AlertDialog(
        modal=True,
        title=ft.Text(I18n.get("agent_research_session_new"), size=AppStyles.FONT_SIZE_TITLE),
        content=ft.TextField(
            key="agent_research_session_create_dialog_input",
            value=state.new_session_title,
            label=I18n.get("agent_research_session_new_label"),
            hint_text=I18n.get("agent_research_session_new_hint"),
            autofocus=True,
            on_change=lambda e: on_title_change(e.control.value or ""),
        ),
        actions=[
            ft.TextButton(I18n.get("common_cancel"), on_click=lambda _e: on_cancel()),
            ft.TextButton(I18n.get("agent_research_session_new"), on_click=lambda _e: on_confirm()),
        ],
    )


def build_rename_session_dialog(
    state: ResearchObserverState,
    *,
    on_text_change: Callable[[str], None],
    on_confirm: Callable[[], None],
    on_cancel: Callable[[], None],
) -> ft.AlertDialog:
    """重命名当前会话对话框（输入态由 VM 持有，View 只渲染与转发）。"""

    return ft.AlertDialog(
        modal=True,
        title=ft.Text(I18n.get("agent_research_session_rename"), size=AppStyles.FONT_SIZE_TITLE),
        content=ft.TextField(
            key="agent_research_session_rename_dialog_input",
            value=state.rename_text,
            label=I18n.get("agent_research_session_rename_label"),
            autofocus=True,
            on_change=lambda e: on_text_change(e.control.value or ""),
        ),
        actions=[
            ft.TextButton(I18n.get("common_cancel"), on_click=lambda _e: on_cancel()),
            ft.TextButton(I18n.get("agent_research_session_rename_confirm"), on_click=lambda _e: on_confirm()),
        ],
    )


def build_session_list(
    state: ResearchObserverState,
    *,
    on_open_session: Callable[[str], None],
    on_new_session_title: Callable[[str], None],
    on_create_session: Callable[[], None],
    on_begin_rename: Callable[[str], None],
    on_rename_text: Callable[[str], None],
    on_commit_rename: Callable[[], None],
    on_cancel_rename: Callable[[], None],
    on_pin_session: Callable[[str], None],
    on_archive_session: Callable[[str], None],
) -> ft.Control:
    """会话列表区：新建标题输入、逐会话动作入口、改名编辑行。"""

    pending = state.session_action_pending
    rows: list[ft.Control] = [
        ft.Row(
            [
                section_title("agent_research_sessions"),
                ft.ProgressRing(width=16, height=16, stroke_width=2) if pending else ft.Container(),
            ],
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
        ),
        ft.Row(
            [
                ft.TextField(
                    key="agent_research_session_new_input",
                    value=state.new_session_title,
                    label=I18n.get("agent_research_session_new_label"),
                    hint_text=I18n.get("agent_research_session_new_hint"),
                    text_size=AppStyles.FONT_SIZE_BODY_SM,
                    dense=True,
                    disabled=pending,
                    on_change=lambda e: on_new_session_title(e.control.value or ""),
                    expand=True,
                ),
                ft.IconButton(
                    icon=ft.Icons.ADD,
                    icon_size=AppStyles.FONT_SIZE_TITLE,
                    tooltip=I18n.get("agent_research_session_new"),
                    disabled=pending,
                    on_click=lambda _e: on_create_session(),
                ),
            ],
            spacing=AppStyles.SPACING_XS,
        ),
    ]
    if state.session_action_error_code:
        if state.session_action_error_code == "REVISION_CONFLICT":
            rows.append(error_text(I18n.get("agent_research_session_revision_conflict")))
        else:
            rows.append(
                error_text(
                    I18n.get("agent_research_session_action_error_fmt").format(code=state.session_action_error_code)
                )
            )
    elif state.session_action_error_key:
        rows.append(error_text(I18n.get(state.session_action_error_key)))
    if state.sessions_loading:
        rows.append(ft.ProgressRing(width=16, height=16, stroke_width=2))
    if state.sessions_error_code:
        rows.append(error_text(I18n.get("agent_research_sessions_error_fmt").format(code=state.sessions_error_code)))
    if not state.sessions and not state.sessions_loading and not state.sessions_error_code:
        rows.append(hint_text("agent_research_session_list_empty"))
    for item in state.sessions:
        rows.append(
            _build_session_item(
                item,
                state,
                on_open_session=on_open_session,
                on_begin_rename=on_begin_rename,
                on_rename_text=on_rename_text,
                on_commit_rename=on_commit_rename,
                on_cancel_rename=on_cancel_rename,
                on_pin_session=on_pin_session,
                on_archive_session=on_archive_session,
            )
        )
    return section_card(rows)


#: 会话管理对话框内容宽度（仅布局，不含颜色/字号语义）。
_MANAGE_DIALOG_WIDTH = 420


def build_all_sessions_dialog(
    state: ResearchObserverState,
    *,
    on_close: Callable[[], None],
    on_open_session: Callable[[str], None],
    on_new_session_title: Callable[[str], None],
    on_create_session: Callable[[], None],
    on_begin_rename: Callable[[str], None],
    on_rename_text: Callable[[str], None],
    on_commit_rename: Callable[[], None],
    on_cancel_rename: Callable[[], None],
    on_pin_session: Callable[[str], None],
    on_archive_session: Callable[[str], None],
) -> ft.AlertDialog:
    """全部会话管理对话框：把原对话 Tab 折叠区收进顶栏 ⋯ 菜单（B-1.4）。

    复用 ``build_session_list`` 作为单一功能入口（新建/切换/改名/置顶/归档），
    释放对话首屏空间又不丢任何管理能力；状态仍全部来自 VM。
    """

    return ft.AlertDialog(
        modal=True,
        title=ft.Text(I18n.get("agent_research_session_manage"), size=AppStyles.FONT_SIZE_TITLE),
        content=ft.Container(
            width=_MANAGE_DIALOG_WIDTH,
            content=ft.Column(
                [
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
                scroll=ft.ScrollMode.AUTO,
                tight=True,
            ),
        ),
        actions=[ft.TextButton(I18n.get("common_close"), on_click=lambda _e: on_close())],
    )


def _build_session_item(
    item: SessionListItemView,
    state: ResearchObserverState,
    *,
    on_open_session: Callable[[str], None],
    on_begin_rename: Callable[[str], None],
    on_rename_text: Callable[[str], None],
    on_commit_rename: Callable[[], None],
    on_cancel_rename: Callable[[], None],
    on_pin_session: Callable[[str], None],
    on_archive_session: Callable[[str], None],
) -> ft.Control:
    """单会话卡：标题/时间/状态/当前标记 + 动作入口；改名编辑行就地展开。"""

    current = item.session_id == state.session_id
    pending = state.session_action_pending
    title = item.title or I18n.get("agent_research_session_untitled")
    header = ft.Row(
        [
            ft.Text(
                title,
                size=AppStyles.FONT_SIZE_BODY_SM,
                weight=ft.FontWeight.BOLD,
                color=AppColors.TEXT_PRIMARY,
                expand=True,
            ),
            ft.Text(
                I18n.get(item.status_key),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_HINT,
            ),
        ],
        spacing=AppStyles.SPACING_XS,
    )
    meta: list[ft.Control] = [
        ft.Text(
            item.updated_at or "-",
            size=AppStyles.FONT_SIZE_CAPTION,
            color=AppColors.TEXT_HINT,
            expand=True,
        )
    ]
    if item.pinned:
        meta.append(
            ft.Text(
                I18n.get("agent_research_session_pinned"),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.PRIMARY,
            )
        )
    actions: list[ft.Control] = []
    if current:
        actions.append(
            ft.Icon(
                ft.Icons.VISIBILITY,
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.PRIMARY,
                tooltip=I18n.get("agent_research_session_current"),
            )
        )
    else:
        actions.append(
            ft.TextButton(
                content=ft.Text(I18n.get("agent_research_session_switch"), size=AppStyles.FONT_SIZE_CAPTION),
                disabled=pending,
                on_click=lambda _e, session_id=item.session_id: on_open_session(session_id),
            )
        )
    actions.append(
        ft.IconButton(
            icon=ft.Icons.EDIT_OUTLINED,
            icon_size=AppStyles.FONT_SIZE_TITLE,
            tooltip=I18n.get("agent_research_session_rename"),
            disabled=pending,
            on_click=lambda _e, session_id=item.session_id: on_begin_rename(session_id),
        )
    )
    actions.append(
        ft.IconButton(
            icon=ft.Icons.PUSH_PIN,
            icon_size=AppStyles.FONT_SIZE_TITLE,
            tooltip=I18n.get("agent_research_session_pin"),
            disabled=pending or item.pinned or item.revision is None,
            on_click=lambda _e, session_id=item.session_id: on_pin_session(session_id),
        )
    )
    actions.append(
        ft.IconButton(
            icon=ft.Icons.ARCHIVE_OUTLINED,
            icon_size=AppStyles.FONT_SIZE_TITLE,
            tooltip=I18n.get("agent_research_session_archive"),
            disabled=pending or item.archived or item.revision is None,
            on_click=lambda _e, session_id=item.session_id: on_archive_session(session_id),
        )
    )
    rows: list[ft.Control] = [header, ft.Row(meta, spacing=AppStyles.SPACING_XS), ft.Row(actions, spacing=0)]
    if state.rename_target_session_id == item.session_id:
        rows.append(
            ft.TextField(
                key="agent_research_session_rename_input",
                value=state.rename_text,
                label=I18n.get("agent_research_session_rename_label"),
                text_size=AppStyles.FONT_SIZE_BODY_SM,
                dense=True,
                disabled=pending,
                on_change=lambda e: on_rename_text(e.control.value or ""),
            )
        )
        rows.append(
            ft.Row(
                [
                    ft.TextButton(
                        content=ft.Text(
                            I18n.get("agent_research_session_rename_confirm"), size=AppStyles.FONT_SIZE_CAPTION
                        ),
                        disabled=pending,
                        on_click=lambda _e: on_commit_rename(),
                    ),
                    ft.TextButton(
                        content=ft.Text(
                            I18n.get("agent_research_session_rename_cancel"), size=AppStyles.FONT_SIZE_CAPTION
                        ),
                        disabled=pending,
                        on_click=lambda _e: on_cancel_rename(),
                    ),
                ],
                spacing=AppStyles.SPACING_XS,
            )
        )
    return ft.Container(
        content=ft.Column(rows, spacing=AppStyles.SPACING_XS),
        padding=AppStyles.SPACING_SM,
        bgcolor=AppColors.BACKGROUND,
        border_radius=4,
        border=ft.Border.all(1, AppColors.PRIMARY if current else AppColors.BORDER),
    )
