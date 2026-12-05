"""ui/components/slider_input.py 单元测试 (UX 3.2, 报告 04 D1 重写).

测试 SliderInput 声明式受控组件（@ft.component）的行为：
1. 渲染契约：label 有值/None、expand、disabled
2. fmt 格式化：默认/自定义、精度（0.035 不丢精度）
3. divisions 自动计算
4. slider 事件：snap + clamp + draft 状态同步
5. textfield 事件：submit/blur commit、非法/空回滚、同值不上抛
6. 受控语义：父级 value 变化经 use_effect 同步 draft（D1 核心）
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import flet as ft
import pytest

from tests.unit.ui.component_renderer import (
    make_component,
    render_once,
    run_mount_effects,
    run_render_effects,
)
from ui.components.slider_input import SliderInput, _default_fmt, _snap_to_step
from ui.i18n import I18n

pytestmark = pytest.mark.unit


def _find_control(root: Any, ctrl_type: type) -> Any | None:
    """在渲染树中查找第一个指定类型的控件。"""
    if isinstance(root, ctrl_type):
        return root
    if isinstance(root, ft.Control):
        for attr in ("controls", "content"):
            children = getattr(root, attr, None)
            if isinstance(children, list):
                for x in children:
                    found = _find_control(x, ctrl_type)
                    if found is not None:
                        return found
            elif children is not None:
                found = _find_control(children, ctrl_type)
                if found is not None:
                    return found
    return None


def _find_all(root: Any, ctrl_type: type) -> list:
    """在渲染树中查找所有指定类型的控件。"""
    found: list = []
    if isinstance(root, ctrl_type):
        found.append(root)
    if isinstance(root, ft.Control):
        for attr in ("controls", "content"):
            children = getattr(root, attr, None)
            if isinstance(children, list):
                for x in children:
                    found.extend(_find_all(x, ctrl_type))
            elif children is not None:
                found.extend(_find_all(children, ctrl_type))
    return found


def _mount(overrides: dict[str, Any] | None = None) -> tuple[Any, Any]:
    """创建并挂载 SliderInput 组件，返回 (component, 首次渲染控件树)。

    声明式范式下事件 handler 闭包捕获渲染时的 state；事件触发 set_draft 后
    必须重新 render_once 才能让新 draft 反映到控件树。
    """
    component = make_component(SliderInput, **({} if overrides is None else overrides))
    run_mount_effects(component)
    result = render_once(component)
    return component, result


def _rerender(component: Any) -> Any:
    """重新渲染组件，返回最新控件树（事件后断言的必经步骤）。"""
    return render_once(component)


def _make_event(value: Any) -> MagicMock:
    """构造带 ``e.control.value`` 的 ControlEvent mock（handler 经 get_control_value 读取）。"""
    e = MagicMock()
    e.control.value = value
    return e


def _invoke(handler: Any, *args: Any) -> None:
    """调用 Flet event handler (pyright safe)。

    Flet 控件事件属性为 Optional[Callable]，且 stub 声明 0 参但运行时注入
    ControlEvent；此 helper 用 Any 参数绕过 reportOptionalCall 与 reportCallIssue。
    """
    handler(*args)


class TestSliderInputRender:
    """SliderInput 渲染契约测试。"""

    def test_renders_column_with_label(
        self,
        mock_app_colors_state,
    ) -> None:
        """label 有值 → Column 包含 Text + Row(Slider + TextField)。"""
        _, result = _mount({"label": "止损率", "value": 5.0})

        assert isinstance(result, ft.Column)
        texts = _find_all(result, ft.Text)
        assert any(t.value == "止损率" for t in texts)
        assert len(_find_all(result, ft.Slider)) == 1
        assert len(_find_all(result, ft.TextField)) == 1

    def test_renders_column_without_label(
        self,
        mock_app_colors_state,
    ) -> None:
        """label=None → Column 仅包含 Row(Slider + TextField)，无 Text。"""
        _, result = _mount({"label": None, "value": 5.0})

        assert isinstance(result, ft.Column)
        texts = _find_all(result, ft.Text)
        assert len(texts) == 0
        assert len(_find_all(result, ft.Slider)) == 1
        assert len(_find_all(result, ft.TextField)) == 1

    def test_expand_true_sets_column_expand(
        self,
        mock_app_colors_state,
    ) -> None:
        """expand=True → Column.expand=True。"""
        _, result = _mount({"value": 5.0, "expand": True})

        assert result.expand is True

    def test_expand_false_default(
        self,
        mock_app_colors_state,
    ) -> None:
        """expand 默认 False → Column.expand 未设置或 False。"""
        _, result = _mount({"value": 5.0})

        assert not result.expand

    def test_disabled_propagates_to_slider_and_textfield(
        self,
        mock_app_colors_state,
    ) -> None:
        """disabled=True → Slider 与 TextField 同步禁用。"""
        _, result = _mount({"value": 5.0, "disabled": True})

        slider = _find_control(result, ft.Slider)
        text_field = _find_control(result, ft.TextField)
        assert slider.disabled is True
        assert text_field.disabled is True

    def test_disabled_false_default(
        self,
        mock_app_colors_state,
    ) -> None:
        """disabled 默认 False → Slider 与 TextField 均可编辑。"""
        _, result = _mount({"value": 5.0})

        slider = _find_control(result, ft.Slider)
        text_field = _find_control(result, ft.TextField)
        assert slider.disabled is False
        assert text_field.disabled is False

    def test_width_propagates_to_column(
        self,
        mock_app_colors_state,
    ) -> None:
        """width 显式传入 → Column.width。"""
        _, result = _mount({"value": 5.0, "width": 200})

        assert result.width == 200


class TestSliderInputAccessibleName:
    """F08 无障碍语义名称：TextField/Slider tooltip 语义关联测试。"""

    def test_accessible_name_sets_tooltip_on_both_controls(
        self,
        mock_app_colors_state,
    ) -> None:
        """accessible_name → TextField 与 Slider 的 tooltip 均为语义名称（嵌入场景）。"""
        _, result = _mount({"value": 5.0, "label": None, "accessible_name": "佣金率"})

        slider = _find_control(result, ft.Slider)
        text_field = _find_control(result, ft.TextField)
        assert slider.tooltip == "佣金率"
        assert text_field.tooltip == "佣金率"

    def test_accessible_name_overrides_label_for_tooltip(
        self,
        mock_app_colors_state,
    ) -> None:
        """accessible_name 与 label 同时提供 → tooltip 取 accessible_name（语义名称可与视觉标题不同）。"""
        _, result = _mount({"value": 5.0, "label": "止损率", "accessible_name": "止损率（百分比）"})

        assert _find_control(result, ft.TextField).tooltip == "止损率（百分比）"

    def test_label_falls_back_as_semantic_name(
        self,
        mock_app_colors_state,
    ) -> None:
        """仅提供 label（无 accessible_name）→ tooltip 回退到 label（顶部标题场景）。"""
        _, result = _mount({"value": 5.0, "label": "止损率"})

        assert _find_control(result, ft.TextField).tooltip == "止损率"
        assert _find_control(result, ft.Slider).tooltip == "止损率"

    def test_no_name_no_tooltip(
        self,
        mock_app_colors_state,
    ) -> None:
        """label 与 accessible_name 均为 None → tooltip 不设置（调用方违反契约由扫描器拦截）。"""
        _, result = _mount({"value": 5.0, "label": None, "accessible_name": None})

        assert _find_control(result, ft.TextField).tooltip is None
        assert _find_control(result, ft.Slider).tooltip is None

    def test_accessible_name_does_not_render_visual_text(
        self,
        mock_app_colors_state,
    ) -> None:
        """accessible_name 不产生额外视觉 Text（不把标题重复显示两遍）。"""
        _, result = _mount({"value": 5.0, "label": None, "accessible_name": "佣金率"})

        texts = _find_all(result, ft.Text)
        assert all(t.value != "佣金率" for t in texts)


class TestSliderInputFormat:
    """SliderInput fmt 格式化测试。"""

    def test_default_fmt_integer_value(
        self,
        mock_app_colors_state,
    ) -> None:
        """默认 fmt：整数值显示为 int。"""
        _, result = _mount({"value": 5.0})

        text_field = _find_control(result, ft.TextField)
        assert text_field.value == "5"

    def test_default_fmt_float_value(
        self,
        mock_app_colors_state,
    ) -> None:
        """默认 fmt：小数去除尾随 0。"""
        _, result = _mount({"value": 3.5})

        text_field = _find_control(result, ft.TextField)
        assert text_field.value == "3.5"

    def test_unit_suffix_rendered_outside_editable_text(
        self,
        mock_app_colors_state,
    ) -> None:
        """单位后缀独立展示：输入框只含裸数值，单位作为 suffix；Slider 标签同样带单位。"""
        _, result = _mount({"value": 3.0, "unit_suffix": "‱"})

        text_field = _find_control(result, ft.TextField)
        assert text_field.value == "3"
        assert text_field.suffix is not None
        assert text_field.suffix.value == "‱"
        assert _find_control(result, ft.Slider).label == "{value}‱"

    def test_default_fmt_small_decimal_precision(
        self,
        mock_app_colors_state,
    ) -> None:
        """默认 fmt：小数值保留完整精度（0.035 → "0.035"，修复 UX-2.2 精度丢失）。"""
        _, result = _mount({"value": 0.035})

        text_field = _find_control(result, ft.TextField)
        assert text_field.value == "0.035"

    def test_default_fmt_strips_trailing_zeros(
        self,
        mock_app_colors_state,
    ) -> None:
        """默认 fmt：去除无意义尾随 0（契约：值已由 _snap_to_step round 到 10 位）。"""
        assert _default_fmt(3.5) == "3.5"
        assert _default_fmt(0.0350) == "0.035"
        assert _default_fmt(5.0) == "5"


class TestSliderInputDivisions:
    """SliderInput divisions 自动计算测试。"""

    def test_divisions_explicit(
        self,
        mock_app_colors_state,
    ) -> None:
        """divisions 显式传入 → 直接使用。"""
        component = make_component(
            SliderInput,
            value=5.0,
            min_val=0,
            max_val=100,
            step=1.0,
            divisions=10,
        )
        run_mount_effects(component)
        result = render_once(component)

        slider = _find_control(result, ft.Slider)
        assert slider.divisions == 10

    def test_divisions_auto_calculated(
        self,
        mock_app_colors_state,
    ) -> None:
        """divisions=None → 由 (max-min)/step 自动计算。"""
        component = make_component(
            SliderInput,
            value=5.0,
            min_val=0,
            max_val=100,
            step=10.0,
            divisions=None,
        )
        run_mount_effects(component)
        result = render_once(component)

        slider = _find_control(result, ft.Slider)
        assert slider.divisions == 10


class TestSliderInputOnChange:
    """SliderInput slider 事件测试（snap + clamp + 拖动中局部状态 + 松手提交）。"""

    def test_slider_drag_updates_draft_and_commits_once_on_end(
        self,
        mock_app_colors_state,
    ) -> None:
        """连续 20 次 on_change + 1 次 on_change_end → 父回调仅 1 次，拖动中文本实时显示。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=0.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        slider = _find_control(result, ft.Slider)

        for step_index in range(1, 21):
            _invoke(slider.on_change, _make_event(step_index * 5.0))

        callback.assert_not_called()

        # 拖动中仅本组件重渲染：文本与 Slider 均已显示最后一档 snap 后的值
        dragging_result = _rerender(component)
        assert _find_control(dragging_result, ft.TextField).value == "100"
        assert _find_control(dragging_result, ft.Slider).value == 100.0

        _invoke(slider.on_change_end, _make_event(100.0))

        callback.assert_called_once_with(100.0)

    def test_slider_on_change_end_clamped_to_max(
        self,
        mock_app_colors_state,
    ) -> None:
        """松手值超过 max → 仅松手时上抛 clamp 后的 max。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=0.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        slider = _find_control(result, ft.Slider)

        _invoke(slider.on_change, _make_event(150.0))
        callback.assert_not_called()
        _invoke(slider.on_change_end, _make_event(150.0))

        callback.assert_called_once_with(100.0)

    def test_slider_on_change_end_clamped_to_min(
        self,
        mock_app_colors_state,
    ) -> None:
        """松手值低于 min → 仅松手时上抛 clamp 后的 min。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=50.0,
            min_val=10,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        slider = _find_control(result, ft.Slider)

        _invoke(slider.on_change, _make_event(-5.0))
        callback.assert_not_called()
        _invoke(slider.on_change_end, _make_event(-5.0))

        callback.assert_called_once_with(10.0)

    def test_slider_change_end_without_value_change_does_not_commit(
        self,
        mock_app_colors_state,
    ) -> None:
        """点击轨道但值未变化（松手值等于父 value）→ 不上抛。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=50.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        slider = _find_control(result, ft.Slider)

        _invoke(slider.on_change, _make_event(50.0))
        _invoke(slider.on_change_end, _make_event(50.0))

        callback.assert_not_called()

    def test_commit_on_drag_true_calls_parent_immediately(
        self,
        mock_app_colors_state,
    ) -> None:
        """commit_on_drag=True → 每次 on_change 即时上抛，on_change_end 不重复提交。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=0.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=callback,
            commit_on_drag=True,
        )
        run_mount_effects(component)
        result = render_once(component)
        slider = _find_control(result, ft.Slider)

        _invoke(slider.on_change, _make_event(55.0))
        _invoke(slider.on_change, _make_event(75.0))
        _invoke(slider.on_change_end, _make_event(75.0))

        assert [c.args[0] for c in callback.call_args_list] == [60.0, 80.0]

    def test_slider_on_change_no_callback_when_none(
        self,
        mock_app_colors_state,
    ) -> None:
        """on_change=None → 拖动与松手均不抛异常。"""
        component = make_component(
            SliderInput,
            value=50.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=None,
        )
        run_mount_effects(component)
        result = render_once(component)
        slider = _find_control(result, ft.Slider)

        _invoke(slider.on_change, _make_event(55.0))
        _invoke(slider.on_change_end, _make_event(55.0))


