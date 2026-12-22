"""初始基线 schema 内容测试（D02-11 迁移合一后）。

55 个历史脚本已合一为单一冻结基线 ``0055_initial_schema_baseline``
（``revision = "0055"`` / ``down_revision = None``）。本文件从基线源码提取建表清单，
守护「期望表集合」的完整性，并用真实测试库验证基线落库结果。
"""

# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, Optional 成员访问（mock 返回 None）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import re
from pathlib import Path

from sqlalchemy import inspect
import pytest


pytestmark = pytest.mark.integration

_BASELINE_PATH = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0055_initial_schema_baseline.py"
_BASELINE_SOURCE = _BASELINE_PATH.read_text(encoding="utf-8")

# 基线以 pg_dump 净 DDL 形式逐条 op.execute("CREATE TABLE [IF NOT EXISTS] public.<name> (")
# 4 张非 ORM 会话表保留 0054 的幂等语义（IF NOT EXISTS），故前缀可选。
_ALL_EXPECTED_TABLES = sorted(set(re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?public\.(\w+) \(", _BASELINE_SOURCE)))


class TestAlembicBaselineContent:
    def test_all_expected_tables_list_is_complete(self):
        assert "daily_quotes" in _ALL_EXPECTED_TABLES
        assert "stock_basic" in _ALL_EXPECTED_TABLES
        assert "financial_reports" in _ALL_EXPECTED_TABLES
        assert "screening_history" in _ALL_EXPECTED_TABLES
        assert "trade_cal" in _ALL_EXPECTED_TABLES
        # 合一前 55 个脚本的净 DDL 共 68 张表（含 4 张非 ORM 的 step_persistence_conv_* 会话表）
        assert len(_ALL_EXPECTED_TABLES) == 68

    def test_missing_tables_detection_logic(self):
        existing = {"daily_quotes", "stock_basic", "financial_reports"}
        missing = [t for t in _ALL_EXPECTED_TABLES if t not in existing]
        assert "block_trade" in missing
        assert "daily_quotes" not in missing
        assert "stock_basic" not in missing

    def test_no_missing_tables_when_all_exist(self):
        existing = set(_ALL_EXPECTED_TABLES)
        missing = [t for t in _ALL_EXPECTED_TABLES if t not in existing]
        assert missing == []

    def test_conversation_store_tables_are_included(self):
        """4 张非 ORM 会话表由基线预建（env.py include_object 只对比对生效，不负责建表）。"""
        assert {
            "step_persistence_conv_messages",
            "step_persistence_conv_entries",
            "step_persistence_conv_records",
            "step_persistence_conv_branches",
        } <= set(_ALL_EXPECTED_TABLES)

    async def test_financial_reports_has_new_columns(self, test_engine):
        """Verify the merged baseline includes money_cap and accounts_receiv."""
        async with test_engine.connect() as conn:
            cols = await conn.run_sync(
                lambda sync_conn: {col["name"] for col in inspect(sync_conn).get_columns("financial_reports")}
            )
        assert "money_cap" in cols, "money_cap column missing from financial_reports"
        assert "accounts_receiv" in cols, "accounts_receiv column missing from financial_reports"
