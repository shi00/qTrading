"""LIVE-02 证据链：可抢占 step 取消后的叶终态事实（真 PG + 真 DBOS 3.7.0）。

本文件同时承担两件事：

1. **探针**：固化本次修复所依赖的 DBOS 实测事实——``StepConfig(preemptible=True)``
   的在途 step 被取消后**不写任何 step 行**，且取消后任何后续 step 都被拒绝
   （``DBOSWorkflowCancelledError``「Aborting function」）。DBOS 版本升级改变该
   行为时本组用例立即变红，避免证据合约悄悄失效。
2. **端到端**：真实 ``run_leaf_workflow`` + 真取消 → ``verify_leaf_outcome`` 必须
   收敛为 ``ended/leaf_workflow_cancelled``（终止，非失败）（退出已核、票据可放空），
   而不是让父 DAG 票据永久停在 ``unknown``。

**进程隔离**：DBOS 的 ``destroy(destroy_registry=True)`` 会清空**进程级**装饰器注册表，
而嵌入式集成测试在同一个进程里串行跑完全部 ``embedded_real`` 用例；本模块之前任何
DBOS 模块 teardown 都会让 ``run_leaf_workflow`` 及其 step 的 import 期注册失效。故每个
场景在**全新解释器**里执行（``tests.integration._leaf_cancel_probe``），顺序无关。

依赖 ``real_embedded_pg`` fixture（临时目录隔离，符合隔离本地验证授权）。

**恢复侧「零重复扣费」不在此文件**：取消收敛后重启恢复的账本语义由既有真 PG 用例
覆盖——``tests/integration/test_agent_dao_recovery.py`` 的
``test_grant_then_resume_exact_set_and_replay_no_double``（同代次重放精确查回原授权、
不新授予代次、用户终止轮不复活）与 ``tests/integration/test_agent_dao_execution_snapshot.py``
（按证据身份查回的用量投影）。本文件只负责「取消后父 DAG 票据可释放」这一半事实，
不重复实现账本用例。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy as sa

from tests.integration.test_agent_runtime_migrator import (
    _create_runtime_database,
    _ensure_runtime_role,
    _reset_runtime_schemas,
)

pytestmark = [pytest.mark.integration, pytest.mark.embedded_real]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SUBPROCESS_TIMEOUT_SEC = 300.0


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


def _run_probe(scenario: str, db_url: str) -> dict[str, Any]:
    """在全新解释器跑一个取消场景，返回其 JSON 结论（子进程自带干净 DBOS 注册表）。"""

    env = dict(os.environ)
    env["QTRADING_LEAF_CANCEL_DB_URL"] = db_url
    completed = subprocess.run(
        [sys.executable, "-m", "tests.integration._leaf_cancel_probe", scenario],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=_SUBPROCESS_TIMEOUT_SEC,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"取消探针子进程失败 scenario={scenario} rc={completed.returncode}\n"
            f"--- stdout ---\n{completed.stdout[-4000:]}\n--- stderr ---\n{completed.stderr[-4000:]}"
        )
    payload_lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    if not payload_lines:
        raise AssertionError(f"取消探针未输出 JSON scenario={scenario}；stdout={completed.stdout[-2000:]}")
    return json.loads(payload_lines[-1])


class TestPreemptibleCancelProbe:
    """探针：DBOS 3.7.0 可抢占 step 取消后的落盘事实（修复前提）。"""

    @pytest.mark.asyncio(loop_scope="session")
    async def test_first_step_cancel_leaves_no_step_record(self, cancel_db_url: str) -> None:
        await _reset_runtime_schemas(cancel_db_url)

        result = _run_probe("first", cancel_db_url)

        assert result["status"] == "CANCELLED"
        assert result["steps"] == []

    @pytest.mark.asyncio(loop_scope="session")
    async def test_second_step_cancel_keeps_only_completed_steps(self, cancel_db_url: str) -> None:
        await _reset_runtime_schemas(cancel_db_url)

        result = _run_probe("second", cancel_db_url)

        assert result["status"] == "CANCELLED"
        assert result["steps"] == ["probe_quick_marker"]


class TestCancelledLeafConverges:
    """端到端：真实叶 workflow 被取消后收敛为已核终止，票据可放空。"""

    @pytest.mark.asyncio(loop_scope="session")
    async def test_cancelled_leaf_projects_verified_ended_outcome(self, cancel_db_url: str) -> None:
        await _reset_runtime_schemas(cancel_db_url)

        result = _run_probe("leaf", cancel_db_url)

        assert result["status"] == "CANCELLED"
        assert result["steps"] == [result["started_step_name"]]
        outcome = result["outcome"]
        assert outcome is not None, "取消后仍须落终态票据（不得永久 unknown）"
        assert outcome["state"] == "ended"
        assert outcome["error_code"] == "leaf_workflow_cancelled"
        assert outcome["exit_verified"] is True
