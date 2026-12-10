"""ModelConnectionForm 组件运行时测试 (S5 双入口, reviews/模型统一.md §11.2/§11.3)。

覆盖契约 (R19)：
- 契约守卫：@ft.component / use_viewmodel(vm=) 外部 VM 模式 / ft.context.page / 签名默认值
- adapter_kind 条件字段：litellm_chat 显 provider/model/api_base/凭据；
  gguf_chat 显对话文件；gguf_sentiment 显编码器/head/tokenizer 三路径
- 分类费用型（encoder_input_tokens）只显 encoder 输入价；llm_tokens 显输入/输出价
- enable_enter_submit 控制字段 on_submit（False 不提交）
- show_internal_save 控制内部保存按钮是否渲染
- 凭据初始为空（不回显）；空输入只 update_credential，不触发显式清除
- FilePicker 注册（mount）/ cleanup（unmount）各一次
- 字段事件 → vm 命令
- 模块级 _select_file 纯函数（正常 / 取消 / 异常）

风格参照 test_local_model_config_panel.py（component_renderer 基础设施 + _walk_controls）。
"""

import asyncio
import contextlib
import inspect
import logging
from typing import Any, cast
from unittest.mock import MagicMock, patch

import flet as ft
import pytest
from flet.components.component import Component

from tests.unit.ui.component_renderer import (
    FakePage,
    make_component,
    render_once,
    run_mount_effects,
    run_render_effects,
    run_unmount_effects,
)
from ui.components.config_panels import model_connection_form as form_module
from ui.components.config_panels.model_connection_form import (
    ModelConnectionForm,
    _select_file,
    render_message,
)
from ui.viewmodels import Message
from ui.viewmodels.model_connections_view_model import (
    ADAPTER_GGUF_CHAT,
    ADAPTER_GGUF_SENTIMENT,
    ADAPTER_LITELLM,
    ModelConnectionDraft,
    ModelConnectionsState,
)
from utils.llm_providers import AZURE_DEFAULT_API_VERSION

pytestmark = pytest.mark.unit

# --- 字段 label / i18n key（与组件模块常量对齐） ---
LABEL_NAME = "model_connection_field_name"
LABEL_ADAPTER = "model_connection_field_adapter"
LABEL_ENABLED = "model_connection_field_enabled"
LABEL_PROVIDER = "model_connection_field_provider"
LABEL_MODEL = "model_connection_field_model"
LABEL_API_BASE = "model_connection_field_api_base"
LABEL_CREDENTIAL = "model_connection_field_credential"
LABEL_TIMEOUT = "model_connection_field_timeout"
LABEL_CONCURRENCY = "model_connection_field_concurrency"
LABEL_INPUT_PRICE = "model_connection_field_input_price"
LABEL_OUTPUT_PRICE = "model_connection_field_output_price"
LABEL_ENCODER_PRICE = "model_connection_field_encoder_price"
LABEL_DIALOG_PATH = "model_connection_field_dialog_model_path"
LABEL_ENCODER_PATH = "model_connection_field_encoder_model_path"
LABEL_HEAD_PATH = "model_connection_field_head_path"
LABEL_TOKENIZER_PATH = "model_connection_field_tokenizer_path"
LABEL_THINKING_EFFORT = "model_connection_field_thinking_effort"
LABEL_THINKING_SUMMARY = "model_connection_field_thinking_summary"
LABEL_IMAGE_INPUT = "model_connection_field_supports_image_input"
LABEL_IMAGE_TYPES = "model_connection_field_image_media_types"
LABEL_CONTEXT_WINDOW = "model_connection_field_context_window"
LABEL_MODEL_CATALOG = "model_connection_field_model_catalog"
LABEL_API_VERSION = "model_connection_field_api_version"
LABEL_CACHE_READ_PRICE = "model_connection_field_cache_read_price"
LABEL_CACHE_WRITE_PRICE = "model_connection_field_cache_write_price"
LABEL_FX_TO_CNY = "model_connection_field_fx_to_cny"

