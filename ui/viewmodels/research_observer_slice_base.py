"""观察层切片 VM 基类（F-12b）。

切片 VM 持有本域字段投影快照（``ResearchObserverSlice`` 语义不变），命令直接写
**组合根**（facade）的聚合 state（单一写入口，避免双份状态）；facade 按字段差异
把最新投影同步回各切片 VM。切片 VM 之间不互相导入，仅依赖本基类与
``research_observer_view_model`` 的共享类型/常量。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, Protocol

from ui.viewmodels.research_observer_view_model import (
    ResearchObserverSlice,
    ResearchObserverState,
    project_state,
)


class ResearchObserverShell(Protocol):
    """切片 VM 需要的组合根最小表面（facade 实现；不含切片 VM 互相导入）。"""

    @property
    def state(self) -> ResearchObserverState: ...

    @property
    def raw_executions(self) -> tuple[Any, ...]: ...

    @property
    def raw_artifacts(self) -> tuple[Any, ...]: ...

    @property
    def raw_messages(self) -> tuple[Any, ...]: ...

    @property
    def token_counter(self) -> Callable[[str, str | None], tuple[int, bool]]: ...

    @property
    def session_cleaned(self) -> bool: ...

    @property
    def stream(self) -> Any: ...

    def apply_state(self, **changes: Any) -> None: ...

    async def load_sessions(self) -> None: ...

    async def load_draft(self, session_id: str, draft_revision: int) -> None: ...

    async def load_plan_preview(self, execution_id: str, plan_revision: int) -> None: ...

    @staticmethod
    def error_code(error: Exception) -> str: ...

    @staticmethod
    def dispatch_reason(result: Any) -> Any: ...

    async def refresh(
        self,
        session_id: str | None = None,
        *,
        preserve_stream: bool = False,
        silent: bool = False,
    ) -> None: ...


class ResearchObserverSliceViewModel(ResearchObserverSlice):
    """切片 VM 骨架：投影快照 + 命令写回组合根 + 本 VM 在途任务登记。"""

    def __init__(self, shell: ResearchObserverShell, owned: Iterable[str]) -> None:
        self._shell = shell
        self._owned_fields = frozenset(owned)
        super().__init__(project_state(shell.state, self._owned_fields))

    # -- 组合根访问（与既有命令代码的 self._xxx 命名保持一致） --------------

    @property
    def _service(self) -> Any:
        return getattr(self._shell, "service", None)

    @property
    def _user_scope(self) -> str:
        return str(getattr(self._shell, "user_scope", "local-desktop"))

    @property
    def _intake(self) -> Any:
        return getattr(self._shell, "intake", None)

    @property
    def _mcp_catalog(self) -> Any:
        return getattr(self._shell, "mcp_catalog", None)

    @property
    def _role_catalog(self) -> Any:
        return getattr(self._shell, "role_catalog", None)

    @property
    def _model_catalog(self) -> Any:
        return getattr(self._shell, "model_catalog", None)

    @property
    def _session_models(self) -> Any:
        return getattr(self._shell, "session_models", None)

    @property
    def _role_model_resolver(self) -> Callable[[str], str | None] | None:
        return getattr(self._shell, "role_model_resolver", None)

    @property
    def _delivery(self) -> Any:
        return getattr(self._shell, "delivery", None)

    @property
    def _stream_hub(self) -> Any:
        return getattr(self._shell, "stream_hub", None)

    @property
    def _view_store(self) -> Any:
        return getattr(self._shell, "view_store", None)

    @property
    def _token_counter(self) -> Callable[[str, str | None], tuple[int, bool]]:
        return self._shell.token_counter

    # -- 写入口 / 生命周期 ---------------------------------------------------

    def _set_state(self, **changes: Any) -> None:
        """命令写回组合根聚合 state（由 facade 统一广播到各切片）。"""

        self._shell.apply_state(**changes)

    def _track_inflight_cancellable(self) -> None:
        """在**本 VM** 的 notifier 登记，保证本 VM dispose 时取消自己的任务。"""

        self._notifier.track_inflight_cancellable()

    def _mark_inflight_committing(self) -> None:
        self._notifier.mark_inflight_committing()

    def _error_code(self, error: Exception) -> str:
        return self._shell.error_code(error)

    def _dispatch_reason(self, result: Any) -> Any:
        return self._shell.dispatch_reason(result)

    async def _refresh(
        self,
        session_id: str | None = None,
        *,
        preserve_stream: bool = False,
        silent: bool = False,
    ) -> None:
        await self._shell.refresh(session_id, preserve_stream=preserve_stream, silent=silent)
