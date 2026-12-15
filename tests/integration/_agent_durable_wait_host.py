"""ADR-0022 3-3 验收舞台：叶持久等待的崩溃/重启宿主与共享 workflow 注册。

T1–T4 / T6 需要「真 PG + 真进程崩溃」：本模块既作为**子进程宿主**启动（组装运行时、
派发 workflow、在等待点 ``os._exit(1)`` 硬崩溃），也被父测试**同进程导入**以获得
同名 workflow 注册（恢复重执行必须同代码版本）。

覆盖的验收场景（与 ADR-0022「验收测试设计」一一对应）：

- ``t1``：生产 ``ToolRuntime.handle_deferred_tool_calls`` 经 ``DBOSDurability`` 在
  workflow 代码内等待工具审批 → 崩溃 → 恢复重放 → 答复 → 工具恰好执行一次；
- ``t2``：生产 ``build_leaf_ask_user`` 的令牌答主等待叶内追问 → 崩溃 → 恢复 →
  答复经 ``resolve_native_answer_event`` 唤醒；
- ``t3``：``wait_for_data_consent_approval`` 的确定性持久令牌等待 → 崩溃 → 恢复 →
  ``resume_data_consent_wait`` 唤醒，只消费一次；
- ``t4``：无等待控制组——模型 step 落盘后崩溃，恢复重放不重复调用模型；
- ``t6``：压缩摘要子请求——摘要 Agent 注入 ``DBOSDurability`` 后模型请求成为
  workflow step，崩溃重放读取已记录摘要、不重复调用摘要模型；
- ``t5`` 的 workflow（成功 / 错误 / 取消）由父测试直接派发，不经过宿主进程。

工作流体只做「读环境 + 装配 + 运行 + 退出」，副作用（模型调用 / 工具调用 /
终态）按行追加到 ``DURABLE_MARKER``，父测试以行数判定是否被重复执行。

环境变量（含密码 URL 只经环境变量，不进 argv）：
``DURABLE_DB_URL`` / ``DURABLE_EXECUTOR_ID`` / ``DURABLE_APP_VERSION`` /
``DURABLE_MARKER`` / ``DURABLE_IDS``（宿主写出的 execution/round 身份 JSON）/
``DURABLE_SCENARIO``。
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# psycopg 异步连接不支持 Windows 默认 ProactorEventLoop（与 CI/单测同一选择器策略）。
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from dbos import DBOS, SetWorkflowID, WorkflowSerializationFormat  # noqa: E402  # sys.path 先置
from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.capabilities import HandleDeferredToolCalls  # noqa: E402
from pydantic_ai.durable_exec.dbos import DBOSDurability  # noqa: E402
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import FunctionModel  # noqa: E402

from services.agent_service.data_consent import (  # noqa: E402
    data_consent_wait_token,
    wait_for_data_consent_approval,
)
from services.agent_service.leaf_agent import LeafAgentDeps, build_leaf_ask_user  # noqa: E402
from services.agent_service.leaf_runtime import LeafModelBinding  # noqa: E402
from services.agent_service.workflows import NodeOutcome, leaf_workflow_id  # noqa: E402

T1_NAME = "durable_wait_t1_tool_approval"
T2_NAME = "durable_wait_t2_leaf_question"
T3_NAME = "durable_wait_t3_data_consent"
T4_NAME = "durable_wait_t4_no_wait"
T5_OK_NAME = "durable_wait_t5_ok"
T5_ERROR_NAME = "durable_wait_t5_error"
T5_WAIT_NAME = "durable_wait_t5_wait"
T6_NAME = "durable_wait_t6_compaction_summary"

T1_WORKFLOW_ID = "agent_leaf:durable-wait-t1"
T2_WORKFLOW_ID = "agent_leaf:durable-wait-t2"
T4_WORKFLOW_ID = "agent_leaf:durable-wait-t4"
T6_WORKFLOW_ID = "agent_leaf:durable-wait-t6"

#: T3 使用的固定身份（令牌由 ``data_consent_wait_token`` 确定性派生，跨进程可复算）。
T3_EXECUTION_ID = "exec-durable-t3"
T3_ROUND_ID = "round-durable-t3"
T3_NODE_ID = "node-durable-t3"
T3_CONSENT_ID = "consent-durable-t3"

#: 资料许可等待要求令牌绑定**当前叶 workflow 身份**，故 T3 的 workflow ID 必须由
#: ``leaf_workflow_id`` 派生（与生产叶派发同名规则），不能自定义。
T3_WORKFLOW_ID = leaf_workflow_id(execution_id=T3_EXECUTION_ID, round_id=T3_ROUND_ID, node_id=T3_NODE_ID)

_SEARCH_ARGS = {"query": "x"}
_ASK_QUESTIONS = [
    {
        "header": "口径",
        "question": "请选择统计口径",
        "options": [{"label": "A"}, {"label": "B"}],
    }
]


@dataclass(frozen=True, slots=True)
class DurableWiring:
    """workflow 代码内使用的进程级装配（宿主与父测试各自安装同一份事实）。"""

    dao: Any
    execution_id: str
    round_id: str
    node_id: str
    tool_runtime: Any | None
    marker: Path


_WIRING: DurableWiring | None = None


def install_wiring(wiring: DurableWiring | None) -> None:
    """安装/清除 workflow 可见的装配（父测试与宿主都必须在 launch 前调用）。"""

    global _WIRING
    _WIRING = wiring


def _require_wiring() -> DurableWiring:
    wiring = _WIRING
    if wiring is None:
        raise RuntimeError("durable wiring not installed")
    return wiring


def marker_append(line: str) -> None:
    """向宿主/父测试共享的 marker 追加一行（行数即执行次数证据）。"""

    wiring = _require_wiring()
    with open(wiring.marker, "a", encoding="utf-8") as handle:
        handle.write(f"{line}\n")


def marker_lines(marker: Path, prefix: str) -> int:
    if not marker.exists():
        return 0
    return sum(
        1 for line in marker.read_text(encoding="utf-8").splitlines() if line == prefix or line.startswith(f"{prefix}:")
    )


def _has_tool_return(messages: list[Any], tool_name: str) -> bool:
    for message in messages:
        for part in getattr(message, "parts", ()):
            if isinstance(part, ToolReturnPart) and part.tool_name == tool_name:
                return True
    return False


def _function_model(tool_name: str | None, call_part: ToolCallPart | None, final_text: str) -> FunctionModel:
    """确定性桩模型：首次请求产出工具调用，工具返回后产出最终文本。

    ``call_part=None`` 时始终产出文本（无工具控制组）。每次调用都追加一行
    ``model``（``FunctionModel.request`` 被 ``DBOSDurability`` 记为 step，重放取
    记录输出、不再执行本函数，故行数即真实模型调用次数）。
    """

    def _respond(messages: list[Any], info: Any) -> ModelResponse:
        del info
        marker_append("model")
        if tool_name is None or call_part is None:
            return ModelResponse(parts=[TextPart(final_text)])
        if _has_tool_return(messages, tool_name):
            return ModelResponse(parts=[TextPart(final_text)])
        return ModelResponse(parts=[call_part])

    return FunctionModel(_respond)


def _leaf_binding() -> LeafModelBinding:
    """最小叶绑定：只需可核验的绝对期限（``build_leaf_ask_user`` 据此取等待上限）。"""

    deadline = asyncio.get_running_loop().time() + 600.0
    return LeafModelBinding(
        executor=cast(Any, None),
        snapshot=cast(Any, None),
        binding={},
        deadline=deadline,
    )


@DBOS.workflow(name=T1_NAME, serialization_type=WorkflowSerializationFormat.PORTABLE)
async def durable_t1_tool_approval() -> str:
    """生产审批处理器在 workflow 代码内等待人答（DBOS 外部事件，跨进程持久）。"""

    runtime = _require_wiring().tool_runtime
    if runtime is None:
        raise RuntimeError("tool runtime not installed for t1")
    agent: Agent[Any, str] = Agent(
        _function_model("search", ToolCallPart("search", _SEARCH_ARGS, tool_call_id="call-1"), "done"),
        output_type=str,
        tools=runtime.build_tools(),
        capabilities=(
            HandleDeferredToolCalls(runtime.handle_deferred_tool_calls),
            DBOSDurability(name="durable-wait-t1"),
        ),
    )
    result = await agent.run("run the search tool")
    marker_append(f"output:{result.output}")
    return result.output


@DBOS.workflow(name=T2_NAME, serialization_type=WorkflowSerializationFormat.PORTABLE)
async def durable_t2_leaf_question() -> str:
    """生产令牌答主经原生 ``AskUser`` 等待叶内追问答复。"""

    wiring = _require_wiring()
    ask_user = build_leaf_ask_user(wiring.dao, _leaf_binding())
    agent: Agent[LeafAgentDeps, str] = Agent(
        _function_model(
            "ask_user_question",
            ToolCallPart("ask_user_question", {"questions": _ASK_QUESTIONS}, "call-ask-1"),
            "answered",
        ),
        deps_type=LeafAgentDeps,
        output_type=str,
        capabilities=(ask_user, DBOSDurability(name="durable-wait-t2")),
    )
    deps = LeafAgentDeps(
        user_scope="u1",
        execution_id=wiring.execution_id,
        session_id="s1",
        round_id=wiring.round_id,
        node_id=wiring.node_id,
    )
    result = await agent.run("ask the user", deps=deps)
    marker_append(f"output:{result.output}")
    return result.output


@DBOS.workflow(name=T3_NAME, serialization_type=WorkflowSerializationFormat.PORTABLE)
async def durable_t3_data_consent() -> bool:
    """资料许可等待：确定性持久令牌 + ``DBOS.recv_async``。"""

    token = data_consent_wait_token(
        execution_id=T3_EXECUTION_ID,
        round_id=T3_ROUND_ID,
        node_id=T3_NODE_ID,
        consent_id=T3_CONSENT_ID,
    )
    approved = await wait_for_data_consent_approval(T3_CONSENT_ID, token=token)
    marker_append(f"consent:{'approved' if approved else 'denied'}")
    return approved


@DBOS.workflow(name=T4_NAME, serialization_type=WorkflowSerializationFormat.PORTABLE)
async def durable_t4_no_wait() -> str:
    """无等待控制组：模型 step 落盘后再挂起，恢复重放不得重复调用模型。"""

    agent: Agent[Any, str] = Agent(
        _function_model(None, None, "hello"),
        output_type=str,
        capabilities=(DBOSDurability(name="durable-wait-t4"),),
    )
    result = await agent.run("say hello")
    marker_append(f"output:{result.output}")
    await DBOS.recv_async(topic="durable-t4", timeout_seconds=600)
    marker_append("resumed")
    return result.output


@DBOS.workflow(name=T6_NAME, serialization_type=WorkflowSerializationFormat.PORTABLE)
async def durable_t6_compaction_summary() -> int:
    """压缩摘要子请求：摘要 Agent 经 ``summarization_capabilities`` 注入持久执行。

    摘要 Agent 独立运行，外层叶能力不会到达；``DBOSDurability`` 使摘要模型请求成为
    本 workflow 的 step——崩溃重放读取已记录的摘要输出，不再调用摘要模型（marker
    行数即真实调用次数）。
    """

    from pydantic_ai.capabilities import CompactionModelRequest, CompactionRequest
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.tools import RunContext
    from pydantic_ai.usage import RunUsage

    from services.agent_service.capabilities import build_summarizing_compaction

    history: list[Any] = []
    for index in range(4):
        history.append(ModelRequest(parts=[UserPromptPart(content=f"user-{index}")]))
        history.append(ModelResponse(parts=[TextPart(content=f"assistant-{index}")]))

    def _summary(messages: list[Any], info: Any) -> ModelResponse:
        del messages, info
        marker_append("summary")
        return ModelResponse(parts=[TextPart(content="compacted summary")])

    summarizer = build_summarizing_compaction(
        max_tokens=100_000,
        keep_messages=1,
        summarization_capabilities=(DBOSDurability(name="durable-wait-t6-summary"),),
    )
    model = FunctionModel(_summary)
    ctx: RunContext[Any] = RunContext(deps=None, model=model, usage=RunUsage())
    # 2.81.0：策略统一经 ``compact_history`` 钩子（``compact(messages, ctx)`` 已移除），
    # 压缩请求须显式携带会话模型请求（摘要模型请求走 DBOS step）。
    result = await summarizer.compact_history(
        ctx,
        CompactionRequest(
            reason="manual",
            messages=history,
            conversation_request=CompactionModelRequest(
                model=model, settings=None, parameters=ModelRequestParameters()
            ),
        ),
    )
    marker_append("compacted")
    await DBOS.recv_async(topic="durable-t6", timeout_seconds=600)
    marker_append("resumed")
    return len(result.messages) if result is not None else 0


@DBOS.workflow(name=T5_OK_NAME, serialization_type=WorkflowSerializationFormat.PORTABLE)
async def durable_t5_ok() -> dict[str, Any]:
    """成功终态：返回合法叶终态 wire（供父投影断言）。"""

    return NodeOutcome(node_id="t5-ok", state="ended").to_wire()


@DBOS.workflow(name=T5_ERROR_NAME, serialization_type=WorkflowSerializationFormat.PORTABLE)
async def durable_t5_error() -> None:
    """工作流级错误终态。"""

    raise RuntimeError("durable wait t5 error")


@DBOS.workflow(name=T5_WAIT_NAME, serialization_type=WorkflowSerializationFormat.PORTABLE)
async def durable_t5_wait() -> None:
    """可取消等待：用于「取消但无执行记录 → unknown」投影。"""

    await DBOS.recv_async(topic="durable-t5", timeout_seconds=600)


# ---------------------------------------------------------------------------
# 宿主与父测试共用的准备逻辑
# ---------------------------------------------------------------------------


def _request() -> Any:
    from core.agent_types import AcceptRequest, Mode, Purpose, json_doc

    return AcceptRequest(
        user_scope="u1",
        session_id="s1",
        source_module="ui",
        business_request_id="durable-wait-req",
        client_command_id="durable-wait-client",
        expected_revision=0,
        node_id="root",
        workflow_id="wf-durable-wait",
        mode=Mode.DISCUSS,
        purpose=Purpose.CONCEPT,
        text="持久等待验收",
        manifest_payload=json_doc(
            {
                "schema_version": 1,
                "source_module": "ui",
                "business_request_id": "durable-wait-req",
                "mode": "discuss",
                "purpose": "concept",
                "text": "持久等待验收",
            }
        ),
        source_display_name="用户消息",
    )


async def seed_execution(dao: Any) -> tuple[str, str]:
    """建立会话 + 受理 + 实际输入绑定，返回 ``(execution_id, round_id)``。

    审批 / 追问决定的行级外键与幂等身份都依赖这组事实；重放只读同一组记录。
    """

    import sqlalchemy as sa

    from core.agent_types import BindActualInputRequest, derive_round_id, json_doc
    from data.persistence.models import AgentSession

    async with dao.engine.begin() as conn:
        await conn.execute(
            sa.insert(AgentSession).values(user_scope="u1", session_id="s1", title="durable wait session")
        )
    request = _request()
    receipt = await dao.accept_request(request)
    bind_receipt = await dao.bind_actual_input(
        BindActualInputRequest(
            user_scope="u1",
            session_id="s1",
            execution_id=receipt.execution_id,
            node_id="root",
            workflow_id=receipt.workflow_id,
            workflow_code_version="wcv-durable-wait",
            run_epoch=1,
            expected_input_revision=1,
            frozen_manifest=json_doc(
                {
                    "payload_version": 2,
                    "execution_id": receipt.execution_id,
                    "round_id": derive_round_id(
                        user_scope="u1", execution_id=receipt.execution_id, workflow_id=receipt.workflow_id
                    ),
                    "binding_identity": {
                        "user_scope": "u1",
                        "session_id": "s1",
                        "workflow_code_version": "wcv-durable-wait",
                        "run_epoch": 1,
                        "expected_input_revision": 1,
                    },
                }
            ),
            actual_input=json_doc({"schema_version": 1, "kind": "actual_input"}),
        )
    )
    return receipt.execution_id, bind_receipt.round_id


def build_tool_runtime(dao: Any, execution_id: str, round_id: str, marker: Path) -> Any:
    """生产 ``ToolRuntime`` + 真实 ``AgentDao``；仅 MCP 会话/管理器为本地替身。"""

    from services.agent_service.mcp import MCPBudgetGuard, MCPToolDescriptor
    from services.agent_service.mcp_tools import MCPToolDispatcher, ToolBoundaryAttestation
    from services.agent_service.tool_grants import DaoToolGrantPort
    from services.agent_service.tool_runtime import ToolRunScope, ToolRuntime, ToolSpec

    identity = _identity()
    schema = _tool_schema()

    class _Session:
        async def call_tool(self, name: str, arguments: dict[str, Any], *, deadline_s: int) -> dict[str, Any]:
            del name, arguments, deadline_s
            marker_append("tool")
            return {"answer": 1}

    class _Manager:
        def __init__(self) -> None:
            self._session = _Session()
            self._catalog = (MCPToolDescriptor("search", schema),)
            self._guard = MCPBudgetGuard(_budget(), identity=identity.stable_key())

        async def recheck_audit_evidence(self, identity: Any) -> Any:
            from services.agent_service.mcp import MCPAuditEvidenceRecheck

            return MCPAuditEvidenceRecheck(admitted=True, reason=None, trust_limited=False)

        def frozen_catalog(self, identity: Any) -> tuple[Any, ...]:
            return self._catalog

        def connection_generation(self, identity: Any) -> int:
            return 1

        def audit_tool_scope(self, identity: Any) -> tuple[str, ...]:
            return ("search",)

        def session(self, identity: Any) -> Any:
            return self._session

        def tool_deadline_s(self, identity: Any) -> int:
            # 审批等待上限：须覆盖「崩溃 + 重启 + 人工答复」的整段窗口。
            return 300

        def budget_guard(self, identity: Any) -> Any:
            return self._guard

        def register_in_flight(self, identity: Any, operation_id: str) -> None:
            return None

        def release_in_flight(self, identity: Any, operation_id: str) -> None:
            return None

        def mark_in_flight_unknown(self, identity: Any, operation_id: str) -> None:
            return None

    class _Boundary:
        async def attest(self) -> ToolBoundaryAttestation:
            return ToolBoundaryAttestation("d" * 64, None)

    class _Validator:
        def validate(self, schema_json: str, arguments: dict[str, Any]) -> None:
            del schema_json, arguments
            return None

    manager = _Manager()
    boundary = _Boundary()
    dispatcher = MCPToolDispatcher(
        manager=manager,  # type: ignore[arg-type]  # 本地会话替身（不发起真实网络 IO）
        validator=_Validator(),  # type: ignore[arg-type]
        grants=DaoToolGrantPort(dao),
        boundary=boundary,  # type: ignore[arg-type]
    )
    return ToolRuntime(
        dispatcher=dispatcher,
        catalog=manager.frozen_catalog(identity),
        connection_generation=manager.connection_generation(identity),
        identity=identity,
        scope=ToolRunScope(
            user_scope="u1",
            session_id="s1",
            execution_id=execution_id,
            round_id=round_id,
            node_id="root",
        ),
        role_tools=("search",),
        request_tools=("search",),
        permission_tools=("search",),
        service_tools=("search",),
        audit_scope=("search",),
        dao=dao,
        boundary=boundary,  # type: ignore[arg-type]
        specs=(
            ToolSpec(
                name="search",
                description="search the corpus",
                json_schema=json.loads(_tool_schema()),
            ),
        ),
    )


def _identity() -> Any:
    from core.agent_types import MCPServiceIdentity

    return MCPServiceIdentity(service_id="svc-1", config_version=1)


def _tool_schema() -> str:
    return json.dumps(
        {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        }
    )


def _budget() -> Any:
    from core.agent_types import MCPBudgetProfile

    return MCPBudgetProfile(
        receive_bytes=10_000,
        decoded_bytes=10_000,
        structure_depth=16,
        catalog_items=10,
        catalog_bytes=10_000,
        schema_bytes=10_000,
        single_result_bytes=10_000,
        retention_bytes=10_000,
    )


def async_dsn(url: str) -> str:
    """同步迁移 DSN → asyncpg DSN（``create_test_engine`` 要求 async 驱动）。"""

    import sqlalchemy as sa

    return sa.make_url(url).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)


def _write_ids(path: Path, execution_id: str, round_id: str) -> None:
    path.write_text(json.dumps({"execution_id": execution_id, "round_id": round_id}), encoding="utf-8")


def read_ids(path: Path) -> tuple[str, str]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return str(payload["execution_id"]), str(payload["round_id"])


def make_wiring(dao: Any, *, execution_id: str, round_id: str, marker: Path, with_tools: bool) -> DurableWiring:
    return DurableWiring(
        dao=dao,
        execution_id=execution_id,
        round_id=round_id,
        node_id="root",
        tool_runtime=(build_tool_runtime(dao, execution_id, round_id, marker) if with_tools else None),
        marker=marker,
    )


def workflow_id_and_func(scenario: str) -> tuple[str, Any, str | None]:
    """场景 → ``(workflow_id, workflow 函数, 需等待的判定前缀)``。"""

    table: dict[str, tuple[str, Any, str | None]] = {
        "t1": (T1_WORKFLOW_ID, durable_t1_tool_approval, None),
        "t2": (T2_WORKFLOW_ID, durable_t2_leaf_question, None),
        "t3": (T3_WORKFLOW_ID, durable_t3_data_consent, None),
        "t4": (T4_WORKFLOW_ID, durable_t4_no_wait, "model"),
        "t6": (T6_WORKFLOW_ID, durable_t6_compaction_summary, "summary"),
    }
    return table[scenario]


def _subprocess_ready(scenario: str, marker: Path, ids_path: Path) -> bool:
    """宿主就绪判定：workflow 已进入等待点且关键副作用已落盘。"""

    if scenario in ("t1", "t2") and not ids_path.exists():
        return False
    if scenario == "t4":
        return marker_lines(marker, "model") >= 1
    if scenario == "t6":
        # 摘要 step 结果已落盘后再崩溃，重放才可验证「不重复调用摘要模型」。
        return marker_lines(marker, "compacted") >= 1
    if scenario in ("t1", "t2"):
        return _decision_row_count() >= 1
    return True


def _decision_row_count() -> int:
    url = os.environ["DURABLE_DB_URL"]
    import sqlalchemy as sa
    from sqlalchemy import text

    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT count(*) FROM agent_decision WHERE user_scope = :u AND execution_id = :e AND round_id = :r"
                ),
                {"u": "u1", "e": _HOST_IDS[0], "r": _HOST_IDS[1]},
            ).scalar_one()
            return int(row)
    finally:
        engine.dispose()


_HOST_IDS: tuple[str, str] = ("", "")


def main() -> int:
    scenario = os.environ["DURABLE_SCENARIO"]
    url = os.environ["DURABLE_DB_URL"]
    marker = Path(os.environ["DURABLE_MARKER"])
    ids_path = Path(os.environ["DURABLE_IDS"])
    marker.write_text("", encoding="utf-8")
    ids_path.unlink(missing_ok=True)

    from alembic import command

    from services.agent_service.runtime import (
        AgentRuntimeSettings,
        assemble_agent_runtime,
        launch_agent_runtime,
    )
    from tests._helpers import create_test_engine, make_alembic_cfg

    # 业务 schema（public）与运行时 schema 分离：先建业务表，再组装运行时。
    command.upgrade(make_alembic_cfg(url), "head")
    handle = assemble_agent_runtime(
        AgentRuntimeSettings(
            system_database_url=url,
            allow_shared_migration_credentials=True,  # 子进程宿主单 superuser 实例：显式共用
            application_version=os.environ["DURABLE_APP_VERSION"],
            executor_id=os.environ["DURABLE_EXECUTOR_ID"],
        )
    )

    global _HOST_IDS
    from data.persistence.daos.agent_dao import AgentDao

    seed_engine = create_test_engine(async_dsn(url))
    seed_dao = AgentDao(seed_engine)

    async def _seed_then_dispose() -> tuple[str, str]:
        try:
            if scenario in ("t1", "t2"):
                return await seed_execution(seed_dao)
            return "unused", "unused"
        finally:
            # 同一事件循环内释放：asyncpg 连接池不可跨 ``asyncio.run`` 复用。
            await seed_engine.dispose()

    execution_id, round_id = asyncio.run(_seed_then_dispose())
    if scenario in ("t1", "t2"):
        _write_ids(ids_path, execution_id, round_id)
    _HOST_IDS = (execution_id, round_id)

    wiring_dao = AgentDao(create_test_engine(async_dsn(url)))
    install_wiring(
        make_wiring(
            wiring_dao,
            execution_id=execution_id,
            round_id=round_id,
            marker=marker,
            with_tools=scenario == "t1",
        )
    )
    launch_agent_runtime(handle)
    workflow_id, function, _prefix = workflow_id_and_func(scenario)
    with SetWorkflowID(workflow_id):
        handle_obj = DBOS.start_workflow(function)

    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        status = handle_obj.get_status()
        pending = status is not None and status.status == "PENDING"
        if pending and _subprocess_ready(scenario, marker, ids_path):
            break
        time.sleep(0.2)
    else:
        status = handle_obj.get_status()
        print(
            f"not ready: scenario={scenario} status={getattr(status, 'status', None)} "
            f"marker={marker.read_text(encoding='utf-8')!r}",
            file=sys.stderr,
        )
        return 2  # 未达等待点，实验前置失败

    # 真进程硬崩溃：无优雅清理（os._exit 不触发 atexit / DBOS.destroy）
    os._exit(1)


if __name__ == "__main__":
    sys.exit(main())
