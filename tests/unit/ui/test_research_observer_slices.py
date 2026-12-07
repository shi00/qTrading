"""F-12 分阶段：观察层按更新频率切分的可观察切片契约测试。"""

from __future__ import annotations

from decimal import Decimal
from inspect import signature
from typing import Any

import flet as ft
import pytest

from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects
from ui.viewmodels.research_observer_slices import (
    ARTIFACT_FIELDS,
    COMPOSER_FIELDS,
    EXECUTION_FIELDS,
    PANEL_EXCLUDED_FIELDS,
    STREAM_FIELDS,
    WORKBENCH_FIELDS,
    ResearchObserverSlice,
    all_state_fields,
)
from ui.viewmodels.research_observer_view_model import (
    CostUsageView,
    ResearchObserverState,
    ResearchObserverViewModel,
    SkillOption,
)
from ui.views.research_observer_panel import (
    ComposerSliceSection,
    StreamSliceSection,
    UsageSliceSection,
)

pytestmark = pytest.mark.unit


class _Counter:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, _state: object) -> None:
        self.calls += 1


def _counters(vm: ResearchObserverViewModel) -> dict[str, _Counter]:
    return {
        "stream": _Counter(),
        "composer": _Counter(),
        "execution": _Counter(),
        "artifact": _Counter(),
        "panel": _Counter(),
        "canonical": _Counter(),
    }


def _subscribe(vm: ResearchObserverViewModel, counters: dict[str, _Counter]) -> None:
    vm.stream_slice.subscribe(counters["stream"])
    vm.composer_slice.subscribe(counters["composer"])
    vm.execution_slice.subscribe(counters["execution"])
    vm.artifact_slice.subscribe(counters["artifact"])
    vm.slices.panel.subscribe(counters["panel"])
    vm.subscribe(counters["canonical"])


def test_stream_fragment_only_notifies_stream_slice() -> None:
    vm = ResearchObserverViewModel(None)
    counters = _counters(vm)
    _subscribe(vm, counters)

    vm.apply_stream_text("hello")

    assert counters["stream"].calls == 1
    assert counters["canonical"].calls == 1, "既有单 state 广播契约必须保持"
    for name in ("composer", "execution", "artifact", "panel"):
        assert counters[name].calls == 0, f"{name} 不应因流式片段重渲染"
    assert vm.stream_slice.state.stream_text == "hello"
    assert vm.slices.panel.state.stream_text == ""


def test_composer_text_only_notifies_composer_slice() -> None:
    vm = ResearchObserverViewModel(None)
    counters = _counters(vm)
    _subscribe(vm, counters)

    vm.set_composer_text("银行")

    assert counters["composer"].calls == 1
    assert counters["canonical"].calls == 1
    for name in ("stream", "execution", "artifact", "panel"):
        assert counters[name].calls == 0
    assert vm.composer_slice.state.composer_text == "银行"
    assert vm.slices.panel.state.composer_text == ""


def test_cost_updates_notify_cost_owners_but_not_stream_or_panel() -> None:
    vm = ResearchObserverViewModel(None)
    counters = _counters(vm)
    _subscribe(vm, counters)
    usage = CostUsageView(
        state="known",
        state_key="agent_research_cost_known",
        known_cny=Decimal("1.25"),
        reserved_cny=None,
        unpriced_attempts=0,
        truncated=False,
        read_error=None,
    )

    vm._set_state(usage_round=usage)

    assert counters["composer"].calls == 1
    assert counters["execution"].calls == 1
    assert counters["artifact"].calls == 1
    assert counters["stream"].calls == 0
    assert counters["panel"].calls == 0
    assert vm.composer_slice.state.usage_round == usage
    assert vm.execution_slice.state.usage_round == usage
    assert vm.artifact_slice.state.usage_round == usage


def test_execution_update_does_not_notify_stream_or_composer() -> None:
    vm = ResearchObserverViewModel(None)
    counters = _counters(vm)
    _subscribe(vm, counters)

    vm._set_state(selected_execution_id="e1")

    assert counters["execution"].calls == 1
    assert counters["stream"].calls == 0
    assert counters["composer"].calls == 0
    assert counters["panel"].calls == 1, "执行选择属于低频面板状态"


def test_no_change_does_not_notify_any_slice() -> None:
    vm = ResearchObserverViewModel(None)
    counters = _counters(vm)
    _subscribe(vm, counters)

    vm.set_composer_text("")

    for name in ("stream", "composer", "execution", "artifact", "panel"):
        assert counters[name].calls == 0, f"{name} 不应因无差异写入重渲染"