_VM_COMMANDS = (
    "update_adapter_kind",
    "update_enabled",
    "update_name",
    "update_provider",
    "update_model",
    "update_api_base",
    "update_billing_mode",
    "update_billing_unit",
    "update_credential",
    "update_credential_cleared",
    "update_timeout_seconds",
    "update_concurrency_limit",
    "update_context_window",
    "update_thinking_effort",
    "update_thinking_summary",
    "update_supports_image_input",
    "update_image_media_types",
    "update_input_price",
    "update_output_price",
    "update_encoder_price",
    "update_cache_read_price",
    "update_cache_write_price",
    "update_fx_to_cny",
    "update_api_version",
    "update_dialog_model_path",
    "update_encoder_model_path",
    "update_head_path",
    "update_tokenizer_path",
    "set_editor_step",
    "save",
    "test",
    "dispose",
    "ensure_catalog_loaded",
    "select_catalog_model",
    "import_catalog_pricing",
)


def _invoke(handler: Any, *args: Any) -> None:
    """调用 Flet event handler（绕过 pyright 的 Optional/0 参 stub 限制）。"""
    handler(*args)


def _make_event(value: Any = None) -> MagicMock:
    e = MagicMock()
    e.control.value = value
    return e


def _walk_controls(root: Any) -> list[Any]:
    if root is None:
        return []
    if isinstance(root, Component):
        return _walk_controls(render_once(root))
    if not isinstance(root, ft.Control):
        return []
    result: list[Any] = [root]
    for attr in ("controls", "items", "tabs"):
        children = getattr(root, attr, None)
        if isinstance(children, list):
            for child in children:
                if child is not None:
                    result.extend(_walk_controls(child))
    content_attr = getattr(root, "content", None)
    if isinstance(content_attr, (ft.Control, Component)):
        result.extend(_walk_controls(content_attr))
    return result


def _find_text_field(root: Any, label: str) -> ft.TextField | None:
    for ctrl in _walk_controls(root):
        if isinstance(ctrl, ft.TextField) and getattr(ctrl, "label", None) == label:
            return ctrl
    return None


def _find_switch(root: Any, label: str) -> ft.Switch | None:
    for ctrl in _walk_controls(root):
        if isinstance(ctrl, ft.Switch) and getattr(ctrl, "label", None) == label:
            return ctrl
    return None


def _find_dropdown(root: Any, label: str) -> ft.Dropdown | None:
    for ctrl in _walk_controls(root):
        if isinstance(ctrl, ft.Dropdown) and getattr(ctrl, "label", None) == label:
            return ctrl
    return None


def _find_radio_group(root: Any) -> ft.RadioGroup | None:
    for ctrl in _walk_controls(root):
        if isinstance(ctrl, ft.RadioGroup):
            return ctrl
    return None


def _find_buttons(root: Any, icon: Any) -> list[ft.Button]:
    return [c for c in _walk_controls(root) if isinstance(c, ft.Button) and getattr(c, "icon", None) == icon]


def _text_field_labels(root: Any) -> set[str]:
    """收集渲染树中所有 TextField 的字符串 label（i18n key）。"""
    labels: set[str] = set()
    for c in _walk_controls(root):
        if isinstance(c, ft.TextField) and isinstance(c.label, str):
            labels.add(c.label)
    return labels


def _require_text_field(root: Any, label: str) -> ft.TextField:
    ctrl = _find_text_field(root, label)
    assert ctrl is not None, f"缺少 TextField: {label}"
    return ctrl


def _require_switch(root: Any, label: str) -> ft.Switch:
    ctrl = _find_switch(root, label)
    assert ctrl is not None, f"缺少 Switch: {label}"
    return ctrl


def _require_dropdown(root: Any, label: str) -> ft.Dropdown:
    ctrl = _find_dropdown(root, label)
    assert ctrl is not None, f"缺少 Dropdown: {label}"
    return ctrl


def _require_radio_group(root: Any) -> ft.RadioGroup:
    ctrl = _find_radio_group(root)
    assert ctrl is not None, "缺少 RadioGroup"
    return ctrl


def _async_return(value: Any) -> Any:
    async def _ret() -> Any:
        return value

    return _ret()


