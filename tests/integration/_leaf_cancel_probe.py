"""LIVE-02 探针子进程脚本：在**全新解释器**里跑 DBOS 取消事实（真 PG + 真 DBOS）。

为什么要子进程：``DBOS.destroy(destroy_registry=True)`` 会清空**进程级**装饰器注册表
（``dbos/_dbos.py`` 把 ``_dbos_global_registry`` 置 ``None``），而嵌入式集成测试在
同一个进程里串行跑完 ``tests/integration/`` 全部 ``embedded_real`` 用例。只要本模块
之前有任何一个 DBOS 模块在 teardown 销毁注册表，``services.agent_service.workflows``
里 import 期注册的 ``run_leaf_workflow`` 及其 step 就会失效（表现为
``DBOSException: System database accessed before DBOS was launched``）。
子进程让本模块自带干净注册表，顺序无关；与 ``test_agent_durable_waits`` 的
「重启类用例走子进程」模式一致。

用法：``python -m tests.integration._leaf_cancel_probe <scenario>``，数据库地址由
父进程经环境变量 ``QTRADING_LEAF_CANCEL_DB_URL`` 传入（同步 psycopg DSN）。
输出：最后一行 JSON（父测试断言其字段，不解析散落日志）。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from typing import Any

from dbos import DBOS, SetWorkflowID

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


def _assemble(db_url: str) -> AgentRuntimeHandle:
    return assemble_agent_runtime(
        AgentRuntimeSettings(
            system_database_url=db_url,
            allow_shared_migration_credentials=True,  # 集成环境单 superuser 实例：显式共用
            application_version=_APP_VERSION,
            executor_id=f"probe-live02-{uuid.uuid4().hex[:8]}",
        )
    )


async def _wait_status(workflow_id: str, expected: set[str], *, timeout: float = 60.0) -> str:
    """轮询原生状态；``await asyncio.sleep`` 让出事件循环，DBOS 执行器才能推进。"""

    deadline = asyncio.get_running_loop().time() + timeout
    last = ""
    while asyncio.get_running_loop().time() < deadline:
        status = await DBOS.get_workflow_status_async(workflow_id)
        last = "" if status is None else status.status
        if last in expected:
            return last
        await asyncio.sleep(0.2)
    raise AssertionError(f"workflow {workflow_id} 未在 {timeout}s 内进入 {sorted(expected)}；实际 {last!r}")


async def _wait_step_recorded(workflow_id: str, *, timeout: float = 60.0) -> list[Any]:
    """等到至少一条 step 落盘（叶已进入执行）。"""

    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        steps = await DBOS.list_workflow_steps_async(workflow_id)
        if steps:
            return steps
        await asyncio.sleep(0.2)
    raise AssertionError(f"workflow {workflow_id} 未在 {timeout}s 内落盘任何 step")


async def _run_first_step_cancel() -> dict[str, Any]:
    handle = _assemble(os.environ["QTRADING_LEAF_CANCEL_DB_URL"])
    launch_agent_runtime(handle)
    workflow_id = f"probe-first-{uuid.uuid4().hex[:8]}"
    with SetWorkflowID(workflow_id):
        await DBOS.start_workflow_async(probe_cancel_first_step, workflow_id)
    await asyncio.sleep(2.0)  # 让首步真正进入执行
    await handle.client.cancel_workflow_async(workflow_id)
    status = await _wait_status(workflow_id, {"CANCELLED"})
    await asyncio.sleep(2.0)  # 等抢占收尾（watcher 轮询间隔 1s）
    steps = await DBOS.list_workflow_steps_async(workflow_id)
    return {"scenario": "first", "status": status, "steps": [step["function_name"] for step in steps]}


async def _run_second_step_cancel() -> dict[str, Any]:
    handle = _assemble(os.environ["QTRADING_LEAF_CANCEL_DB_URL"])
    launch_agent_runtime(handle)
    workflow_id = f"probe-second-{uuid.uuid4().hex[:8]}"
    with SetWorkflowID(workflow_id):
        await DBOS.start_workflow_async(probe_cancel_second_step, workflow_id)
    await _wait_step_recorded(workflow_id)
    await handle.client.cancel_workflow_async(workflow_id)
    status = await _wait_status(workflow_id, {"CANCELLED"})
    await asyncio.sleep(2.0)
    steps = await DBOS.list_workflow_steps_async(workflow_id)
    return {"scenario": "second", "status": status, "steps": [step["function_name"] for step in steps]}


async def _run_leaf_cancel() -> dict[str, Any]:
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
    handle = _assemble(os.environ["QTRADING_LEAF_CANCEL_DB_URL"])
    launch_agent_runtime(handle)
    workflow_id = f"leaf-cancel-{uuid.uuid4().hex[:8]}"
    with SetWorkflowID(workflow_id):
        await DBOS.start_workflow_async(run_leaf_workflow, payload)
    steps = await _wait_step_recorded(workflow_id)
    started = [step["function_name"] for step in steps]
    await handle.client.cancel_workflow_async(workflow_id)
    status = await _wait_status(workflow_id, {"CANCELLED"})
    await asyncio.sleep(2.0)
    wire = await verify_leaf_outcome("n-cancel", workflow_id)
    outcome = decode_node_outcome(wire, "$.node_outcome") if wire is not None else None
    return {
        "scenario": "leaf",
        "status": status,
        "steps": started,
        "outcome": None
        if outcome is None
        else {
            "state": outcome.state,
            "error_code": outcome.error_code,
            "exit_verified": outcome.exit_verified,
        },
        "started_step_name": LEAF_STARTED_STEP_NAME,
    }


_SCENARIOS = {
    "first": _run_first_step_cancel,
    "second": _run_second_step_cancel,
    "leaf": _run_leaf_cancel,
}


def main() -> int:
    scenario = sys.argv[1]
    if scenario not in _SCENARIOS:
        print(f"unknown scenario: {scenario}", file=sys.stderr)
        return 2
    result = asyncio.run(_SCENARIOS[scenario]())
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
