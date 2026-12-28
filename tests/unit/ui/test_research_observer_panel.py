"""首问/计划预览面板渲染单测（控件构建，无页面上下文）。"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Iterator
from decimal import Decimal
from inspect import signature
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import flet as ft
import pytest

from services.agent_service.model import STREAM_SOURCE_SYNTHETIC, StreamedTextFragment
from ui.components._markdown_safe import safe_open_url
from ui.i18n import I18n
from ui.viewmodels.research_observer_view_model import (
    CATCH_UP_INCOMPLETE,
    MESSAGE_COPY_DONE_KEY,
    MESSAGE_COPY_EMPTY_KEY,
    MESSAGE_COPY_FAILED_KEY,
    MESSAGE_TOOLS_UNAVAILABLE_KEY,
    PENDING_SCOPE_ALL,
    PROGRESS_DOING_RUNNING,
    PROGRESS_NEXT_WAIT,
    PROGRESS_SAVED_ARTIFACTS,
    PROGRESS_WAITING_NONE,
    BudgetEstimate,
    DispatchReasonView,
    ExecutionNodeView,
    ModelConnectionOption,
    PendingAnswerView,
    PendingDecision,
    PlanEditStepView,
    PlanStepView,
    ProgressSummaryView,
    ResearchObserverState,
    RoleOption,
    SessionListItemView,
    SkillOption,
    SessionMessageView,
    build_duration_segments,
    cost_state_view,
)
from ui.views.research_observer_artifacts import build_comparison_entry
from ui.views.research_observer_composer import (
    build_answer_preview as _build_answer_preview,
    PlanEditHandlers,
    build_compaction_notice,
    build_composer as _build_composer,
    build_composer_dock,
    build_plan_preview as _build_plan_preview,
    build_skill_selection,
    build_thinking_summary,
    dispatch_reason_text,
)
from ui.views.research_observer_composer import _ignore_text_pair as _composer_ignore_text_pair
from ui.views import research_observer_conversation as conversation_mod
from ui.views.research_observer_conversation import (
    MessageActionHandlers,
    build_execution_section,
    build_messages_section,
)
from ui.views.research_observer_decisions import build_decisions_section, build_pending_overview
from ui.views.research_observer_panel import _build_body
from ui.views.research_observer_session_list import build_session_list

pytestmark = pytest.mark.unit


def _noop_text(_value: str) -> None:
    return None


async def _async_noop() -> None:
    return None


def _noop_mode(_value: str) -> None:
    return None


def _noop() -> None:
    return None


def test_composer_disabled_without_intake_and_shows_hint() -> None:
    state = ResearchObserverState(available=True, composer_available=False)

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
    )

    assert isinstance(control, ft.Container)
    rows = control.content.controls
    texts = [row.value for row in rows if isinstance(row, ft.Text)]
    assert any("首问入口未接线" in text for text in texts)
    field = next(row for row in rows if isinstance(row, ft.TextField))
    assert field.disabled is True


def test_composer_renders_three_modes_and_send_button() -> None:
    state = ResearchObserverState(
        available=True,
        composer_available=True,
        composer_text="研究银行股",
        composer_mode="plan",
    )

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
    )
    assert isinstance(control, ft.Container)
    rows = control.content.controls

    field = next(row for row in rows if isinstance(row, ft.TextField))
    assert field.value == "研究银行股"
    mode_row = next(row for row in rows if isinstance(row, ft.Row) and len(row.controls) == 3)
    labels = [button.content.value for button in mode_row.controls]
    assert labels == ["讨论", "计划", "执行"]
    send_row = next(row for row in rows if isinstance(row, ft.Row) and len(row.controls) == 1)
    assert isinstance(send_row.controls[0], ft.FilledButton)


def _submit_composer(field: ft.TextField, value: str) -> None:
    """以最小事件替身触发 Composer 的 ``on_submit``。

    ``TextField.on_submit`` 声明为事件处理器类型，运行期只读 ``e.control.value``；
    此处用 cast 收窄签名后传入 SimpleNamespace 替身，避免伪造完整 ControlEvent。
    """

    from collections.abc import Callable
    from types import SimpleNamespace
    from typing import Any, cast

    handler = cast("Callable[[Any], None] | None", field.on_submit)
    assert callable(handler), "Composer 输入框必须挂载 on_submit"
    handler(SimpleNamespace(control=SimpleNamespace(value=value)))


def test_composer_input_enables_ime_safe_enter_submit() -> None:
    """1.2 起启用 shift_enter=True + on_submit（IME 组合态 Enter 安全）。"""

    state = ResearchObserverState(available=True, composer_available=True, composer_text="研究银行股")

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
    )
    rows = control.content.controls
    field = next(row for row in rows if isinstance(row, ft.TextField))
    assert field.shift_enter is True
    assert callable(field.on_submit)


def test_composer_submit_syncs_leading_tail_text_then_sends() -> None:
    """Enter 提交优先取事件控件最新值（尾字竞态）并在非空时发送。"""

    state = ResearchObserverState(available=True, composer_available=True, composer_text="研究")
    calls: list[str] = []

    control = _build_composer(
        state,
        on_composer_text=calls.append,
        on_composer_mode=_noop_mode,
        on_send=lambda: calls.append("send"),
    )
    field = next(row for row in control.content.controls if isinstance(row, ft.TextField))
    _submit_composer(field, "研究银行股")

    assert calls == ["研究银行股", "send"], "应先用事件最新值同步草稿，再发送一次"


def test_composer_submit_blocks_blank_text() -> None:
    """纯空白 Enter 不发送，也不误同步出额外草稿。"""

    state = ResearchObserverState(available=True, composer_available=True, composer_text="   ")
    calls: list[str] = []

    control = _build_composer(
        state,
        on_composer_text=calls.append,
        on_composer_mode=_noop_mode,
        on_send=lambda: calls.append("send"),
    )
    field = next(row for row in control.content.controls if isinstance(row, ft.TextField))
    _submit_composer(field, "   ")

    assert calls == []


def test_composer_submit_blocked_while_preflight_pending() -> None:
    """出站预检待确认期间，Enter 不得绕过预检直接重发。"""

    state = ResearchObserverState(
        available=True,
        composer_available=True,
        composer_text="研究银行股",
        preflight_pending=True,
    )
    calls: list[str] = []

    control = _build_composer(
        state,
        on_composer_text=calls.append,
        on_composer_mode=_noop_mode,
        on_send=lambda: calls.append("send"),
    )
    field = next(row for row in control.content.controls if isinstance(row, ft.TextField))
    _submit_composer(field, "研究银行股")

    assert calls == []


def test_composer_submit_blocked_while_pending_or_unavailable() -> None:
    """发送中 / 入口未接线时 Enter 无效（disabled 之外再加一层提交门控）。"""

    from functools import partial

    for overrides in ({"composer_available": True, "composer_pending": True}, {"composer_available": False}):
        state = ResearchObserverState(available=True, composer_text="x", **overrides)
        calls: list[str] = []

        control = _build_composer(
            state,
            on_composer_text=calls.append,
            on_composer_mode=_noop_mode,
            on_send=partial(calls.append, "send"),
        )
        field = next(row for row in control.content.controls if isinstance(row, ft.TextField))
        _submit_composer(field, "x")
        assert calls == [], f"overrides={overrides} 时 Enter 不应发送"


def test_composer_renders_mcp_scope_checkboxes_and_error() -> None:
    toggled: list[str] = []
    state = ResearchObserverState(
        available=True,
        composer_available=True,
        mcp_scope_available=True,
        mcp_scope_options=(("svc-a@1", "行情服务"), ("svc-b@2", "新闻服务")),
        mcp_scope_selected=("svc-a@1",),
    )

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
        on_toggle_mcp_scope=toggled.append,
    )
    assert isinstance(control, ft.Container)
    rows = control.content.controls
    checkboxes = [row for row in rows if isinstance(row, ft.Checkbox)]
    assert [(box.label, box.value) for box in checkboxes] == [("行情服务", True), ("新闻服务", False)]
    callback = checkboxes[1].on_change
    assert callable(callback)
    cast(Any, callback)(None)
    assert toggled == ["svc-b@2"]

    failed = _build_composer(
        ResearchObserverState(
            available=True,
            composer_available=True,
            mcp_scope_available=True,
            mcp_scope_error_key="agent_research_mcp_scope_error",
        ),
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
    )
    assert isinstance(failed, ft.Container)
    texts = [row.value for row in failed.content.controls if isinstance(row, ft.Text)]
    assert "MCP 服务目录读取失败，请稍后重试。" in texts


def test_plan_preview_hidden_without_plan() -> None:
    assert _build_plan_preview(ResearchObserverState(available=True), on_start_plan=_noop) is None


def test_plan_preview_lists_steps_and_start_button_only_with_reference() -> None:
    with_reference = ResearchObserverState(
        available=True,
        composer_available=True,
        plan_steps=(PlanStepView("s1", "步骤一", ()), PlanStepView("s2", "步骤二", ("s1",))),
        plan_reference=("execution-0", 1),
    )
    control = _build_plan_preview(with_reference, on_start_plan=_noop)

    assert isinstance(control, ft.Container)
    texts = [
        child.value
        for row in control.content.controls
        if isinstance(row, ft.Column)
        for child in row.controls
        if isinstance(child, ft.Text)
    ]
    assert any("步骤一" in text for text in texts)
    assert any("依赖" in text for text in texts)
    assert any(
        isinstance(row, ft.Row) and any(isinstance(c, ft.FilledButton) for c in row.controls)
        for row in control.content.controls
    )

    without_reference = ResearchObserverState(
        available=True,
        plan_steps=(PlanStepView("s1", "步骤一", ()),),
    )
    control = _build_plan_preview(without_reference, on_start_plan=_noop)
    assert control is not None
    assert not any(
        isinstance(row, ft.Row) and any(isinstance(c, ft.FilledButton) for c in row.controls)
        for row in control.content.controls
    )


def test_plan_edit_renders_fields_and_hides_start_button() -> None:
    state = ResearchObserverState(
        available=True,
        composer_available=True,
        plan_steps=(PlanStepView("s1", "步骤一", ()),),
        plan_reference=("execution-0", 1),
        plan_editing=True,
        plan_edit_steps=(PlanEditStepView("s1", "步骤一", ""),),
        plan_edit_error_key="agent_research_plan_edit_empty",
    )
    calls: list[tuple[str, object]] = []
    handlers = PlanEditHandlers(
        on_begin_edit=lambda: calls.append(("begin", None)),
        on_content_change=lambda index, text: calls.append(("content", (index, text))),
        on_depends_change=lambda index, text: calls.append(("depends", (index, text))),
        on_add_step=lambda: calls.append(("add", None)),
        on_remove_step=lambda index: calls.append(("remove", index)),
        on_save=_async_noop,
        on_cancel=lambda: calls.append(("cancel", None)),
    )

    control = _build_plan_preview(state, on_start_plan=_noop, edit_handlers=handlers)

    assert isinstance(control, ft.Container)
    texts = [child.value for child in _walk(control) if isinstance(child, ft.Text)]
    fields = [child.value for child in _walk(control) if isinstance(child, ft.TextField)]
    assert "步骤一" in fields
    assert I18n.get("agent_research_plan_edit_empty") in texts
    assert I18n.get("agent_research_start_plan") not in texts, "编辑中不得启动旧计划"
    assert I18n.get("agent_research_plan_edit_add") in texts

    save = next(
        button
        for button in _walk(control)
        if isinstance(button, ft.FilledButton)
        and getattr(button.content, "value", None) == I18n.get("agent_research_plan_edit_save")
    )
    assert save.disabled is False


def test_plan_preview_offers_begin_edit_with_handlers() -> None:
    state = ResearchObserverState(
        available=True,
        plan_steps=(PlanStepView("s1", "步骤一", ()),),
        plan_reference=("execution-0", 1),
    )
    calls: list[str] = []
    handlers = PlanEditHandlers(
        on_begin_edit=lambda: calls.append("begin"),
        on_content_change=lambda _index, _text: None,
        on_depends_change=lambda _index, _text: None,
        on_add_step=lambda: None,
        on_remove_step=lambda _index: None,
        on_save=_async_noop,
        on_cancel=lambda: None,
    )

    control = _build_plan_preview(state, on_start_plan=_noop, edit_handlers=handlers)

    assert isinstance(control, ft.Container)
    labels = [child.value for child in _walk(control) if isinstance(child, ft.Text)]
    assert I18n.get("agent_research_plan_edit_begin") in labels
    assert I18n.get("agent_research_start_plan") in labels


def test_body_keeps_composer_visible_without_session() -> None:
    state = ResearchObserverState(available=True, composer_available=True)

    body = _build_body(
        state,
        on_draft_change=lambda _d, _t: None,
        on_submit=lambda _d, _e, _r: None,
        on_toggle_execution=lambda _e: None,
        on_select_execution=lambda _e: None,
        on_load_artifact=lambda _a, _v, _e, _r: None,
        on_load_draft=lambda _s, _r: None,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
        on_start_plan=_noop,
    )

    assert isinstance(body, ft.Column)
    assert isinstance(body.controls[0], ft.Container)
    texts = [row.value for row in body.controls if isinstance(row, ft.Text)]
    assert any("暂无" in text or "无" in text for text in texts)


def test_body_default_callbacks_are_safe_noops() -> None:
    """宿主未注入可选回调时，默认回调一律安全空操作（不误发命令）。"""

    from ui.viewmodels.research_observer_view_model import ControlActionView, ExecutionNodeView

    node = ExecutionNodeView(
        execution_id="e-1",
        parent_execution_id=None,
        display_state="running",
        goal_coverage="partial",
        model_attempt_count=1,
        tool_call_count=0,
        active_ms=100,
        depth=0,
        has_children=False,
    )
    state = ResearchObserverState(
        available=True,
        session_id="s-1",
        composer_available=True,
        composer_mode="discuss",
        sessions=(_session("s-1"), _session("s-2")),
        execution_nodes=(node,),
        control_reason_execution_id="e-1",
        control_reason_kind="terminate",
        control_reason_text="",
    )
    body_kwargs = dict(
        on_draft_change=lambda _d, _t: None,
        on_submit=lambda _d, _e, _r: None,
        on_toggle_execution=lambda _e: None,
        on_select_execution=lambda _e: None,
        on_load_artifact=lambda _a, _v, _e, _r: None,
        on_load_draft=lambda _s, _r: None,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
        on_start_plan=_noop,
        control_actions=lambda _e: (
            ControlActionView(
                kind="pause",
                label_key="agent_research_control_pause",
                enabled=True,
                disabled_reason_key=None,
            ),
        ),
    )
    # 条件渲染当前页：执行 Tab 的控件需以 selected_tab=1 构建后查找。
    conv_body = _build_body(state, **body_kwargs)
    exec_body = _build_body(state, selected_tab=1, **body_kwargs)

    pause = _find_text_button(exec_body, I18n.get("agent_research_control_pause"))
    assert cast(Any, pause.on_click)(SimpleNamespace()) is None

    confirm = _find_text_button(exec_body, I18n.get("agent_research_control_confirm"))
    assert cast(Any, confirm.on_click)(SimpleNamespace()) is None

    mode = next(
        item
        for item in _walk(conv_body)
        if isinstance(item, (ft.FilledButton, ft.OutlinedButton))
        and isinstance(item.content, ft.Text)
        and item.content.value == I18n.get("agent_research_mode_discuss")
    )
    assert cast(Any, mode.on_click)(SimpleNamespace()) is None


def test_answer_preview_renders_real_text_only() -> None:
    state = ResearchObserverState(available=True, last_answer_text="银行股要看息差")

    control = _build_answer_preview(state)

    assert isinstance(control, ft.Container)
    markdowns = [child for child in control.content.controls if isinstance(child, ft.Markdown)]
    assert len(markdowns) == 1
    assert markdowns[0].value == "银行股要看息差"
    assert markdowns[0].extension_set is ft.MarkdownExtensionSet.GITHUB_WEB
    assert markdowns[0].selectable is True
    assert markdowns[0].on_tap_link is safe_open_url


def test_body_omits_answer_preview_when_empty() -> None:
    state = ResearchObserverState(available=True, composer_available=True, session_id="s1")

    body = _build_body(
        state,
        on_draft_change=lambda _d, _t: None,
        on_submit=lambda _d, _e, _r: None,
        on_toggle_execution=lambda _e: None,
        on_select_execution=lambda _e: None,
        on_load_artifact=lambda _a, _v, _e, _r: None,
        on_load_draft=lambda _s, _r: None,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
        on_start_plan=_noop,
    )

    labels = [
        child.value
        for row in body.controls
        if isinstance(row, ft.Container)
        for child in getattr(row.content, "controls", [])
        if isinstance(child, ft.Text)
    ]
    assert "主回合回答" not in labels


def _walk(root: Any) -> Iterator[Any]:
    """深度遍历控件树（与面板渲染结构一致的三个挂载点；支持控件列表根）。"""

    if isinstance(root, (list, tuple)):
        for item in root:
            yield from _walk(item)
        return
    if not isinstance(root, ft.Control):
        return
    yield root
    for attr in ("content", "controls", "leading", "trailing"):
        value = getattr(root, attr, None)
        if isinstance(value, ft.Control):
            yield from _walk(value)
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, ft.Control):
                    yield from _walk(item)


def _find_text_button(root: Any, label: str) -> ft.TextButton:
    for control in _walk(root):
        if isinstance(control, ft.TextButton):
            content = control.content
            if isinstance(content, ft.Text) and content.value == label:
                return control
    raise AssertionError(f"未找到按钮 {label}")


def _find_icon_button(root: Any, tooltip: str) -> ft.IconButton:
    for control in _walk(root):
        if isinstance(control, ft.IconButton) and control.tooltip == tooltip:
            return control
    raise AssertionError(f"未找到图标按钮 {tooltip}")


def _invoke(handler: Any, event: Any) -> None:
    """按 Flet 事件签名调用处理器（测试替身事件，避免声明式控件类型噪声）。"""

    assert handler is not None
    handler(event)


def _session(session_id: str, title: str | None = None, **overrides: Any) -> SessionListItemView:
    base: dict[str, Any] = {
        "session_id": session_id,
        "title": title,
        "updated_at": "2026-11-17T02:00:00.000000Z",
        "revision": 3,
        "pinned": False,
        "archived": False,
        "cleaned": False,
    }
    base.update(overrides)
    return SessionListItemView(**base)


def _build_list(state: ResearchObserverState, calls: dict[str, list[Any]] | None = None) -> ft.Control:
    calls = calls if calls is not None else {}
    return build_session_list(
        state,
        on_open_session=lambda session_id: calls.setdefault("open", []).append(session_id),
        on_new_session_title=lambda text: calls.setdefault("new_title", []).append(text),
        on_create_session=lambda: calls.setdefault("create", []).append(None),
        on_begin_rename=lambda session_id: calls.setdefault("begin_rename", []).append(session_id),
        on_rename_text=lambda text: calls.setdefault("rename_text", []).append(text),
        on_commit_rename=lambda: calls.setdefault("commit_rename", []).append(None),
        on_cancel_rename=lambda: calls.setdefault("cancel_rename", []).append(None),
        on_pin_session=lambda session_id: calls.setdefault("pin", []).append(session_id),
        on_archive_session=lambda session_id: calls.setdefault("archive", []).append(session_id),
    )


def test_session_list_renders_title_time_status_and_current_marker() -> None:
    state = ResearchObserverState(
        available=True,
        session_id="s-1",
        sessions=(
            _session("s-1", "研究 A"),
            _session("s-2", "研究 B", pinned=True),
            _session("s-3", None, revision=None, status_unknown=True),
        ),
    )

    control = _build_list(state)

    texts = [item.value for item in _walk(control) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_sessions") in texts
    assert "研究 A" in texts
    assert "研究 B" in texts
    assert I18n.get("agent_research_session_untitled") in texts
    assert I18n.get("agent_research_session_pinned") in texts
    assert I18n.get("agent_research_session_status_active") in texts
    assert I18n.get("agent_research_session_status_unknown") in texts
    current = [item for item in _walk(control) if isinstance(item, ft.Icon)]
    assert any(icon.tooltip == I18n.get("agent_research_session_current") for icon in current)
    assert any(
        isinstance(item, ft.TextField) and item.key == "agent_research_session_new_input" for item in _walk(control)
    )


def test_session_list_forwards_switch_pin_archive_and_new_session() -> None:
    calls: dict[str, list[Any]] = {}
    state = ResearchObserverState(
        available=True,
        session_id="s-1",
        new_session_title="待建标题",
        sessions=(_session("s-1", "研究 A"), _session("s-2", "研究 B")),
    )
    control = _build_list(state, calls)

    _invoke(
        _find_text_button(control, I18n.get("agent_research_session_switch")).on_click, SimpleNamespace(control=None)
    )
    _invoke(_find_icon_button(control, I18n.get("agent_research_session_pin")).on_click, SimpleNamespace(control=None))
    _invoke(
        _find_icon_button(control, I18n.get("agent_research_session_archive")).on_click, SimpleNamespace(control=None)
    )
    _invoke(_find_icon_button(control, I18n.get("agent_research_session_new")).on_click, SimpleNamespace(control=None))
    new_field = next(
        item
        for item in _walk(control)
        if isinstance(item, ft.TextField) and item.key == "agent_research_session_new_input"
    )
    assert new_field.value == "待建标题"
    _invoke(new_field.on_change, SimpleNamespace(control=SimpleNamespace(value="新标题")))

    assert calls["open"] == ["s-2"]
    assert calls["pin"] == ["s-1"]
    assert calls["archive"] == ["s-1"]
    assert calls["create"] == [None]
    assert calls["new_title"] == ["新标题"]


def test_session_list_rename_editor_wires_text_and_actions() -> None:
    calls: dict[str, list[Any]] = {}
    state = ResearchObserverState(
        available=True,
        session_id="s-1",
        rename_target_session_id="s-1",
        rename_text="旧标题",
        sessions=(_session("s-1", "研究 A"),),
    )
    control = _build_list(state, calls)

    field = next(
        item
        for item in _walk(control)
        if isinstance(item, ft.TextField) and item.key == "agent_research_session_rename_input"
    )
    assert field.value == "旧标题"
    _invoke(field.on_change, SimpleNamespace(control=SimpleNamespace(value="新标题")))
    _invoke(
        _find_text_button(control, I18n.get("agent_research_session_rename_confirm")).on_click,
        SimpleNamespace(control=None),
    )
    _invoke(
        _find_text_button(control, I18n.get("agent_research_session_rename_cancel")).on_click,
        SimpleNamespace(control=None),
    )

    assert calls["rename_text"] == ["新标题"]
    assert calls["commit_rename"] == [None]
    assert calls["cancel_rename"] == [None]


def test_session_list_actions_disabled_without_revision() -> None:
    state = ResearchObserverState(
        available=True,
        session_id="s-1",
        sessions=(_session("s-2", "研究 B", revision=None, status_unknown=False),),
    )
    control = _build_list(state)

    assert _find_icon_button(control, I18n.get("agent_research_session_pin")).disabled is True
    assert _find_icon_button(control, I18n.get("agent_research_session_archive")).disabled is True


def _list_texts(control: ft.Control) -> list[str]:
    return [item.value for item in _walk(control) if isinstance(item, ft.Text)]


def test_session_list_renders_revision_conflict_error() -> None:
    state = ResearchObserverState(
        available=True,
        session_id="s-1",
        session_action_error_code="REVISION_CONFLICT",
        sessions=(_session("s-1", "研究 A"),),
    )
    texts = _list_texts(_build_list(state))

    assert any(I18n.get("agent_research_session_revision_conflict") in (t or "") for t in texts)


def test_session_list_renders_generic_action_error_code() -> None:
    state = ResearchObserverState(
        available=True,
        session_id="s-1",
        session_action_error_code="CAS_UNAVAILABLE",
        sessions=(_session("s-1", "研究 A"),),
    )
    texts = _list_texts(_build_list(state))
    expected = I18n.get("agent_research_session_action_error_fmt").format(code="CAS_UNAVAILABLE")

    assert any(expected in (t or "") for t in texts)


def test_session_list_renders_action_error_key() -> None:
    state = ResearchObserverState(
        available=True,
        session_id="s-1",
        session_action_error_key="agent_research_session_pinned",
        sessions=(_session("s-1", "研究 A"),),
    )
    texts = _list_texts(_build_list(state))

    assert any(I18n.get("agent_research_session_pinned") in (t or "") for t in texts)


def test_session_list_renders_loading_error_and_empty_hint() -> None:
    loading = ResearchObserverState(available=True, sessions_loading=True)
    loading_control = _build_list(loading)
    assert any(isinstance(item, ft.ProgressRing) for item in _walk(loading_control))

    errored = ResearchObserverState(available=True, sessions_error_code="E_LOAD")
    error_texts = _list_texts(_build_list(errored))
    assert any(I18n.get("agent_research_sessions_error_fmt").format(code="E_LOAD") in (t or "") for t in error_texts)

    empty_texts = _list_texts(_build_list(ResearchObserverState(available=True)))
    assert I18n.get("agent_research_session_list_empty") in empty_texts


def test_current_session_resolves_current_item_or_none() -> None:
    from ui.views.research_observer_session_list import _current_session

    assert _current_session(ResearchObserverState(available=True)) is None
    state = ResearchObserverState(
        available=True,
        session_id="s-2",
        sessions=(_session("s-1", "研究 A"), _session("s-2", "研究 B")),
    )
    current = _current_session(state)
    assert current is not None
    assert current.session_id == "s-2"
    assert _current_session(ResearchObserverState(available=True, session_id="missing")) is None


def test_comparison_entry_is_disabled_honest_placeholder() -> None:
    control = build_comparison_entry()

    texts = [item.value for item in _walk(control) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_comparison") in texts
    assert I18n.get("agent_research_comparison_placeholder") in texts
    button = next(item for item in _walk(control) if isinstance(item, ft.OutlinedButton))
    assert button.disabled is True
    assert button.tooltip == I18n.get("agent_research_comparison_pending")


@pytest.mark.parametrize(
    ("module_name", "builder"),
    [
        ("ui.views.research_observer_session_list", "build_session_list"),
        ("ui.views.research_observer_composer", "build_composer"),
        ("ui.views.research_observer_conversation", "build_messages_section"),
        ("ui.views.research_observer_artifacts", "build_artifacts_section"),
        ("ui.views.research_observer_decisions", "build_decisions_section"),
        ("ui.views.research_observer_widgets", "section_card"),
    ],
)
def test_panel_partitioned_into_subview_modules(module_name: str, builder: str) -> None:
    module = importlib.import_module(module_name)
    assert callable(getattr(module, builder))


def test_dispatch_reason_unknown_code_falls_back_to_generic_without_fake_success() -> None:
    reason = DispatchReasonView(code="unmapped_reason")

    assert dispatch_reason_text(reason) == I18n.get("agent_research_dispatch_zero")


def test_composer_renders_pending_error_and_structured_dispatch_reason() -> None:
    state = ResearchObserverState(
        available=True,
        composer_available=True,
        composer_pending=True,
        composer_error_key="agent_research_empty_draft",
        last_dispatch_reason=DispatchReasonView(code="dispatch_closed", params=(("mode", "execute"),)),
    )

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
    )

    texts = [item.value for item in _walk(control) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_sending") in texts
    assert I18n.get("agent_research_empty_draft") in texts
    expected_reason = I18n.get("agent_research_dispatch_reason_detail_fmt").format(
        reason=I18n.get("agent_research_dispatch_reason_dispatch_closed"),
        detail="mode=execute",
    )
    assert expected_reason in texts
    field = next(item for item in _walk(control) if isinstance(item, ft.TextField))
    assert field.disabled is True
    buttons = [item for item in _walk(control) if isinstance(item, (ft.FilledButton, ft.OutlinedButton))]
    assert buttons and all(button.disabled for button in buttons), "在途时模式与发送入口都必须禁用"


def test_dispatch_closed_renders_settings_deep_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """A-1：派发门闩关闭时给出直达「设置 → AI 大脑 → 研究配置」的引导按钮。"""

    page = MagicMock()
    monkeypatch.setattr("ui.views.research_observer_composer._get_page", lambda: page)
    state = ResearchObserverState(
        available=True,
        composer_available=True,
        last_dispatch_reason=DispatchReasonView(code="dispatch_closed"),
    )

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
    )

    guidance = next(
        item
        for item in _walk(control)
        if isinstance(item, ft.TextButton) and item.key == "agent_research_open_research_settings"
    )
    cast(Any, guidance.on_click)(MagicMock())

    from ui.pubsub_topics import TOPIC_NAVIGATE

    page.pubsub.send_all_on_topic.assert_called_once_with(TOPIC_NAVIGATE, "settings:ai")


def test_dispatch_reason_without_gate_closure_has_no_settings_link() -> None:
    """其它零派发原因不追加设置入口（避免把所有失败都导向配置页）。"""

    state = ResearchObserverState(
        available=True,
        composer_available=True,
        last_dispatch_reason=DispatchReasonView(code="plan_unavailable"),
    )

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
    )

    assert not any(
        isinstance(item, ft.TextButton) and item.key == "agent_research_open_research_settings"
        for item in _walk(control)
    )


def test_mcp_scope_empty_catalogue_shows_honest_hint() -> None:
    state = ResearchObserverState(
        available=True,
        composer_available=True,
        mcp_scope_available=True,
        mcp_scope_options=(),
    )

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
    )

    texts = [item.value for item in _walk(control) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_mcp_scope") in texts
    assert I18n.get("agent_research_mcp_scope_hint") in texts
    assert I18n.get("agent_research_mcp_scope_empty") in texts
    assert not any(isinstance(item, ft.Checkbox) for item in _walk(control)), "空选择不得渲染默认勾选"


def test_plan_preview_pending_error_and_empty_branches() -> None:
    pending = _build_plan_preview(ResearchObserverState(available=True, plan_pending=True), on_start_plan=_noop)
    assert pending is not None
    assert any(isinstance(item, ft.ProgressRing) for item in _walk(pending))

    failed = _build_plan_preview(
        ResearchObserverState(available=True, plan_error_key="agent_research_plan_missing"),
        on_start_plan=_noop,
    )
    assert failed is not None
    failed_texts = [item.value for item in _walk(failed) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_plan_missing") in failed_texts
    assert I18n.get("agent_research_plan_empty") in failed_texts

    empty_with_reference = _build_plan_preview(
        ResearchObserverState(available=True, plan_reference=("execution-1", 1)),
        on_start_plan=_noop,
    )
    assert empty_with_reference is not None
    empty_texts = [item.value for item in _walk(empty_with_reference) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_plan_empty") in empty_texts
    start = next(item for item in _walk(empty_with_reference) if isinstance(item, ft.FilledButton))
    assert start.content.value == I18n.get("agent_research_start_plan")


def _decision(decision_id: str = "d-1", *, kind: str = "user_choice", expires_at: str | None = None) -> PendingDecision:
    return PendingDecision(
        decision_id=decision_id,
        execution_id="e-1",
        round_id="r-1",
        decision_kind=kind,
        revision=2,
        created_at="2026-11-17T02:00:00.000000Z",
        expires_at=expires_at,
        question_text="是否继续？",
    )


def test_decisions_section_renders_answerable_card_and_forwards_actions() -> None:
    typed: list[tuple[str, str]] = []
    submitted: list[tuple[str, str, str]] = []
    state = ResearchObserverState(
        available=True,
        decisions=(_decision(expires_at="2026-11-17T03:00:00.000000Z"),),
        answer_drafts=(("d-1", "已有草稿"),),
        last_answer_delivery_state="delivered",
    )

    controls = build_decisions_section(
        state,
        on_draft_change=lambda decision_id, text: typed.append((decision_id, text)),
        on_submit=lambda decision_id, execution_id, round_id: submitted.append((decision_id, execution_id, round_id)),
    )

    texts = [item.value for item in _walk(controls) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_decision_expires_fmt").format(expires_at="2026-11-17T03:00:00.000000Z") in texts
    assert I18n.get("agent_research_delivery_state_fmt").format(state="delivered") in texts
    field = next(item for item in _walk(controls) if isinstance(item, ft.TextField))
    assert field.key == "agent_research_answer_d-1"
    assert field.label == I18n.get("agent_research_answer_label")
    assert field.value == "已有草稿"
    _invoke(field.on_change, SimpleNamespace(control=SimpleNamespace(value="改后的草稿")))
    submit = _find_text_button(controls, I18n.get("agent_research_submit"))
    _invoke(submit.on_click, SimpleNamespace(control=None))

    assert typed == [("d-1", "改后的草稿")]
    assert submitted == [("d-1", "e-1", "r-1")]


def test_decisions_section_readonly_authorization_and_submitting_state() -> None:
    readonly = build_decisions_section(
        ResearchObserverState(available=True, decisions=(_decision(kind="authorization"),)),
        on_draft_change=lambda _d, _t: None,
        on_submit=lambda _d, _e, _r: None,
    )
    readonly_texts = [item.value for item in _walk(readonly) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_decision_dedicated") in readonly_texts
    assert not any(isinstance(item, ft.TextField) for item in _walk(readonly))
    assert not any(isinstance(item, ft.TextButton) for item in _walk(readonly))

    submitting = build_decisions_section(
        ResearchObserverState(available=True, decisions=(_decision(),), submitting=True),
        on_draft_change=lambda _d, _t: None,
        on_submit=lambda _d, _e, _r: None,
    )
    submit = _find_text_button(submitting, I18n.get("agent_research_submitting"))
    assert submit.disabled is True


def test_decisions_section_renders_delivery_failure_reason() -> None:
    controls = build_decisions_section(
        ResearchObserverState(
            available=True,
            last_answer_delivery_state="failed",
            last_answer_delivery_reason="channel_closed",
        ),
        on_draft_change=lambda _d, _t: None,
        on_submit=lambda _d, _e, _r: None,
    )

    texts = [item.value for item in _walk(controls) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_delivery_state_fmt").format(state="failed") in texts
    assert I18n.get("agent_research_delivery_reason_fmt").format(reason="channel_closed") in texts
    assert I18n.get("agent_research_no_decisions") in texts


def _pending(
    stage: str,
    *,
    session_id: str = "s-2",
    session_title: str | None = "研究 B",
    decision_id: str = "d-2",
    delivery_state: str | None = None,
    consumption_state: str | None = None,
) -> PendingAnswerView:
    return PendingAnswerView(
        session_id=session_id,
        session_title=session_title,
        decision_id=decision_id,
        execution_id="e-2",
        round_id="r-2",
        decision_kind="user_choice",
        revision=2,
        stage=stage,
        created_at="2026-11-17T02:00:00.000000Z",
        expires_at=None,
        question_text="继续吗？",
        command_record_id="cmd-1" if stage != "answer" else None,
        delivery_state=delivery_state,
        consumption_state=consumption_state,
    )


def test_pending_overview_lists_other_sessions_and_retry_entry() -> None:
    retried: list[str] = []
    state = ResearchObserverState(
        available=True,
        session_id="s-1",
        pending_scope=PENDING_SCOPE_ALL,
        pending_count=4,
        pending_items=(
            _pending("answer", session_id="s-1", session_title="研究 A", decision_id="d-self"),
            _pending("answer", decision_id="d-other"),
            _pending("answer", session_title=None, decision_id="d-untitled"),
            _pending("delivery", decision_id="d-delivery", delivery_state="not_delivered"),
            _pending("consumption", decision_id="d-consumed", consumption_state="consumed"),
        ),
        pending_items_truncated=True,
    )

    control = build_pending_overview(state, on_retry_delivery=retried.append)

    texts = [item.value for item in _walk(control) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_pending_global") in texts
    assert I18n.get("agent_research_pending_fmt").format(count=4) in texts
    assert I18n.get("agent_research_pending_item_fmt").format(session="研究 B", kind="user_choice", revision=2) in texts
    assert (
        I18n.get("agent_research_pending_item_fmt").format(
            session=I18n.get("agent_research_pending_unknown_session"),
            kind="user_choice",
            revision=2,
        )
        in texts
    )
    assert I18n.get("agent_research_delivery_state_fmt").format(state="not_delivered") in texts
    assert I18n.get("agent_research_consumption_state_fmt").format(state="consumed") in texts
    assert I18n.get("agent_research_pending_truncated") in texts
    assert (
        I18n.get("agent_research_pending_item_fmt").format(session="研究 A", kind="user_choice", revision=2)
        not in texts
    ), "当前会话的待答复决定由决定卡呈现，概览不得重复"
    retry = _find_text_button(control, I18n.get("agent_research_delivery_retry"))
    _invoke(retry.on_click, SimpleNamespace(control=None))
    assert retried == ["d-delivery"]


def test_pending_overview_empty_scope_only() -> None:
    control = build_pending_overview(
        ResearchObserverState(available=True, session_id="s-1"),
        on_retry_delivery=_noop_text,
    )

    texts = [item.value for item in _walk(control) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_pending_session_only") in texts
    assert I18n.get("agent_research_pending_fmt").format(count=0) in texts
    assert not any(isinstance(item, ft.TextButton) for item in _walk(control))


def _w12_state() -> ResearchObserverState:
    return ResearchObserverState(
        available=True,
        composer_available=True,
        model_selection_available=True,
        model_options=(
            ModelConnectionOption("conn-a", "连接 A", "gpt-4o", 128000, 1, True, None),
            ModelConnectionOption(
                "conn-off", "连接 B", "gpt-4.1", None, 2, False, "agent_research_model_selection_disabled"
            ),
        ),
        model_selection="conn-a",
        role_options=(RoleOption("main", "agent_research_role_label", "v1", None),),
        role_selection="main",
        model_selection_frozen="conn-a",
        budget=BudgetEstimate(
            state="estimated",
            state_key="agent_research_budget_estimated",
            amount_cny=Decimal("0.08"),
            unit_key="agent_research_budget_unit_per_request",
            basis_key="agent_research_budget_basis",
            input_tokens=4,
            output_reserve_tokens=4000,
            tokens_verified=True,
        ),
        usage_round=cost_state_view("known", known_cny=Decimal("0.5")),
        usage_cumulative=cost_state_view("unknown"),
        durations=build_duration_segments(active_ms=1500),
    )


def test_composer_renders_model_role_budget_and_usage_sections() -> None:
    state = _w12_state()

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
        on_select_model=_noop_text,
        on_select_role=_noop_text,
    )

    dropdown_keys = {item.key for item in _walk(control) if isinstance(item, ft.Dropdown)}
    assert dropdown_keys == {"agent_research_model_select", "agent_research_role_select"}
    texts = [item.value for item in _walk(control) if isinstance(item, ft.Text)]
    joined = "\n".join(texts)
    assert "¥0.08" in joined
    assert I18n.get("agent_research_model_frozen_fmt").format(model="连接 A") in texts
    assert I18n.get("agent_research_duration_queue") in joined
    assert I18n.get("agent_research_duration_unknown") in joined
    assert I18n.get("agent_research_duration_source_work") in joined
    assert I18n.get("agent_research_duration_source_model_wait") in joined
    assert I18n.get("agent_research_cost_state_unknown") in joined


def test_composer_budget_unknown_never_renders_zero() -> None:
    state = ResearchObserverState(
        available=True,
        composer_available=True,
        model_selection_available=True,
        budget=BudgetEstimate(
            state="unknown",
            state_key="agent_research_budget_unknown_no_model",
            amount_cny=None,
            unit_key="agent_research_budget_unit_per_request",
            basis_key=None,
            input_tokens=None,
            output_reserve_tokens=None,
            tokens_verified=False,
        ),
        usage_round=cost_state_view("reserved"),
        durations=build_duration_segments(active_ms=None),
    )

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
    )

    texts = [item.value for item in _walk(control) if isinstance(item, ft.Text)]
    assert I18n.get("agent_research_budget_unknown_no_model") in texts
    assert I18n.get("agent_research_cost_state_reserved") in "\n".join(texts)
    assert not any("¥" in text for text in texts), "未知/预留费用不得渲染成金额"
    assert not any(I18n.get("agent_research_duration_value_fmt").format(ms=0) in text for text in texts)


def _control_texts(root: Any) -> list[str]:
    return [control.value for control in _walk(root) if isinstance(control, (ft.Text, ft.Markdown))]


def test_progress_section_shows_four_questions_with_explicit_unknown() -> None:
    rows = build_messages_section(ResearchObserverState(available=True))
    texts = _control_texts(rows)

    assert I18n.get("agent_research_progress") in texts
    for label in (
        I18n.get("agent_research_progress_doing"),
        I18n.get("agent_research_progress_waiting"),
        I18n.get("agent_research_progress_saved"),
        I18n.get("agent_research_progress_next"),
    ):
        assert label in texts
    unknown = I18n.get("agent_research_progress_unknown")
    assert texts.count(unknown) == 4, "未读到会话时四项都必须显式未知（R21）"


def test_progress_section_renders_state_keys() -> None:
    state = ResearchObserverState(
        available=True,
        progress=ProgressSummaryView(
            doing_key=PROGRESS_DOING_RUNNING,
            waiting_key=PROGRESS_WAITING_NONE,
            saved_key=PROGRESS_SAVED_ARTIFACTS,
            next_key=PROGRESS_NEXT_WAIT,
        ),
    )

    texts = _control_texts(build_messages_section(state))

    assert I18n.get(PROGRESS_DOING_RUNNING) in texts
    assert I18n.get(PROGRESS_SAVED_ARTIFACTS) in texts
    assert I18n.get(PROGRESS_NEXT_WAIT) in texts


def test_stream_section_keeps_synthetic_text_out_of_conclusion() -> None:
    state = ResearchObserverState(
        available=True,
        stream_fragments=(
            StreamedTextFragment(sequence=1, text="真实结论"),
            StreamedTextFragment(sequence=2, text="占位文本", source=STREAM_SOURCE_SYNTHETIC),
        ),
        stream_text="真实结论",
        stream_synthetic_visible=True,
    )

    rows = build_messages_section(state)
    texts = _control_texts(rows)

    assert "真实结论" in texts
    assert any(isinstance(item, ft.Markdown) for item in _walk(rows))
    assert "占位文本" not in texts, "合成片段不得渲染成模型结论正文"
    assert I18n.get("agent_research_stream_synthetic_badge") in texts


def test_execution_section_back_button_returns_to_parent_and_marks_readonly() -> None:
    calls: list[str | None] = []
    state = ResearchObserverState(
        available=True,
        selected_execution_id="e-2",
        observation_path=("e-1",),
        return_to_execution_id="e-1",
        restored_child_selection="e-2",
        execution_nodes=(
            ExecutionNodeView(
                execution_id="e-2",
                parent_execution_id="e-1",
                display_state="running",
                goal_coverage="partial",
                model_attempt_count=1,
                tool_call_count=0,
                active_ms=10,
                depth=0,
                has_children=False,
            ),
        ),
    )

    rows = build_execution_section(
        state,
        on_toggle_execution=lambda _execution_id: None,
        on_select_execution=calls.append,
    )

    assert I18n.get("agent_research_child_readonly") in _control_texts(rows)
    history_icons = [
        control for control in _walk(rows) if isinstance(control, ft.Icon) and control.icon == ft.Icons.HISTORY
    ]
    assert history_icons, "返回父级后应标出上次从此处查看的子任务"
    back = _find_text_button(rows, I18n.get("agent_research_observation_back"))
    _invoke(back.on_click, SimpleNamespace(control=None))
    assert calls == ["e-1"]


def test_messages_section_marks_restored_scroll_anchor_target() -> None:
    state = ResearchObserverState(
        available=True,
        restored_scroll_anchor="m-2",
        messages=(
            SessionMessageView(
                message_id="m-1",
                role="user",
                body_text="问题",
                body_available=True,
                execution_id=None,
                occurred_at="2026-11-17T01:00:00.000000Z",
            ),
            SessionMessageView(
                message_id="m-2",
                role="assistant",
                body_text="答复",
                body_available=True,
                execution_id=None,
                occurred_at="2026-11-17T01:01:00.000000Z",
            ),
        ),
    )

    rows = build_messages_section(state)
    keys = [control.key for control in _walk(rows) if isinstance(control, ft.Container)]

    assert "agent_research_anchor_m-2" in keys
    assert "agent_research_anchor_m-1" not in keys


def _message_handlers(calls: list[Any] | None = None) -> MessageActionHandlers:
    """消息工具栏回调替身（记录调用；与组合根注入签名一致）。"""

    log = calls if calls is not None else []

    return MessageActionHandlers(
        on_begin_edit=lambda mid: log.append(("edit", mid)),
        on_edit_text=lambda text: log.append(("text", text)),
        on_submit_edit=lambda: log.append(("submit",)),
        on_cancel_edit=lambda: log.append(("cancel",)),
        on_branch=lambda mid: log.append(("branch", mid)),
        on_selection=lambda mid, text: log.append(("select", mid, text)),
        on_copy=lambda: "选中文本",
        on_copy_summary=lambda: "摘要",
        on_copy_done=lambda: log.append(("copy_done",)),
        on_copy_failed=lambda: log.append(("copy_failed",)),
    )


def _w15_state(**overrides: Any) -> ResearchObserverState:
    messages = overrides.pop(
        "messages",
        (
            SessionMessageView(
                message_id="m-1",
                role="user",
                body_text="原提问",
                body_available=True,
                execution_id=None,
                occurred_at="2026-11-17T01:00:00.000000Z",
                session_seq=1,
                subject_revision=2,
            ),
        ),
    )
    return ResearchObserverState(available=True, messages=messages, **overrides)


def test_message_row_edit_mode_renders_field_submit_and_server_error_code() -> None:
    state = _w15_state(
        message_edit_available=True,
        edit_message_id="m-1",
        edit_text="修订中的提问",
        edit_error_key="agent_research_message_edit_body_unavailable",
        edit_error_code="REVISION_CONFLICT",
    )

    rows = build_messages_section(state, handlers=_message_handlers())
    texts = _control_texts(rows)

    field = next(item for item in _walk(rows) if isinstance(item, ft.TextField))
    assert field.value == "修订中的提问"
    assert field.tooltip == I18n.get("agent_research_message_edit")
    assert I18n.get("agent_research_message_edit_body_unavailable") in texts
    assert I18n.get("agent_research_error_fmt").format(code="REVISION_CONFLICT") in texts
    submit = _find_text_button(rows, I18n.get("agent_research_message_edit_submit"))
    assert submit.disabled is False


def test_message_copy_toolbar_empty_selection_disables_and_reports_reason() -> None:
    state = _w15_state(copy_toolbar_message_id="m-1", copy_selection_text="   ")

    rows = build_messages_section(state, handlers=_message_handlers())
    texts = _control_texts(rows)

    copy = _find_text_button(rows, I18n.get("agent_research_message_copy"))
    summary = _find_text_button(rows, I18n.get("agent_research_message_copy_summary"))
    assert copy.disabled is True
    assert summary.disabled is True
    assert I18n.get(MESSAGE_COPY_EMPTY_KEY) in texts


def test_message_branch_disabled_exposes_reason_key_in_tooltip() -> None:
    state = _w15_state(
        message_branch_available=False,
        message_tools_unavailable_reason_key=MESSAGE_TOOLS_UNAVAILABLE_KEY,
    )

    rows = build_messages_section(state, handlers=_message_handlers())

    icons = [
        item
        for item in _walk(rows)
        if isinstance(item, ft.IconButton) and item.tooltip == I18n.get(MESSAGE_TOOLS_UNAVAILABLE_KEY)
    ]
    assert len(icons) == 2, "编辑与分支在能力缺失时都应显示原因码"
    assert all(item.disabled for item in icons)
    assert any(item.icon == ft.Icons.CALL_SPLIT for item in icons)


def test_message_branch_available_invokes_handler_with_message_id() -> None:
    calls: list[Any] = []
    state = _w15_state(message_branch_available=True, message_edit_available=True)

    rows = build_messages_section(state, handlers=_message_handlers(calls))
    branch = _find_icon_button(rows, I18n.get("agent_research_message_branch"))
    _invoke(branch.on_click, SimpleNamespace(control=branch))

    assert calls == [("branch", "m-1")]
    assert branch.disabled is False


def test_message_selection_forwards_text_and_normalizes_non_string_payload() -> None:
    calls: list[Any] = []
    rows = build_messages_section(_w15_state(), handlers=_message_handlers(calls))
    area = next(item for item in _walk(rows) if isinstance(item, ft.SelectionArea))

    _invoke(area.on_change, SimpleNamespace(data=" 选中片段 "))
    _invoke(area.on_change, SimpleNamespace(data=None))

    assert calls == [("select", "m-1", " 选中片段 "), ("select", "m-1", "")]


def _assistant_state(body_text: str) -> ResearchObserverState:
    return _w15_state(
        messages=(
            SessionMessageView(
                message_id="m-1",
                role="assistant",
                body_text=body_text,
                body_available=True,
                execution_id=None,
                occurred_at="2026-11-17T01:00:00.000000Z",
            ),
        )
    )


def test_assistant_message_body_renders_safe_markdown() -> None:
    state = _assistant_state("**答复**")

    rows = build_messages_section(state)
    markdowns = [item for item in _walk(rows) if isinstance(item, ft.Markdown)]

    assert len(markdowns) == 1
    markdown = markdowns[0]
    assert markdown.value == "**答复**"
    assert markdown.selectable is True
    assert markdown.extension_set is ft.MarkdownExtensionSet.GITHUB_WEB
    assert markdown.auto_follow_links is False
    assert markdown.on_tap_link is safe_open_url


def test_user_message_body_stays_plain_text() -> None:
    rows = build_messages_section(_w15_state(), handlers=_message_handlers())

    assert [item for item in _walk(rows) if isinstance(item, ft.Markdown)] == []
    assert "原提问" in _control_texts(rows)
    assert any(isinstance(item, ft.SelectionArea) for item in _walk(rows))


def test_assistant_markdown_selection_forwards_selected_text() -> None:
    calls: list[Any] = []
    rows = build_messages_section(_assistant_state("**答复**"), handlers=_message_handlers(calls))
    markdown = next(item for item in _walk(rows) if isinstance(item, ft.Markdown))

    _invoke(markdown.on_selection_change, SimpleNamespace(selected_text="答复"))

    assert calls == [("select", "m-1", "答复")]


def test_assistant_markdown_never_auto_follows_dangerous_link() -> None:
    rows = build_messages_section(_assistant_state("[危险](javascript:alert(1))"))
    markdown = next(item for item in _walk(rows) if isinstance(item, ft.Markdown))

    assert markdown.auto_follow_links is False
    with patch("ui.components._markdown_safe.webbrowser.open") as mock_open:
        _invoke(
            markdown.on_tap_link,
            SimpleNamespace(data="javascript:alert(1)", control=None, page=None),
        )
    mock_open.assert_not_called()


def test_message_row_hides_edit_for_assistant_and_shows_branch_pending_ring() -> None:
    state = _w15_state(
        messages=(
            SessionMessageView(
                message_id="m-1",
                role="assistant",
                body_text="答复",
                body_available=True,
                execution_id=None,
                occurred_at="2026-11-17T01:00:00.000000Z",
            ),
        ),
        message_edit_available=True,
        message_branch_available=True,
        branch_pending_message_id="m-1",
    )

    rows = build_messages_section(state, handlers=_message_handlers())

    edit_buttons = [item for item in _walk(rows) if isinstance(item, ft.IconButton) and item.icon == ft.Icons.EDIT]
    assert edit_buttons == [], "助手消息不提供编辑入口"
    assert [item for item in _walk(rows) if isinstance(item, ft.ProgressRing)], "分支在途应显示进度环"
    assert _find_icon_button(rows, I18n.get("agent_research_message_branch")).disabled is False


def test_message_edit_mode_without_errors_disables_actions_while_pending() -> None:
    calls: list[Any] = []
    state = _w15_state(
        message_edit_available=True,
        edit_message_id="m-1",
        edit_text="待提交",
        edit_pending=True,
    )

    rows = build_messages_section(state, handlers=_message_handlers(calls))
    field = next(item for item in _walk(rows) if isinstance(item, ft.TextField))
    submit = _find_text_button(rows, I18n.get("agent_research_message_edit_submit"))
    cancel = _find_text_button(rows, I18n.get("agent_research_message_edit_cancel"))

    assert field.disabled is True
    assert submit.disabled is True
    assert cancel.disabled is True
    texts = _control_texts(rows)
    assert I18n.get("agent_research_message_edit_body_unavailable") not in texts
    assert I18n.get("agent_research_error_fmt").format(code="REVISION_CONFLICT") not in texts

    _invoke(field.on_change, SimpleNamespace(control=SimpleNamespace(value="新正文")))
    _invoke(field.on_change, SimpleNamespace(control=SimpleNamespace(value=None)))

    assert calls == [("text", "新正文"), ("text", "")]


def test_message_body_unloaded_and_stream_without_model_text_render_honest_hints() -> None:
    state = _w15_state(
        messages=(
            SessionMessageView(
                message_id="m-1",
                role="user",
                body_text="",
                body_available=False,
                execution_id=None,
                occurred_at="2026-11-17T01:00:00.000000Z",
            ),
        ),
        stream_fragments=(StreamedTextFragment(sequence=1, text="占位"),),
        stream_text="",
        stream_synthetic_visible=False,
    )

    texts = _control_texts(build_messages_section(state))

    assert I18n.get("agent_research_message_body_unloaded") in texts
    assert I18n.get("agent_research_stream_no_model_text") in texts
    assert I18n.get("agent_research_stream_synthetic_badge") not in texts


def test_messages_section_renders_branch_origin_and_error_codes() -> None:
    state = _w15_state(
        session_parent_id="s-parent",
        session_branch_source_message_id="m-9",
        branch_error_key="agent_research_message_branch_unavailable",
        branch_error_code="BRANCH_UNSUPPORTED",
    )

    texts = _control_texts(build_messages_section(state, handlers=_message_handlers()))

    assert I18n.get("agent_research_branch_origin_fmt").format(parent="s-parent", message="m-9") in texts
    assert I18n.get("agent_research_message_branch_unavailable") in texts
    assert I18n.get("agent_research_error_fmt").format(code="BRANCH_UNSUPPORTED") in texts


def test_copy_toolbar_renders_notice_and_failure_code() -> None:
    state = _w15_state(
        copy_toolbar_message_id="m-1",
        copy_selection_text="选中文本",
        copy_notice_key=MESSAGE_COPY_DONE_KEY,
        copy_error_key=MESSAGE_COPY_FAILED_KEY,
        copy_error_code="clipboard_denied",
    )

    rows = build_messages_section(state, handlers=_message_handlers())
    texts = _control_texts(rows)

    assert I18n.get(MESSAGE_COPY_DONE_KEY) in texts
    assert I18n.get(MESSAGE_COPY_FAILED_KEY) in texts
    assert I18n.get("agent_research_error_fmt").format(code="clipboard_denied") in texts
    assert I18n.get(MESSAGE_COPY_EMPTY_KEY) not in texts
    assert _find_text_button(rows, I18n.get("agent_research_message_copy")).disabled is False


def _copy_handlers(calls: list[Any], *, copy_text: str | None) -> MessageActionHandlers:
    return MessageActionHandlers(
        on_begin_edit=lambda mid: calls.append(("edit", mid)),
        on_edit_text=lambda text: calls.append(("text", text)),
        on_submit_edit=lambda: calls.append(("submit",)),
        on_cancel_edit=lambda: calls.append(("cancel",)),
        on_branch=lambda mid: calls.append(("branch", mid)),
        on_selection=lambda mid, text: calls.append(("select", mid, text)),
        on_copy=lambda: copy_text,
        on_copy_summary=lambda: copy_text,
        on_copy_done=lambda: calls.append(("copy_done",)),
        on_copy_failed=lambda: calls.append(("copy_failed",)),
    )


async def _click_button(button: ft.TextButton) -> None:
    handler = cast(Any, button.on_click)
    assert handler is not None, "按钮应绑定点击回调"
    await handler(SimpleNamespace(control=button))


def test_copy_toolbar_buttons_write_clipboard_and_report_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    state = _w15_state(copy_toolbar_message_id="m-1", copy_selection_text="选中文本")
    rows = build_messages_section(state, handlers=_copy_handlers(calls, copy_text="选中文本"))
    copy_button = _find_text_button(rows, I18n.get("agent_research_message_copy"))
    summary_button = _find_text_button(rows, I18n.get("agent_research_message_copy_summary"))

    async def _ok(_text: str) -> bool:
        return True

    monkeypatch.setattr(conversation_mod, "_write_clipboard", _ok)
    asyncio.run(_click_button(copy_button))
    asyncio.run(_click_button(summary_button))

    async def _failed(_text: str) -> bool:
        return False

    monkeypatch.setattr(conversation_mod, "_write_clipboard", _failed)
    asyncio.run(_click_button(copy_button))
    asyncio.run(_click_button(summary_button))

    assert calls == [("copy_done",), ("copy_done",), ("copy_failed",), ("copy_failed",)]


def test_copy_toolbar_does_not_touch_clipboard_without_text(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    writes: list[str] = []

    async def _record(text: str) -> bool:
        writes.append(text)
        return True

    monkeypatch.setattr(conversation_mod, "_write_clipboard", _record)
    state = _w15_state(copy_toolbar_message_id="m-1", copy_selection_text="选中文本")
    rows = build_messages_section(state, handlers=_copy_handlers(calls, copy_text=None))
    copy_button = _find_text_button(rows, I18n.get("agent_research_message_copy"))
    summary_button = _find_text_button(rows, I18n.get("agent_research_message_copy_summary"))

    asyncio.run(_click_button(copy_button))
    asyncio.run(_click_button(summary_button))

    assert writes == []
    assert calls == []


def test_write_clipboard_returns_false_without_render_context() -> None:
    assert asyncio.run(conversation_mod._write_clipboard("文本")) is False


def test_write_clipboard_uses_shared_service(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[str] = []

    class _Clipboard:
        async def set(self, text: str) -> None:
            written.append(text)

    monkeypatch.setattr(conversation_mod, "get_app_services", lambda: SimpleNamespace(clipboard=_Clipboard()))

    assert asyncio.run(conversation_mod._write_clipboard("文本")) is True
    assert written == ["文本"]


def test_write_clipboard_reports_failure_when_set_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Clipboard:
        async def set(self, _text: str) -> None:
            raise RuntimeError("clipboard denied")

    monkeypatch.setattr(conversation_mod, "get_app_services", lambda: SimpleNamespace(clipboard=_Clipboard()))

    assert asyncio.run(conversation_mod._write_clipboard("文本")) is False


def test_write_clipboard_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Clipboard:
        async def set(self, _text: str) -> None:
            raise asyncio.CancelledError()

    monkeypatch.setattr(conversation_mod, "get_app_services", lambda: SimpleNamespace(clipboard=_Clipboard()))

    with pytest.raises(asyncio.CancelledError) as exc_info:
        asyncio.run(conversation_mod._write_clipboard("文本"))
    assert str(exc_info.value) == ""


def test_message_row_unknown_role_is_labelled_not_faked_as_user() -> None:
    state = _w15_state(
        messages=(
            SessionMessageView(
                message_id="m-1",
                role=None,
                body_text="",
                body_available=True,
                execution_id=None,
                occurred_at="2026-11-17T01:00:00.000000Z",
            ),
        )
    )

    texts = _control_texts(build_messages_section(state, handlers=_message_handlers()))

    assert I18n.get("agent_research_role_unknown") in texts
    assert I18n.get("agent_research_role_user") not in texts


def test_copy_toolbar_error_key_without_code_renders_single_error_row() -> None:
    state = _w15_state(
        copy_toolbar_message_id="m-1",
        copy_selection_text="选中文本",
        copy_error_key=MESSAGE_COPY_FAILED_KEY,
    )

    texts = _control_texts(build_messages_section(state, handlers=_message_handlers()))

    assert I18n.get(MESSAGE_COPY_FAILED_KEY) in texts
    assert not any(text.startswith(I18n.get("agent_research_error_fmt").format(code="")) for text in texts)


def test_messages_section_marks_more_items_available() -> None:
    state = _w15_state(messages_has_more=True)

    texts = _control_texts(build_messages_section(state, handlers=_message_handlers()))

    assert I18n.get("agent_research_more_items") in texts


def test_execution_row_with_children_exposes_expand_toggle() -> None:
    state = ResearchObserverState(
        available=True,
        execution_nodes=(
            ExecutionNodeView(
                execution_id="e-1",
                parent_execution_id=None,
                display_state="running",
                goal_coverage="partial",
                model_attempt_count=1,
                tool_call_count=0,
                active_ms=10,
                depth=0,
                has_children=True,
            ),
        ),
    )

    rows = build_execution_section(
        state,
        on_toggle_execution=lambda _execution_id: None,
        on_select_execution=lambda _execution_id: None,
    )

    toggle = _find_icon_button(rows, I18n.get("agent_research_collapse"))
    assert toggle.icon == ft.Icons.EXPAND_LESS


def test_execution_row_uses_human_title_and_localized_state() -> None:
    state = ResearchObserverState(
        available=True,
        execution_nodes=(
            ExecutionNodeView(
                execution_id="e-uuid-leaf",
                parent_execution_id=None,
                display_state="running",
                goal_coverage="partial",
                model_attempt_count=1,
                tool_call_count=0,
                active_ms=10,
                depth=0,
                has_children=False,
                execution_kind="leaf",
                step_index=2,
            ),
        ),
    )

    rows = build_execution_section(
        state,
        on_toggle_execution=lambda _execution_id: None,
        on_select_execution=lambda _execution_id: None,
    )
    texts = _control_texts(rows)
    title = I18n.get("agent_research_execution_node_leaf_fmt").format(index=2)

    assert title in texts, "子任务标题须可读（步骤序号 + 类别），不得直出 UUID"
    assert (
        I18n.get("agent_research_execution_progress_fmt").format(
            state=I18n.get("agent_research_exec_state_running"),
            models=1,
            tools=0,
            active_ms=10,
            coverage="partial",
        )
        in texts
    ), "展示状态须本地化，不得直出运行期状态码"
    assert all("e-uuid-leaf" not in text for text in texts), "原始执行 UUID 不得作为可见文案"
    title_controls = [control for control in _walk(rows) if isinstance(control, ft.Text) and control.value == title]
    assert title_controls and title_controls[0].tooltip == "e-uuid-leaf", "UUID 仅作悬浮提示保留"


def _build_three_segment_body() -> ft.Column:
    state = ResearchObserverState(available=True, composer_available=True, session_id="s1")
    return _build_body(
        state,
        on_draft_change=lambda _d, _t: None,
        on_submit=lambda _d, _e, _r: None,
        on_toggle_execution=lambda _e: None,
        on_select_execution=lambda _e: None,
        on_load_artifact=lambda _a, _v, _e, _r: None,
        on_load_draft=lambda _s, _r: None,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
        on_start_plan=_noop,
    )


def test_body_three_segment_layout_has_expanding_tabs_and_fixed_composer() -> None:
    """F-09: 顶部固定条 / 中部 expand 三 Tab / 底部固定 Composer。"""

    body = _build_three_segment_body()

    assert isinstance(body, ft.Column)
    assert isinstance(body.controls[0], ft.Container), "首段为顶部固定条"
    # 自绘标签栏（不用 Tabs/TabBarView，规避客户端类型错误与 page-view 布局崩溃）。
    tab_header = body.controls[1]
    assert isinstance(tab_header, ft.Row)
    tab_buttons = [control for control in tab_header.controls if isinstance(control, ft.TextButton)]
    assert len(tab_buttons) == 3
    assert [
        cast(Any, button.content).value if isinstance(button.content, ft.Text) else None for button in tab_buttons
    ] == [
        I18n.get("agent_research_tab_conversation"),
        I18n.get("agent_research_tab_execution"),
        I18n.get("agent_research_tab_artifacts"),
    ]
    tab_stack = body.controls[2]
    assert isinstance(tab_stack, ft.Column)
    pages = tab_stack.controls
    assert len(pages) == 3, "三个轻量 Tab"
    assert [page.visible for page in pages] == [True, False, False]
    for page in pages:
        assert isinstance(page, ft.Container)
        assert isinstance(page.content, ft.Column)
        assert page.content.expand is True
        assert page.content.scroll == ft.ScrollMode.AUTO
    composer = body.controls[-1]
    assert isinstance(composer, ft.Container), "Composer 固定在底部"
    assert composer.border is not None


def test_top_bar_has_session_dropdown_and_progress_capsule() -> None:
    """F-09: 顶部固定条默认一行：会话下拉 + 会话模型胶囊 + 进度胶囊。"""

    body = _build_three_segment_body()
    top_bar = body.controls[0]
    assert isinstance(top_bar, ft.Container)
    dropdown = next(control for control in _walk(top_bar) if isinstance(control, ft.Dropdown))
    assert dropdown.key == "agent_research_session_select"
    assert any(
        isinstance(control, ft.IconButton) and control.tooltip == I18n.get("agent_research_progress")
        for control in _walk(top_bar)
    )
    assert any(
        isinstance(control, ft.Text) and control.key == "agent_research_session_title" for control in _walk(top_bar)
    )


def test_compaction_notice_renders_reason_and_counts() -> None:
    state = ResearchObserverState(
        stream_compaction_kind="compaction_start",
        stream_compaction_reason="threshold",
        stream_compaction_messages_before=12,
    )

    control = build_compaction_notice(state)

    assert isinstance(control, ft.Text)
    expected = I18n.get("agent_research_compaction_started_fmt").format(
        reason=I18n.get("agent_research_compaction_reason_threshold"), messages="12"
    )
    assert control.value == expected


def test_compaction_notice_unknown_reason_and_missing_count_uses_unknown() -> None:
    state = ResearchObserverState(
        stream_compaction_kind="compaction_start",
        stream_compaction_reason="oops",
        stream_compaction_messages_before=None,
    )

    control = build_compaction_notice(state)

    assert isinstance(control, ft.Text)
    expected = I18n.get("agent_research_compaction_started_fmt").format(
        reason=I18n.get("agent_research_compaction_reason_unknown"),
        messages=I18n.get("model_usage_unknown"),
    )
    assert control.value == expected


def test_compaction_notice_finished_and_absent() -> None:
    assert build_compaction_notice(ResearchObserverState()) is None

    control = build_compaction_notice(
        ResearchObserverState(
            stream_compaction_kind="compaction_end",
            stream_compaction_messages_before=3,
        )
    )

    assert isinstance(control, ft.Text)
    assert control.value == I18n.get("agent_research_compaction_finished_fmt").format(messages="3")


def test_compaction_notice_finished_shows_before_after_counts() -> None:
    """K-S01/0.79：压缩结束同时给出前后条数，展示「12 → 8」。"""

    control = build_compaction_notice(
        ResearchObserverState(
            stream_compaction_kind="compaction_end",
            stream_compaction_messages_before=12,
            stream_compaction_messages_after=8,
        )
    )

    assert isinstance(control, ft.Text)
    assert control.value == I18n.get("agent_research_compaction_finished_fmt").format(messages="12 → 8")


def test_composer_dock_renders_deep_review_toggle_and_binds_command() -> None:
    toggled: list[bool] = []
    state = ResearchObserverState(
        available=True,
        composer_available=True,
        stream_thinking_summary="思考摘要",
        stream_compaction_kind="compaction_end",
        stream_compaction_messages_before=4,
    )

    control = build_composer_dock(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
        on_toggle_deep_review=lambda: toggled.append(True),
        options_expanded=True,
    )

    checkbox = next(
        item
        for item in _walk(control)
        if isinstance(item, ft.Checkbox) and item.key == "agent_research_deep_review_toggle"
    )
    assert checkbox.key == "agent_research_deep_review_toggle"
    assert checkbox.value is False
    assert checkbox.label == I18n.get("agent_research_deep_review_toggle")
    assert any(
        isinstance(item, ft.Text) and item.value == I18n.get("agent_research_deep_review_hint")
        for item in _walk(control)
    )
    assert any(
        isinstance(item, ft.ExpansionTile) and item.key == "agent_research_thinking_summary" for item in _walk(control)
    )
    cast(Any, checkbox.on_change)(None)
    assert toggled == [True]


def test_panel_default_callbacks_and_session_model_text_are_safe() -> None:
    from ui.views import research_observer_panel as panel_module

    assert panel_module._ignore_text_pair("a", "b") is None
    assert panel_module._ignore_optional_text(None) is None
    assert panel_module._ignore_mode("discuss") is None
    assert panel_module._ignore_decision("decision") is None
    assert panel_module._ignore_three_texts("a", "b", "c") is None
    assert panel_module._ignore_tab(1) is None
    unavailable = panel_module._session_model_text(ResearchObserverState())
    assert unavailable == I18n.get("agent_research_session_model_unavailable")
    inherit = panel_module._session_model_text(ResearchObserverState(session_model_available=True))
    assert inherit == I18n.get("agent_research_session_model_inherit")


def test_composer_renders_thinking_and_compaction_temporary_channels() -> None:
    state = ResearchObserverState(
        stream_thinking_summary="思考摘要",
        stream_compaction_kind="compaction_start",
        stream_compaction_reason="threshold",
        stream_compaction_messages_before=6,
    )

    control = _build_composer(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
    )

    nodes = list(_walk(control))
    assert any(isinstance(item, ft.Text) and item.key == "agent_research_compaction_notice" for item in nodes)


def test_thinking_summary_renders_only_when_present_and_starts_collapsed() -> None:
    assert build_thinking_summary(ResearchObserverState()) is None

    control = build_thinking_summary(ResearchObserverState(stream_thinking_summary="摘要正文"))

    assert isinstance(control, ft.ExpansionTile)
    assert control.expanded is False
    assert isinstance(control.controls[0], ft.Text)
    assert control.controls[0].value == "摘要正文"


def test_composer_ignore_text_pair_is_noop() -> None:
    assert _composer_ignore_text_pair("a", "b") is None


def test_skill_selection_without_options_shows_empty_hint() -> None:
    frozen_state = ResearchObserverState(skill_selection_frozen=(("skill-1", "1"),))

    control = build_skill_selection(frozen_state)

    assert not any(isinstance(item, ft.Checkbox) for item in _walk(control))
    assert any(
        isinstance(item, ft.Text) and item.value == I18n.get("agent_research_skill_empty") for item in _walk(control)
    )
    assert any(
        isinstance(item, ft.Text) and item.value == I18n.get("agent_research_skill_frozen_fmt").format(count=1)
        for item in _walk(control)
    )


def test_skill_selection_renders_authorized_options_and_binds_toggle() -> None:
    toggled: list[tuple[str, str]] = []
    option = SkillOption(skill_id="skill-1", version="2", display_name="财报拆解")
    state = ResearchObserverState(
        skill_options=(option,),
        skill_selection=(option.key,),
    )

    control = build_skill_selection(
        state, on_toggle_role_skill=lambda skill_id, version: toggled.append((skill_id, version))
    )

    checkbox = next(item for item in _walk(control) if isinstance(item, ft.Checkbox))
    assert checkbox.key == "agent_research_skill_skill-1_2"
    assert checkbox.value is True
    assert checkbox.label == I18n.get("agent_research_skill_option_fmt").format(name="财报拆解", version="2")
    cast(Any, checkbox.on_change)(None)
    assert toggled == [("skill-1", "2")]


def test_skill_selection_reports_scope_error_without_options() -> None:
    state = ResearchObserverState(skill_scope_error_key="agent_research_skill_scope_error")

    control = build_skill_selection(state)

    assert not any(isinstance(item, ft.Checkbox) for item in _walk(control))
    assert any(
        isinstance(item, ft.Text) and item.value == I18n.get("agent_research_skill_scope_error")
        for item in _walk(control)
    )


def test_composer_dock_shows_frozen_deep_review_hint() -> None:
    state = ResearchObserverState(available=True, composer_available=True, deep_review_frozen=True)

    control = build_composer_dock(
        state,
        on_composer_text=_noop_text,
        on_composer_mode=_noop_mode,
        on_send=_noop,
        options_expanded=True,
    )

    assert any(
        isinstance(item, ft.Text) and item.value == I18n.get("agent_research_deep_review_frozen")
        for item in _walk(control)
    )


class TestBudgetRefreshSingleLayerDebounce:
    """F-07: 预算重算防抖只由 VM 承担，视图层不得再启动 250ms 计时器。"""

    def test_model_selection_change_triggers_budget_directly_without_view_timer(self) -> None:
        from tests.unit.ui.component_renderer import make_component, run_mount_effects, run_render_effects
        from ui.views.research_observer_panel import ResearchObserverPanel

        calls: list[str] = []
        required = {
            name: (lambda *_args, **_kwargs: None)
            for name, parameter in signature(ResearchObserverPanel).parameters.items()
            if parameter.default is parameter.empty and name not in {"state", "slices"}
        }
        required["on_refresh_budget"] = lambda: calls.append("budget")
        component = make_component(
            ResearchObserverPanel,
            **required,
            state=ResearchObserverState(available=True, composer_available=True),
            slices=None,
        )

        page = run_mount_effects(component)
        assert calls == ["budget"], "挂载时正文/模型依赖就绪，应直接提交一次预算重算"

        # 连续切换模型：每次依赖变化各直接提交一次，视图层不额外启动 250ms timer。
        for connection_id in ("conn-a", "conn-b"):
            component.kwargs["state"] = ResearchObserverState(
                available=True,
                composer_available=True,
                model_selection=connection_id,
            )
            run_render_effects(component)

        assert calls == ["budget", "budget", "budget"], "每次模型选择变化应只直接提交一次"
        assert page.scheduled_tasks == [], "视图层不得再启动预算防抖计时器"

    def test_composer_slice_triggers_budget_directly_without_view_timer(self) -> None:
        from tests.unit.ui.component_renderer import make_component, run_mount_effects
        from ui.viewmodels.research_observer_slices import ResearchObserverSlices
        from ui.views.research_observer_panel import ComposerSliceSection

        calls: list[str] = []
        slices = ResearchObserverSlices(ResearchObserverState(available=True, composer_available=True))
        required = {
            name: (lambda *_args, **_kwargs: None)
            for name, parameter in signature(ComposerSliceSection).parameters.items()
            if parameter.default is parameter.empty and name != "slice_vm"
        }
        required["on_refresh_budget"] = lambda: calls.append("budget")
        component = make_component(ComposerSliceSection, slices.composer, **required)

        page = run_mount_effects(component)

        assert calls == ["budget"], "切片挂载即按当前正文/模型直接提交一次预算重算"
        assert page.scheduled_tasks == [], "切片层不得启动视图预算防抖计时器"


def test_panel_with_slices_wires_high_frequency_subtrees() -> None:
    from flet.components.component import Component

    from tests.unit.ui.component_renderer import make_component, render_once
    from ui.viewmodels.research_observer_slices import ResearchObserverSlices
    from ui.views.research_observer_panel import ResearchObserverPanel

    state = ResearchObserverState(available=True, composer_available=True, session_id="s1")
    required = {
        name: (lambda *_args, **_kwargs: None)
        for name, parameter in signature(ResearchObserverPanel).parameters.items()
        if parameter.default is parameter.empty and name not in {"state", "slices"}
    }
    component = make_component(
        ResearchObserverPanel,
        **required,
        state=state,
        slices=ResearchObserverSlices(state),
    )
    from tests.unit.ui.component_renderer import attach_fake_page

    attach_fake_page(component)
    rendered = render_once(component)

    def _components(root: Any) -> list[Any]:
        found: list[Any] = []
        if isinstance(root, Component):
            return [root]
        if isinstance(root, list | tuple):
            for item in root:
                found.extend(_components(item))
            return found
        if isinstance(root, ft.Control):
            for attr in ("content", "controls", "leading", "trailing"):
                value = getattr(root, attr, None)
                if value is not None:
                    found.extend(_components(value))
        return found

    children = _components(rendered)
    names = [getattr(child.fn, "__name__", "") for child in children]
    assert "ComposerSliceSection" in names, f"composer 切片子树缺失: {names!r}"
    assert "StreamSliceSection" in names, f"流式切片子树缺失: {names!r}"


def test_top_bar_with_slices_uses_usage_slice() -> None:
    from flet.components.component import Component

    from tests.unit.ui.component_renderer import make_component, render_once
    from ui.viewmodels.research_observer_slices import ResearchObserverSlices
    from ui.views.research_observer_panel import _build_top_bar

    state = ResearchObserverState(available=True, session_id="s1")
    slices = ResearchObserverSlices(state)

    container = render_once(
        make_component(
            lambda: _build_top_bar(
                state,
                on_open_session=_noop_text,
                on_refresh=_noop,
                on_close=_noop,
                progress_expanded=True,
                on_toggle_progress=_noop,
                slices=slices,
            )
        )
    )

    def _components(root: Any) -> list[Any]:
        if isinstance(root, Component):
            return [root]
        if isinstance(root, list | tuple):
            found: list[Any] = []
            for item in root:
                found.extend(_components(item))
            return found
        if isinstance(root, ft.Control):
            found = []
            for attr in ("content", "controls", "leading", "trailing"):
                value = getattr(root, attr, None)
                if value is not None:
                    found.extend(_components(value))
            return found
        return []

    names = [getattr(child.fn, "__name__", "") for child in _components(container)]
    assert "UsageSliceSection" in names


# ---------------------------------------------------------------------------
# 顶栏会话菜单（B-1d）
# ---------------------------------------------------------------------------


def _session_menu_state(**overrides: Any) -> ResearchObserverState:
    base: dict[str, Any] = {
        "available": True,
        "session_id": "s-1",
        "sessions": (_session("s-1", "研究 A"),),
    }
    base.update(overrides)
    return ResearchObserverState(**base)


def _menu_handlers(calls: dict[str, list[Any]]) -> Any:
    from ui.views.research_observer_session_list import SessionMenuHandlers

    return SessionMenuHandlers(
        on_new=lambda: calls.setdefault("new", []).append(None),
        on_rename=lambda session_id: calls.setdefault("rename", []).append(session_id),
        on_pin=lambda session_id: calls.setdefault("pin", []).append(session_id),
        on_archive=lambda session_id: calls.setdefault("archive", []).append(session_id),
        on_manage=lambda: calls.setdefault("manage", []).append(None),
    )


def test_session_actions_menu_forwards_current_session_actions() -> None:
    from ui.views.research_observer_session_list import build_session_actions_menu

    calls: dict[str, list[Any]] = {}
    menu = build_session_actions_menu(_session_menu_state(), _menu_handlers(calls))

    items = {item.key: item for item in menu.items if isinstance(item, ft.PopupMenuItem)}
    assert set(items) >= {
        "agent_research_session_menu_new",
        "agent_research_session_menu_rename",
        "agent_research_session_menu_pin",
        "agent_research_session_menu_archive",
        "agent_research_session_menu_manage",
    }
    for item in items.values():
        _invoke(item.on_click, SimpleNamespace(control=None))

    assert calls["new"] == [None]
    assert calls["rename"] == ["s-1"]
    assert calls["pin"] == ["s-1"]
    assert calls["archive"] == ["s-1"]
    assert calls["manage"] == [None]


def test_session_actions_menu_skips_current_session_actions_without_session() -> None:
    from ui.views.research_observer_session_list import build_session_actions_menu

    calls: dict[str, list[Any]] = {}
    state = _session_menu_state(session_id=None, sessions=())
    menu = build_session_actions_menu(state, _menu_handlers(calls))

    items = {item.key: item for item in menu.items if isinstance(item, ft.PopupMenuItem)}
    for key in (
        "agent_research_session_menu_rename",
        "agent_research_session_menu_pin",
        "agent_research_session_menu_archive",
    ):
        _invoke(items[key].on_click, SimpleNamespace(control=None))

    assert calls == {}


def test_create_session_dialog_forwards_title_and_actions() -> None:
    from ui.views.research_observer_session_list import build_create_session_dialog

    calls: dict[str, list[Any]] = {}
    dialog = build_create_session_dialog(
        _session_menu_state(new_session_title="草稿"),
        on_title_change=lambda text: calls.setdefault("title", []).append(text),
        on_confirm=lambda: calls.setdefault("confirm", []).append(None),
        on_cancel=lambda: calls.setdefault("cancel", []).append(None),
    )

    field = next(item for item in _walk(dialog) if isinstance(item, ft.TextField))
    assert field.value == "草稿"
    _invoke(field.on_change, SimpleNamespace(control=SimpleNamespace(value="新标题")))
    buttons = list(dialog.actions)
    assert len(buttons) == 2
    _invoke(buttons[0].on_click, SimpleNamespace(control=None))
    _invoke(buttons[1].on_click, SimpleNamespace(control=None))

    assert calls["title"] == ["新标题"]
    assert calls["cancel"] == [None]
    assert calls["confirm"] == [None]


def test_rename_session_dialog_forwards_text_and_actions() -> None:
    from ui.views.research_observer_session_list import build_rename_session_dialog

    calls: dict[str, list[Any]] = {}
    dialog = build_rename_session_dialog(
        _session_menu_state(rename_text="旧标题"),
        on_text_change=lambda text: calls.setdefault("text", []).append(text),
        on_confirm=lambda: calls.setdefault("confirm", []).append(None),
        on_cancel=lambda: calls.setdefault("cancel", []).append(None),
    )

    field = next(item for item in _walk(dialog) if isinstance(item, ft.TextField))
    assert field.value == "旧标题"
    _invoke(field.on_change, SimpleNamespace(control=SimpleNamespace(value="新标题")))
    buttons = list(dialog.actions)
    assert len(buttons) == 2
    _invoke(buttons[0].on_click, SimpleNamespace(control=None))
    _invoke(buttons[1].on_click, SimpleNamespace(control=None))

    assert calls["text"] == ["新标题"]
    assert calls["cancel"] == [None]
    assert calls["confirm"] == [None]


def test_all_sessions_dialog_renders_list_and_close_action() -> None:
    """B-1.4 管理对话框：复用会话列表并提供无障碍关闭动作。"""

    from ui.views.research_observer_session_list import build_all_sessions_dialog

    calls: dict[str, list[Any]] = {}
    dialog = build_all_sessions_dialog(
        _session_menu_state(sessions=(_session("s-1", "研究 A"), _session("s-2", "研究 B"))),
        on_close=lambda: calls.setdefault("close", []).append(None),
        on_open_session=lambda session_id: calls.setdefault("open", []).append(session_id),
        on_new_session_title=_noop_text,
        on_create_session=_noop,
        on_begin_rename=_noop_text,
        on_rename_text=_noop_text,
        on_commit_rename=_noop,
        on_cancel_rename=_noop,
        on_pin_session=_noop_text,
        on_archive_session=_noop_text,
    )

    assert cast(Any, dialog.title).value == I18n.get("agent_research_session_manage")
    assert len(dialog.actions) == 1
    _invoke(dialog.actions[0].on_click, SimpleNamespace(control=None))
    assert calls["close"] == [None]


def test_top_bar_renders_session_actions_menu() -> None:
    from tests.unit.ui.component_renderer import make_component, render_once
    from ui.views.research_observer_panel import _build_top_bar

    calls: dict[str, list[Any]] = {}
    container = render_once(
        make_component(
            lambda: _build_top_bar(
                _session_menu_state(),
                on_open_session=_noop_text,
                on_refresh=_noop,
                on_close=_noop,
                progress_expanded=False,
                on_toggle_progress=_noop,
                session_menu=_menu_handlers(calls),
            )
        )
    )

    assert any(isinstance(item, ft.PopupMenuButton) for item in _walk(container))


def test_panel_session_menu_opens_create_dialog_and_confirms() -> None:
    import inspect

    from tests.unit.ui.component_renderer import attach_fake_page, make_component, render_once
    from ui.views.research_observer_panel import ResearchObserverPanel

    calls: list[Any] = []
    required = {
        name: (lambda *_a, **_k: None)
        for name, parameter in inspect.signature(ResearchObserverPanel).parameters.items()
        if parameter.default is parameter.empty and name not in {"state", "slices"}
    }
    component = make_component(
        ResearchObserverPanel,
        **required,
        state=ResearchObserverState(available=True, session_id="s-1", sessions=(_session("s-1", "研究 A"),)),
        on_create_session=lambda: calls.append(None),
    )
    page = attach_fake_page(component)

    rendered = render_once(component)
    menu = next(item for item in _walk(rendered) if isinstance(item, ft.PopupMenuButton))
    menu_items = {item.key: item for item in menu.items if isinstance(item, ft.PopupMenuItem)}
    _invoke(menu_items["agent_research_session_menu_new"].on_click, SimpleNamespace(control=None))

    render_once(component)
    dialogs = [item for item in page._dialogs.controls if isinstance(item, ft.AlertDialog)]
    assert len(dialogs) == 1
    _invoke(dialogs[0].actions[1].on_click, SimpleNamespace(control=None))

    render_once(component)
    assert calls == [None]
    # use_dialog(None) 将上次 dialog 置为关闭（等待客户端 dismiss），不移除列表项。
    assert dialogs[0].open is False


def test_panel_session_menu_opens_all_sessions_manage_dialog() -> None:
    """B-1.4：顶栏 ⋯「全部会话」打开管理对话框，切换会话后关闭，不再回到对话 Tab。"""

    import inspect

    from tests.unit.ui.component_renderer import attach_fake_page, make_component, render_once
    from ui.views.research_observer_panel import ResearchObserverPanel

    opened: list[str] = []
    required = {
        name: (lambda *_a, **_k: None)
        for name, parameter in inspect.signature(ResearchObserverPanel).parameters.items()
        if parameter.default is parameter.empty and name not in {"state", "slices"}
    }
    component = make_component(
        ResearchObserverPanel,
        **required,
        state=ResearchObserverState(
            available=True,
            session_id="s-1",
            sessions=(_session("s-1", "研究 A"), _session("s-2", "研究 B")),
        ),
        on_open_session=lambda session_id: opened.append(session_id),
    )
    page = attach_fake_page(component)

    rendered = render_once(component)
    menu = next(item for item in _walk(rendered) if isinstance(item, ft.PopupMenuButton))
    menu_items = {item.key: item for item in menu.items if isinstance(item, ft.PopupMenuItem)}
    _invoke(menu_items["agent_research_session_menu_manage"].on_click, SimpleNamespace(control=None))

    render_once(component)
    dialogs = [item for item in page._dialogs.controls if isinstance(item, ft.AlertDialog)]
    assert len(dialogs) == 1
    dialog = dialogs[0]
    assert cast(Any, dialog.title).value == I18n.get("agent_research_session_manage")

    switch = _find_text_button(dialog.content, I18n.get("agent_research_session_switch"))
    _invoke(switch.on_click, SimpleNamespace(control=None))
    assert opened == ["s-2"]

    render_once(component)
    assert dialog.open is False
