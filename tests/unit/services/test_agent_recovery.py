"""D-03 启动隔离与手动恢复单元测试（HANDOFF §8.4；设计 §10.6）。

用假控制面/假登记面验证行为契约（无真实 DB/DBOS）：

- 启动隔离：读满分页后才取消（固定集合）、先保存原状态再取消、派发门闩先关、
  任一步失败不得 launch（``ready=False``）、复查仍在途即阻塞；
- 手动恢复：只 resume 被授予的精确集合（A 不动 B），用户终止/终态由 DAO 拒绝
  并进入 ``blocked``，resume 失败不冒充完整恢复；
- R2：``CancelledError`` 穿透（不转成 ready=False 吞掉）。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from core.agent_types import (
    DispatchCloseFact,
    DispatchCloseRequest,
    RecoveryExecution,
    RecoveryGrantFact,
    RecoveryGrantRequest,
    StartupIsolationRecord,
)
from services.agent_service.recovery import (
    ISOLATION_PAGE_SIZE,
    STARTUP_WORKFLOW_NAMES,
    VERSION_UNPROVEN,
    resume_selected_workflows,
    run_startup_isolation,
)

pytestmark = pytest.mark.unit

_APP = "qtrading-agent-runtime"
_VERSION = "0.11.7"
_OTHER_VERSION = "0.11.6"


@dataclass
class _Native:
    workflow_id: str
    status: str
    queue_name: str | None = None
    parent_workflow_id: str | None = None
    name: str | None = None
    application_name: str | None = _APP
    application_version: str | None = _VERSION


def _allowed(value: Any) -> set[str]:
    return {value} if isinstance(value, str) else set(value)


class _FakeClient:
    """假原生控制面：按分页返回在途集合，记录 cancel/resume。"""

    def __init__(self, active: list[_Native]) -> None:
        self._active = {item.workflow_id: item for item in active}
        self.list_calls: list[dict[str, Any]] = []
        self.cancelled: list[tuple[str, ...]] = []
        self.resumed: list[str] = []
        self.list_error: BaseException | None = None
        self.cancel_error: BaseException | None = None
        self.verify_error: BaseException | None = None
        self.resume_error: BaseException | None = None
        #: 按 ID 注入 resume 失败（验证「叶未接续则父不推进」）。
        self.resume_error_workflows: set[str] = set()
        self.cancel_effect = True
        self.list_ignores_offset = False
        self.vanishes_after_cancel = False

    @staticmethod
    def _name(item: _Native) -> str:
        return item.name if item.name is not None else item.workflow_id.split(":", 1)[0]

    def _matches_scope(self, item: _Native, kwargs: dict[str, Any]) -> bool:
        app_version = kwargs.get("app_version")
        if app_version is not None and item.application_version not in _allowed(app_version):
            return False
        application_name = kwargs.get("application_name")
        if (
            application_name is not None
            and item.application_name is not None
            and item.application_name not in _allowed(application_name)
        ):
            return False
        name_filter = kwargs.get("name")
        return not (name_filter is not None and self._name(item) not in _allowed(name_filter))

    async def list_workflows_async(self, **kwargs: Any) -> list[Any]:
        self.list_calls.append(kwargs)
        if "workflow_ids" in kwargs:
            if self.verify_error is not None:
                raise self.verify_error
            if self.vanishes_after_cancel and not kwargs.get("app_version"):
                return []
            ids = kwargs["workflow_ids"]
            return [
                _Native(
                    workflow_id=item,
                    status=self._active[item].status,
                    parent_workflow_id=self._active[item].parent_workflow_id,
                    application_version=self._active[item].application_version,
                    application_name=self._active[item].application_name,
                )
                for item in ids
                if item in self._active and self._matches_scope(self._active[item], kwargs)
            ]
        if self.list_error is not None:
            raise self.list_error
        limit = kwargs.get("limit", ISOLATION_PAGE_SIZE)
        offset = 0 if self.list_ignores_offset else kwargs.get("offset", 0)
        items = sorted(self._active.values(), key=lambda item: item.workflow_id)
        status_filter = kwargs.get("status")
        if status_filter is not None:
            allowed = _allowed(status_filter)
            items = [item for item in items if item.status in allowed]
        items = [item for item in items if self._matches_scope(item, kwargs)]
        parent_filter = kwargs.get("parent_workflow_id")
        if parent_filter is not None:
            allowed_parents = _allowed(parent_filter)
            items = [item for item in items if item.parent_workflow_id in allowed_parents]
        return [
            _Native(
                workflow_id=item.workflow_id,
                status=item.status,
                parent_workflow_id=item.parent_workflow_id,
                application_version=item.application_version,
                application_name=item.application_name,
            )
            for item in items[offset : offset + limit]
        ]

    async def cancel_workflows_async(self, workflow_ids: list[str], *, cancel_children: bool = False) -> None:
        if self.cancel_error is not None:
            raise self.cancel_error
        self.cancelled.append(tuple(workflow_ids))
        if self.cancel_effect:
            for workflow_id in workflow_ids:
                if workflow_id in self._active:
                    self._active[workflow_id].status = "CANCELLED"

    async def resume_workflows_async(self, workflow_ids: list[str]) -> Any:
        if self.resume_error is not None:
            raise self.resume_error
        for workflow_id in workflow_ids:
            if workflow_id in self.resume_error_workflows:
                raise RuntimeError("resume failed")
        self.resumed.extend(workflow_ids)
        return []


@dataclass
class _FakeRegistry:
    """假应用登记面：记录门闩/保存/回填/授予，可注入失败。"""

    registered: tuple[RecoveryExecution, ...] = ()
    list_error: BaseException | None = None
    save_error: BaseException | None = None
    fence_error: BaseException | None = None
    finalize_error: BaseException | None = None
    grant: RecoveryGrantFact | None = None
    calls: list[str] = field(default_factory=list)
    saved_records: list[StartupIsolationRecord] = field(default_factory=list)
    finalized: list[tuple[str, str]] = field(default_factory=list)
    fence_requests: list[DispatchCloseRequest] = field(default_factory=list)
    grant_requests: list[RecoveryGrantRequest] = field(default_factory=list)
    #: 授权事务发生时（只读）原生列举的次数，用于验证「先核叶终态、再授予」。
    client_ref: Any = None
    native_list_calls_at_grant: list[int] = field(default_factory=list)

    async def list_recovery_executions(self, user_scope: str) -> tuple[RecoveryExecution, ...]:
        self.calls.append("list")
        if self.list_error is not None:
            raise self.list_error
        return self.registered

    async def mark_dispatch_closed(self, request: DispatchCloseRequest) -> DispatchCloseFact:
        self.calls.append("fence")
        if self.fence_error is not None:
            raise self.fence_error
        self.fence_requests.append(request)
        return DispatchCloseFact(user_scope=request.user_scope, closed_execution_ids=())

    async def save_startup_isolation(self, record: StartupIsolationRecord) -> str:
        self.calls.append("save")
        if self.save_error is not None:
            raise self.save_error
        self.saved_records.append(record)
        from core.agent_types import stable_id

        return stable_id("command", [record.user_scope, record.target_id, record.client_command_id])

    async def finalize_startup_isolation(
        self, *, user_scope: str, isolation_command_id: str, receipt_payload: str
    ) -> None:
        self.calls.append("finalize")
        if self.finalize_error is not None:
            raise self.finalize_error
        self.finalized.append((isolation_command_id, receipt_payload))

    async def grant_recovery_epoch(self, request: RecoveryGrantRequest) -> RecoveryGrantFact:
        self.calls.append("grant")
        self.grant_requests.append(request)
        if self.client_ref is not None:
            self.native_list_calls_at_grant.append(len(self.client_ref.list_calls))
        assert self.grant is not None
        return self.grant


def _execution(execution_id: str, workflow_id: str | None, **overrides: Any) -> RecoveryExecution:
    values: dict[str, Any] = {
        "execution_id": execution_id,
        "session_id": "session-1",
        "execution_kind": "root",
        "display_state": "running",
        "owner_epoch": 1,
        "dispatch_closed": False,
        "ended_at": None,
        "round_id": "round-1",
        "round_number": 1,
        "workflow_id": workflow_id,
        "run_epoch": 1,
        "stop_reason": None,
    }
    values.update(overrides)
    return RecoveryExecution(**values)


async def _isolate(client: _FakeClient, registry: _FakeRegistry, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "user_scope": "user-1",
        "isolation_id": "startup-batch-1",
        "target_id": _APP,
        "client": client,
        "registry": registry,
        "application_name": _APP,
        "app_version": _VERSION,
    }
    kwargs.update(overrides)
    return await run_startup_isolation(**kwargs)


class TestStartupIsolation:
    async def test_reads_every_page_before_cancel_and_unions_registered(self) -> None:
        active = [
            _Native(
                workflow_id=f"agent_leaf:wf-{index:03d}", status="PENDING", parent_workflow_id="agent_research:root-1"
            )
            for index in range(150)
        ]
        active.append(_Native(workflow_id="agent_research:root-1", status="DELAYED"))
        active.append(
            _Native(workflow_id="agent_leaf:suspended", status="SUSPENDED", parent_workflow_id="agent_research:root-1")
        )
        client = _FakeClient(active)
        registry = _FakeRegistry(
            registered=(
                _execution("exec-1", "agent_research:registered-1"),
                _execution("exec-2", "agent_research:root-1"),
            )
        )

        receipt = await _isolate(client, registry)

        assert receipt.ready is True
        assert receipt.blocking_reasons == ()
        # 读满两页才取消（固定集合后再取消）
        assert [call.get("offset") for call in client.list_calls if "workflow_ids" not in call] == [
            0,
            ISOLATION_PAGE_SIZE,
        ]
        assert len(client.cancelled) == 1
        cancelled = client.cancelled[0]
        assert set(cancelled) == {item.workflow_id for item in active}
        assert list(cancelled) == sorted(cancelled)
        # 登记但原生查无此行（无法证明同版本）不进入取消集，只如实标记
        assert receipt.unproven_version_workflow_ids == ("agent_research:registered-1",)
        assert dict(receipt.original_states)["agent_research:registered-1"] == VERSION_UNPROVEN
        # 原状态快照包含原生在途项
        original = dict(receipt.original_states)
        assert original["agent_research:root-1"] == "DELAYED"
        # 先保存再取消、先关门闩
        assert registry.calls[:3] == ["list", "save", "fence"]
        assert registry.saved_records[0].snapshot
        assert registry.fence_requests[0].workflow_ids == (
            "agent_research:registered-1",
            "agent_research:root-1",
        )

    async def test_registered_terminal_native_state_is_read_back_not_absent(self) -> None:
        """R15：登记项原生已终态（被在途过滤）时按同版本谓词补读，如实区分终态与不可证明。"""

        client = _FakeClient(
            [
                _Native("agent_research:done-1", "SUCCESS"),
                _Native("agent_research:stopped-1", "CANCELLED"),
                _Native("agent_leaf:a", "PENDING", parent_workflow_id="agent_research:done-1"),
            ]
        )
        registry = _FakeRegistry(
            registered=(
                _execution("exec-1", "agent_research:done-1"),
                _execution("exec-2", "agent_research:stopped-1"),
                _execution("exec-3", "agent_research:gone-1"),
            )
        )

        receipt = await _isolate(client, registry)

        original = dict(receipt.original_states)
        assert original["agent_research:done-1"] == "SUCCESS"
        assert original["agent_research:stopped-1"] == "CANCELLED"
        assert original["agent_leaf:a"] == "PENDING"
        # 补读仍查无此行：无法证明同应用同版本，不取消、如实标记
        assert original["agent_research:gone-1"] == VERSION_UNPROVEN
        assert receipt.unproven_version_workflow_ids == ("agent_research:gone-1",)
        # 已终态与不可证明项都不进入取消集（零改写）
        assert client.cancelled == [("agent_leaf:a",)]
        assert receipt.cancelled_workflow_ids == ("agent_leaf:a",)
        assert receipt.ready is True

    async def test_registered_other_version_is_not_cancelled(self) -> None:
        """①：版本谓词必须贯穿登记补读——别的制品版本的在途执行（含其直属叶）不得被误杀。"""

        client = _FakeClient(
            [
                _Native("agent_leaf:mine", "PENDING", parent_workflow_id="agent_research:old"),
                _Native("agent_research:old", "PENDING", application_version=_OTHER_VERSION),
            ]
        )
        registry = _FakeRegistry(registered=(_execution("exec-old", "agent_research:old"),))

        receipt = await _isolate(client, registry)

        assert client.cancelled == []
        assert receipt.cancelled_workflow_ids == ()
        assert receipt.unproven_version_workflow_ids == ("agent_leaf:mine", "agent_research:old")
        assert dict(receipt.original_states)["agent_research:old"] == VERSION_UNPROVEN
        assert receipt.unproven_ownership_workflow_ids == ()
        assert receipt.ready is True

    async def test_foreign_business_database_workflow_is_not_cancelled_and_blocks(self) -> None:
        """N06：切库 N→N+1 时旧业务库原生在途执行未登记，必须零改写并阻塞 launch。"""

        client = _FakeClient(
            [
                _Native("agent_research:foreign-root", "PENDING"),
                _Native(
                    "agent_leaf:foreign-leaf",
                    "ENQUEUED",
                    parent_workflow_id="agent_research:foreign-root",
                ),
                _Native("agent_research:mine", "PENDING"),
                _Native("agent_leaf:mine-leaf", "DELAYED", parent_workflow_id="agent_research:mine"),
            ]
        )
        registry = _FakeRegistry(registered=(_execution("exec-mine", "agent_research:mine"),))

        receipt = await _isolate(client, registry)

        # 只清理当前业务库已归属子树；旧库执行零改写
        assert client.cancelled == [("agent_leaf:mine-leaf", "agent_research:mine")]
        assert receipt.cancelled_workflow_ids == ("agent_leaf:mine-leaf", "agent_research:mine")
        assert client._active["agent_research:foreign-root"].status == "PENDING"
        assert client._active["agent_leaf:foreign-leaf"].status == "ENQUEUED"
        # 归属不可证如实报告并阻塞（不得宣称 0 派发后 launch）
        assert receipt.unproven_ownership_workflow_ids == (
            "agent_leaf:foreign-leaf",
            "agent_research:foreign-root",
        )
        assert receipt.blocking_reasons == ("ownership_unproven",)
        assert receipt.ready is False
        assert dict(receipt.original_states)["agent_research:foreign-root"] == "PENDING"

    async def test_user_terminated_registered_workflow_is_not_cancelled(self) -> None:
        """④：用户终止（CANCELLED）不得再进取消集（DBOS 会把非 SUCCESS/ERROR 改写状态）。"""

        client = _FakeClient([_Native("agent_research:stopped", "CANCELLED")])
        registry = _FakeRegistry(registered=(_execution("exec-1", "agent_research:stopped"),))

        receipt = await _isolate(client, registry)

        assert client.cancelled == []
        assert receipt.cancelled_workflow_ids == ()
        assert dict(receipt.original_states)["agent_research:stopped"] == "CANCELLED"
        assert receipt.ready is True

    async def test_missing_row_after_cancel_is_not_ready(self) -> None:
        """复查缺行不能证明原在途已退出：不得把缺行当成功。"""

        client = _FakeClient(
            [
                _Native("agent_research:root-1", "SUCCESS"),
                _Native("agent_leaf:a", "PENDING", parent_workflow_id="agent_research:root-1"),
            ]
        )
        client.vanishes_after_cancel = True
        registry = _FakeRegistry(registered=(_execution("exec-root", "agent_research:root-1"),))

        receipt = await _isolate(client, registry)

        assert receipt.ready is False
        assert receipt.unverified_workflow_ids == ("agent_leaf:a",)
        assert "cancel_unverified" in receipt.blocking_reasons

    async def test_registered_state_read_failure_blocks_without_cancel(self) -> None:
        """R15 负例：补读失败即无法证明登记项已结案，不得取消/launch。"""

        client = _FakeClient([_Native("agent_research:stopped-1", "CANCELLED")])
        client.verify_error = RuntimeError("by-id read broken")
        registry = _FakeRegistry(registered=(_execution("exec-1", "agent_research:stopped-1"),))

        receipt = await _isolate(client, registry)

        assert receipt.ready is False
        assert "registered_state_read_failed" in receipt.blocking_reasons
        assert client.cancelled == []
        assert registry.calls == ["list"]

    async def test_empty_snapshot_is_ready_without_cancel(self) -> None:
        client = _FakeClient([])
        receipt = await _isolate(client, _FakeRegistry())
        assert receipt.ready is True
        assert receipt.isolated_workflow_ids == ()
        assert client.cancelled == []

    async def test_native_listing_failure_blocks_without_cancel(self) -> None:
        client = _FakeClient([_Native("agent_leaf:a", "PENDING")])
        client.list_error = RuntimeError("pagination broken")
        receipt = await _isolate(client, _FakeRegistry())
        assert receipt.ready is False
        assert "native_listing_failed" in receipt.blocking_reasons
        assert client.cancelled == []

    async def test_partial_pagination_failure_does_not_cancel(self) -> None:
        """第一页成功、第二页失败：集合不完整即不得取消（避免漏项）。"""

        class _FlakyClient(_FakeClient):
            async def list_workflows_async(self, **kwargs: Any) -> list[Any]:
                if kwargs.get("offset"):
                    raise RuntimeError("second page broken")
                return await super().list_workflows_async(**kwargs)

        client = _FlakyClient([_Native(f"agent_leaf:wf-{i:03d}", "ENQUEUED") for i in range(120)])
        receipt = await _isolate(client, _FakeRegistry())
        assert receipt.ready is False
        assert client.cancelled == []

    async def test_unsaved_isolation_record_blocks_without_cancel(self) -> None:
        client = _FakeClient([_Native("agent_leaf:a", "PENDING")])
        registry = _FakeRegistry(save_error=RuntimeError("insert failed"))
        receipt = await _isolate(client, registry)
        assert receipt.ready is False
        assert "isolation_record_unsaved" in receipt.blocking_reasons
        assert client.cancelled == []
        assert registry.calls == ["list", "save"]

    async def test_dispatch_fence_failure_blocks_without_cancel(self) -> None:
        client = _FakeClient([_Native("agent_leaf:a", "PENDING")])
        registry = _FakeRegistry(fence_error=RuntimeError("fence failed"))
        receipt = await _isolate(client, registry)
        assert receipt.ready is False
        assert "dispatch_fence_unsaved" in receipt.blocking_reasons
        assert client.cancelled == []
        assert "finalize" in registry.calls

    async def test_cancel_failure_blocks(self) -> None:
        client = _FakeClient(
            [
                _Native("agent_research:root-1", "SUCCESS"),
                _Native("agent_leaf:a", "PENDING", parent_workflow_id="agent_research:root-1"),
            ]
        )
        client.cancel_error = RuntimeError("cancel unknown")
        registry = _FakeRegistry(registered=(_execution("exec-root", "agent_research:root-1"),))
        receipt = await _isolate(client, registry)
        assert receipt.ready is False
        assert "cancel_failed" in receipt.blocking_reasons

    async def test_cancel_unverified_blocks(self) -> None:
        client = _FakeClient(
            [
                _Native("agent_research:root-1", "SUCCESS"),
                _Native("agent_leaf:a", "PENDING", parent_workflow_id="agent_research:root-1"),
            ]
        )
        client.cancel_effect = False  # 取消未生效（模拟未知/失败静默）
        registry = _FakeRegistry(registered=(_execution("exec-root", "agent_research:root-1"),))
        receipt = await _isolate(client, registry)
        assert receipt.ready is False
        assert receipt.unverified_workflow_ids == ("agent_leaf:a",)
        assert "cancel_unverified" in receipt.blocking_reasons

    async def test_finalize_failure_blocks_launch(self) -> None:
        client = _FakeClient([_Native("agent_leaf:a", "PENDING")])
        registry = _FakeRegistry(finalize_error=RuntimeError("update failed"))
        receipt = await _isolate(client, registry)
        assert receipt.ready is False
        assert "isolation_receipt_unsaved" in receipt.blocking_reasons

    async def test_cancelled_error_propagates(self) -> None:
        """R2：取消不吞（不转成 ready=False）。"""

        client = _FakeClient(
            [
                _Native("agent_research:root-1", "SUCCESS"),
                _Native("agent_leaf:a", "PENDING", parent_workflow_id="agent_research:root-1"),
            ]
        )
        client.cancel_error = asyncio.CancelledError()
        registry = _FakeRegistry(registered=(_execution("exec-root", "agent_research:root-1"),))
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await _isolate(client, registry)
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert client.cancelled == []


def _granted(*execution_ids: str, workflow_ids: tuple[str, ...] = ()) -> RecoveryGrantFact:
    return RecoveryGrantFact(
        user_scope="user-1",
        owner_epoch=9,
        run_epoch=9,
        granted_execution_ids=tuple(execution_ids),
        workflow_ids=workflow_ids,
        blocked=(),
    )


class TestManualRecovery:
    async def test_resumes_only_granted_ids(self) -> None:
        client = _FakeClient([])
        registry = _FakeRegistry(
            registered=(
                _execution("exec-a", "agent_research:a"),
                _execution("exec-b", "agent_research:b"),
            ),
            client_ref=client,
            grant=RecoveryGrantFact(
                user_scope="user-1",
                owner_epoch=9,
                run_epoch=9,
                granted_execution_ids=("exec-a",),
                workflow_ids=("agent_research:a",),
                blocked=(("exec-b", "user_termination"),),
            ),
        )
        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a", "exec-b"),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )
        assert receipt.ready is True
        assert client.resumed == ["agent_research:a"]
        assert receipt.blocked == (("exec-b", "user_termination"),)
        assert registry.grant_requests[0].execution_ids == ("exec-a", "exec-b")
        assert registry.grant_requests[0].application_version == _VERSION
        # 先核叶终态（只读）再提交授权：两个候选 root 的列举都发生在 grant 之前
        assert registry.native_list_calls_at_grant == [2]

    async def test_all_candidates_blocked_is_not_ready(self) -> None:
        client = _FakeClient([])
        registry = _FakeRegistry(
            registered=(_execution("exec-b", "agent_research:b"),),
            grant=RecoveryGrantFact(
                user_scope="user-1",
                owner_epoch=9,
                run_epoch=9,
                granted_execution_ids=(),
                workflow_ids=(),
                blocked=(("exec-b", "user_termination"),),
            ),
        )
        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-b",),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )
        assert receipt.ready is False
        assert receipt.blocking_reasons == ("no_granted_execution",)
        assert client.resumed == []

    async def test_mixed_batch_grants_pending_items_and_resumes_both(self) -> None:
        """混合批次：已授权项不重复授予，待授予项提交授权，两类合并后统一复接。"""

        client = _FakeClient(
            [
                _Native("agent_leaf:a:r1:n1", "CANCELLED", parent_workflow_id="agent_research:a"),
                _Native("agent_leaf:c:r1:n1", "CANCELLED", parent_workflow_id="agent_research:c"),
            ]
        )
        registry = _FakeRegistry(
            registered=(
                _execution("exec-a", "agent_research:a", owner_epoch=9, run_epoch=9),
                _execution("exec-b", "agent_research:b", owner_epoch=1, run_epoch=1, stop_reason="user_termination"),
                _execution("exec-c", "agent_research:c", owner_epoch=1, run_epoch=1),
                _execution("exec-d", "agent_research:d", owner_epoch=9, run_epoch=9, dispatch_closed=True),
            ),
            client_ref=client,
            grant=RecoveryGrantFact(
                user_scope="user-1",
                owner_epoch=9,
                run_epoch=9,
                granted_execution_ids=("exec-c",),
                workflow_ids=("agent_research:c",),
                blocked=(("exec-d", "epoch_not_advanced"),),
            ),
        )

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a", "exec-b", "exec-c", "exec-d"),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is True
        # 只对需要新代次的项提交授权：已授权项不重复授予，用户终止项不进授权
        assert [request.execution_ids for request in registry.grant_requests] == [("exec-c", "exec-d")]
        # 必要叶核对覆盖全部可恢复 root（a/c/d），且全部发生在提交授权之前
        assert registry.native_list_calls_at_grant == [3]
        assert receipt.granted_execution_ids == ("exec-a", "exec-c")
        assert set(receipt.resumed_workflow_ids) == {
            "agent_leaf:a:r1:n1",
            "agent_research:a",
            "agent_leaf:c:r1:n1",
            "agent_research:c",
        }
        # 混合批次不得整体拒掉合法待恢复项，也不得静默复活被拒项
        assert dict(receipt.blocked) == {"exec-b": "user_termination", "exec-d": "epoch_not_advanced"}
        assert {"agent_research:b", "agent_research:d"}.isdisjoint(client.resumed)

    async def test_mixed_batch_leaf_failure_grants_nothing(self) -> None:
        """混合批次的必要叶不可核：零授予、零复接（已授权项也只报不推进）。"""

        client = _FakeClient([])
        client.list_error = RuntimeError("leaf listing broken")
        registry = _FakeRegistry(
            registered=(
                _execution("exec-a", "agent_research:a", owner_epoch=9, run_epoch=9),
                _execution("exec-c", "agent_research:c", owner_epoch=1, run_epoch=1),
            ),
        )

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a", "exec-c"),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is False
        assert receipt.blocking_reasons == ("leaf_resolution_failed", "leaf_resolution_failed:RuntimeError")
        assert registry.grant_requests == []
        assert client.resumed == []
        assert receipt.granted_execution_ids == ("exec-a",)

    async def test_all_unrecoverable_selection_is_not_ready_without_grant(self) -> None:
        """整批不可恢复：不提交授权、不列举、不复接，如实报精确拒绝码。"""

        client = _FakeClient([])
        registry = _FakeRegistry(
            registered=(
                _execution("exec-a", "agent_research:a", stop_reason="user_termination"),
                _execution("exec-b", "agent_research:b", display_state="partial"),
                _execution("exec-c", "agent_research:c", display_state="paused"),
            ),
        )

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a", "exec-b", "exec-c"),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is False
        assert receipt.blocking_reasons == ("no_granted_execution",)
        assert dict(receipt.blocked) == {
            "exec-a": "user_termination",
            "exec-b": "already_terminal",
            "exec-c": "state_unverified",
        }
        assert client.list_calls == []
        assert client.resumed == []

    async def test_resolves_necessary_leaves_before_root(self) -> None:
        """R03：必要叶（中断未结案）先于 root 复接；成功/失败叶与未选研究不动。"""

        client = _FakeClient(
            [
                _Native("agent_research:a", "CANCELLED"),
                _Native("agent_leaf:a:r1:n1", "CANCELLED", parent_workflow_id="agent_research:a"),
                _Native("agent_leaf:a:r1:n2", "ENQUEUED", parent_workflow_id="agent_research:a"),
                _Native("agent_leaf:a:r1:n3", "SUCCESS", parent_workflow_id="agent_research:a"),
                _Native("agent_leaf:a:r1:n4", "ERROR", parent_workflow_id="agent_research:a"),
                _Native("agent_leaf:a:r1:n5", "SUSPENDED", parent_workflow_id="agent_research:a"),
                _Native("agent_leaf:b:r1:n1", "CANCELLED", parent_workflow_id="agent_research:b"),
            ]
        )
        registry = _FakeRegistry(
            registered=(_execution("exec-a", "agent_research:a"),),
            grant=_granted("exec-a", workflow_ids=("agent_research:a",)),
        )

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a",),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is True
        # 必要叶（取消/在途）先复接，root 最后；成功叶与已定失败叶不重跑
        assert client.resumed == [
            "agent_leaf:a:r1:n1",
            "agent_leaf:a:r1:n2",
            "agent_leaf:a:r1:n5",
            "agent_research:a",
        ]
        # 未选研究（B）不被列举、不被扩入
        assert {"agent_leaf:b:r1:n1", "agent_research:b"}.isdisjoint(client.resumed)
        leaf_listing = [call for call in client.list_calls if call.get("parent_workflow_id") == "agent_research:a"]
        assert leaf_listing
        assert set(leaf_listing[0]["status"]) == {
            "PENDING",
            "ENQUEUED",
            "DELAYED",
            "SUSPENDED",
            "CANCELLED",
        }

    async def test_leaf_resolution_failure_blocks_before_grant(self) -> None:
        """必要叶终态不可核：不授予（派发门保持关闭）、不部分恢复。"""

        client = _FakeClient([_Native("agent_leaf:a:r1:n1", "CANCELLED", parent_workflow_id="agent_research:a")])
        client.list_error = RuntimeError("leaf listing broken")
        registry = _FakeRegistry(
            registered=(_execution("exec-a", "agent_research:a"),),
            grant=_granted("exec-a", workflow_ids=("agent_research:a",)),
        )

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a",),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is False
        assert receipt.blocking_reasons == ("leaf_resolution_failed", "leaf_resolution_failed:RuntimeError")
        assert receipt.resumed_workflow_ids == ()
        assert client.resumed == []
        assert registry.grant_requests == []  # 未提交授权：派发门未被打开

    async def test_leaf_resume_failure_keeps_parent_unadvanced(self) -> None:
        """必要叶未可靠接续：该 root 不推进，其余 root 不受牵连。"""

        client = _FakeClient(
            [
                _Native("agent_leaf:a:r1:n1", "CANCELLED", parent_workflow_id="agent_research:a"),
                _Native("agent_leaf:b:r1:n1", "CANCELLED", parent_workflow_id="agent_research:b"),
            ]
        )
        client.resume_error_workflows = {"agent_leaf:a:r1:n1"}
        registry = _FakeRegistry(
            registered=(
                _execution("exec-a", "agent_research:a"),
                _execution("exec-b", "agent_research:b"),
            ),
            grant=_granted("exec-a", "exec-b", workflow_ids=("agent_research:a", "agent_research:b")),
        )

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a", "exec-b"),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is False
        assert "necessary_leaf_not_resumed" in receipt.blocking_reasons
        assert "agent_research:a" not in client.resumed
        assert client.resumed == ["agent_leaf:b:r1:n1", "agent_research:b"]
        assert ("agent_leaf:a:r1:n1", "RuntimeError") in receipt.resume_failures

    async def test_resume_failure_marks_not_ready(self) -> None:
        client = _FakeClient([])
        client.resume_error = RuntimeError("resume failed")
        registry = _FakeRegistry(
            registered=(_execution("exec-a", "agent_research:a"),),
            grant=_granted("exec-a", workflow_ids=("agent_research:a",)),
        )
        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a",),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )
        assert receipt.ready is False
        assert receipt.resumed_workflow_ids == ()
        assert receipt.resume_failures == (("agent_research:a", "RuntimeError"),)

    async def test_cancelled_error_propagates_on_resume(self) -> None:
        client = _FakeClient([])
        client.resume_error = asyncio.CancelledError()
        registry = _FakeRegistry(
            registered=(_execution("exec-a", "agent_research:a"),),
            grant=_granted("exec-a", workflow_ids=("agent_research:a",)),
        )
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await resume_selected_workflows(
                user_scope="user-1",
                execution_ids=("exec-a",),
                owner_epoch=9,
                run_epoch=9,
                application_version=_VERSION,
                client=client,
                registry=registry,
            )
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert client.resumed == []

    async def test_retry_authorization_excludes_terminal_and_terminated(self) -> None:
        """重试沿用同一代次：终态/未核/用户终止即使代次匹配也不得凭旧授权复活。"""

        client = _FakeClient(
            [
                _Native("agent_leaf:a:r1:n1", "CANCELLED", parent_workflow_id="agent_research:a"),
                _Native("agent_leaf:e:r1:n1", "CANCELLED", parent_workflow_id="agent_research:e"),
            ]
        )
        registry = _FakeRegistry(
            registered=(
                _execution("exec-a", "agent_research:a", owner_epoch=9, run_epoch=9),
                _execution("exec-b", "agent_research:b", owner_epoch=9, run_epoch=9, stop_reason="user_termination"),
                _execution("exec-e", "agent_research:e", owner_epoch=9, run_epoch=9, display_state="ended"),
                _execution("exec-f", "agent_research:f", owner_epoch=9, run_epoch=9, display_state="unknown"),
            ),
        )

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a", "exec-b", "exec-e", "exec-f"),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is True
        assert registry.grant_requests == []  # 原授权已存在：不再开新代次
        assert receipt.granted_execution_ids == ("exec-a",)
        # 终态项的中断叶不得被复接（不凭旧代次复活）
        assert client.resumed == ["agent_leaf:a:r1:n1", "agent_research:a"]
        assert dict(receipt.blocked) == {
            "exec-b": "user_termination",
            "exec-e": "already_terminal",
            "exec-f": "state_unverified",
        }

    async def test_unverified_leaf_state_blocks_root_progress(self) -> None:
        """已授予 root 缺叶终态核对结果：视为未核，父不得推进（fail-closed）。"""

        client = _FakeClient([])
        registry = _FakeRegistry(
            registered=(_execution("exec-a", "agent_research:a"),),
            grant=_granted("exec-a", workflow_ids=("agent_research:a", "agent_research:unknown")),
        )

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a",),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is False
        assert "agent_research:unknown" not in client.resumed
        assert ("agent_research:unknown", "leaf_state_unverified") in receipt.resume_failures

    async def test_preflight_requires_registered_workflow(self) -> None:
        """登记缺行/无有效轮：无法证明选择项现状，不授予、不派发。"""

        client = _FakeClient([])
        registry = _FakeRegistry(grant=_granted("exec-a", workflow_ids=("agent_research:a",)))

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a",),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is False
        assert receipt.blocking_reasons == ("preflight_incomplete",)
        assert receipt.blocked == (("exec-a", "workflow_unknown"),)
        assert registry.grant_requests == []
        assert client.resumed == []

    async def test_empty_selection_is_not_ready_without_grant(self) -> None:
        client = _FakeClient([])
        registry = _FakeRegistry(grant=_granted("exec-a", workflow_ids=("agent_research:a",)))

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=(),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is False
        assert receipt.blocking_reasons == ("no_granted_execution",)
        assert registry.grant_requests == []

    async def test_preflight_read_failure_fails_closed(self) -> None:
        client = _FakeClient([])
        registry = _FakeRegistry(
            list_error=RuntimeError("registry read failed"),
            grant=_granted("exec-a", workflow_ids=("agent_research:a",)),
        )

        receipt = await resume_selected_workflows(
            user_scope="user-1",
            execution_ids=("exec-a",),
            owner_epoch=9,
            run_epoch=9,
            application_version=_VERSION,
            client=client,
            registry=registry,
        )

        assert receipt.ready is False
        assert receipt.blocking_reasons == ("recovery_state_unreadable", "recovery_state_unreadable:RuntimeError")
        assert registry.grant_requests == []
        assert client.resumed == []


class _FakeHandle:
    def __init__(self, client: _FakeClient) -> None:
        self.client = client
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class _FlakyCloseHandle(_FakeHandle):
    """关闭失败的假宿主：验证「关闭失败保锁、保句柄、可重试关闭」。"""

    def __init__(self, client: _FakeClient, *, exc: BaseException | None = None) -> None:
        super().__init__(client)
        self._close_exc = exc or RuntimeError("close failed")
        self.close_attempts = 0

    def close(self) -> None:
        self.close_attempts += 1
        if self.close_attempts == 1:
            raise self._close_exc
        super().close()


class _FakeGuard:
    def __init__(self, *, acquired: bool = True, exited: bool = True) -> None:
        self._acquired = acquired
        self._exited = exited
        self.released = 0
        self.acquired_calls = 0

    async def acquire(self) -> Any:
        from services.agent_service.recovery import InstanceGuardEvidence

        self.acquired_calls += 1
        return InstanceGuardEvidence(acquired=self._acquired, prior_writer_exited=self._exited, detail="fake")

    def release(self) -> None:
        self.released += 1


async def _direct_blocking(fn: Any) -> Any:
    return fn()


class TestStartupOrchestration:
    """启动编排接线：唯一执行锁 → 组装 → 隔离 → 就绪才 launch。"""

    def _settings(self) -> Any:
        from services.agent_service.runtime import AgentRuntimeSettings

        return AgentRuntimeSettings(
            system_database_url="postgresql+psycopg://u@host/db",
            application_version=_VERSION,
        )

    async def _start(self, **overrides: Any) -> Any:
        from services.agent_service.recovery import start_agent_runtime

        kwargs: dict[str, Any] = {
            "user_scope": "user-1",
            "isolation_id": "startup-1",
            "registry": _FakeRegistry(),
            "instance_guard": _FakeGuard(),
            "blocking_runner": _direct_blocking,
        }
        kwargs.update(overrides)
        return await start_agent_runtime(self._settings(), **kwargs)

    async def test_guard_blocked_stops_before_assemble(self) -> None:
        assemble_calls: list[Any] = []
        guard = _FakeGuard(acquired=False)
        outcome = await self._start(assemble_func=assemble_calls.append, instance_guard=guard)
        assert outcome.handle is None
        assert outcome.failure == "instance_guard_blocked:fake"
        assert assemble_calls == []
        assert guard.released == 1

    async def test_guard_without_prior_exit_evidence_blocks(self) -> None:
        outcome = await self._start(instance_guard=_FakeGuard(exited=False))
        assert outcome.failure == "instance_guard_blocked:fake"

    async def test_assemble_failure_stops_before_isolation(self) -> None:
        launch_calls: list[Any] = []
        guard = _FakeGuard()

        def _assemble(_settings: Any) -> Any:
            raise RuntimeError("dual migration failed")

        outcome = await self._start(assemble_func=_assemble, launch_func=launch_calls.append, instance_guard=guard)
        assert outcome.handle is None
        assert outcome.isolation is None
        assert outcome.failure == "assemble_failed:RuntimeError"
        assert launch_calls == []
        assert guard.released == 1

    async def test_not_ready_isolation_closes_handle_without_launch(self) -> None:
        client = _FakeClient([_Native("agent_leaf:a", "PENDING")])
        client.list_error = RuntimeError("listing broken")
        handle = _FakeHandle(client)
        launch_calls: list[Any] = []
        guard = _FakeGuard()

        outcome = await self._start(
            assemble_func=lambda _settings: handle,
            launch_func=launch_calls.append,
            instance_guard=guard,
        )
        assert outcome.handle is None
        assert outcome.isolation is not None and outcome.isolation.ready is False
        assert handle.closed == 1
        assert launch_calls == []
        assert guard.released == 1

    async def test_ready_isolation_launches_once_and_holds_guard(self) -> None:
        handle = _FakeHandle(_FakeClient([]))
        launch_calls: list[Any] = []
        guard = _FakeGuard()

        outcome = await self._start(
            assemble_func=lambda _settings: handle,
            launch_func=launch_calls.append,
            instance_guard=guard,
        )
        assert outcome.handle is handle
        assert outcome.isolation is not None and outcome.isolation.ready is True
        assert outcome.instance_guard is guard
        assert launch_calls == [handle]
        assert guard.released == 0  # 成功后锁须持有到进程关闭

    async def test_launch_failure_closes_handle_and_releases_guard(self) -> None:
        handle = _FakeHandle(_FakeClient([]))
        guard = _FakeGuard()

        def _launch(_handle: Any) -> None:
            raise RuntimeError("launch failed")

        outcome = await self._start(assemble_func=lambda _settings: handle, launch_func=_launch, instance_guard=guard)
        assert outcome.failure == "launch_failed:RuntimeError"
        assert handle.closed == 1
        assert guard.released == 1

    async def test_cancellation_closes_assembled_handle(self) -> None:
        client = _FakeClient(
            [
                _Native("agent_research:root-1", "SUCCESS"),
                _Native("agent_leaf:a", "PENDING", parent_workflow_id="agent_research:root-1"),
            ]
        )
        client.cancel_error = asyncio.CancelledError()
        handle = _FakeHandle(client)
        guard = _FakeGuard()

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await self._start(
                assemble_func=lambda _settings: handle,
                launch_func=lambda _handle: None,
                registry=_FakeRegistry(registered=(_execution("exec-root", "agent_research:root-1"),)),
                instance_guard=guard,
            )
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert handle.closed == 1
        assert guard.released == 1

    async def test_cancel_during_assemble_waits_worker_exit_then_closes_handle(self) -> None:
        """R06：取消落在组装等待点时，仍在跑的同步组装不得被遗弃（无主宿主）。"""

        from services.agent_service.recovery import start_agent_runtime

        handle = _FakeHandle(_FakeClient([]))
        guard = _FakeGuard()
        launched: list[Any] = []
        assemble_calls: list[str] = []
        started = asyncio.Event()
        release = asyncio.Event()

        def _assemble(_settings: Any) -> Any:
            assemble_calls.append("assembled")
            return handle

        async def _delayed_runner(fn: Any) -> Any:
            started.set()
            await release.wait()
            return fn()

        task = asyncio.create_task(
            start_agent_runtime(
                self._settings(),
                user_scope="user-1",
                isolation_id="startup-1",
                registry=_FakeRegistry(),
                assemble_func=_assemble,
                launch_func=launched.append,
                instance_guard=guard,
                blocking_runner=_delayed_runner,
            )
        )
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        # worker 未真实退出前不得传播取消（否则组装产物成为无主资源）
        assert task.done() is False
        release.set()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert assemble_calls == ["assembled"]
        assert handle.closed == 1
        assert guard.released == 1
        assert launched == []

    async def test_cancel_during_launch_closes_launched_handle(self) -> None:
        """R06：launch 已真实执行完时传播取消前仍须关闭宿主并释放实例锁。"""

        from services.agent_service.recovery import start_agent_runtime

        handle = _FakeHandle(_FakeClient([]))
        guard = _FakeGuard()
        launched: list[Any] = []
        launch_started = asyncio.Event()
        launch_gate = asyncio.Event()
        calls = 0

        async def _delayed_runner(fn: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 2:  # 第二个同步段是 launch：在此制造取消窗口
                launch_started.set()
                await launch_gate.wait()
            return fn()

        task = asyncio.create_task(
            start_agent_runtime(
                self._settings(),
                user_scope="user-1",
                isolation_id="startup-1",
                registry=_FakeRegistry(),
                assemble_func=lambda _settings: handle,
                launch_func=launched.append,
                instance_guard=guard,
                blocking_runner=_delayed_runner,
            )
        )
        await launch_started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert task.done() is False
        launch_gate.set()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert launched == [handle]
        assert handle.closed == 1
        assert guard.released == 1

    async def test_not_ready_isolation_close_failure_keeps_guard_and_handle(self) -> None:
        """关闭失败：不释放唯一执行锁（防新实例接管），保留句柄供重试关闭。"""

        client = _FakeClient([_Native("agent_leaf:a", "PENDING")])
        client.list_error = RuntimeError("listing broken")
        handle = _FlakyCloseHandle(client)
        guard = _FakeGuard()

        outcome = await self._start(
            assemble_func=lambda _settings: handle,
            launch_func=lambda _handle: None,
            instance_guard=guard,
        )
        assert outcome.handle is None
        assert outcome.isolation is not None and outcome.isolation.ready is False
        assert outcome.failure == "close_failed:RuntimeError"
        assert outcome.unclosed_handle is handle
        assert outcome.instance_guard is guard
        assert guard.released == 0  # 未证明全部关闭：保锁

        handle.close()  # 按资源粒度幂等：原关闭可重试
        guard.release()
        assert handle.closed == 1

    async def test_launch_failure_close_failure_keeps_guard_and_handle(self) -> None:
        """部分 launch 后关闭失败：仍保锁并保留句柄，新实例不得接管。"""

        handle = _FlakyCloseHandle(_FakeClient([]), exc=OSError("destroy failed"))
        guard = _FakeGuard()

        def _launch(_handle: Any) -> None:
            raise RuntimeError("launch failed")

        outcome = await self._start(assemble_func=lambda _settings: handle, launch_func=_launch, instance_guard=guard)
        assert outcome.failure == "launch_failed:RuntimeError;close_failed:OSError"
        assert outcome.unclosed_handle is handle
        assert outcome.instance_guard is guard
        assert handle.close_attempts == 1
        assert guard.released == 0

    async def test_cancellation_close_failure_keeps_guard(self) -> None:
        """取消且关闭失败：取消继续传播（R2），唯一执行锁保持持有。"""

        client = _FakeClient(
            [
                _Native("agent_research:root-1", "SUCCESS"),
                _Native("agent_leaf:a", "PENDING", parent_workflow_id="agent_research:root-1"),
            ]
        )
        client.cancel_error = asyncio.CancelledError()
        handle = _FlakyCloseHandle(client)
        guard = _FakeGuard()

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await self._start(
                assemble_func=lambda _settings: handle,
                launch_func=lambda _handle: None,
                registry=_FakeRegistry(registered=(_execution("exec-root", "agent_research:root-1"),)),
                instance_guard=guard,
            )
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert handle.close_attempts == 1
        assert guard.released == 0


class _FakeLockScalar:
    def __init__(self, value: bool) -> None:
        self._value = value

    def scalar(self) -> bool:
        return self._value


class _FakeLockConnection:
    def __init__(self, acquired: bool) -> None:
        self.acquired = acquired
        self.closed = 0

    def execute(self, statement: Any, parameters: Any) -> _FakeLockScalar:
        return _FakeLockScalar(self.acquired)

    def close(self) -> None:
        self.closed += 1


class _FakeLockEngine:
    def __init__(self, connection: _FakeLockConnection) -> None:
        self._connection = connection
        self.disposed = 0

    def connect(self) -> _FakeLockConnection:
        return self._connection

    def dispose(self) -> None:
        self.disposed += 1


class TestAdvisoryLockCancellation:
    """R06：拿锁等待被取消时，仍须等同步 worker 退出并释放连接（会话锁随之释放）。"""

    async def test_cancelled_acquire_waits_worker_then_releases_connection(self, monkeypatch: Any) -> None:
        from services.agent_service import recovery

        connection = _FakeLockConnection(acquired=True)
        engine = _FakeLockEngine(connection)

        def _fake_create_engine(*args: Any, **kwargs: Any) -> _FakeLockEngine:
            return engine

        monkeypatch.setattr(recovery.sa, "create_engine", _fake_create_engine)
        started = asyncio.Event()
        release = asyncio.Event()

        async def _delayed_runner(fn: Any) -> Any:
            started.set()
            await release.wait()
            return fn()

        guard = recovery.AdvisoryLockInstanceGuard("postgresql+psycopg://u@host/db", blocking_runner=_delayed_runner)
        task = asyncio.create_task(guard.acquire())
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert task.done() is False
        release.set()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert connection.closed == 1
        assert engine.disposed == 1


class _ProbeLockConnection:
    """可模拟失活的实例锁连接：记录语句，失活后 ``execute`` 抛错。"""

    def __init__(self, *, alive: bool = True, acquired: bool = True) -> None:
        self.alive = alive
        self.acquired = acquired
        self.closed = 0
        self.statements: list[str] = []

    def execute(self, statement: Any, parameters: Any = None) -> _FakeLockScalar:
        self.statements.append(str(statement))
        if not self.alive:
            raise RuntimeError("connection lost")
        return _FakeLockScalar(self.acquired)

    def close(self) -> None:
        self.closed += 1


class _ProbeLockEngine:
    def __init__(self, connection: _ProbeLockConnection) -> None:
        self.connection = connection
        self.disposed = 0

    def connect(self) -> _ProbeLockConnection:
        return self.connection

    def dispose(self) -> None:
        self.disposed += 1


def _install_lock_fakes(monkeypatch: Any) -> tuple[_ProbeLockConnection, _ProbeLockEngine, list[_ProbeLockEngine]]:
    from services.agent_service import recovery

    connection = _ProbeLockConnection()
    engine = _ProbeLockEngine(connection)
    created: list[_ProbeLockEngine] = []

    def _fake_create_engine(*args: Any, **kwargs: Any) -> _ProbeLockEngine:
        created.append(engine)
        return engine

    monkeypatch.setattr(recovery.sa, "create_engine", _fake_create_engine)
    return connection, engine, created


class TestAdvisoryLockAcquireSerialization:
    """R11：串行拿锁 + 独立成功状态；并发第二次不得冒充 already-held，失活不得冒充持有。"""

    async def test_concurrent_acquire_waits_first_query_then_already_held(self, monkeypatch: Any) -> None:
        from services.agent_service import recovery

        connection, engine, created = _install_lock_fakes(monkeypatch)
        entered = asyncio.Event()
        gate = asyncio.Event()
        calls = 0

        async def _gated_runner(fn: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await gate.wait()
            return fn()

        guard = recovery.AdvisoryLockInstanceGuard("postgresql+psycopg://u@host/db", blocking_runner=_gated_runner)
        first = asyncio.create_task(guard.acquire())
        await entered.wait()
        second = asyncio.create_task(guard.acquire())
        for _ in range(5):
            await asyncio.sleep(0)
        # 首次查锁仍阻塞：第二次必须等待，不得凭中途写入的连接冒充成功
        assert second.done() is False
        assert calls == 1

        gate.set()
        first_evidence = await first
        second_evidence = await second
        assert first_evidence.detail == "acquired"
        assert second_evidence.detail == "already-held"
        assert second_evidence.acquired is True
        # 只建过一次连接；already-held 走探针复核而非重新建连
        assert created == [engine]
        assert connection.statements == ["SELECT pg_try_advisory_lock(:key)", "SELECT 1"]

    async def test_dead_held_connection_is_not_reported_as_held(self, monkeypatch: Any) -> None:
        from services.agent_service import recovery

        connection, engine, _created = _install_lock_fakes(monkeypatch)
        guard = recovery.AdvisoryLockInstanceGuard("postgresql+psycopg://u@host/db", blocking_runner=_direct_blocking)
        assert (await guard.acquire()).detail == "acquired"

        connection.alive = False
        lost = await guard.acquire()
        assert lost.acquired is False
        assert lost.prior_writer_exited is False
        assert lost.detail == "connection-lost"
        # 失活连接必须收口（不得留下无主连接/引擎），也不得凭旧状态宣称持有
        assert connection.closed == 1
        assert engine.disposed == 1

    async def test_release_resets_success_state_for_fresh_acquire(self, monkeypatch: Any) -> None:
        from services.agent_service import recovery

        _connection, _engine, created = _install_lock_fakes(monkeypatch)
        guard = recovery.AdvisoryLockInstanceGuard("postgresql+psycopg://u@host/db", blocking_runner=_direct_blocking)
        assert (await guard.acquire()).detail == "acquired"
        guard.release()
        assert (await guard.acquire()).detail == "acquired"
        assert len(created) == 2


class TestInstanceGuardConnectionBudget:
    """检视 R12：实例锁连接计入运行期增量 7 条预算，且不得额外溢出/共享池。"""

    async def test_guard_engine_is_single_non_overflowing_connection(self, monkeypatch: Any) -> None:
        from services.agent_service import recovery
        from services.agent_service.runtime import (
            AGENT_RUNTIME_CONNECTION_BUDGET,
            INSTANCE_GUARD_CONNECTION_RESERVE,
        )

        connection, engine, _created = _install_lock_fakes(monkeypatch)
        captured: dict[str, Any] = {}

        def _capturing_create_engine(*args: Any, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return engine

        monkeypatch.setattr(recovery.sa, "create_engine", _capturing_create_engine)
        guard = recovery.AdvisoryLockInstanceGuard("postgresql+psycopg://u@host/db", blocking_runner=_direct_blocking)
        assert (await guard.acquire()).acquired is True
        # 独立单连接：pool 1 且禁 overflow，故不会把「7 条」放大成 8 条
        assert captured["pool_size"] == INSTANCE_GUARD_CONNECTION_RESERVE == 1
        assert captured["max_overflow"] == 0
        assert captured["connect_args"]["application_name"] == "qtrading_agent_instance_guard"
        assert AGENT_RUNTIME_CONNECTION_BUDGET == 7
        guard.release()
        assert connection.closed == 1


def test_startup_workflow_names_match_published_constants() -> None:
    """启动隔离列举名须与 D-02 发布 workflow 名一致（防硬编码漂移）。"""

    from services.agent_service.workflows import LEAF_WORKFLOW_NAME, RESEARCH_WORKFLOW_NAME

    assert set(STARTUP_WORKFLOW_NAMES) == {RESEARCH_WORKFLOW_NAME, LEAF_WORKFLOW_NAME}
