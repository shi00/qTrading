"""ADR-0022 3-3 验收：叶持久等待的真 PG + 真进程崩溃/重启集成测试（T1–T6）。

被测事实（与 ADR「验收测试设计」一致）：

- **T1**：生产 ``ToolRuntime`` 的审批等待在 workflow 代码内经持久外部事件挂起；
  崩溃重启后重放到等待点，答复唤醒后工具恰好执行一次，模型调用计数跨重启不变。
- **T2**：生产 ``build_leaf_ask_user`` 的令牌答主落库决定并交出持久令牌；重启后
  答复经 ``resolve_native_answer_event`` 分流到 DBOS 令牌完成唤醒。
- **T3**：资料许可等待使用确定性令牌；重启后 ``resume_data_consent_wait`` 只唤醒
  一次，运行继续。
- **T4**：无等待控制组——模型 step 落盘后崩溃，恢复重放不重复调用模型。
- **T5**：取消 / 工作流错误 / 恢复耗尽三种状态下，父对叶终态的投影与既有语义
  一致（有落盘按真实成果，无落盘报未知且票据不放空）。
- **T6**：压缩摘要子请求——摘要 Agent 注入 ``DBOSDurability`` 后模型请求成为
  workflow step，摘要落盘后崩溃、恢复重放不重复调用摘要模型。

真实进程宿主见 ``_agent_durable_wait_host``；父进程负责启动隔离式取消 + 人工恢复
（与生产「启动隔离 → 人工恢复」同构），并用真实 ``AgentDao`` 走人答事务。
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import text

from dbos import DBOS, SetWorkflowID, WorkflowSerializationFormat
from services.agent_service.answer_events import is_durable_event_token, resolve_native_answer_event
from services.agent_service.data_consent import data_consent_wait_token, resume_data_consent_wait
from services.agent_service.runtime import (
    AgentRuntimeHandle,
    AgentRuntimeSettings,
    assemble_agent_runtime,
    launch_agent_runtime,
)
from services.agent_service.workflows import _terminal_outcome
from tests._helpers import create_test_engine
from tests.integration._agent_durable_wait_host import (
    async_dsn,
    T1_WORKFLOW_ID,
    T2_WORKFLOW_ID,
    T3_CONSENT_ID,
    T3_EXECUTION_ID,
    T3_NODE_ID,
    T3_ROUND_ID,
    T3_WORKFLOW_ID,
    T4_WORKFLOW_ID,
    T5_ERROR_NAME,
    T5_OK_NAME,
    T5_WAIT_NAME,
    T6_WORKFLOW_ID,
    DurableWiring,
    durable_t5_error,
    durable_t5_ok,
    durable_t5_wait,
    install_wiring,
    make_wiring,
    marker_lines,
    read_ids,
)
from tests.integration.test_agent_runtime_migrator import (
    _create_runtime_database,
    _drop_runtime_database,
    _ensure_runtime_role,
    _reset_runtime_schemas,
)

pytestmark = [pytest.mark.integration, pytest.mark.embedded_real]

_APP_VERSION = "0.11.7"
_SUBPROCESS_TIMEOUT_SEC = 180.0


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def durable_db_url(real_embedded_pg) -> AsyncGenerator[str]:
    """独立逻辑库（module 级），逐用例重置 dbos/agent_ds 与业务 public schema。"""

    info = real_embedded_pg
    admin_url = info.url
    await _create_runtime_database(admin_url)
    await _ensure_runtime_role(admin_url)
    sync_url = (
        sa.make_url(admin_url)
        .set(drivername="postgresql+psycopg", database="qtrading_agent_runtime")
        .render_as_string(hide_password=False)
    )
    yield sync_url
    DBOS.destroy(destroy_registry=True)
    await _drop_runtime_database(admin_url)


async def _reset_business_schema(url: str) -> None:
    """重置业务 schema（与运行时 schema 分离；SQL 为静态字面量常量，R4）。"""

    engine = create_test_engine(async_dsn(url))
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()


async def _reset_all(url: str) -> None:
    await _reset_runtime_schemas(url)
    await _reset_business_schema(url)


def _subprocess_env() -> dict[str, str]:
    keep = (
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "PATH",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
    )
    return {key: value for key, value in os.environ.items() if key in keep}


def _run_crash_host(scenario: str, db_url: str, marker: Path, ids_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "tests.integration._agent_durable_wait_host"],
        env={
            **_subprocess_env(),
            "DURABLE_DB_URL": db_url,
            "DURABLE_EXECUTOR_ID": f"durable-{scenario}-{uuid.uuid4().hex[:8]}",
            "DURABLE_APP_VERSION": _APP_VERSION,
            "DURABLE_MARKER": str(marker),
            "DURABLE_IDS": str(ids_path),
            "DURABLE_SCENARIO": scenario,
        },
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=_SUBPROCESS_TIMEOUT_SEC,
        check=False,
    )
    assert result.returncode == 1 and "Traceback" not in result.stderr, (
        f"崩溃宿主未按设计退出：scenario={scenario} code={result.returncode}\n"
        f"stdout={result.stdout[-1200:]}\nstderr={result.stderr[-2000:]}"
    )


def _statuses(db_url: str, workflow_ids: tuple[str, ...]) -> dict[str, str]:
    engine = sa.create_engine(db_url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT workflow_uuid, status FROM dbos.workflow_status WHERE workflow_uuid = ANY(:ids)"),
                {"ids": list(workflow_ids)},
            ).fetchall()
            return {str(row[0]): str(row[1]) for row in rows}
    finally:
        engine.dispose()


async def _wait_status(db_url: str, workflow_id: str, expected: set[str], *, timeout: float = 60.0) -> str:
    """轮询原生状态；``await asyncio.sleep`` 让出事件循环，DBOS 执行器才能推进 workflow。"""

    import asyncio

    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        last = _statuses(db_url, (workflow_id,)).get(workflow_id, "")
        if last in expected:
            return last
        await asyncio.sleep(0.2)
    raise AssertionError(f"workflow {workflow_id} 未在 {timeout}s 内进入 {sorted(expected)}；实际 {last!r}")


def _read_decision(db_url: str, execution_id: str, round_id: str) -> tuple[str, str]:
    engine = sa.create_engine(db_url)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT decision_id, question_payload FROM agent_decision "
                    "WHERE user_scope = :u AND execution_id = :e AND round_id = :r"
                ),
                {"u": "u1", "e": execution_id, "r": round_id},
            ).first()
    finally:
        engine.dispose()
    assert row is not None, "审批/追问决定未落库"
    payload = row.question_payload if isinstance(row.question_payload, dict) else {}
    token = payload.get("resume_token")
    assert isinstance(token, str) and token
    return str(row.decision_id), token


def _decision_row_count(db_url: str, execution_id: str, round_id: str) -> int:
    engine = sa.create_engine(db_url)
    try:
        with engine.connect() as conn:
            return int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM agent_decision "
                        "WHERE user_scope = :u AND execution_id = :e AND round_id = :r"
                    ),
                    {"u": "u1", "e": execution_id, "r": round_id},
                ).scalar_one()
            )
    finally:
        engine.dispose()


def _assemble(db_url: str, tag: str) -> AgentRuntimeHandle:
    return assemble_agent_runtime(
        AgentRuntimeSettings(
            system_database_url=db_url,
            allow_shared_migration_credentials=True,  # 集成环境单 superuser 实例：显式共用
            application_version=_APP_VERSION,
            executor_id=f"durable-parent-{tag}-{uuid.uuid4().hex[:8]}",
        )
    )


async def _close_runtime(handle: AgentRuntimeHandle) -> None:
    """关闭运行时并恢复事件循环默认执行器（DBOS 接管过默认线程池，关闭后须复位）。

    DBOS 在 launch / 派发时把 ``loop.set_default_executor`` 换成自己的线程池；销毁后
    该池拒绝新任务，后续 ``asyncio.to_thread``（如 sidecar stop fixture）会失败。
    """

    import asyncio
    import concurrent.futures

    handle.close()
    asyncio.get_running_loop().set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=8))


async def _recover(handle: AgentRuntimeHandle, workflow_id: str) -> None:
    """启动隔离式取消 + 人工恢复（与生产同构，非自动恢复）。"""

    await handle.client.cancel_workflows_async([workflow_id], cancel_children=False)
    await handle.client.resume_workflows_async([workflow_id])


async def _answer_decision(
    db_url: str,
    *,
    decision_id: str,
    execution_id: str,
    round_id: str,
    answer_payload: dict[str, Any],
    client_command_id: str,
) -> Any:
    """真实人答事务：save → consume；返回消费回执（供断言只消费一次）。"""

    from core.agent_types import ConsumeAnswerRequest, SaveAnswerRequest, json_doc
    from data.persistence.daos.agent_dao import AgentDao

    engine = create_test_engine(async_dsn(db_url))
    try:
        dao = AgentDao(engine)
        receipt = await dao.save_answer(
            SaveAnswerRequest(
                user_scope="u1",
                decision_id=decision_id,
                client_command_id=client_command_id,
                expected_decision_revision=1,
                expected_execution_id=execution_id,
                expected_round_id=round_id,
                answer_payload=json_doc(answer_payload),
            )
        )
        return await dao.consume_answer(
            ConsumeAnswerRequest(user_scope="u1", command_record_id=receipt.command_record_id)
        )
    finally:
        await engine.dispose()


class TestDurableToolApproval:
    @pytest.mark.asyncio(loop_scope="session")
    async def test_t1_tool_approval_survives_restart(self, durable_db_url: str, tmp_path: Path) -> None:
        await _reset_all(durable_db_url)
        marker = tmp_path / "marker.txt"
        ids_path = tmp_path / "ids.json"
        _run_crash_host("t1", durable_db_url, marker, ids_path)
        assert _statuses(durable_db_url, (T1_WORKFLOW_ID,))[T1_WORKFLOW_ID] == "PENDING"
        assert marker_lines(marker, "model") == 1
        assert marker_lines(marker, "tool") == 0
        execution_id, round_id = read_ids(ids_path)

        handle = _assemble(durable_db_url, "t1")
        wiring_dao = None
        from data.persistence.daos.agent_dao import AgentDao

        wiring_dao = AgentDao(create_test_engine(async_dsn(durable_db_url)))
        install_wiring(
            make_wiring(wiring_dao, execution_id=execution_id, round_id=round_id, marker=marker, with_tools=True)
        )
        try:
            launch_agent_runtime(handle)
            await _recover(handle, T1_WORKFLOW_ID)
            await _wait_status(durable_db_url, T1_WORKFLOW_ID, {"PENDING"})

            decision_id, token = _read_decision(durable_db_url, execution_id, round_id)
            assert is_durable_event_token(token)
            consumed = await _answer_decision(
                durable_db_url,
                decision_id=decision_id,
                execution_id=execution_id,
                round_id=round_id,
                answer_payload={"approve": True},
                client_command_id="t1-approve",
            )
            assert consumed.consumption_state.value == "consumed"
            started = time.monotonic()
            woken = await resolve_native_answer_event(token, {"approve": True, "decision_id": decision_id})
            assert woken is True

            await _wait_status(durable_db_url, T1_WORKFLOW_ID, {"SUCCESS"}, timeout=30.0)
            assert time.monotonic() - started < 10.0
            assert marker_lines(marker, "model") == 2  # 崩溃前 1 次 + 批准后 1 次（重放未重复）
            assert marker_lines(marker, "tool") == 1  # 工具恰好执行一次
            assert marker_lines(marker, "output:done") == 1
        finally:
            await _close_runtime(handle)
            await wiring_dao.engine.dispose()


class TestDurableLeafQuestion:
    @pytest.mark.asyncio(loop_scope="session")
    async def test_t2_leaf_question_survives_restart(self, durable_db_url: str, tmp_path: Path) -> None:
        await _reset_all(durable_db_url)
        marker = tmp_path / "marker.txt"
        ids_path = tmp_path / "ids.json"
        _run_crash_host("t2", durable_db_url, marker, ids_path)
        assert _statuses(durable_db_url, (T2_WORKFLOW_ID,))[T2_WORKFLOW_ID] == "PENDING"
        assert marker_lines(marker, "model") == 1
        execution_id, round_id = read_ids(ids_path)
        assert _decision_row_count(durable_db_url, execution_id, round_id) == 1

        handle = _assemble(durable_db_url, "t2")
        from data.persistence.daos.agent_dao import AgentDao

        wiring_dao = AgentDao(create_test_engine(async_dsn(durable_db_url)))
        install_wiring(
            make_wiring(wiring_dao, execution_id=execution_id, round_id=round_id, marker=marker, with_tools=False)
        )
        try:
            launch_agent_runtime(handle)
            await _recover(handle, T2_WORKFLOW_ID)
            await _wait_status(durable_db_url, T2_WORKFLOW_ID, {"PENDING"})

            decision_id, token = _read_decision(durable_db_url, execution_id, round_id)
            assert is_durable_event_token(token)
            answer = {"answers": [{"header": "口径", "selected": ["A"]}], "cancelled": False}
            consumed = await _answer_decision(
                durable_db_url,
                decision_id=decision_id,
                execution_id=execution_id,
                round_id=round_id,
                answer_payload={"answers": [{"header": "口径", "selected": ["A"]}]},
                client_command_id="t2-answer",
            )
            assert consumed.consumption_state.value == "consumed"
            woken = await resolve_native_answer_event(token, answer)
            assert woken is True

            await _wait_status(durable_db_url, T2_WORKFLOW_ID, {"SUCCESS"}, timeout=30.0)
            assert marker_lines(marker, "model") == 2  # 重放未重复调用模型
            assert marker_lines(marker, "output:answered") == 1
            assert _decision_row_count(durable_db_url, execution_id, round_id) == 1
        finally:
            await _close_runtime(handle)
            await wiring_dao.engine.dispose()


class TestDurableDataConsent:
    @pytest.mark.asyncio(loop_scope="session")
    async def test_t3_data_consent_survives_restart(self, durable_db_url: str, tmp_path: Path) -> None:
        await _reset_all(durable_db_url)
        marker = tmp_path / "marker.txt"
        ids_path = tmp_path / "ids.json"
        _run_crash_host("t3", durable_db_url, marker, ids_path)
        assert _statuses(durable_db_url, (T3_WORKFLOW_ID,))[T3_WORKFLOW_ID] == "PENDING"

        token = data_consent_wait_token(
            execution_id=T3_EXECUTION_ID,
            round_id=T3_ROUND_ID,
            node_id=T3_NODE_ID,
            consent_id=T3_CONSENT_ID,
        )
        assert is_durable_event_token(token)
        handle = _assemble(durable_db_url, "t3")
        install_wiring(
            DurableWiring(dao=None, execution_id="", round_id="", node_id="", tool_runtime=None, marker=marker)
        )
        try:
            launch_agent_runtime(handle)
            await _recover(handle, T3_WORKFLOW_ID)
            await _wait_status(durable_db_url, T3_WORKFLOW_ID, {"PENDING"})

            woken = await resume_data_consent_wait(T3_CONSENT_ID, approved=True, token=token)
            assert woken is True

            await _wait_status(durable_db_url, T3_WORKFLOW_ID, {"SUCCESS"}, timeout=30.0)
            # 首个答复生效且只消费一次：再次答复不产生第二次审批副作用。
            await resume_data_consent_wait(T3_CONSENT_ID, approved=True, token=token)
            assert marker_lines(marker, "consent:approved") == 1
            assert marker_lines(marker, "consent:denied") == 0
        finally:
            await _close_runtime(handle)


class TestDurableNoWaitControl:
    @pytest.mark.asyncio(loop_scope="session")
    async def test_t4_no_wait_replay_does_not_repeat_model(self, durable_db_url: str, tmp_path: Path) -> None:
        await _reset_all(durable_db_url)
        marker = tmp_path / "marker.txt"
        ids_path = tmp_path / "ids.json"
        _run_crash_host("t4", durable_db_url, marker, ids_path)
        assert _statuses(durable_db_url, (T4_WORKFLOW_ID,))[T4_WORKFLOW_ID] == "PENDING"
        assert marker_lines(marker, "model") == 1
        assert marker_lines(marker, "output:hello") == 1

        handle = _assemble(durable_db_url, "t4")
        from data.persistence.daos.agent_dao import AgentDao

        wiring_dao = AgentDao(create_test_engine(async_dsn(durable_db_url)))
        install_wiring(
            make_wiring(wiring_dao, execution_id="unused", round_id="unused", marker=marker, with_tools=False)
        )
        try:
            launch_agent_runtime(handle)
            await _recover(handle, T4_WORKFLOW_ID)
            await _wait_status(durable_db_url, T4_WORKFLOW_ID, {"PENDING"})
            # 重放取模型 step 记录输出：模型不被再次调用。
            assert marker_lines(marker, "model") == 1

            await DBOS.send_async(
                T4_WORKFLOW_ID,
                "go",
                "durable-t4",
                idempotency_key="durable-t4",
                serialization_type=WorkflowSerializationFormat.PORTABLE,
            )
            await _wait_status(durable_db_url, T4_WORKFLOW_ID, {"SUCCESS"}, timeout=30.0)
            # 重放取模型 step 记录输出：模型不被再次调用；workflow 代码本身重放一次
            # （output 追加 2 行即崩溃前 + 恢复后各一次，证明确实从等待点继续）。
            assert marker_lines(marker, "model") == 1
            assert marker_lines(marker, "output:hello") == 2
            assert marker_lines(marker, "resumed") == 1

            completed = await DBOS.retrieve_workflow_async(T4_WORKFLOW_ID)
            assert await completed.get_result() == "hello"
        finally:
            await _close_runtime(handle)
            await wiring_dao.engine.dispose()


class TestDurableCompactionSummary:
    @pytest.mark.asyncio(loop_scope="session")
    async def test_t6_summary_request_is_durable_step(self, durable_db_url: str, tmp_path: Path) -> None:
        await _reset_all(durable_db_url)
        marker = tmp_path / "marker.txt"
        ids_path = tmp_path / "ids.json"
        _run_crash_host("t6", durable_db_url, marker, ids_path)
        assert _statuses(durable_db_url, (T6_WORKFLOW_ID,))[T6_WORKFLOW_ID] == "PENDING"
        assert marker_lines(marker, "summary") == 1
        assert marker_lines(marker, "compacted") == 1

        handle = _assemble(durable_db_url, "t6")
        install_wiring(
            DurableWiring(dao=None, execution_id="", round_id="", node_id="", tool_runtime=None, marker=marker)
        )
        try:
            launch_agent_runtime(handle)
            await _recover(handle, T6_WORKFLOW_ID)
            await _wait_status(durable_db_url, T6_WORKFLOW_ID, {"PENDING"})
            # 重放读取已记录的摘要 step 输出：摘要模型不被再次调用。
            assert marker_lines(marker, "summary") == 1

            await DBOS.send_async(
                T6_WORKFLOW_ID,
                "go",
                "durable-t6",
                idempotency_key="durable-t6",
                serialization_type=WorkflowSerializationFormat.PORTABLE,
            )
            await _wait_status(durable_db_url, T6_WORKFLOW_ID, {"SUCCESS"}, timeout=30.0)
            # workflow 代码本身重放一次（compacted 追加 2 行），但摘要模型只调用一次。
            assert marker_lines(marker, "summary") == 1
            assert marker_lines(marker, "compacted") == 2
            assert marker_lines(marker, "resumed") == 1
        finally:
            await _close_runtime(handle)


class TestLeafTerminalProjection:
    @pytest.mark.asyncio(loop_scope="session")
    async def test_t5_terminal_projection_matches_existing_semantics(self, durable_db_url: str) -> None:
        await _reset_all(durable_db_url)
        handle = _assemble(durable_db_url, "t5")
        install_wiring(
            DurableWiring(dao=None, execution_id="", round_id="", node_id="", tool_runtime=None, marker=Path("."))
        )
        try:
            launch_agent_runtime(handle)

            ok_id = f"t5-ok-{uuid.uuid4().hex[:8]}"
            with SetWorkflowID(ok_id):
                await DBOS.start_workflow_async(durable_t5_ok)
            await _wait_status(durable_db_url, ok_id, {"SUCCESS"}, timeout=30.0)
            ok_handle = await DBOS.retrieve_workflow_async(ok_id)
            ok_wire = await ok_handle.get_result()
            ok_outcome = _terminal_outcome("t5-ok", state="SUCCESS", output=ok_wire)
            assert ok_outcome is not None
            assert ok_outcome.state == "ended"
            assert ok_outcome.exit_verified is True

            error_id = f"t5-error-{uuid.uuid4().hex[:8]}"
            with SetWorkflowID(error_id):
                await DBOS.start_workflow_async(durable_t5_error)
            await _wait_status(durable_db_url, error_id, {"ERROR"}, timeout=30.0)
            error_outcome = _terminal_outcome("t5-error", state="ERROR", output=None)
            assert error_outcome is not None
            assert error_outcome.state == "failed"
            assert error_outcome.error_code == "leaf_workflow_error"

            wait_id = f"t5-wait-{uuid.uuid4().hex[:8]}"
            with SetWorkflowID(wait_id):
                await DBOS.start_workflow_async(durable_t5_wait)
            await _wait_status(durable_db_url, wait_id, {"PENDING"}, timeout=30.0)
            await handle.client.cancel_workflows_async([wait_id], cancel_children=False)
            await _wait_status(durable_db_url, wait_id, {"CANCELLED"}, timeout=30.0)
            cancelled = _terminal_outcome("t5-wait", state="CANCELLED", output=None, executed=False, step_output=None)
            assert cancelled is not None
            assert cancelled.state == "unknown"
            assert cancelled.exit_verified is False
            assert cancelled.error_code == "leaf_workflow_exit_unverified"

            exhausted = _terminal_outcome("t5-exhausted", state="MAX_RECOVERY_ATTEMPTS_EXCEEDED", output=None)
            assert exhausted is not None
            assert exhausted.state == "failed"
            assert exhausted.error_code == "leaf_workflow_recovery_exhausted"
        finally:
            await _close_runtime(handle)