def test_slice_fields_partition_the_state_contract() -> None:
    all_fields = all_state_fields()
    declared = (
        STREAM_FIELDS | COMPOSER_FIELDS | EXECUTION_FIELDS | ARTIFACT_FIELDS | (all_fields - PANEL_EXCLUDED_FIELDS)
    )

    assert declared == all_fields
    for fields in (STREAM_FIELDS, COMPOSER_FIELDS, EXECUTION_FIELDS, ARTIFACT_FIELDS, WORKBENCH_FIELDS):
        assert fields <= all_fields
    assert all_fields >= PANEL_EXCLUDED_FIELDS


def test_workbench_slice_carries_candidates_and_config_facts() -> None:
    """工作台切片必须带计划/Skill/MCP 候选与模型/角色/费用（panel 切片已剔除这些字段）。"""

    vm = ResearchObserverViewModel(None)
    skill = SkillOption(skill_id="fundamental", version="1.0", display_name="基本面分析")

    vm._set_state(skill_options=(skill,), mcp_scope_options=(("mcp:news", "News Feed"),))

    workbench_state = vm.slices.workbench.state
    assert workbench_state.skill_options == (skill,)
    assert workbench_state.mcp_scope_options == (("mcp:news", "News Feed"),)
    assert vm.slices.panel.state.skill_options == ()
    assert vm.slices.panel.state.mcp_scope_options == ()


def test_workbench_slice_ignores_high_frequency_stream_updates() -> None:
    vm = ResearchObserverViewModel(None)
    counter = _Counter()
    vm.slices.workbench.subscribe(counter)

    vm.apply_stream_text("增量正文")

    assert counter.calls == 0
    assert vm.slices.workbench.state.stream_text == ""


def test_dispose_disposes_slices() -> None:
    vm = ResearchObserverViewModel(None)
    counter = _Counter()
    vm.composer_slice.subscribe(counter)

    vm.dispose()
    vm.set_composer_text("ignored")

    assert counter.calls == 0
    assert vm.composer_slice.disposed is True


def _walk(control: Any) -> list[Any]:
    items: list[Any] = [control]
    for attr in ("controls", "items"):
        children = getattr(control, attr, None)
        if isinstance(children, list | tuple):
            for child in children:
                items.extend(_walk(child))
    content = getattr(control, "content", None)
    if content is not None:
        items.extend(_walk(content))
    return items


def _component_kwargs(fn: Any, *, slice_vm: Any, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for name, parameter in signature(fn).parameters.items():
        if name == "slice_vm":
            continue
        if parameter.default is not parameter.empty:
            continue
        values[name] = lambda *_args, **_kwargs: None
    values.update(overrides or {})
    values["slice_vm"] = slice_vm
    return values


def test_composer_slice_section_renders_from_slice_state() -> None:
    state = ResearchObserverState(available=True, composer_available=True, composer_text="银行草稿")
    component = make_component(
        ComposerSliceSection,
        **_component_kwargs(
            ComposerSliceSection, slice_vm=ResearchObserverSlice(state), overrides={"options_expanded": False}
        ),
    )

    run_mount_effects(component)
    control = render_once(component)

    texts = [item.value for item in _walk(control) if isinstance(item, ft.Text)]
    assert "银行草稿" in texts or any(
        isinstance(item, ft.TextField) and item.value == "银行草稿" for item in _walk(control)
    )


def test_slice_update_is_noop_for_equal_snapshot() -> None:
    slice_vm = ResearchObserverSlice(ResearchObserverState(available=True))
    counter = _Counter()
    slice_vm.subscribe(counter)

    slice_vm.update(ResearchObserverState(available=True))

    assert counter.calls == 0


def test_stream_and_usage_slice_sections_render_their_slice() -> None:
    vm = ResearchObserverViewModel(None)
    vm.apply_stream_text("增量正文")
    vm._set_state(
        usage_round=CostUsageView(
            state="known",
            state_key="agent_research_cost_state_known",
            known_cny=Decimal("2.00"),
            reserved_cny=None,
            unpriced_attempts=0,
            truncated=False,
            read_error=None,
        )
    )
    stream_component = make_component(StreamSliceSection, vm.stream_slice)
    usage_component = make_component(UsageSliceSection, vm.execution_slice)

    run_mount_effects(stream_component)
    run_mount_effects(usage_component)

    stream_texts = [
        item.value for item in _walk(render_once(stream_component)) if isinstance(item, (ft.Text, ft.Markdown))
    ]
    usage_texts = [item.value for item in _walk(render_once(usage_component)) if isinstance(item, ft.Text)]
    assert any("增量正文" in (value or "") for value in stream_texts)
    assert any("2.00" in (value or "") for value in usage_texts)
