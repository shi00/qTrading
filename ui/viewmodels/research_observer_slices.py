"""研究观察层按更新频率切分的可观察切片（F-12 分阶段）。

背景：``ResearchObserverViewModel`` 的单个 ``ResearchObserverState`` 同时承载
高频临时态（流式片段、预算重算、费用/耗时）与低频会话/执行/成果态，任何一次
``_set_state`` 都会广播给所有消费者，导致高频更新把整棵观察层重新渲染。

本模块提供五个**同构切片**（仍以 ``ResearchObserverState`` 为快照类型，既有
builder 无需改动）与一个 ``panel`` 粗粒度切片：切片只承载自己负责的字段，其余
字段取 dataclass 默认值；VM 在每次 ``_set_state`` 后按字段差异只通知受影响切片。
子树经 ``use_viewmodel(vm=vm.slices.<name>)`` 只订阅自己的切片。

后续把切片提升为独立 VM 的路径见 ``ResearchObserverSlices`` 类文档。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import fields
from functools import lru_cache
from typing import TYPE_CHECKING

from ui.viewmodels.observable_mixin import ObservableViewModelMixin

if TYPE_CHECKING:
    from ui.viewmodels.research_observer_view_model import ResearchObserverState

#: 所有切片都携带的能力/身份基线字段：既有 builder 依赖这些字段判断「是否可用」，
#: 缺省会把可用面板误渲染为未接线（R21）。
BASE_FIELDS: frozenset[str] = frozenset(
    {
        "available",
        "unavailable_reason_key",
        "session_id",
        "session_title",
        "composer_available",
        "mcp_scope_available",
        "model_selection_available",
        "skill_scope_available",
        "session_model_available",
        "artifact_delivery_available",
        "cleanup_available",
        "cleanup_unavailable_reason",
        "materials_transfer_available",
        "materials_transfer_unavailable_key",
        "message_edit_available",
        "message_branch_available",
        "message_tools_unavailable_reason_key",
    }
)

#: 高频流式临时态（50ms 批合并；只在会话流块内渲染）。
STREAM_FIELDS: frozenset[str] = BASE_FIELDS | frozenset(
    {
        "messages",
        "messages_has_more",
        "stream_fragments",
        "stream_text",
        "stream_thinking_summary",
        "stream_synthetic_visible",
        "stream_tool_name",
        "stream_compaction_kind",
        "stream_compaction_reason",
        "stream_compaction_messages_before",
        "authoritative_seq",
        "last_catch_up_error_code",
        "progress",
        "session_revision",
        "last_updated_at",
        "session_parent_id",
        "session_branch_source_message_id",
        "restored_scroll_anchor",
        "restored_child_selection",
        "observation_path",
        "return_to_execution_id",
    }
)

#: 高频输入/预算/费用态（预算重算防抖 250ms、费用随实时事件刷新）。
COMPOSER_FIELDS: frozenset[str] = BASE_FIELDS | frozenset(
    {
        "composer_text",
        "composer_mode",
        "composer_pending",
        "composer_error_key",
        "last_dispatch_reason",
        "mcp_scope_options",
        "mcp_scope_selected",
        "mcp_scope_error_key",
        "model_options",
        "model_selection_error_key",
        "role_options",
        "role_selection_error_key",
        "role_catalog_error_key",
        "skill_options",
        "skill_selection",
        "skill_scope_error_key",
        "model_selection",
        "model_selection_explicit",
        "role_selection",
        "deep_review_enabled",
        "model_selection_frozen",
        "role_selection_frozen",
        "skill_selection_frozen",
        "deep_review_frozen",
        "session_model_connection_id",
        "session_model_source_key",
        "session_model_error_key",
        "budget",
        "usage_round",
        "usage_cumulative",
        "usage_error_key",
        "durations",
        "durations_execution_id",
        "materials",
        "rejected_materials",
        "materials_notice_key",
        "materials_notice_params",
        "materials_error_key",
        "materials_error_code",
        "materials_target_session_id",
        "materials_transfer_pending",
        "materials_transfer_notice_key",
        "materials_transfer_notice_params",
        "materials_transfer_error_key",
        "materials_transfer_error_code",
        "sessions",
        "session_draft",
    }
)

#: 执行树/控制/费用耗时（费用与耗时与 composer 共用，广播到两侧）。
EXECUTION_FIELDS: frozenset[str] = BASE_FIELDS | frozenset(
    {
        "executions",
        "execution_nodes",
        "selected_execution_id",
        "collapsed_execution_ids",
        "progress",
        "control_pending_execution_id",
        "control_result",
        "control_reason_execution_id",
        "control_reason_kind",
        "control_reason_text",
        "control_reason_error_key",
        "usage_round",
        "usage_cumulative",
        "usage_error_key",
        "durations",
        "durations_execution_id",
        "pending_count",
        "pending_items",
        "pending_items_truncated",
        "pending_scope",
        "loading",
        "error_key",
        "last_error_code",
    }
)

#: 成果导出/历史清理/会话目录。
ARTIFACT_FIELDS: frozenset[str] = BASE_FIELDS | frozenset(
    {
        "artifacts",
        "artifacts_has_more",
        "artifact_bodies",
        "artifact_body_pending_keys",
        "artifact_selected_keys",
        "artifact_export_format",
        "artifact_export_target_path",
        "artifact_preview",
        "artifact_preview_pending",
        "artifact_preview_error_key",
        "artifact_preview_error_code",
        "artifact_copy_notice_key",
        "artifact_copy_error_key",
        "artifact_export_pending",
        "artifact_export_confirmation",
        "artifact_export_receipt",
        "artifact_export_notice_key",
        "artifact_export_error_key",
        "artifact_export_error_code",
        "artifact_export_blocked_keys",
        "history_query",
        "history_scope_filter",
        "session_status_filter",
        "history_hits",
        "history_cursor",
        "history_has_more",
        "history_loading",
        "history_error_code",
        "usage",
        "cleanup_preview",
        "cleanup_receipt",
        "cleanup_pending",
        "cleanup_error_key",
        "cleanup_error_code",
        "stop_source_id",
        "stop_source_version",
        "stop_source_pending",
        "stop_source_error_key",
        "stop_source_error_code",
        "stop_source_receipt",
        "sessions",
        "sessions_loading",
        "sessions_error_code",
        "session_action_pending",
        "session_action_error_key",
        "session_action_error_code",
        "new_session_title",
        "rename_target_session_id",
        "rename_text",
        "session_revision",
        "usage_round",
        "usage_cumulative",
        "usage_error_key",
        "durations",
        "durations_execution_id",
    }
)

#: 工作台（概览/证据/结论/配置 + 指令补全）读取的字段：含模型/角色目录、
#: 预算/费用与计划/Skill/MCP 候选来源。工作台不在 ``panel`` 切片内消费这些
#: 高频/目录字段，独占切片避免把高频流式与输入广播带进观察层。
WORKBENCH_FIELDS: frozenset[str] = BASE_FIELDS | frozenset(
    {
        "error_key",
        "last_updated_at",
        "pending_count",
        "messages",
        "artifacts",
        "execution_nodes",
        "last_answer_text",
        "last_answer_delivery_state",
        "model_options",
        "model_selection",
        "model_selection_frozen",
        "role_options",
        "role_selection",
        "role_selection_frozen",
        "budget",
        "usage_round",
        "usage_cumulative",
        "plan_steps",
        "plan_reference",
        "plan_pending",
        "plan_error_key",
        "skill_options",
        "mcp_scope_options",
    }
)

#: 从 ``panel`` 粗粒度切片中剔除的字段：由独立子树切片承接，避免高频广播整层重渲染。
PANEL_EXCLUDED_FIELDS: frozenset[str] = frozenset(
    {
        "stream_fragments",
        "stream_text",
        "stream_thinking_summary",
        "stream_synthetic_visible",
        "stream_tool_name",
        "stream_compaction_kind",
        "stream_compaction_reason",
        "stream_compaction_messages_before",
        "composer_text",
        "composer_mode",
        "composer_error_key",
        "last_dispatch_reason",
        "mcp_scope_options",
        "mcp_scope_selected",
        "mcp_scope_error_key",
        "model_selection_error_key",
        "role_options",
        "role_selection_error_key",
        "role_catalog_error_key",
        "skill_options",
        "skill_selection",
        "skill_scope_error_key",
        "model_selection",
        "model_selection_explicit",
        "role_selection",
        "deep_review_enabled",
        "model_selection_frozen",
        "role_selection_frozen",
        "skill_selection_frozen",
        "deep_review_frozen",
        "session_model_source_key",
        "session_model_error_key",
        "budget",
        "usage_round",
        "usage_cumulative",
        "usage_error_key",
        "durations",
        "durations_execution_id",
        "materials",
        "rejected_materials",
        "materials_notice_key",
        "materials_notice_params",
        "materials_error_key",
        "materials_error_code",
        "materials_target_session_id",
        "materials_transfer_pending",
        "materials_transfer_notice_key",
        "materials_transfer_notice_params",
        "materials_transfer_error_key",
        "materials_transfer_error_code",
    }
)


@lru_cache(maxsize=1)
def all_state_fields() -> frozenset[str]:
    """``ResearchObserverState`` 的全部字段名（延迟导入避免循环依赖）。"""

    from ui.viewmodels.research_observer_view_model import ResearchObserverState

    return frozenset(field.name for field in fields(ResearchObserverState))


def project_state(source: ResearchObserverState, owned: Iterable[str]) -> ResearchObserverState:
    """按字段集合投影出同构快照（未选字段取 dataclass 默认值）。"""

    from ui.viewmodels.research_observer_view_model import ResearchObserverState

    values = {name: getattr(source, name) for name in owned}
    return ResearchObserverState(**values)


class ResearchObserverSlice(ObservableViewModelMixin[object]):
    """单切片的可观察门面：state 为 ``ResearchObserverState`` 的字段投影。

    生命周期由宿主 VM 管理（VM dispose 时一并 dispose）；``update`` 只在投影
    实际变化时通知订阅者，避免无差异广播。
    """

    def __init__(self, state: ResearchObserverState) -> None:
        self._state = state
        self._init_mixin_fields()

    def update(self, state: ResearchObserverState) -> None:
        """用新的投影快照覆盖并通知；与当前快照相等时零副作用。"""

        if state == self._state:
            return
        self._notifier.set_state_and_notify({field.name: getattr(state, field.name) for field in fields(state)})


class ResearchObserverSlices:
    """五切片 + 粗粒度 panel 切片的持有者（``ResearchObserverViewModel.slices``）。

    字段归属由本模块的 ``*_FIELDS`` 常量声明；VM 每次 ``_set_state`` 后按字段差异
    只通知受影响的切片，``panel`` 切片不承接高频临时态。

    提升为独立 VM 的路径：当切片需要独立命令/异步生命周期时，把对应
    ``ResearchObserverSlice`` 提升为持有该字段组的独立 ``ObservableViewModelMixin``
    子类（命令直接写自身 state），VM 只保留跨切片编排；``slices`` 属性改为返回
    独立 VM 实例，View 侧 ``use_viewmodel(vm=...)`` 调用面不变。
    """

    def __init__(self, state: ResearchObserverState) -> None:
        #: panel 切片的负责字段（低频态全集减高频剔除集），构造期算一次。
        self._panel_fields = all_state_fields() - PANEL_EXCLUDED_FIELDS
        self.stream = ResearchObserverSlice(project_state(state, STREAM_FIELDS))
        self.composer = ResearchObserverSlice(project_state(state, COMPOSER_FIELDS))
        self.execution = ResearchObserverSlice(project_state(state, EXECUTION_FIELDS))
        self.artifact = ResearchObserverSlice(project_state(state, ARTIFACT_FIELDS))
        self.workbench = ResearchObserverSlice(project_state(state, WORKBENCH_FIELDS))
        self.panel = ResearchObserverSlice(project_state(state, self._panel_fields))

    def named_slices(self) -> tuple[tuple[str, ResearchObserverSlice, frozenset[str]], ...]:
        """(名称, 切片, 负责字段) 列表，供 VM 按字段差异同步。"""

        return (
            ("stream", self.stream, STREAM_FIELDS),
            ("composer", self.composer, COMPOSER_FIELDS),
            ("execution", self.execution, EXECUTION_FIELDS),
            ("artifact", self.artifact, ARTIFACT_FIELDS),
            ("workbench", self.workbench, WORKBENCH_FIELDS),
            ("panel", self.panel, self._panel_fields),
        )

    def dispose(self) -> None:
        for _, slice_vm, _ in self.named_slices():
            slice_vm.dispose()
