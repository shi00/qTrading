"""ExecutionControl 切片 VM（F-12b）：执行/轮次控制与决定卡、费用耗时展示。

字段归属见 ``EXECUTION_FIELDS``；控制命令只作用于目标执行，不连带其它执行。
命令直接写组合根聚合 state（单一写入口）。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterable
from typing import Any

from core.agent_types import ExecutionControlKind
from ui.viewmodels.research_observer_slice_base import ResearchObserverSliceViewModel
from ui.viewmodels.research_observer_view_model import (
    _CONTROL_COMMAND_KEY_PREFIX,
    ControlActionView,
    ControlResultView,
    ExecutionControlReceipt,
    ExecutionControlRequest,
    ExecutionNodeView,
    RetryExecutionRequest,
    control_actions_for,
)


class ExecutionControlViewModel(ResearchObserverSliceViewModel):
    """执行控制切片：暂停/继续/终止/未知结案/重试/撤回与决定卡状态。"""

    def __init__(self, shell: Any, owned: Iterable[str]) -> None:
        super().__init__(shell, owned)

    # ------------------------------------------------------------------
    # W-01 执行控制（显式命令族；只作用于目标执行，不连带其它执行）
    # ------------------------------------------------------------------

    def execution_node(self, execution_id: str) -> ExecutionNodeView | None:
        """按执行身份取当前投影节点（未知返回 ``None``，不按猜测提交）。"""

        for node in self._state.execution_nodes:
            if node.execution_id == execution_id:
                return node
        return None

    def control_actions(self, execution_id: str) -> tuple[ControlActionView, ...]:
        """取某执行节点的控制动作表（不可用动作给原因 key）。"""

        node = self.execution_node(execution_id)
        if node is None:
            return ()
        return control_actions_for(node, root=self._root_for(node))

    async def pause_execution(self, execution_id: str) -> None:
        """暂停目标执行（关该执行的派发门，不连带其它执行/轮次）。"""

        await self._submit_control(ExecutionControlKind.PAUSE, execution_id)

    async def resume_execution(self, execution_id: str) -> None:
        """继续暂停中的目标执行（从持久状态重开派发门）。"""

        await self._submit_control(ExecutionControlKind.RESUME, execution_id)

    async def terminate_execution(self, execution_id: str, *, reason: str) -> None:
        """终止目标执行（必填终止原因；不释放未核实名额）。"""

        await self._submit_control(ExecutionControlKind.TERMINATE, execution_id, reason=reason)

    async def close_unknown_execution(self, execution_id: str, *, reason: str) -> None:
        """未知结案（必填证据原因；落 ``closed_unknown``，不伪装完成，R21）。"""

        await self._submit_control(ExecutionControlKind.CLOSE_UNKNOWN, execution_id, reason=reason)

    async def withdraw_execution(self, execution_id: str) -> None:
        """撤回排队项（仅未派发排队项；已派发一律拒绝，不按撤回处理）。"""

        await self._submit_control(ExecutionControlKind.WITHDRAW_QUEUED, execution_id)

    def prompt_control_reason(self, execution_id: str, kind: str) -> None:
        """进入终止/未知结案的原因输入态（原因必填，UI 不预设默认原因）。"""

        if kind not in (ExecutionControlKind.TERMINATE.value, ExecutionControlKind.CLOSE_UNKNOWN.value):
            return
        self._set_state(
            control_reason_execution_id=execution_id,
            control_reason_kind=kind,
            control_reason_text="",
            control_reason_error_key=None,
        )

    def cancel_control_reason(self) -> None:
        """取消原因输入（不发命令）。"""

        self._set_state(
            control_reason_execution_id=None,
            control_reason_kind=None,
            control_reason_text="",
            control_reason_error_key=None,
        )

    def update_control_reason(self, text: str) -> None:
        """更新原因输入（仅本地展示态，不触达执行）。"""

        self._set_state(control_reason_text=text, control_reason_error_key=None)

    async def submit_control_reason(self) -> None:
        """提交带原因的终止/未知结案（空原因不发命令，如实标必填）。"""

        execution_id = self._state.control_reason_execution_id
        kind = self._state.control_reason_kind
        reason = self._state.control_reason_text.strip()
        if execution_id is None or kind is None:
            return
        if not reason:
            self._set_state(control_reason_error_key="agent_research_control_reason_required")
            return
        self._set_state(control_reason_execution_id=None, control_reason_kind=None, control_reason_text="")
        if kind == ExecutionControlKind.TERMINATE.value:
            await self.terminate_execution(execution_id, reason=reason)
        elif kind == ExecutionControlKind.CLOSE_UNKNOWN.value:
            await self.close_unknown_execution(execution_id, reason=reason)

    def _resolve_retry_target(self, root: ExecutionNodeView, node_id: str) -> tuple[ExecutionNodeView | None, str]:
        """在根执行子树内按计划 ``node_id`` 唯一解析目标叶（不猜）。

        返回 ``(目标, "")``；缺失返回 ``CONTROL_TARGET_UNAVAILABLE``，同一子树内
        多个执行共享同一 ``node_id``（跨轮历史/异常投影）返回
        ``CONTROL_TARGET_AMBIGUOUS``——两者都显式拒绝，绝不按首个命中提交（R21）。
        """

        wanted = (node_id or "").strip()
        if not wanted:
            return None, "CONTROL_TARGET_UNAVAILABLE"
        children: dict[str | None, list[ExecutionNodeView]] = {}
        for item in self._state.execution_nodes:
            children.setdefault(item.parent_execution_id, []).append(item)
        matches: list[ExecutionNodeView] = []
        seen: set[str] = set()
        stack = list(children.get(root.execution_id, ()))
        while stack:
            current = stack.pop()
            if current.execution_id == root.execution_id or current.execution_id in seen:
                continue
            seen.add(current.execution_id)
            if current.node_id == wanted:
                matches.append(current)
            stack.extend(children.get(current.execution_id, ()))
        if len(matches) == 1:
            return matches[0], ""
        return None, "CONTROL_TARGET_AMBIGUOUS" if len(matches) > 1 else "CONTROL_TARGET_UNAVAILABLE"

    async def retry_execution(self, execution_id: str, target_node_id: str) -> None:
        """重试某单任务（``execution_id`` 为根执行，``target_node_id`` 为计划 node_id）。"""

        if self._service is None or not self._state.available:
            self._set_state(last_error_code="CONTROL_UNAVAILABLE")
            return
        node = self.execution_node(execution_id)
        if node is None or node.parent_execution_id is not None or node.current_round_id is None:
            self._set_control_error(execution_id, "retry", "CONTROL_TARGET_UNAVAILABLE")
            return
        target, resolution_error = self._resolve_retry_target(node, target_node_id)
        if target is None:
            self._set_control_error(execution_id, "retry", resolution_error)
            return
        if self._state.control_pending_execution_id is not None:
            return
        session_id = self._shell.state.session_id
        if session_id is None:
            self._set_control_error(execution_id, "retry", "CONTROL_SESSION_UNAVAILABLE")
            return
        command_id = self._control_command_id("retry", execution_id, node.revision, target.node_id)
        request = RetryExecutionRequest(
            user_scope=self._user_scope,
            session_id=session_id,
            execution_id=execution_id,
            client_command_id=command_id,
            expected_execution_revision=node.revision,
            round_id=node.current_round_id,
            targets=(target.node_id,),
        )
        self._set_state(control_pending_execution_id=execution_id, last_error_code=None)
        try:
            receipt = await self._service.retry_execution(request)
        except asyncio.CancelledError:
            self._set_state(control_pending_execution_id=None)
            raise
        except Exception as error:  # facade 已脱敏；如实报码，不伪装成功
            self._set_control_error(execution_id, "retry", self._error_code(error))
            return
        self._set_state(
            control_pending_execution_id=None,
            control_result=ControlResultView(
                execution_id=execution_id,
                kind="retry",
                display_state="planned" if receipt.applied else node.display_state,
                applied=receipt.applied,
                replayed=receipt.replayed,
                reason=receipt.dispatch_reason or receipt.reason,
                error_code=None,
                released_slot_count=0,
                open_slot_count=0,
                native_control_state=receipt.dispatch_state,
            ),
        )
        await self._refresh(self._shell.state.session_id)

    async def _submit_control(
        self,
        kind: ExecutionControlKind,
        execution_id: str,
        *,
        reason: str | None = None,
    ) -> None:
        """提交单条控制命令：CAS 预期版取当前投影，成功/冲突/未知如实落状态。"""

        if self._service is None or not self._state.available:
            self._set_state(last_error_code="CONTROL_UNAVAILABLE")
            return
        node = self.execution_node(execution_id)
        if node is None:
            self._set_control_error(execution_id, kind.value, "CONTROL_TARGET_UNAVAILABLE")
            return
        if kind in (ExecutionControlKind.TERMINATE, ExecutionControlKind.CLOSE_UNKNOWN):
            cleaned = (reason or "").strip()
            if not cleaned:
                self._set_control_error(execution_id, kind.value, "CONTROL_REASON_REQUIRED")
                return
            reason = cleaned
        if self._state.control_pending_execution_id is not None:
            return
        session_id = self._shell.state.session_id
        if session_id is None:
            self._set_control_error(execution_id, kind.value, "CONTROL_SESSION_UNAVAILABLE")
            return
        request = ExecutionControlRequest(
            user_scope=self._user_scope,
            session_id=session_id,
            execution_id=execution_id,
            client_command_id=self._control_command_id(kind.value, execution_id, node.revision, reason),
            expected_execution_revision=node.revision,
            kind=kind,
            round_id=node.current_round_id,
            reason=reason,
        )
        self._set_state(control_pending_execution_id=execution_id, last_error_code=None)
        try:
            receipt = await self._service.control(request)
        except asyncio.CancelledError:
            # R2：取消必须传播；先释放在途标记，避免存续期间永久禁用控制。
            self._set_state(control_pending_execution_id=None)
            raise
        except Exception as error:  # facade 已脱敏；如实报码，不伪装已生效
            self._set_control_error(execution_id, kind.value, self._error_code(error))
            return
        if not isinstance(receipt, ExecutionControlReceipt):
            # 契约收窄：非控制回执不得读成控制成功（R21）。
            self._set_control_error(execution_id, kind.value, "CONTROL_UNTYPED_RECEIPT")
            return
        self._set_state(
            control_pending_execution_id=None,
            control_result=ControlResultView(
                execution_id=execution_id,
                kind=kind.value,
                display_state=receipt.display_state,
                applied=receipt.applied,
                replayed=receipt.replayed,
                reason=receipt.reason,
                error_code=None,
                released_slot_count=len(receipt.released_slot_ids),
                open_slot_count=len(receipt.open_slot_ids),
                native_control_state=receipt.native_control_state,
            ),
        )
        await self._refresh(self._shell.state.session_id)

    def _set_control_error(self, execution_id: str, kind: str, error_code: str) -> None:
        node = self.execution_node(execution_id)
        self._set_state(
            control_pending_execution_id=None,
            control_result=ControlResultView(
                execution_id=execution_id,
                kind=kind,
                display_state=node.display_state if node is not None else "",
                applied=False,
                replayed=False,
                reason=None,
                error_code=error_code,
                released_slot_count=0,
                open_slot_count=0,
                native_control_state="unknown",
            ),
        )

    def _root_for(self, node: ExecutionNodeView) -> ExecutionNodeView | None:
        current = node
        for _ in range(32):  # 防御异常深链；仍找不到即未知（不猜根）
            if current.parent_execution_id is None:
                return current
            parent = self.execution_node(current.parent_execution_id)
            if parent is None:
                return None
            current = parent
        return None

    @staticmethod
    def _control_command_id(kind: str, execution_id: str, revision: int, extra: str | None) -> str:
        suffix = hashlib.sha256((extra or "").encode("utf-8")).hexdigest()[:12]
        return f"{_CONTROL_COMMAND_KEY_PREFIX}{kind}:{execution_id}:{revision}:{suffix}"