class _FakeModelConnectionsVM:
    """模拟 ModelConnectionsViewModel（满足 use_viewmodel(vm=) 外部 VM 模式契约）。"""

    def __init__(self, state: ModelConnectionsState | None = None) -> None:
        self._state = state if state is not None else ModelConnectionsState()
        self._subscribers: list[Any] = []
        for name in _VM_COMMANDS:
            setattr(self, name, MagicMock())

    @property
    def state(self) -> ModelConnectionsState:
        return self._state

    def subscribe(self, callback: Any) -> Any:
        self._subscribers.append(callback)

        def _unsub() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsub

    def dispose(self) -> None:
        self._subscribers.clear()


def _render_form(
    state: ModelConnectionsState | None = None,
    *,
    editor_step: int = 1,
    compact: bool = False,
    enable_enter_submit: bool = True,
    show_internal_save: bool = False,
    page: FakePage | None = None,
) -> tuple[_FakeModelConnectionsVM, FakePage, Any, Any]:
    """渲染 ModelConnectionForm，返回 (vm, page, result, component)。"""
    vm = _FakeModelConnectionsVM(state=state)
    if page is None:
        page = FakePage()
    page.run_task = MagicMock()  # type: ignore[reportAttributeAccessIssue]  # reason: FakePage 不定义 run_task, 测试注入

    with contextlib.ExitStack() as stack:
        mock_i18n = stack.enter_context(patch.object(form_module, "I18n"))
        mock_i18n.get.side_effect = lambda key, **kw: kw.get("default", key) if "default" in kw else key
        stack.enter_context(patch.object(form_module, "AppColors"))
        component = make_component(
            ModelConnectionForm,
            vm=vm,
            editor_step=editor_step,
            compact=compact,
            enable_enter_submit=enable_enter_submit,
            show_internal_save=show_internal_save,
        )
        run_mount_effects(component, page=page)
        result = render_once(component)

    return vm, page, result, component


def _draft(**kwargs: Any) -> ModelConnectionDraft:
    return ModelConnectionDraft(**kwargs)


# ============================================================================
# 契约守卫
# ============================================================================


class TestModelConnectionFormContract:
    def test_is_ft_component(self) -> None:
        assert hasattr(ModelConnectionForm, "__wrapped__"), "ModelConnectionForm 必须用 @ft.component 装饰"

    def test_signature(self) -> None:
        sig = inspect.signature(ModelConnectionForm)
        assert "vm" in sig.parameters
        assert "editor_step" in sig.parameters
        assert sig.parameters["compact"].default is False
        assert sig.parameters["enable_enter_submit"].default is True
        assert sig.parameters["show_internal_save"].default is False

    def test_uses_use_viewmodel_external_mode(self) -> None:
        source = form_module.__file__
        assert source  # 触发模块加载
        import pathlib

        text = pathlib.Path(source).read_text(encoding="utf-8")
        assert "use_viewmodel(vm=vm)" in text
        assert "ft.context.page" in text
        assert "get_app_services" in text


# ============================================================================
# adapter_kind 条件字段
# ============================================================================


