"""LIVE-02 证据链：可抢占 step 取消后的叶终态事实（真 PG + 真 DBOS 3.7.0）。

本文件同时承担两件事：

1. **探针**：固化本次修复所依赖的 DBOS 实测事实——``StepConfig(preemptible=True)``
   的在途 step 被取消后**不写任何 step 行**，且取消后任何后续 step 都被拒绝
   （``DBOSWorkflowCancelledError``「Aborting function」）。DBOS 版本升级改变该
   行为时本组用例立即变红，避免证据合约悄悄失效。
2. **端到端**：真实 ``run_leaf_workflow`` + 真取消 → ``verify_leaf_outcome`` 必须
   收敛为 ``ended/leaf_workflow_cancelled``（终止，非失败）（退出已核、票据可放空），而不是让父
   DAG 票据永久停在 ``unknown``。

依赖 ``real_embedded_pg`` fixture（临时目录隔离，符合隔离本地验证授权）。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy as sa
from dbos import DBOS, SetWorkflowID
from sqlalchemy import text

from core.agent_types import PlanNodeSpec
from services.agent_service.runtime import (
    AgentRuntimeHandle,
    AgentRuntimeSettings,
    assemble_agent_runtime,
    launch_agent_runtime,
)
from services.agent_service.workflows import (
    LEAF_STARTED_STEP_NAME,
    LeafRuntimeRegistry,
    NodeOutcome,
    build_leaf_payload,
    decode_node_outcome,
    run_leaf_workflow,
    verify_leaf_outcome,
)
from tests.integration.test_agent_runtime_migrator import (
    _create_runtime_database,
    _ensure_runtime_role,
    _reset_runtime_schemas,
)

pytestmark = [pytest.mark.integration, pytest.mark.embedded_real]

_APP_VERSION = "probe-live02"
_PROBE_SLEEP_SECONDS = 30.0


@DBOS.step(name="probe_preemptible_sleep", preemptible=True)
async def probe_preemptible_sleep(tag: str) -> str:
    """可抢占长 step（模拟叶内流式模型回合）。"""

    await asyncio.sleep(_PROBE_SLEEP_SECONDS)
    return f"slept-{tag}"


@DBOS.step(name="probe_quick_marker")
async def probe_quick_marker() -> str:
    """已完成 step（证明「已落盘 step 一定出现在记录里」）。"""

    return "quick"


@DBOS.workflow()
async def probe_cancel_first_step(tag: str) -> str:
    return await probe_preemptible_sleep(tag)


@DBOS.workflow()
async def probe_cancel_second_step(tag: str) -> str:
    quick = await probe_quick_marker()
    return quick + await probe_preemptible_sleep(tag)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def cancel_db_url(real_embedded_pg) -> AsyncGenerator[str]:
    """独立逻辑库（module 级），逐用例重置 dbos/agent_ds 与业务 public schema。"""

    admin_url = real_embedded_pg.url
    await _create_runtime_database(admin_url)
    await _ensure_runtime_role(admin_url)
    sync_url = (
        sa.make_url(admin_url)
        .set(drivername="postgresql+psycopg", database="qtrading_agent_runtime")
        .render_as_string(hide_password=False)
    )
    yield sync_url
    DBOS.destroy(destroy_registry=True)


def _assemble(db_url: str) -> AgentRuntimeHandle:
    return assemble_agent_runtime(
        AgentRuntimeSettings(
            system_database_url=db_url,
            allow_shared_migration_credentials=True,  # 集成环境单 superuser 实例：显式共用
            application_version=_APP_VERSION,
            executor_id=f"probe-live02-{uuid.uuid4().hex[:8]}",
        )
    )


async def _close_runtime(handle: AgentRuntimeHandle) -> None:
    """关闭运行时并复位事件循环默认执行器（DBOS 接管过默认线程池）。"""

    import concurrent.futures

    handle.close()
    asyncio.get_running_loop().set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=8))


async def _wait_status(workflow_id: str, expected: set[str], *, timeout: float = 60.0) -> str:
    """轮询原生状态；``await asyncio.sleep`` 让出事件循环，DBOS 执行器才能推进。"""

    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        status = await DBOS.get_workflow_status_async(workflow_id)
        last = "" if status is None else status.status
        if last in expected:
            return last
        await asyncio.sleep(0.2)
    raise AssertionError(f"workflow {workflow_id} 未在 {timeout}s 内进入 {sorted(expected)}；实际 {last!r}")


async def _wait_step_recorded(workflow_id: str, *, timeout: float = 60.0) -> list[Any]:
    """等到至少一条 step 落盘（叶已进入执行）。"""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        steps = await DBOS.list_workflow_steps_async(workflow_id)
        if steps:
            return steps
        await asyncio.sleep(0.2)
    raise AssertionError(f"workflow {workflow_id} 未在 {timeout}s 内落盘任何 step")


class TestPreemptibleCancelProbe:
    """探针：DBOS 3.7.0 可抢占 step 取消后的落盘事实（修复前提）。"""

    @pytest.mark.asyncio(loop_scope="session")
    async def test_first_step_cancel_leaves_no_step_record(self, cancel_db_url: str) -> None:
        await _reset_runtime_schemas(cancel_db_url)
        handle = _assemble(cancel_db_url)
        try:
            launch_agent_runtime(handle)
            workflow_id = f"probe-first-{uuid.uuid4().hex[:8]}"
            with SetWorkflowID(workflow_id):
                await DBOS.start_workflow_async(probe_cancel_first_step, workflow_id)
            await asyncio.sleep(2.0)  # 让首步真正进入执行
            await handle.client.cancel_workflow_async(workflow_id)
            assert await _wait_status(workflow_id, {"CANCELLED"}) == "CANCELLED"
            await asyncio.sleep(2.0)  # 等抢占收尾（watcher 轮询间隔 1s）
            assert await DBOS.list_workflow_steps_async(workflow_id) == []
        finally:
            await _close_runtime(handle)

    @pytest.mark.asyncio(loop_scope="session")
    async def test_second_step_cancel_keeps_only_completed_steps(self, cancel_db_url: str) -> None:
        await _reset_runtime_schemas(cancel_db_url)
        handle = _assemble(cancel_db_url)
        try:
            launch_agent_runtime(handle)
            workflow_id = f"probe-second-{uuid.uuid4().hex[:8]}"
            with SetWorkflowID(workflow_id):
                await DBOS.start_workflow_async(probe_cancel_second_step, workflow_id)
            await _wait_step_recorded(workflow_id)
            await handle.client.cancel_workflow_async(workflow_id)
            assert await _wait_status(workflow_id, {"CANCELLED"}) == "CANCELLED"
            await asyncio.sleep(2.0)
            names = [step["function_name"] for step in await DBOS.list_workflow_steps_async(workflow_id)]
            assert names == ["probe_quick_marker"]
        finally:
            await _close_runtime(handle)


class TestCancelledLeafConverges:
    """端到端：真实叶 workflow 被取消后收敛为已核失败，票据可放空。"""

    @pytest.mark.asyncio(loop_scope="session")
    async def test_cancelled_leaf_projects_verified_ended_outcome(self, cancel_db_url: str) -> None:
        await _reset_runtime_schemas(cancel_db_url)
        node = PlanNodeSpec(node_id="n-cancel", target="取消目标", role_key="researcher")
        payload = build_leaf_payload(
            execution_id="exec-live02",
            round_id="round-live02",
            plan_digest="c" * 64,
            node=node,
        )

        async def fake_leaf_runner(context: Any) -> NodeOutcome:
            # 模拟叶内可抢占模型回合：取消会先抢占该 step，之后 workflow 体收到
            # DBOSWorkflowCancelledError，永远走不到终态落盘。
            await probe_preemptible_sleep(context.node.node_id)
            return NodeOutcome(node_id=context.node.node_id, state="complete")

        LeafRuntimeRegistry.install(fake_leaf_runner)
        handle = _assemble(cancel_db_url)
        try:
            launch_agent_runtime(handle)
            workflow_id = f"leaf-cancel-{uuid.uuid4().hex[:8]}"
            with SetWorkflowID(workflow_id):
                await DBOS.start_workflow_async(run_leaf_workflow, payload)
            steps = await _wait_step_recorded(workflow_id)
            assert [step["function_name"] for step in steps] == [LEAF_STARTED_STEP_NAME]
            await handle.client.cancel_workflow_async(workflow_id)
            assert await _wait_status(workflow_id, {"CANCELLED"}) == "CANCELLED"

            wire = await verify_leaf_outcome("n-cancel", workflow_id)

            assert wire is not None
            outcome = decode_node_outcome(wire, "$.node_outcome")
            assert outcome.state == "ended"
            assert outcome.error_code == "leaf_workflow_cancelled"
            assert outcome.exit_verified is True
        finally:
            LeafRuntimeRegistry._reset_singleton()
            await _close_runtime(handle)