class TestSliderInputTextInput:
    """SliderInput TextField 输入测试。"""

    def test_text_submit_triggers_on_change(
        self,
        mock_app_colors_state,
    ) -> None:
        """textfield submit → 解析 + snap + on_change，draft 同步。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=0.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        text_field = _find_control(result, ft.TextField)

        _invoke(text_field.on_submit, _make_event("55"))

        callback.assert_called_once_with(60.0)
        assert _find_control(_rerender(component), ft.TextField).value == "60"

    def test_text_blur_triggers_on_change(
        self,
        mock_app_colors_state,
    ) -> None:
        """textfield blur → 解析 + snap + on_change。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=0.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        text_field = _find_control(result, ft.TextField)

        _invoke(text_field.on_blur, _make_event("26"))

        callback.assert_called_once_with(30.0)

    def test_invalid_text_input_keeps_text_with_visible_error(
        self,
        mock_app_colors_state,
    ) -> None:
        """非法输入 → 不触发 on_change；保留用户文本并显示错误（不静默还原）。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=50.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        text_field = _find_control(result, ft.TextField)

        _invoke(text_field.on_blur, _make_event("abc"))

        callback.assert_not_called()
        rerendered = _find_control(_rerender(component), ft.TextField)
        assert rerendered.value == "abc"
        assert rerendered.error == I18n.get("screener_param_invalid")

    def test_empty_text_input_keeps_empty_with_visible_error(
        self,
        mock_app_colors_state,
    ) -> None:
        """空输入 → 不触发 on_change；保持空文本并显示错误（不静默还原）。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=50.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        text_field = _find_control(result, ft.TextField)

        _invoke(text_field.on_blur, _make_event(""))

        callback.assert_not_called()
        rerendered = _find_control(_rerender(component), ft.TextField)
        assert rerendered.value == ""
        assert rerendered.error == I18n.get("screener_param_invalid")

    def test_text_input_same_value_no_callback(
        self,
        mock_app_colors_state,
    ) -> None:
        """输入与当前 value 相同 → 不触发 on_change。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=50.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        text_field = _find_control(result, ft.TextField)

        _invoke(text_field.on_blur, _make_event("50"))

        callback.assert_not_called()

    def test_text_input_negative_below_min_clamped(
        self,
        mock_app_colors_state,
    ) -> None:
        """输入超出 [min, max] → 解析后 clamp + snap，上抛边界值。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=50.0,
            min_val=10,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        text_field = _find_control(result, ft.TextField)

        _invoke(text_field.on_blur, _make_event("5"))

        callback.assert_called_once_with(10.0)

    def test_text_input_non_divisible_step_never_emits_out_of_range(
        self,
        mock_app_colors_state,
    ) -> None:
        """回归 C1：step 不整除区间时不得把越界网格点（1.2）上抛给父级。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=0.0,
            min_val=0,
            max_val=1,
            step=0.6,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        text_field = _find_control(result, ft.TextField)

        _invoke(text_field.on_blur, _make_event("1"))

        callback.assert_called_once_with(1.0)
        assert _find_control(_rerender(component), ft.TextField).value == "1"

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "infinity", "NaN"])
    def test_non_finite_text_input_keeps_text_with_visible_error(
        self,
        mock_app_colors_state,
        raw: str,
    ) -> None:
        """非有限输入（nan/±inf）→ float() 可解析但不上抛；保留文本并显示错误。

        回归：NaN 经 _snap_to_step 与 min/max 比较恒 False 会意外收敛到
        max_val 并上抛（静默写入边界极值），须与 "abc" 同口径拒绝。
        """
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=50.0,
            min_val=0,
            max_val=100,
            step=10.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        text_field = _find_control(result, ft.TextField)

        _invoke(text_field.on_blur, _make_event(raw))

        callback.assert_not_called()
        rerendered = _find_control(_rerender(component), ft.TextField)
        assert rerendered.value == raw
        assert rerendered.error == I18n.get("screener_param_invalid")


class TestSliderInputUnitAndValidation:
    """D18-003：单位后缀编辑、零值、越界/非法输入的可见反馈。"""

    @pytest.mark.parametrize(
        ("raw", "unit_suffix", "value", "max_val", "step", "expected", "draft"),
        [
            ("4‱", "‱", 3.0, 10.0, 1.0, 4.0, "4"),
            ("1.0‰", "‰", 0.5, 2.0, 0.5, 1.0, "1"),
            ("7 bps", " bps", 5.0, 20.0, 1.0, 7.0, "7"),
            ("7bps", " bps", 5.0, 20.0, 1.0, 7.0, "7"),
            ("4", "‱", 3.0, 10.0, 1.0, 4.0, "4"),
        ],
    )
    def test_unit_suffixed_or_bare_number_commits(
        self,
        mock_app_colors_state,
        raw: str,
        unit_suffix: str,
        value: float,
        max_val: float,
        step: float,
        expected: float,
        draft: str,
    ) -> None:
        """保留后缀或粘贴裸数值均可提交；提交后输入框回到裸数值且无错误。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=value,
            min_val=0,
            max_val=max_val,
            step=step,
            unit_suffix=unit_suffix,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)
        text_field = _find_control(result, ft.TextField)

        _invoke(text_field.on_blur, _make_event(raw))

        callback.assert_called_once_with(expected)
        rerendered = _find_control(_rerender(component), ft.TextField)
        assert rerendered.value == draft
        assert rerendered.error is None

    def test_zero_value_commits_and_is_not_reverted(
        self,
        mock_app_colors_state,
    ) -> None:
        """输入 0 → 提交 0（0 是合法值，不回退为当前值）。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=3.0,
            min_val=0,
            max_val=10,
            step=1.0,
            unit_suffix="‱",
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)

        _invoke(_find_control(result, ft.TextField).on_blur, _make_event("0"))

        callback.assert_called_once_with(0.0)
        rerendered = _find_control(_rerender(component), ft.TextField)
        assert rerendered.value == "0"
        assert rerendered.error is None

    def test_out_of_range_clamps_and_shows_range_error(
        self,
        mock_app_colors_state,
    ) -> None:
        """越界输入 → clamp 到边界后提交，同时显示范围错误（不静默夹取）。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=3.0,
            min_val=0,
            max_val=10,
            step=1.0,
            unit_suffix="‱",
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)

        _invoke(_find_control(result, ft.TextField).on_blur, _make_event("11‱"))

        callback.assert_called_once_with(10.0)
        rerendered = _find_control(_rerender(component), ft.TextField)
        assert rerendered.value == "10"
        assert rerendered.error == I18n.get("sys_err_out_of_range_fmt", min="0", max="10")

    def test_negative_below_min_clamps_and_shows_range_error(
        self,
        mock_app_colors_state,
    ) -> None:
        """负值低于 min → clamp 到 min，并显示范围错误。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=50.0,
            min_val=0,
            max_val=100,
            step=1.0,
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)

        _invoke(_find_control(result, ft.TextField).on_blur, _make_event("-1"))

        callback.assert_called_once_with(0.0)
        rerendered = _find_control(_rerender(component), ft.TextField)
        assert rerendered.value == "0"
        assert rerendered.error == I18n.get("sys_err_out_of_range_fmt", min="0", max="100")

    @pytest.mark.parametrize("raw", ["1,000", "bps", "7 MB"])
    def test_unparseable_or_foreign_unit_text_preserved_with_error(
        self,
        mock_app_colors_state,
        raw: str,
    ) -> None:
        """逗号分隔/仅单位/未知单位均不提交，保留文本并显示错误（不猜格式化逆运算）。"""
        callback = MagicMock()
        component = make_component(
            SliderInput,
            value=5.0,
            min_val=0,
            max_val=20,
            step=1.0,
            unit_suffix=" bps",
            on_change=callback,
        )
        run_mount_effects(component)
        result = render_once(component)

        _invoke(_find_control(result, ft.TextField).on_blur, _make_event(raw))

        callback.assert_not_called()
        rerendered = _find_control(_rerender(component), ft.TextField)
        assert rerendered.value == raw
        assert rerendered.error == I18n.get("screener_param_invalid")

    def test_parent_value_change_clears_validation_error(
        self,
        mock_app_colors_state,
    ) -> None:
        """父级 value 变化（rAF/effect 同步）→ draft 更新且错误清除。"""
        component = make_component(SliderInput, value=5.0, min_val=0, max_val=20, step=1.0)
        run_mount_effects(component)
        result = render_once(component)
        _invoke(_find_control(result, ft.TextField).on_blur, _make_event("abc"))

        component.kwargs["value"] = 10.0  # type: ignore[index]  # 测试模拟父级 props 变化
        run_render_effects(component)
        rerendered = _find_control(render_once(component), ft.TextField)

        assert rerendered.value == "10"
        assert rerendered.error is None


class TestSliderInputControlledSync:
    """D1 受控语义：父级 value 驱动 draft（use_effect deps 同步）。"""

    def test_parent_value_change_syncs_draft(
        self,
        mock_app_colors_state,
    ) -> None:
        """父级 value 变化 → use_effect 检测到 deps 变化 → draft 同步为受控值。"""
        component = make_component(SliderInput, value=5.0)
        run_mount_effects(component)
        result = render_once(component)
        assert _find_control(result, ft.TextField).value == "5"

        # 模拟父级以新 value 重渲染：use_effect deps 检测 → set_draft(格式化新值)
        component.kwargs["value"] = 10.0  # type: ignore[index]  [reason: 测试模拟父级 props 变化, 组件 kwargs 为 dict[str, Any] 但 make_component 泛型未暴露 mutable 更新接口]
        run_render_effects(component)
        result = render_once(component)

        assert _find_control(result, ft.TextField).value == "10"
        assert _find_control(result, ft.Slider).value == 10.0

    def test_parent_value_unchanged_no_draft_reset(
        self,
        mock_app_colors_state,
    ) -> None:
        """value 未变时 use_effect 不重跑：编辑中的 draft 不被覆盖。"""
        component = make_component(SliderInput, value=5.0)
        run_mount_effects(component)

        # 用户在 TextField 中输入中间值（未 commit），draft 变为 "7"
        result = render_once(component)
        text_field = _find_control(result, ft.TextField)
        _invoke(text_field.on_change, _make_event("7"))

        # 父级用相同 value 重渲染 → deps 未变 → 不 set_draft，编辑中草稿保留
        run_render_effects(component)
        result = render_once(component)
        assert _find_control(result, ft.TextField).value == "7"


class TestSnapToStepEdgeCases:
    """_snap_to_step 边界分支补强（L32 step<=0 防御分支 + 越界夹紧）。"""

    def test_step_zero_returns_clamped_value(self):
        """step<=0 → 返回 clamp 后的值（不做 snap）。"""

        # step=0 → 不 snap，仅 clamp
        assert _snap_to_step(55, 0, 100, 0) == 55
        # step 负数 → 同样不 snap
        assert _snap_to_step(55, 0, 100, -1) == 55
        # clamp 仍然生效
        assert _snap_to_step(150, 0, 100, 0) == 100
        assert _snap_to_step(-10, 0, 100, 0) == 0

    def test_non_divisible_step_snaps_max_endpoint_back_into_range(self):
        """step 不整除区间：max 端点的最近网格点越界 → 端点优先，返回 max。

        min=0, max=1, step=0.6：输入 1 → 网格点 2*0.6=1.2（越界），须返回 1。
        """
        assert _snap_to_step(1, 0, 1, 0.6) == 1
        assert _snap_to_step(3, 2, 3, 0.6) == 3
        # 略低于 max 但最近网格点仍越界（0.9 → round(1.5)=2 → 1.2）
        assert _snap_to_step(0.9, 0, 1, 0.6) == 1

    def test_non_divisible_step_negative_range(self):
        """负数区间：越界网格点同样夹紧回 max 端点，区间内网格点保持不变。"""
        assert _snap_to_step(0, -1, 0, 0.6) == 0
        assert _snap_to_step(-10, -100, -10, 0.6) == -10
        # 区间内正常 snap（-0.4 → (-0.4+1)/0.6=1 → -0.4）
        assert _snap_to_step(-0.4, -1, 0, 0.6) == -0.4

    def test_min_endpoint_returns_min(self):
        """min 端点：低于 min 或恰为 min 均返回 min（不做负向偏移）。"""
        assert _snap_to_step(2, 2, 3, 0.6) == 2
        assert _snap_to_step(1, 2, 3, 0.6) == 2

    def test_step_larger_than_range_stays_in_range(self):
        """step 大于区间：最近网格点只有 min，结果仍须落在 [min, max]。"""
        assert _snap_to_step(1, 0, 1, 5) == 0
        assert _snap_to_step(0.5, 0, 1, 5) == 0

    def test_endpoint_floating_point_noise(self):
        """端点浮点噪声（0.1+0.2）→ round(...,10) 修正后等于精确端点。"""
        assert _snap_to_step(0.1 + 0.2, 0, 0.3, 0.1) == 0.3
        assert _snap_to_step(0.30000000000000004, 0, 0.3, 0.1) == 0.3

    def test_snap_keeps_round_precision_for_small_step(self):
        """小步长精度：0.035 网格点经 round(...,10) 返回精确 0.105，不被夹紧漂移。"""
        assert _snap_to_step(0.1, 0, 1, 0.035) == 0.105
        assert _snap_to_step(0.105, 0, 1, 0.035) == 0.105

    @pytest.mark.parametrize(
        ("value", "min_val", "max_val", "step"),
        [
            (1.0, 0, 1, 0.6),
            (0.9999999, 0, 1, 0.3),
            (-0.0001, 0, 1, 0.3),
            (0.3, 0, 0.3, 0.1),
            (1.2, 0, 1, 0.6),
            (5.0, -5, 5, 0.7),
            (-5.0, -5, 5, 0.7),
            (100, 0, 10, 3),
            (1, 0, 1, 5),
            (0.035, 0, 0.1, 0.035),
        ],
    )
    def test_result_always_within_range(
        self,
        value: float,
        min_val: float,
        max_val: float,
        step: float,
    ):
        """不变量：任意输入下返回值恒在 [min_val, max_val] 且不超过 10 位小数。"""
        result = _snap_to_step(value, min_val, max_val, step)

        assert min_val <= result <= max_val
        assert result == round(result, 10)
