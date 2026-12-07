"""ArtifactHistory 切片 VM（F-12b）：成果选择/复制与历史清理状态。

字段归属见 ``ARTIFACT_FIELDS``；命令直接写组合根聚合 state（单一写入口）。
预览/导出/历史读取等异步编排暂由组合根承担（本 VM 持有其状态与本地命令）。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ui.viewmodels.research_observer_slice_base import ResearchObserverSliceViewModel
from ui.viewmodels.research_observer_view_model import (
    ARTIFACT_COPY_CLIPBOARD_FAILED_KEY,
    ARTIFACT_COPY_DONE_KEY,
    ARTIFACT_COPY_INCOMPLETE_KEY,
    ARTIFACT_COPY_NOT_LOADED_KEY,
    ARTIFACT_COPY_TRUNCATED_KEY,
    ARTIFACT_EXPORT_FORMATS,
    ARTIFACT_NOT_FOUND_KEY,
    ARTIFACT_SELECTION_EMPTY_KEY,
    ARTIFACT_SELECT_ONE_KEY,
    HISTORY_SCOPE_FILTERS,
    SESSION_STATUS_FILTERS,
    SessionArtifactView,
    _artifact_key,
)


class ArtifactHistoryViewModel(ResearchObserverSliceViewModel):
    """成果与历史切片：选择/格式/目标路径/复制通知 + 历史与来源筛选状态。"""

    def __init__(self, shell: Any, owned: Iterable[str]) -> None:
        super().__init__(shell, owned)

    # -- 成果预览/复制/导出（W-03） ----------------------------------------

    def set_artifact_export_format(self, format_name: str) -> None:
        """切换导出/预览格式（未知格式忽略，保持上次已知值）。"""

        if format_name not in ARTIFACT_EXPORT_FORMATS:
            return
        self._set_state(
            artifact_export_format=format_name,
            artifact_preview=None,
            artifact_preview_error_key=None,
            artifact_preview_error_code=None,
        )

    def set_artifact_export_target_path(self, path: str) -> None:
        """记录用户输入的目标路径（导出前据此探测是否已存在）。"""

        self._set_state(artifact_export_target_path=(path or "").strip())

    def toggle_artifact_selection(self, key: str) -> None:
        """勾选/取消勾选当前会话中的成果（未知键忽略，不造幽灵选择）。"""

        if self._selected_artifact(key) is None:
            return
        selected = self._state.artifact_selected_keys
        if key in selected:
            self._set_state(artifact_selected_keys=tuple(item for item in selected if item != key))
            return
        self._set_state(artifact_selected_keys=(*selected, key))

    def select_all_artifacts(self) -> None:
        """全选当前会话成果（空会话即空选择，按钮由 View 按原因禁用）。"""

        self._set_state(
            artifact_selected_keys=tuple(
                _artifact_key(artifact.artifact_id, artifact.artifact_version) for artifact in self._state.artifacts
            )
        )

    def clear_artifact_selection(self) -> None:
        """清空成果选择。"""

        self._set_state(artifact_selected_keys=())

    def copy_selected_artifacts(self) -> str | None:
        """精确复制所选成果正文；不可精确复制时拒绝并给出原因（不复制预览/摘要）。"""

        selected = self._state.artifact_selected_keys
        if not selected:
            self._set_state(artifact_copy_notice_key=None, artifact_copy_error_key=ARTIFACT_SELECTION_EMPTY_KEY)
            return None
        bodies: list[str] = []
        for key in selected:
            artifact = self._selected_artifact(key)
            if artifact is None:
                self._set_state(artifact_copy_notice_key=None, artifact_copy_error_key=ARTIFACT_NOT_FOUND_KEY)
                return None
            if self._shell.session_cleaned or self._artifact_is_cleaned(key):
                self._set_state(artifact_copy_notice_key=None, artifact_copy_error_key=ARTIFACT_COPY_INCOMPLETE_KEY)
                return None
            body = self._state.artifact_body_for(artifact.artifact_id, artifact.artifact_version)
            if body is None:
                self._set_state(artifact_copy_notice_key=None, artifact_copy_error_key=ARTIFACT_COPY_NOT_LOADED_KEY)
                return None
            if not body.body_available or body.body_text is None:
                self._set_state(artifact_copy_notice_key=None, artifact_copy_error_key=ARTIFACT_COPY_INCOMPLETE_KEY)
                return None
            if body.truncated:
                self._set_state(artifact_copy_notice_key=None, artifact_copy_error_key=ARTIFACT_COPY_TRUNCATED_KEY)
                return None
            bodies.append(body.body_text)
        self._set_state(artifact_copy_error_key=None, artifact_copy_notice_key=None)
        return "\n\n".join(bodies)

    def confirm_artifact_copy(self) -> None:
        """剪贴板写入成功后标记「已复制」（由 View 在真实写入后回调）。"""

        self._set_state(artifact_copy_error_key=None, artifact_copy_notice_key=ARTIFACT_COPY_DONE_KEY)

    def note_artifact_copy_failed(self) -> None:
        """剪贴板写入失败：不标记成功，给出可重试原因。"""

        self._set_state(
            artifact_copy_notice_key=None,
            artifact_copy_error_key=ARTIFACT_COPY_CLIPBOARD_FAILED_KEY,
        )

    def _selected_artifact(self, key: str) -> SessionArtifactView | None:
        """按选择键找当前会话成果；不在当前快照即视为未知（不跨会话复用）。"""

        for artifact in self._state.artifacts:
            if _artifact_key(artifact.artifact_id, artifact.artifact_version) == key:
                return artifact
        return None

    def _single_selected_artifact(self) -> tuple[SessionArtifactView | None, str | None]:
        """预览/导出只接受单个成果版本（多版本并列由用户显式选择其一）。"""

        selected = self._state.artifact_selected_keys
        if not selected:
            return None, ARTIFACT_SELECTION_EMPTY_KEY
        if len(selected) != 1:
            return None, ARTIFACT_SELECT_ONE_KEY
        artifact = self._selected_artifact(selected[0])
        if artifact is None:
            return None, ARTIFACT_NOT_FOUND_KEY
        return artifact, None

    def _artifact_is_cleaned(self, key: str) -> bool:
        """当前首读投影中该成果版本是否已清理（清理只换 tombstone 文本）。"""

        return any(
            f"{item.artifact_id}:{item.artifact_version}" == key and item.cleaned_at is not None
            for item in self._shell.raw_artifacts
        )

    # -- 历史目录筛选（W-04） ----------------------------------------------

    def set_history_query(self, text: str) -> None:
        """记录历史搜索关键词（纯状态；空串表示无关键词过滤）。"""

        self._set_state(history_query=text)

    def set_history_scope_filter(self, scope: str) -> None:
        """设置命中类型筛选（``all`` / ``main`` / ``child``）；未知值不改写。"""

        if scope not in HISTORY_SCOPE_FILTERS:
            return
        self._set_state(history_scope_filter=scope)

    def set_session_status_filter(self, status: str) -> None:
        """设置会话目录状态筛选（``all`` / ``archived`` / ``cleaned``）。"""

        if status not in SESSION_STATUS_FILTERS:
            return
        self._set_state(session_status_filter=status)

    # -- 停止使用来源 ------------------------------------------------------

    def set_stop_source_id(self, text: str) -> None:
        self._set_state(stop_source_id=text)

    def set_stop_source_version(self, text: str) -> None:
        self._set_state(stop_source_version=text)
