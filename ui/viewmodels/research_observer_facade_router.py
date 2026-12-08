"""组合根命令路由（F-12b）。

``ResearchObserverViewModel`` 作为组合根/facade：本 mixin 只做命令转发与切片
访问，真实状态与命令实现位于四个切片 VM；View 侧调用面保持不变。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any


class ResearchObserverFacadeRouter:
    """把既有 facade 命令转发到对应切片 VM（不含业务实现）。"""

    # 组合根在具体类中初始化；此处仅声明供静态检查解析。
    _slices: Any
    _service: Any
    _user_scope: str
    _intake: Any
    _mcp_catalog: Any
    _role_catalog: Any
    _model_catalog: Any
    _session_models: Any
    _role_model_resolver: Callable[[str], str | None] | None
    _delivery: Any
    _stream_hub: Any
    _token_counter: Callable[[str, str | None], tuple[int, bool]]
    _view_store: Any
    _raw_executions: tuple[Any, ...]
    _raw_artifacts: tuple[Any, ...]
    _raw_messages: tuple[Any, ...]
    _session_cleaned: bool
    _set_state: Any
    _error_code: Any
    _dispatch_reason: Any

    # ------------------------------------------------------------------
    # 切片访问（组合根聚合快照仍由 facade.state 提供）
    # ------------------------------------------------------------------

    @property
    def stream(self) -> Any:
        return self._slices.stream

    @property
    def composer(self) -> Any:
        return self._slices.composer

    @property
    def execution(self) -> Any:
        return self._slices.execution

    @property
    def artifact(self) -> Any:
        return self._slices.artifact

    # ------------------------------------------------------------------
    # 切片 VM 的 shell 表面（切片只读组合根事实，不反向持有切片逻辑）
    # ------------------------------------------------------------------

    @property
    def service(self) -> Any:
        return self._service

    @property
    def user_scope(self) -> str:
        return self._user_scope

    @property
    def intake(self) -> Any:
        return self._intake

    @property
    def mcp_catalog(self) -> Any:
        return self._mcp_catalog

    @property
    def role_catalog(self) -> Any:
        return self._role_catalog

    @property
    def model_catalog(self) -> Any:
        return self._model_catalog

    @property
    def session_models(self) -> Any:
        return self._session_models

    @property
    def role_model_resolver(self) -> Callable[[str], str | None] | None:
        return self._role_model_resolver

    @property
    def delivery(self) -> Any:
        return self._delivery

    @property
    def stream_hub(self) -> Any:
        return self._stream_hub

    @property
    def token_counter(self) -> Callable[[str, str | None], tuple[int, bool]]:
        return self._token_counter

    @property
    def view_store(self) -> Any:
        return self._view_store

    @property
    def raw_executions(self) -> tuple[Any, ...]:
        return self._raw_executions

    @property
    def raw_artifacts(self) -> tuple[Any, ...]:
        return self._raw_artifacts

    @property
    def raw_messages(self) -> tuple[Any, ...]:
        return self._raw_messages

    @property
    def session_cleaned(self) -> bool:
        return self._session_cleaned

    def apply_state(self, **changes: Any) -> None:
        self._set_state(**changes)

    def error_code(self, error: Exception) -> str:
        return self._error_code(error)

    def dispatch_reason(self, result: Any) -> Any:
        return self._dispatch_reason(result)

    # 既有 facade 内部编排仍需要的纯投影/查找助手（实现唯一在切片 VM）。
    def _observation_changes(self, selected: str | None) -> dict[str, Any]:
        return self.stream._observation_changes(selected)

    def _projection_changes(self, *, selected: str | None, collapsed: tuple[str, ...]) -> dict[str, Any]:
        return self.stream._projection_changes(selected=selected, collapsed=collapsed)

    def _role_option(self, options: Sequence[Any], role_key: str | None) -> Any:
        return self.composer._role_option(options, role_key)

    def _selected_artifact(self, key: str) -> Any:
        return self.artifact._selected_artifact(key)

    def _single_selected_artifact(self) -> tuple[Any, str | None]:
        return self.artifact._single_selected_artifact()

    def _artifact_is_cleaned(self, key: str) -> bool:
        return self.artifact._artifact_is_cleaned(key)

    # ------------------------------------------------------------------
    # SessionStream 命令
    # ------------------------------------------------------------------

    async def open_session(self, session_id: str) -> None:
        await self.stream.open_session(session_id)

    def toggle_execution(self, execution_id: str) -> None:
        self.stream.toggle_execution(execution_id)

    def select_execution(self, execution_id: str | None, *, scroll_anchor: str | None = None) -> None:
        self.stream.select_execution(execution_id, scroll_anchor=scroll_anchor)

    def apply_stream_event(self, event: object, *, synthetic: bool = False) -> None:
        self.stream.apply_stream_event(event, synthetic=synthetic)

    def apply_stream_text(self, text: str, *, sequence: int | None = None, synthetic: bool = False) -> None:
        self.stream.apply_stream_text(text, sequence=sequence, synthetic=synthetic)

    def reset_stream(self) -> None:
        self.stream.reset_stream()

    def start_stream_watch(self, session_id: str | None) -> None:
        self.stream.start_stream_watch(session_id)

    def stop_stream_watch(self) -> None:
        self.stream.stop_stream_watch()

    def _start_stream_watch(self, session_id: str | None) -> None:
        self.stream.start_stream_watch(session_id)

    def _stop_stream_watch(self) -> None:
        self.stream.stop_stream_watch()

    async def watch_live_events(self, *, on_activity: Callable[[], None] | None = None) -> None:
        await self.stream.watch_live_events(on_activity=on_activity)

    async def catch_up(self) -> None:
        await self.stream.catch_up()

    # ------------------------------------------------------------------
    # Composer 命令
    # ------------------------------------------------------------------

    def set_composer_text(self, text: str) -> None:
        self.composer.set_composer_text(text)

    def set_composer_mode(self, mode: str) -> None:
        self.composer.set_composer_mode(mode)

    def set_composer_compact(self, enabled: bool) -> None:
        self.composer.set_composer_compact(enabled)

    def set_composer_compact_focus(self, text: str) -> None:
        self.composer.set_composer_compact_focus(text)

    def attach_materials(self, candidates: Sequence[Any]) -> None:
        self.composer.attach_materials(candidates)

    def remove_material(self, key: str) -> None:
        self.composer.remove_material(key)

    def select_materials_target(self, session_id: str | None) -> None:
        self.composer.select_materials_target(session_id)

    async def add_materials_to_existing_session(self) -> None:
        await self.composer.add_materials_to_existing_session()

    async def transfer_draft_to_target(self) -> None:
        await self.composer.transfer_draft_to_target()

    async def load_mcp_scope(self) -> None:
        await self.composer.load_mcp_scope()

    def toggle_mcp_scope(self, identity_key: str) -> None:
        self.composer.toggle_mcp_scope(identity_key)

    async def load_model_selection(self) -> None:
        await self.composer.load_model_selection()

    async def load_role_skill_scope(self) -> None:
        await self.composer.load_role_skill_scope()

    def toggle_deep_review(self) -> None:
        self.composer.toggle_deep_review()

    def toggle_role_skill(self, skill_id: str, version: str) -> None:
        self.composer.toggle_role_skill(skill_id, version)

    async def select_model_connection(self, connection_id: str) -> None:
        await self.composer.select_model_connection(connection_id)

    async def select_session_model(self, connection_id: str) -> None:
        await self.composer.select_session_model(connection_id)

    async def clear_session_model(self) -> None:
        await self.composer.clear_session_model()

    async def load_session_model(self, session_id: str) -> None:
        await self.composer.load_session_model(session_id)

    def select_role(self, role_key: str) -> None:
        self.composer.select_role(role_key)

    async def refresh_budget_hint(self, *, debounce: bool = True) -> None:
        await self.composer.refresh_budget_hint(debounce=debounce)

    async def send_first_question(self) -> None:
        await self.composer.send_first_question()

    async def prepare_draft_send(self, session_id: str, draft_revision: int) -> None:
        """把会话草稿载入发送区（正文/模式/冻结资料引用）；不发送。"""

        await self.composer.prepare_draft_send(session_id, draft_revision)

    async def confirm_preflight_and_send(self) -> None:
        """确认本次外发并按当前资料发送首问（逐派发仍在执行期重新核权）。"""

        await self.composer.confirm_preflight_and_send()

    def cancel_preflight(self) -> None:
        """取消本次外发确认（保留正文与资料，不发送）。"""

        self.composer.cancel_preflight()

    async def start_confirmed_plan(self) -> None:
        await self.composer.start_confirmed_plan()

    # ------------------------------------------------------------------
    # ExecutionControl 命令
    # ------------------------------------------------------------------

    def execution_node(self, execution_id: str) -> Any:
        return self.execution.execution_node(execution_id)

    def control_actions(self, execution_id: str) -> tuple[Any, ...]:
        return self.execution.control_actions(execution_id)

    async def pause_execution(self, execution_id: str) -> None:
        await self.execution.pause_execution(execution_id)

    async def resume_execution(self, execution_id: str) -> None:
        await self.execution.resume_execution(execution_id)

    async def terminate_execution(self, execution_id: str, *, reason: str) -> None:
        await self.execution.terminate_execution(execution_id, reason=reason)

    async def close_unknown_execution(self, execution_id: str, *, reason: str) -> None:
        await self.execution.close_unknown_execution(execution_id, reason=reason)

    async def withdraw_execution(self, execution_id: str) -> None:
        await self.execution.withdraw_execution(execution_id)

    def prompt_control_reason(self, execution_id: str, kind: str) -> None:
        self.execution.prompt_control_reason(execution_id, kind)

    def cancel_control_reason(self) -> None:
        self.execution.cancel_control_reason()

    def update_control_reason(self, text: str) -> None:
        self.execution.update_control_reason(text)

    async def submit_control_reason(self) -> None:
        await self.execution.submit_control_reason()

    async def retry_execution(self, execution_id: str, target_node_id: str) -> None:
        await self.execution.retry_execution(execution_id, target_node_id)

    # ------------------------------------------------------------------
    # ArtifactHistory 命令
    # ------------------------------------------------------------------

    def set_artifact_export_format(self, format_name: str) -> None:
        self.artifact.set_artifact_export_format(format_name)

    def set_artifact_export_target_path(self, path: str) -> None:
        self.artifact.set_artifact_export_target_path(path)

    def toggle_artifact_selection(self, key: str) -> None:
        self.artifact.toggle_artifact_selection(key)

    def select_all_artifacts(self) -> None:
        self.artifact.select_all_artifacts()

    def clear_artifact_selection(self) -> None:
        self.artifact.clear_artifact_selection()

    def copy_selected_artifacts(self) -> str | None:
        return self.artifact.copy_selected_artifacts()

    def confirm_artifact_copy(self) -> None:
        self.artifact.confirm_artifact_copy()

    def note_artifact_copy_failed(self) -> None:
        self.artifact.note_artifact_copy_failed()

    def set_history_query(self, text: str) -> None:
        self.artifact.set_history_query(text)

    def set_history_scope_filter(self, scope: str) -> None:
        self.artifact.set_history_scope_filter(scope)

    def set_session_status_filter(self, status: str) -> None:
        self.artifact.set_session_status_filter(status)

    def set_stop_source_id(self, text: str) -> None:
        self.artifact.set_stop_source_id(text)

    def set_stop_source_version(self, text: str) -> None:
        self.artifact.set_stop_source_version(text)
