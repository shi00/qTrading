"""MIG-02 回归：带 ``Skills(workspace=...)`` 的 DBOS 运行里并行工具调用的证据可见性。

上游 v2.82.0（PR #16455）说明：在**带 workspace 的 DBOS 运行**中，模型同一回合发起的
工具调用「各自跑在自己的 workflow 里」，且 DBOS 会为该应用计算新的版本。若真如此，
工具内的 ``ctx.deps``（证据收集器 / ``LeafBudgetClock``）可能落在另一个上下文而丢失。

本文件用真 PG + 真 DBOS 固化实测结论：当前叶的工具装配（未声明 durable 工具）下，
并行调用**不拆分**子 workflow，两个工具看到同一 ``deps`` 实例、写入全部可见；DBOS
仍按 ``<agent>__model.request`` 记录模型 step。上游行为若变化，本用例立即变红。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy as sa
from dbos import DBOS
from pydantic_ai import Agent
from pydantic_ai.durable_exec.dbos import DBOSDurability
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.tools import RunContext
import sys

from pydantic_ai.workspaces import LocalWorkspaceBackend, WindowsWorkspaceBackend
from pydantic_ai_harness.skills import Skills

from services.agent_service.runtime import (
    AgentRuntimeHandle,
    AgentRuntimeSettings,
    assemble_agent_runtime,
    launch_agent_runtime,
)
from tests.integration.test_agent_runtime_migrator import (
    _create_runtime_database,
    _ensure_runtime_role,
    _reset_runtime_schemas,
)

pytestmark = [pytest.mark.integration, pytest.mark.embedded_real]

_APP_VERSION = "probe-mig02"


def _skill_backend(root: Path) -> LocalWorkspaceBackend | WindowsWorkspaceBackend:
    """按平台选官方后端：``WindowsWorkspaceBackend`` 仅 Windows 可用，POSIX 用 Local。"""

    return WindowsWorkspaceBackend(root) if sys.platform == "win32" else LocalWorkspaceBackend(root)


@dataclass
class _ProbeDeps:
    """模拟叶 deps：工具写入的证据收集面。"""

    seen: list[str] = field(default_factory=list)


def _build_agent(skill_root: Path) -> Agent[_ProbeDeps, str]:
    """与叶同构的能力栈：``DBOSDurability`` + 带 workspace 的 ``Skills``。"""

    turns = {"n": 0}

    def handler(_messages: list[Any], _info: Any) -> ModelResponse:
        turns["n"] += 1
        if turns["n"] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart("probe_tool", {"tag": "a"}, tool_call_id="call-a"),
                    ToolCallPart("probe_tool", {"tag": "b"}, tool_call_id="call-b"),
                ]
            )
        return ModelResponse(parts=[TextPart("done")])

    agent: Agent[_ProbeDeps, str] = Agent(
        FunctionModel(handler),  # type: ignore[arg-type]  # 桩模型不区分消息细节
        deps_type=_ProbeDeps,
        capabilities=[
            DBOSDurability(name="probe_leaf_agent"),
            Skills(".", include={"demo"}, workspace=_skill_backend(skill_root)),
        ],
    )

    @agent.tool
    async def probe_tool(ctx: RunContext[_ProbeDeps], tag: str) -> str:
        ctx.deps.seen.append(tag)
        return f"tag={tag}"

    return agent


@DBOS.workflow()
async def probe_workspace_parallel_workflow(skill_root: str) -> dict[str, Any]:
    deps = _ProbeDeps()
    agent = _build_agent(Path(skill_root))
    result = await agent.run("并发调用两个工具", deps=deps)
    return {"output": result.output, "seen": list(deps.seen), "deps_id": id(deps)}


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def workspace_db_url(real_embedded_pg) -> AsyncGenerator[str]:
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


@pytest.mark.asyncio(loop_scope="session")
async def test_parallel_tools_keep_same_deps_and_spawn_no_child_workflow(workspace_db_url: str, tmp_path: Path) -> None:
    await _reset_runtime_schemas(workspace_db_url)
    handle: AgentRuntimeHandle = assemble_agent_runtime(
        AgentRuntimeSettings(
            system_database_url=workspace_db_url,
            allow_shared_migration_credentials=True,  # 集成环境单 superuser 实例：显式共用
            application_version=_APP_VERSION,
            executor_id=f"probe-mig02-{uuid.uuid4().hex[:8]}",
        )
    )
    skill_root = tmp_path / "skill"
    (skill_root / "demo").mkdir(parents=True)
    (skill_root / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: 探针技能\n---\n\n# Demo\n\n探针用技能。\n",
        encoding="utf-8",
    )
    try:
        launch_agent_runtime(handle)
        workflow = await DBOS.start_workflow_async(probe_workspace_parallel_workflow, str(skill_root))
        payload = await workflow.get_result()
        workflow_id = workflow.get_workflow_id()

        # 两个并行工具看到同一 deps 实例，写入全部可见（证据收集不被隔离）
        assert payload["seen"] == ["a", "b"]
        # 模型请求按叶身份记成 step，且未因 workspace 产生子 workflow
        step_names = [step["function_name"] for step in await DBOS.list_workflow_steps_async(workflow_id)]
        assert step_names.count("probe_leaf_agent__model.request") == 2
        assert await DBOS.list_workflows_async(parent_workflow_id=workflow_id) == []
    finally:
        import concurrent.futures

        handle.close()
        asyncio.get_running_loop().set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=8))
