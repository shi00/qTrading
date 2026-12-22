"""初始基线中 agent runtime 表结构与延迟循环外键契约（D02-11 迁移合一后）。

原 ``0046_add_agent_runtime_application_tables`` 的 DDL 已并入冻结基线
``0055_initial_schema_baseline``。本文件守护其结构契约不被误删：14 张 ``agent_*`` 表、
8 条延迟（DEFERRABLE）循环外键，且基线不依赖当前 ORM 元数据。
"""

import ast
import re
from pathlib import Path

import pytest

_BASELINE_PATH = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0055_initial_schema_baseline.py"

FROZEN_TABLES = {
    "agent_artifact",
    "agent_asset_version",
    "agent_body_payload",
    "agent_cleanup_job",
    "agent_command",
    "agent_decision",
    "agent_execution",
    "agent_message",
    "agent_operation",
    "agent_read_mark",
    "agent_resource_slot",
    "agent_round",
    "agent_session",
    "agent_source_link",
}

# §9.10.1：body/owner 环引用 6 条 + execution/session 环 2 条，均为 use_alter 补建。
CYCLE_FKS = {
    "fk_agent_message_body",
    "fk_agent_artifact_body",
    "fk_agent_asset_version_body",
    "fk_agent_body_payload_message",
    "fk_agent_body_payload_artifact",
    "fk_agent_body_payload_asset",
    "fk_agent_execution_current_round",
    "fk_agent_session_draft_transfer",
}

# 环引用中真正需要延迟校验的 6 条（execution.current_round / session.draft_transfer 非延迟）
DEFERRABLE_FKS = CYCLE_FKS - {"fk_agent_execution_current_round", "fk_agent_session_draft_transfer"}


@pytest.fixture(scope="module")
def baseline_source() -> str:
    return _BASELINE_PATH.read_text(encoding="utf-8")


class TestFrozenSnapshot:
    """冻结基线的结构契约（内容变更必须走后续迁移）。"""

    def test_creates_exactly_the_14_agent_tables(self, baseline_source: str) -> None:
        created = set(re.findall(r"CREATE TABLE public\.(agent_\w+) \(", baseline_source))
        assert created == FROZEN_TABLES

    def test_deferred_circular_fks_are_frozen(self, baseline_source: str) -> None:
        all_fks = set(re.findall(r"ADD CONSTRAINT (\w+) FOREIGN KEY", baseline_source))
        assert all_fks >= CYCLE_FKS

    def test_cycle_fks_are_marked_deferrable(self, baseline_source: str) -> None:
        deferrable = set(re.findall(r"ADD CONSTRAINT (\w+) FOREIGN KEY[^;]*?DEFERRABLE", baseline_source))
        assert deferrable >= DEFERRABLE_FKS, f"以下循环外键缺少 DEFERRABLE：{DEFERRABLE_FKS - deferrable}"


class TestNoOrmDependency:
    """冻结基线不得依赖当前 ORM 元数据（D33 的结构性保证）。"""

    def test_imports_only_alembic(self) -> None:
        tree = ast.parse(_BASELINE_PATH.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported.add(node.module)
        assert imported == {"alembic"}