class TestAdapterConditionalFields:
    def test_litellm_shows_api_fields(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(draft=_draft(adapter_kind=ADAPTER_LITELLM))
        _, _, result, _ = _render_form(state, editor_step=1)

        # P1-2a：provider 改已知供应商下拉，model/api_base/凭据/context_window 仍为输入框
        assert _text_field_labels(result) >= {
            LABEL_MODEL,
            LABEL_API_BASE,
            LABEL_CREDENTIAL,
            LABEL_CONTEXT_WINDOW,
        }
        assert _find_dropdown(result, LABEL_PROVIDER) is not None
        # gguf 专属路径不出现
        assert _text_field_labels(result).isdisjoint(
            {LABEL_DIALOG_PATH, LABEL_ENCODER_PATH, LABEL_HEAD_PATH, LABEL_TOKENIZER_PATH}
        )

    def test_gguf_chat_shows_dialog_file(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(draft=_draft(adapter_kind=ADAPTER_GGUF_CHAT))
        _, _, result, _ = _render_form(state, editor_step=1)

        labels = _text_field_labels(result)
        assert LABEL_DIALOG_PATH in labels
        assert labels.isdisjoint({LABEL_PROVIDER, LABEL_MODEL, LABEL_API_BASE, LABEL_CREDENTIAL})

    def test_gguf_sentiment_shows_three_paths(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(draft=_draft(adapter_kind=ADAPTER_GGUF_SENTIMENT))
        _, _, result, _ = _render_form(state, editor_step=1)

        labels = _text_field_labels(result)
        assert labels >= {LABEL_ENCODER_PATH, LABEL_HEAD_PATH, LABEL_TOKENIZER_PATH}
        assert LABEL_DIALOG_PATH not in labels
        assert LABEL_PROVIDER not in labels

    def test_adapter_selector_always_present(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(draft=_draft(adapter_kind=ADAPTER_GGUF_CHAT))
        _, _, result, _ = _render_form(state, editor_step=1)
        controls = _walk_controls(result)
        assert any(isinstance(c, ft.Dropdown) and c.label == LABEL_ADAPTER for c in controls)
        assert any(isinstance(c, ft.Switch) and c.label == LABEL_ENABLED for c in controls)


class TestBillingPricingFields:
    def test_llm_pricing_shows_input_output(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(
            draft=_draft(
                adapter_kind=ADAPTER_LITELLM,
                billing_mode="estimate_cost",
                billing_unit="llm_tokens",
            )
        )
        _, _, result, _ = _render_form(state, editor_step=2)

        labels = _text_field_labels(result)
        assert labels >= {LABEL_INPUT_PRICE, LABEL_OUTPUT_PRICE}
        assert LABEL_ENCODER_PRICE not in labels

    def test_encoder_pricing_shows_only_encoder_price(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(
            draft=_draft(
                adapter_kind=ADAPTER_GGUF_SENTIMENT,
                billing_mode="estimate_cost",
                billing_unit="encoder_input_tokens",
            )
        )
        _, _, result, _ = _render_form(state, editor_step=2)

        assert _find_text_field(result, LABEL_ENCODER_PRICE) is not None
        assert _find_text_field(result, LABEL_INPUT_PRICE) is None
        assert _find_text_field(result, LABEL_OUTPUT_PRICE) is None

    def test_usage_only_hides_price_fields(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(draft=_draft(adapter_kind=ADAPTER_LITELLM, billing_mode="usage_only"))
        _, _, result, _ = _render_form(state, editor_step=2)

        assert _find_radio_group(result) is not None
        assert _find_text_field(result, LABEL_INPUT_PRICE) is None
        assert _find_text_field(result, LABEL_OUTPUT_PRICE) is None


class TestCatalogAndPricingUI:
    """P1-2a：目录投影下拉 / context_window / 参考价导入 / Azure api_version。"""

    def test_catalog_model_dropdown_offers_provider_models(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(
            draft=_draft(adapter_kind=ADAPTER_LITELLM, provider="openai"),
            catalog_models=(("gpt-4o", 128000), ("gpt-4o-mini", 64000)),
        )
        _, _, result, _ = _render_form(state, editor_step=1)

        dropdown = _require_dropdown(result, LABEL_MODEL_CATALOG)
        keys = [option.key for option in dropdown.options or []]
        assert {"gpt-4o", "gpt-4o-mini"} <= set(keys)

    def test_catalog_dropdown_enables_native_filter_and_search(self, mock_i18n_state, mock_app_colors_state) -> None:
        """F-13：目录下拉启用 Flet 原生过滤 / 搜索（百级模型不再纯滚动选型）。"""
        state = ModelConnectionsState(
            draft=_draft(adapter_kind=ADAPTER_LITELLM, provider="openai"),
            catalog_models=(("gpt-4o", 128000), ("gpt-4o-mini", 64000)),
        )
        _, _, result, _ = _render_form(state, editor_step=1)

        dropdown = _require_dropdown(result, LABEL_MODEL_CATALOG)
        assert dropdown.enable_filter is True
        assert dropdown.enable_search is True
        # 原生过滤依赖可输入文本框（Flet 官方示例 enable_filter + editable 配套）
        assert dropdown.editable is True

    def test_selecting_catalog_model_schedules_command(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(
            draft=_draft(adapter_kind=ADAPTER_LITELLM, provider="openai"),
            catalog_models=(("gpt-4o", 128000),),
        )
        vm, page, result, _ = _render_form(state, editor_step=1)

        dropdown = _require_dropdown(result, LABEL_MODEL_CATALOG)
        _invoke(dropdown.on_select, _make_event("gpt-4o"))

        cast(MagicMock, cast(Any, page).run_task).assert_any_call(vm.select_catalog_model, "gpt-4o")

    def test_context_window_value_rendered(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(
            draft=_draft(adapter_kind=ADAPTER_LITELLM, provider="openai", context_window="128000")
        )
        _, _, result, _ = _render_form(state, editor_step=1)

        assert _require_text_field(result, LABEL_CONTEXT_WINDOW).value == "128000"

    def test_import_pricing_button_schedules_command(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(
            draft=_draft(adapter_kind=ADAPTER_LITELLM, provider="deepseek", model="deepseek-chat"),
            editor_step=2,
        )
        vm, page, result, _ = _render_form(state, editor_step=2)

        buttons = _find_buttons(result, ft.Icons.DOWNLOAD)
        assert len(buttons) == 1
        _invoke(buttons[0].on_click, _make_event())

        cast(MagicMock, cast(Any, page).run_task).assert_any_call(vm.import_catalog_pricing)

    def test_estimate_cost_shows_cache_and_fx(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(
            draft=_draft(
                adapter_kind=ADAPTER_LITELLM,
                provider="deepseek",
                model="deepseek-chat",
                billing_mode="estimate_cost",
                billing_unit="llm_tokens",
            )
        )
        _, _, result, _ = _render_form(state, editor_step=2)

        labels = _text_field_labels(result)
        assert labels >= {
            LABEL_INPUT_PRICE,
            LABEL_OUTPUT_PRICE,
            LABEL_CACHE_READ_PRICE,
            LABEL_CACHE_WRITE_PRICE,
            LABEL_FX_TO_CNY,
        }

    def test_azure_provider_shows_api_version(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(draft=_draft(adapter_kind=ADAPTER_LITELLM, provider="azure"))
        _, _, result, _ = _render_form(state, editor_step=1)

        assert _require_dropdown(result, LABEL_API_VERSION).value == AZURE_DEFAULT_API_VERSION

    def test_mount_schedules_catalog_load(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, page, _result, _ = _render_form(editor_step=1)

        cast(MagicMock, cast(Any, page).run_task).assert_any_call(vm.ensure_catalog_loaded)


# ============================================================================
# enable_enter_submit / show_internal_save
# ============================================================================


class TestEnterSubmit:
    def test_enter_submit_bound_when_enabled(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, page, result, _ = _render_form(enable_enter_submit=True)
        name = _require_text_field(result, LABEL_NAME)
        on_submit = name.on_submit
        assert callable(on_submit)

        run_task = cast(MagicMock, cast(Any, page).run_task)
        run_task.reset_mock()
        _invoke(on_submit, _make_event())
        run_task.assert_called_once_with(vm.save)

    def test_enter_submit_none_when_disabled(self, mock_i18n_state, mock_app_colors_state) -> None:
        _, _, result, _ = _render_form(enable_enter_submit=False)
        name = _require_text_field(result, LABEL_NAME)
        assert name.on_submit is None


class TestInternalSave:
    def test_no_save_button_when_hidden(self, mock_i18n_state, mock_app_colors_state) -> None:
        _, _, result, _ = _render_form(show_internal_save=False)
        assert _find_buttons(result, ft.Icons.SAVE) == []

    def test_save_button_rendered_and_schedules_save(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, page, result, _ = _render_form(show_internal_save=True)
        buttons = _find_buttons(result, ft.Icons.SAVE)
        assert len(buttons) == 1

        run_task = cast(MagicMock, cast(Any, page).run_task)
        run_task.reset_mock()
        _invoke(buttons[0].on_click, _make_event())
        run_task.assert_called_once_with(vm.save)


# ============================================================================
# 凭据：不回显 + 留空 ≠ 清除
# ============================================================================


class TestCredentialHandling:
    def test_credential_not_echoed(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(draft=_draft(adapter_kind=ADAPTER_LITELLM, credential_api_key="secret"))
        _, _, result, _ = _render_form(state, editor_step=1)
        credential = _require_text_field(result, LABEL_CREDENTIAL)
        # draft 中即便有值，输入框仍为空（不回显）
        assert credential.value == ""

    def test_empty_credential_change_keeps_existing(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, _, result, _ = _render_form(editor_step=1)
        credential = _require_text_field(result, LABEL_CREDENTIAL)

        _invoke(credential.on_change, _make_event(""))
        vm.update_credential.assert_called_once_with("")
        # 留空不触发显式清除
        vm.update_credential_cleared.assert_not_called()


# ============================================================================
# FilePicker 生命周期
# ============================================================================


class TestFilePickerLifecycle:
    def test_mount_reuses_single_shared_picker(self, mock_i18n_state, mock_app_colors_state) -> None:
        """页面级共享 FilePicker：挂载后仅注册一个实例（Flet 1.1 自动注册，无手动挂载）。"""

        _, page, _, component = _render_form(editor_step=1)
        pickers = [s for s in page.services if isinstance(s, ft.FilePicker)]
        assert len(pickers) == 1

        run_render_effects(component)
        assert [s for s in page.services if isinstance(s, ft.FilePicker)] == pickers

    def test_unmount_does_not_unregister_shared_picker(self, mock_i18n_state, mock_app_colors_state) -> None:
        """共享服务生命周期与页面一致：组件卸载不得移除（否则其他视图复用会失效）。"""

        _, page, _, component = _render_form(editor_step=1)
        pickers = [s for s in page.services if isinstance(s, ft.FilePicker)]
        assert len(pickers) == 1

        run_unmount_effects(component)
        assert [s for s in page.services if isinstance(s, ft.FilePicker)] == pickers


# ============================================================================
# 字段事件 → vm 命令
# ============================================================================


class TestFieldEvents:
    def test_adapter_select_calls_update_adapter_kind(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, _, result, _ = _render_form(editor_step=1)
        dd = _require_dropdown(result, LABEL_ADAPTER)
        _invoke(dd.on_select, _make_event(ADAPTER_GGUF_CHAT))
        vm.update_adapter_kind.assert_called_once_with(ADAPTER_GGUF_CHAT)

    def test_enabled_switch_calls_update_enabled(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, _, result, _ = _render_form(editor_step=1)
        sw = _require_switch(result, LABEL_ENABLED)
        _invoke(sw.on_change, _make_event(False))
        vm.update_enabled.assert_called_once_with(False)

    def test_name_change_calls_update_name(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, _, result, _ = _render_form(editor_step=1)
        name = _require_text_field(result, LABEL_NAME)
        _invoke(name.on_change, _make_event("conn-a"))
        vm.update_name.assert_called_once_with("conn-a")

    def test_billing_mode_change_calls_update_billing_mode(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, _, result, _ = _render_form(editor_step=2)
        group = _require_radio_group(result)
        _invoke(group.on_change, _make_event("estimate_cost"))
        vm.update_billing_mode.assert_called_once_with("estimate_cost")

    def test_timeout_change_calls_update_timeout(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, _, result, _ = _render_form(editor_step=1)
        timeout = _require_text_field(result, LABEL_TIMEOUT)
        _invoke(timeout.on_change, _make_event("600"))
        vm.update_timeout_seconds.assert_called_once_with("600")

    def test_gguf_dialog_change_calls_update_dialog_path(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(draft=_draft(adapter_kind=ADAPTER_GGUF_CHAT))
        vm, _, result, _ = _render_form(state, editor_step=1)
        dialog = _require_text_field(result, LABEL_DIALOG_PATH)
        _invoke(dialog.on_change, _make_event("/models/chat.gguf"))
        vm.update_dialog_model_path.assert_called_once_with("/models/chat.gguf")

    def test_thinking_effort_change_calls_update(self, mock_i18n_state, mock_app_colors_state) -> None:
        """P0-5：高级折叠区的思考档位下拉可写回 VM（litellm 适配器）。"""
        vm, _, result, _ = _render_form(editor_step=1)
        effort = _require_dropdown(result, LABEL_THINKING_EFFORT)
        _invoke(effort.on_select, _make_event("high"))
        vm.update_thinking_effort.assert_called_once_with("high")

    def test_image_media_types_change_calls_update(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, _, result, _ = _render_form(editor_step=1)
        media = _require_text_field(result, LABEL_IMAGE_TYPES)
        _invoke(media.on_change, _make_event("image/png"))
        vm.update_image_media_types.assert_called_once_with("image/png")

    def test_advanced_fields_hidden_for_gguf(self, mock_i18n_state, mock_app_colors_state) -> None:
        """高级能力仅对云端 litellm 连接显示（gguf 本地连接不渲染）。"""
        state = ModelConnectionsState(draft=_draft(adapter_kind=ADAPTER_GGUF_CHAT))
        _, _, result, _ = _render_form(state, editor_step=1)
        assert _find_text_field(result, LABEL_IMAGE_TYPES) is None


# ============================================================================
# 校验展示
# ============================================================================


class TestValidationDisplay:
    def test_validation_errors_rendered(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(validation_errors=("model_connection_error_name_required",))
        _, _, result, _ = _render_form(state, editor_step=1)
        texts = [c.value for c in _walk_controls(result) if isinstance(c, ft.Text)]
        assert "model_connection_error_name_required" in texts


# ============================================================================
# 模块级 _select_file 纯函数
# ============================================================================


class TestSelectFileHelper:
    def test_select_file_normal_updates(self) -> None:
        picker = MagicMock(spec=ft.FilePicker)
        fake_file = MagicMock(path="/models/chat.gguf")
        picker.pick_files = MagicMock(return_value=_async_return([fake_file]))
        update = MagicMock()

        asyncio.run(_select_file(picker, update, ["gguf"]))

        update.assert_called_once_with("/models/chat.gguf")

    def test_select_file_cancel_skips_update(self) -> None:
        picker = MagicMock(spec=ft.FilePicker)
        picker.pick_files = MagicMock(return_value=_async_return(None))
        update = MagicMock()

        asyncio.run(_select_file(picker, update, ["gguf"]))

        update.assert_not_called()

    def test_select_file_error_logs_and_shows_toast(self, caplog) -> None:
        """pick_files 抛异常 → 分类脱敏日志 + 用户可见 error toast，且不清空已有路径。"""
        picker = MagicMock(spec=ft.FilePicker)

        async def _raise(**_kwargs: Any) -> None:
            raise RuntimeError("picker unavailable")

        picker.pick_files = MagicMock(side_effect=_raise)
        update = MagicMock()
        page = MagicMock()

        with patch.object(form_module, "show_toast") as mock_show_toast:
            with caplog.at_level(logging.ERROR, logger=form_module.__name__):
                asyncio.run(_select_file(picker, update, ["gguf"], page=page))

        mock_show_toast.assert_called_once_with(
            page,
            f"{form_module.I18n.get(form_module.KEY_BTN_SELECT_FILE)}: {form_module.I18n.get('common_op_fail')}",
            "error",
        )
        update.assert_not_called()
        error_messages = [r.message for r in caplog.records if r.levelno == logging.ERROR]
        assert any("File pick failed" in msg for msg in error_messages)

    def test_select_file_error_without_page_does_not_crash(self) -> None:
        """无 page 上下文（直接调用）时失败不崩溃：page=None 交由 toast 层静默处理。"""
        picker = MagicMock(spec=ft.FilePicker)

        async def _raise(**_kwargs: Any) -> None:
            raise RuntimeError("picker unavailable")

        picker.pick_files = MagicMock(side_effect=_raise)
        update = MagicMock()

        with patch.object(form_module, "show_toast") as mock_show_toast:
            asyncio.run(_select_file(picker, update, ["gguf"]))

        assert mock_show_toast.call_args.args[0] is None
        update.assert_not_called()

    def test_select_file_cancelled_propagates_without_toast(self) -> None:
        """R2: CancelledError 必须继续传播，且不弹失败 toast、不更新路径。"""
        picker = MagicMock(spec=ft.FilePicker)

        async def _raise(**_kwargs: Any) -> None:
            raise asyncio.CancelledError()

        picker.pick_files = MagicMock(side_effect=_raise)
        update = MagicMock()

        with patch.object(form_module, "show_toast") as mock_show_toast:
            with pytest.raises(asyncio.CancelledError) as exc_info:
                asyncio.run(_select_file(picker, update, ["gguf"], page=MagicMock()))
            assert exc_info.type is asyncio.CancelledError

        mock_show_toast.assert_not_called()
        update.assert_not_called()


# ============================================================================
# 选择文件按钮：调度 _select_file 且显式传入 page（失败 toast 依赖）
# ============================================================================


class TestSelectFileClick:
    def test_click_schedules_select_file_with_page(self, mock_i18n_state, mock_app_colors_state) -> None:
        state = ModelConnectionsState(draft=_draft(adapter_kind=ADAPTER_GGUF_CHAT))
        vm, page, result, _ = _render_form(state, editor_step=1)
        buttons = [
            c
            for c in _walk_controls(result)
            if isinstance(c, ft.OutlinedButton) and getattr(c, "icon", None) == ft.Icons.FOLDER_OPEN
        ]
        assert len(buttons) == 1

        run_task = cast(MagicMock, cast(Any, page).run_task)
        run_task.reset_mock()
        _invoke(buttons[0].on_click, _make_event())

        assert run_task.call_count == 1
        call_args = run_task.call_args
        assert call_args.args[0] is _select_file
        assert isinstance(call_args.args[1], ft.FilePicker)
        assert call_args.args[2:] == (vm.update_dialog_model_path, ["gguf"])
        assert call_args.kwargs == {"page": page}


# ============================================================================
# VM 订阅生命周期（外部 VM 模式）
# ============================================================================


class TestVMLifecycle:
    def test_mount_subscribes(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, _, _, _ = _render_form(editor_step=1)
        assert len(vm._subscribers) > 0

    def test_unmount_unsubscribes(self, mock_i18n_state, mock_app_colors_state) -> None:
        vm, _, _, component = _render_form(editor_step=1)
        run_unmount_effects(component)
        assert len(vm._subscribers) == 0


# ============================================================================
# 共享消息渲染辅助（F-08：设置页与首次引导向导共用）
# ============================================================================


class TestRenderMessage:
    def test_none_returns_empty(self, monkeypatch) -> None:
        mock_i18n = MagicMock()
        monkeypatch.setattr(form_module, "I18n", mock_i18n)
        assert render_message(None) == ""
        mock_i18n.get.assert_not_called()

    def test_plain_params_passthrough(self, monkeypatch) -> None:
        mock_i18n = MagicMock()
        mock_i18n.get = MagicMock(return_value="TEXT")
        monkeypatch.setattr(form_module, "I18n", mock_i18n)
        assert render_message(Message("k", {"a": 1})) == "TEXT"
        mock_i18n.get.assert_called_once_with("k", a=1)

    def test_nested_key_params_translated_first(self, monkeypatch) -> None:
        """thinking_key / vision_key 先翻译为 thinking / vision 再填入主模板。"""
        mock_i18n = MagicMock()
        mock_i18n.get = MagicMock(side_effect=lambda key, **kw: f"T[{key}]")
        monkeypatch.setattr(form_module, "I18n", mock_i18n)
        msg = Message(
            "model_connection_test_success",
            {
                "thinking_key": "model_connection_option_on",
                "vision_key": "model_connection_option_off",
            },
        )
        assert render_message(msg) == "T[model_connection_test_success]"
        mock_i18n.get.assert_any_call("model_connection_option_on")
        mock_i18n.get.assert_any_call("model_connection_option_off")
        mock_i18n.get.assert_any_call(
            "model_connection_test_success",
            thinking="T[model_connection_option_on]",
            vision="T[model_connection_option_off]",
        )
