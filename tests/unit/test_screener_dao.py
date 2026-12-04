# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import contextlib
import datetime
import re

import pytest
from unittest.mock import MagicMock, AsyncMock, patch
import pandas as pd

from data.persistence.daos.screener_dao import ScreenerDao, _derive_screening_from_fundamental
from data.persistence.daos.base_dao import EngineDisposedError
from data.persistence.daos.quote_dao import QuoteDao
from data.persistence.daos.stock_dao import stock_alive_condition
from data.constants import (
    REVIEW_STATUS_COMPLETED,
    REVIEW_STATUS_DELISTED,
    REVIEW_STATUS_EXPIRED,
    REVIEW_STATUS_PENDING,
    REVIEW_STATUS_STALE_UNRESOLVED,
    REVIEW_STATUS_SUSPENDED_AT_T5,
    REVIEW_STATUS_T1_DONE,
)

pytestmark = [pytest.mark.unit, pytest.mark.no_auto_mock]


def _snapshot_relation_sql(compiled_sql: str) -> str:
    """提取 ``latest_learning`` 快照关系 SQL（排除外层 SELECT/FROM 前缀）。"""
    return compiled_sql.split("FROM (SELECT", 1)[1].split(") AS latest_learning", 1)[0]


def _bound_param_values(stmt) -> list:
    """返回 Core 语句编译后的绑定参数值（用于断言 DAO 边界归一后的绑定形态）。"""
    return list(dict(stmt.compile().params).values())


class TestScreenerDaoGetScreeningHistory:
    @pytest.mark.asyncio
    async def test_with_strategy(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_screening_history("test_strategy", limit=10)
        assert isinstance(result, pd.DataFrame)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_without_strategy(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_screening_history(None, limit=10)
        assert isinstance(result, pd.DataFrame)
        assert len(result) == 1


class TestScreenerDaoGetHistoryTree:
    @pytest.mark.asyncio
    async def test_basic(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "run_id": ["r1"],
                    "trade_date": ["20240615"],
                    "strategy_name": ["test"],
                    "cnt": [5],
                }
            )
        )
        result = await dao.get_history_tree(offset=0, limit=30)
        assert isinstance(result, pd.DataFrame)
        assert "run_id" in result.columns
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_groups_by_trade_date_strategy_and_run(self):
        """RV-03: 历史树按 (trade_date, strategy_name, run_id) 聚合——同 (date, strategy)
        的多次运行分别成行（「今天跑了 3 次」分别可见），cnt 为该 run 股票数。"""
        dao = ScreenerDao(MagicMock())
        df = pd.DataFrame(
            {
                "trade_date": ["20240615", "20240615", "20240615"],
                "strategy_name": ["strat_a", "strat_a", "strat_b"],
                "cnt": [3, 5, 7],
                "run_id": ["r1", "r2", "r3"],
            }
        )
        dao._read_db = AsyncMock(return_value=df)
        result = await dao.get_history_tree(offset=0, limit=30)
        assert len(result) == 3  # strat_a 两个 run 分别成行
        assert set(result["strategy_name"]) == {"strat_a", "strat_b"}

    @pytest.mark.asyncio
    async def test_window_interval_renders_constant(self):
        """UX-05 回归：窗口 INTERVAL 必须插值为受控常量，而非字面花括号占位。

        窗口天数由 REVIEW_STATS_WINDOW_DAYS 模块常量经 f-string 插值到 SQL；
        若漏加 f 前缀，'{REVIEW_STATS_WINDOW_DAYS}' 以字面量进入 pg 报非法 interval，
        导致 get_history_tree 返回空表（本用例在修复前必失败）。
        """
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_history_tree(offset=0, limit=30)
        sql = dao._read_db.call_args.args[0]
        assert "REVIEW_STATS_WINDOW_DAYS}" not in sql  # 占位符必须已插值
        assert "INTERVAL '180 days'" in sql


class TestScreenerDaoGetHistoryRecords:
    @pytest.mark.asyncio
    async def test_with_run_id(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_history_records(trade_date=None, run_id="r1")
        assert isinstance(result, pd.DataFrame)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_with_trade_date(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_history_records(trade_date="20240615")
        assert isinstance(result, pd.DataFrame)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_with_strategy_name(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_history_records(trade_date="20240615", strategy_name="test")
        assert isinstance(result, pd.DataFrame)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_ai_score_desc_nulls_last(self):
        """BIZ-01: 历史记录按 ai_score DESC 排序，无 AI 记录（NULL）靠后（Postgres 默认 NULLS FIRST 会顶到最前）。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_history_records(trade_date="20240615")
        sql = str(dao._read_db_select.call_args[0][0])
        assert "NULLS LAST" in sql.upper()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("raw_trade_date", "expected"),
        [
            ("20240615", datetime.date(2024, 6, 15)),
            ("2024-06-15", datetime.date(2024, 6, 15)),
            (datetime.date(2024, 6, 15), datetime.date(2024, 6, 15)),
        ],
    )
    async def test_without_run_id_binds_trade_date_as_date_object(self, raw_trade_date, expected):
        """SC-F1: 无 run_id 分支必须在 DAO 边界经 _to_db_date 归一为 date 对象绑定。

        screening_history.trade_date 为 DATE 列，asyncpg 不接受字符串绑定；此前字符串
        日期（YYYYMMDD / ISO）直接进谓词，DB 报错被 _read_db_select 默认吞成空历史。
        """
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_history_records(trade_date=raw_trade_date)

        bound = _bound_param_values(dao._read_db_select.call_args[0][0])
        assert bound == [expected]
        assert isinstance(bound[0], datetime.date)
        assert result["id"].tolist() == [1]

    @pytest.mark.asyncio
    async def test_without_run_id_all_strategies_binds_only_date(self):
        """无 run_id + 未指定策略：只绑定归一后的日期，语义仍是「该日全策略」。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"id": [1, 2]}))
        result = await dao.get_history_records(trade_date="20240615")

        assert _bound_param_values(dao._read_db_select.call_args[0][0]) == [datetime.date(2024, 6, 15)]
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_without_run_id_with_strategy_binds_date_and_strategy(self):
        """无 run_id + 指定策略：日期归一与策略过滤并存，绑定顺序不变（日期、策略）。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_history_records(trade_date="20240615", strategy_name="test")

        assert _bound_param_values(dao._read_db_select.call_args[0][0]) == [datetime.date(2024, 6, 15), "test"]
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_without_run_id_none_trade_date_keeps_null_predicate(self):
        """trade_date 为 None 时保持既有 IS NULL 语义，不补当前日期（R21 禁止伪造取值）。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_history_records(trade_date=None)

        stmt = dao._read_db_select.call_args[0][0]
        # IS NULL 为无参谓词（compile().params 不含 None 绑定），证明未把 None 伪造成具体日期。
        assert _bound_param_values(stmt) == []
        assert "IS NULL" in str(stmt).upper()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("irrelevant_trade_date", ["2024-13-45", "20241345", "not-a-date"])
    async def test_with_run_id_ignores_trade_date(self, irrelevant_trade_date):
        """run_id 分支不绑定/解析 trade_date：无关的坏日期不得影响查询，也不得进入绑定参数。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_history_records(trade_date=irrelevant_trade_date, run_id="r1")

        assert _bound_param_values(dao._read_db_select.call_args[0][0]) == ["r1"]
        assert len(result) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("invalid_trade_date", ["2024-13-45", "20241345", "not-a-date"])
    async def test_invalid_trade_date_passes_through_unchanged(self, invalid_trade_date):
        """非法日期沿用 _to_db_date 既有契约：原样透传交由 DB 报错，不猜测/不补默认日期。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_history_records(trade_date=invalid_trade_date)

        assert _bound_param_values(dao._read_db_select.call_args[0][0]) == [invalid_trade_date]


class TestScreenerDaoGetPendingReviews:
    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "id": [1],
                    "ts_code": ["000001.SZ"],
                }
            )
        )
        result = await dao.get_pending_reviews()
        assert isinstance(result, list)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        result = await dao.get_pending_reviews()
        assert result == []


class TestScreenerDaoGetScreeningData:
    @pytest.mark.asyncio
    async def test_with_trade_date(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        result = await dao.get_screening_data(trade_date="20240615")
        assert isinstance(result, pd.DataFrame)
        assert "ts_code" in result.columns

    @pytest.mark.asyncio
    async def test_without_trade_date(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(
            side_effect=[
                pd.DataFrame({"max_td": ["20240615"]}),
                pd.DataFrame({"ts_code": ["000001.SZ"]}),
            ]
        )
        result = await dao.get_screening_data()
        assert isinstance(result, pd.DataFrame)
        assert "ts_code" in result.columns

    @pytest.mark.asyncio
    async def test_range_query_passes_max_rows_guardrail(self):
        """DAT-10: 两个区间预载查询都必须携带 max_rows 护栏，防止 OOM。"""
        import data.persistence.daos.screener_dao as screener_mod

        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "close": [10.5]}))
        result = await dao.get_screening_data_range("20240601", "20240615")
        assert isinstance(result, pd.DataFrame)
        assert dao._read_db.call_args.kwargs.get("max_rows") == screener_mod._MAX_SCREENING_RANGE_ROWS

        result_f = await dao.get_fundamental_screening_data_range("20240601", "20240615")
        assert isinstance(result_f, pd.DataFrame)
        assert dao._read_db.call_args.kwargs.get("max_rows") == screener_mod._MAX_SCREENING_RANGE_ROWS
        assert screener_mod._MAX_SCREENING_RANGE_ROWS == 1_500_000

    @pytest.mark.asyncio
    async def test_range_query_does_not_suppress_read_errors(self):
        """R21: 区间预载读取失败必须传播，不得吞成空 DataFrame 伪装「区间无数据」。"""
        from data.persistence.daos.base_dao import DatabaseQueryError

        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(side_effect=DatabaseQueryError("read boom"))
        with pytest.raises(DatabaseQueryError, match="read boom"):
            await dao.get_fundamental_screening_data_range("20240601", "20240615")
        assert dao._read_db.call_args.kwargs["suppress_errors"] is False


class TestScreenerDaoGetPendingPredictions:
    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "id": [1],
                    "trade_date": ["20240615"],
                    "ts_code": ["000001.SZ"],
                }
            )
        )
        result = await dao.get_pending_predictions("20240601")
        assert isinstance(result, pd.DataFrame)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_pending_predictions("20240601")
        assert isinstance(result, pd.DataFrame)

    @pytest.mark.asyncio
    async def test_sql_no_ai_score_filter(self):
        """BIZ-01: 复盘池查询不再以 ``ai_score > 0`` 过滤，纯数学/无 AI 记录可进入。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_pending_predictions("20240601")
        sql = str(dao._read_db.call_args[0][0])
        assert "ai_score > 0" not in sql
        assert "review_status" in sql
        assert "$1" in sql or "$2" in sql

    @pytest.mark.asyncio
    async def test_date_threshold_iso_string_normalized_to_date(self):
        """D03-F03: DATE 列入口传入 ISO 串 → DAO 边界归一为 datetime.date。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_pending_predictions("2026-04-29")
        params = dao._read_db.call_args[0][1]
        assert params[0] == datetime.date(2026, 4, 29)

    @pytest.mark.asyncio
    async def test_date_threshold_yyyymmdd_string_normalized_to_date(self):
        """D03-F03: DATE 列入口传入 8 位 YYYYMMDD 串 → DAO 边界归一为 datetime.date。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_pending_predictions("20260429")
        params = dao._read_db.call_args[0][1]
        assert params[0] == datetime.date(2026, 4, 29)

    @pytest.mark.asyncio
    async def test_date_threshold_date_object_passthrough(self):
        """D03-F03: 已是 date 对象的入参原样绑定。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        threshold = datetime.date(2026, 4, 29)
        await dao.get_pending_predictions(threshold)
        params = dao._read_db.call_args[0][1]
        assert params[0] == threshold


class TestScreenerDaoGetLearningContext:
    @pytest.mark.asyncio
    async def test_win(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "alpha": [0.5],
                }
            )
        )
        result = await dao.get_learning_context(limit=3, is_win=True)
        assert isinstance(result, pd.DataFrame)
        assert "ts_code" in result.columns

    @pytest.mark.asyncio
    async def test_loss(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "alpha": [-0.5],
                }
            )
        )
        result = await dao.get_learning_context(limit=3, is_win=False)
        assert isinstance(result, pd.DataFrame)
        assert "ts_code" in result.columns

    @pytest.mark.asyncio
    async def test_as_of_adds_date_filter(self):
        import datetime

        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        as_of_date = datetime.date(2024, 6, 1)
        await dao.get_learning_context(limit=3, is_win=True, as_of=as_of_date)
        call_args = dao._read_db_select.call_args
        stmt = call_args[0][0]
        sql = str(stmt)
        assert "trade_date <" in sql
        compiled = stmt.compile()
        assert compiled.params["prediction_result_1"] == "WIN"
        assert compiled.params["review_status_1"] == REVIEW_STATUS_COMPLETED
        assert compiled.params["trade_date_1"] == as_of_date
        assert "LIMIT :PARAM_1" in sql.upper() or "LIMIT 3" in sql.upper()
        assert compiled.params.get("param_1") == 3 or compiled.params.get("limit_1") == 3

    @pytest.mark.asyncio
    async def test_no_as_of_no_date_filter(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context(limit=3, is_win=True)
        call_args = dao._read_db_select.call_args
        stmt = call_args[0][0]
        sql = str(stmt)
        assert "trade_date <" not in sql

    @pytest.mark.asyncio
    async def test_sql_includes_t5_pct_filter(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context(limit=3, is_win=True)
        call_args = dao._read_db_select.call_args
        stmt = call_args[0][0]
        sql = str(stmt)
        assert "t5_pct IS NOT NULL" in sql

    @pytest.mark.asyncio
    async def test_sql_includes_review_status_filter(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context(limit=3, is_win=True)
        call_args = dao._read_db_select.call_args
        stmt = call_args[0][0]
        sql = str(stmt)
        assert "review_status" in sql
        compiled = stmt.compile()
        assert REVIEW_STATUS_COMPLETED in compiled.params.values()

    @pytest.mark.asyncio
    async def test_sql_includes_ai_score_not_null(self):
        """BIZ-01: 学习样例过滤 ``ai_score IS NOT NULL``，避免非 AI 记录污染 few-shot。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context(limit=3, is_win=True)
        sql = str(dao._read_db_select.call_args[0][0])
        assert "ai_score IS NOT NULL" in sql

    @pytest.mark.asyncio
    async def test_as_of_sql_includes_t5_pct_and_review_status(self):
        import datetime

        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        as_of_date = datetime.date(2024, 6, 1)
        await dao.get_learning_context(limit=3, is_win=True, as_of=as_of_date)
        call_args = dao._read_db_select.call_args
        stmt = call_args[0][0]
        sql = str(stmt)
        assert "t5_pct IS NOT NULL" in sql
        assert "review_status" in sql
        compiled = stmt.compile()
        assert REVIEW_STATUS_COMPLETED in compiled.params.values()

    @pytest.mark.asyncio
    async def test_strategy_name_filter_added(self):
        """D4-M3: 传入 strategy_name 时 WHERE 增加同策略过滤。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context(limit=3, is_win=True, strategy_name="strategy_oversold")
        stmt = dao._read_db_select.call_args[0][0]
        compiled = stmt.compile()
        assert "strategy_oversold" in compiled.params.values()

    @pytest.mark.asyncio
    async def test_no_strategy_name_no_filter(self):
        """D4-M3: strategy_name 为 None 时不追加策略过滤（向后兼容）。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context(limit=3, is_win=True)
        sql = str(dao._read_db_select.call_args[0][0])
        # 全表 SQL 不应包含 strategy_name 相等比较
        compiled = dao._read_db_select.call_args[0][0].compile()
        assert "strategy_name =" not in sql and not any(
            isinstance(v, str) and "strategy" in str(v).lower() for v in compiled.params.values()
        )

    @pytest.mark.asyncio
    async def test_latest_run_dedup_distinct_on_id_desc(self):
        """RV-03: 学习样本按 (trade_date, strategy_name, ts_code) 去重取最近运行（id DESC），
        避免 append-only 下同日同股多 run 重复取样挤占 few-shot 多样性。"""
        from sqlalchemy.dialects import postgresql

        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context(limit=3, is_win=True)
        stmt = dao._read_db_select.call_args[0][0]
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        # 子查询（latest_learning）含 DISTINCT ON + id DESC（最近一次运行去重）
        assert "DISTINCT ON" in sql
        assert "screening_history.id DESC" in sql
        assert "screening_history.run_id DESC" not in sql

    @pytest.mark.asyncio
    async def test_label_filter_applied_outside_latest_snapshot(self):
        """D03-F04 A：WIN/LOSS 标签必须作用在「最近运行」快照**之外**。

        反例：同键旧 run WIN、新 run LOSS（均已完成且有 AI）。若标签先于 DISTINCT ON 施加，
        旧 WIN 会被单独取出而「复活」；正确口径是先取最近快照，再由标签决定归属桶。
        """
        from sqlalchemy.dialects import postgresql

        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context(limit=3, is_win=True)
        sql = str(dao._read_db_select.call_args[0][0].compile(dialect=postgresql.dialect()))
        snapshot_sql = _snapshot_relation_sql(sql)
        _, sep, outer_sql = sql.partition(") AS latest_learning")
        assert sep, "样本查询必须基于 latest_learning 快照关系"
        # 快照内只有 SELECT 列表携带 prediction_result 列，不得出现标签比较谓词
        assert "prediction_result =" not in snapshot_sql
        # 标签过滤位于快照关系之外（旧/新 run 的标签在去重后才参与筛选）
        assert "latest_learning.prediction_result = " in outer_sql

    @pytest.mark.asyncio
    async def test_win_and_loss_share_identical_snapshot_relation(self):
        """D03-F04 A（反向等价）：WIN/LOSS 两次查询共用同一快照关系，标签仅在快照外分桶。

        保证「旧 WIN/新 LOSS 只进入新 LOSS，反向同理」——同一研究键的最近快照不会因
        查询标签不同而改变。
        """
        from sqlalchemy.dialects import postgresql

        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())

        await dao.get_learning_context(limit=3, is_win=True)
        win_sql = str(dao._read_db_select.call_args[0][0].compile(dialect=postgresql.dialect()))
        win_snapshot = _snapshot_relation_sql(win_sql)

        await dao.get_learning_context(limit=3, is_win=False)
        loss_sql = str(dao._read_db_select.call_args[0][0].compile(dialect=postgresql.dialect()))
        loss_snapshot = _snapshot_relation_sql(loss_sql)

        assert win_snapshot == loss_snapshot
        assert "prediction_result =" not in win_snapshot

    @pytest.mark.asyncio
    async def test_learning_context_stats_aggregates(self):
        """D4-M3: stats 聚合返回总数/win/loss/中位数。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "total": [100],
                    "win_cnt": [30],
                    "loss_cnt": [20],
                    "alpha_mean": [0.5],
                    "alpha_median": [0.2],
                }
            )
        )
        result = await dao.get_learning_context_stats(strategy_name="strategy_oversold")
        assert result is not None
        assert result["total"] == 100
        assert result["win_cnt"] == 30
        assert result["loss_cnt"] == 20
        assert result["alpha_median"] == 0.2

    @pytest.mark.asyncio
    async def test_learning_context_stats_empty_returns_none(self):
        """D4-M3: 无样本时 stats 返回 None 而非异常。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        result = await dao.get_learning_context_stats()
        assert result is None

    @pytest.mark.asyncio
    async def test_stats_aggregates_latest_snapshot_relation(self):
        """D03-F04 B：统计必须基于「最近运行」快照，同键多次重跑只算 1 个研究键。

        反例：同一 (trade_date, strategy_name, ts_code) 有 30 次已完成 AI 重跑，独立研究键
        仅 1 个。若直接聚合原始表，``total=30`` 会穿透 ``REVIEW_MIN_SAMPLE`` 门槛；正确口径
        是在 DISTINCT ON 快照上 COUNT，``total=1``。
        """
        from sqlalchemy.dialects import postgresql

        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context_stats()
        sql = str(dao._read_db_select.call_args[0][0].compile(dialect=postgresql.dialect()))
        snapshot_sql = _snapshot_relation_sql(sql)
        assert ") AS latest_learning" in sql, "统计查询必须基于 latest_learning 快照关系"
        # DISTINCT ON 三键 + id DESC 保证每个研究键只保留最近一次运行
        assert (
            "DISTINCT ON (screening_history.trade_date, screening_history.strategy_name, "
            "screening_history.ts_code)" in snapshot_sql
        )
        assert "screening_history.id DESC" in snapshot_sql
        # COUNT / 胜负 / 均值 / 中位数均取自快照列，而非原始表重复行
        assert "count(*) AS total" in sql
        assert "latest_learning.prediction_result = " in sql
        assert "latest_learning.alpha" in sql

    @pytest.mark.asyncio
    async def test_rejected_scope_applied_outside_latest_snapshot(self):
        """D3-01：AI 否决行隔离必须作用在「最近运行」快照之外。

        若把否决过滤前移到 DISTINCT ON 之前，同键旧推荐会在新一次否决后「复活」，
        与总体统计口径分叉。
        """
        from sqlalchemy.dialects import postgresql

        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context(limit=3, is_win=True)
        stmt = dao._read_db_select.call_args[0][0]
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        snapshot_sql, sep, outer_sql = sql.partition(") AS latest_learning")
        assert sep, "样本查询必须基于 latest_learning 快照关系"
        assert "IS DISTINCT FROM" not in snapshot_sql
        assert "latest_learning.ai_status IS DISTINCT FROM" in outer_sql
        assert "latest_learning.conclusion_label IS DISTINCT FROM" in outer_sql
        assert {"rejected", "reject"} <= set(stmt.compile().params.values())

    @pytest.mark.asyncio
    async def test_learning_stats_exclude_rejected_outside_snapshot(self):
        """D3-01：学习总体统计同样在快照之外排除否决行（推荐表现口径）。"""
        from sqlalchemy.dialects import postgresql

        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_learning_context_stats()
        sql = str(dao._read_db_select.call_args[0][0].compile(dialect=postgresql.dialect()))
        snapshot_sql, sep, outer_sql = sql.partition(") AS latest_learning")
        assert sep
        assert "IS DISTINCT FROM" not in snapshot_sql
        assert "latest_learning.ai_status IS DISTINCT FROM" in outer_sql

    @pytest.mark.asyncio
    async def test_stats_and_samples_share_scope_filters(self):
        """D03-F04：stats 与样本共用同一范围与资格关系（含 as_of / strategy_name）。

        未完成 run 或无 AI 评分记录的处理因此天然一致：两者都由同一快照关系的资格过滤
        决定（最新未完成时回退到该键最近一个合格快照，ADR-0010 未规定整键剔除）。
        """
        import datetime

        from sqlalchemy.dialects import postgresql

        as_of_date = datetime.date(2024, 6, 1)
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())

        await dao.get_learning_context(limit=3, is_win=True, as_of=as_of_date, strategy_name="strategy_x")
        sample_stmt = dao._read_db_select.call_args[0][0]
        sample_sql = str(sample_stmt.compile(dialect=postgresql.dialect()))
        sample_params = sample_stmt.compile().params

        await dao.get_learning_context_stats(as_of=as_of_date, strategy_name="strategy_x")
        stats_stmt = dao._read_db_select.call_args[0][0]
        stats_sql = str(stats_stmt.compile(dialect=postgresql.dialect()))
        stats_params = stats_stmt.compile().params

        # 两个查询的快照关系逐字一致（唯一差异是快照外是否叠加标签/聚合）
        sample_snapshot = _snapshot_relation_sql(sample_sql)
        stats_snapshot = _snapshot_relation_sql(stats_sql)
        assert sample_snapshot == stats_snapshot
        # 资格过滤（未完成/无 AI 分支）同源
        assert "review_status = " in stats_snapshot
        assert "screening_history.t5_pct IS NOT NULL" in stats_snapshot
        assert "screening_history.ai_score IS NOT NULL" in stats_snapshot
        # as_of 范围排除未来日期，strategy_name 范围一致
        assert "screening_history.trade_date < " in stats_sql
        assert stats_params["trade_date_1"] == as_of_date
        assert stats_params["strategy_name_1"] == "strategy_x"
        assert sample_params["trade_date_1"] == as_of_date
        assert sample_params["strategy_name_1"] == "strategy_x"


class TestScreenerDaoUpdatePredictionResult:
    @pytest.mark.asyncio
    async def test_basic(self):
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))

        mock_conn = AsyncMock()

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin

        await dao.update_prediction_result(
            record_id=1,
            pct=5.0,
            label="WIN",
            t1_price=10.0,
            t5_pct=3.0,
            t5_price=10.3,
            index_pct=1.0,
            alpha=4.0,
        )
        mock_conn.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_with_review_status(self):
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))

        mock_conn = AsyncMock()

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin

        await dao.update_prediction_result(
            record_id=1,
            pct=5.0,
            label="WIN",
            review_status="completed",
        )
        mock_conn.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_benchmark_code_written_when_provided(self):
        """D2-5：传入 benchmark_code 时，UPDATE 应包含 benchmark_code 列。"""
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))
        mock_conn = AsyncMock()

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin

        await dao.update_prediction_result(
            record_id=1,
            pct=5.0,
            label="WIN",
            benchmark_code="000985.CSI",
        )
        stmt = mock_conn.execute.call_args.args[0]
        assert "benchmark_code" in str(stmt)

    @pytest.mark.asyncio
    async def test_benchmark_code_not_overwritten_when_absent(self):
        """D2-5：未传入 benchmark_code（如 T+5 回填路径）时不应触碰该列，避免用 NULL 覆写已落库基准。"""
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))
        mock_conn = AsyncMock()

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin

        await dao.update_prediction_result(record_id=1, pct=5.0, label="WIN", t5_pct=3.0)
        stmt = mock_conn.execute.call_args.args[0]
        assert "benchmark_code" not in str(stmt)


class TestScreenerDaoRv04LabelDecouple:
    """RV-04: 数值/标签解耦的 DAO 侧契约——finalize 幂等守卫、backfill 状态语义、A/B 分池。"""

    @staticmethod
    def _make_dao_with_conn():
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))
        mock_conn = AsyncMock()

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin
        return dao, mock_conn

    @pytest.mark.asyncio
    async def test_finalize_prediction_label_has_alpha_null_guard(self):
        """T3: finalize 的 UPDATE WHERE 带 alpha IS NULL 幂等守卫——已定稿标签不被覆盖。"""
        dao, mock_conn = self._make_dao_with_conn()
        await dao.finalize_prediction_label(
            record_id=1, label="WIN", index_pct=1.0, benchmark_code="000300.SH", alpha=4.0
        )
        mock_conn.execute.assert_called_once()
        sql = str(mock_conn.execute.call_args.args[0])
        assert "alpha IS NULL" in sql

    @pytest.mark.asyncio
    async def test_finalize_prediction_label_writes_completed(self):
        """T3: finalize 推进 review_status 为 COMPLETED，并写 label/index_pct/benchmark_code/alpha。"""
        dao, mock_conn = self._make_dao_with_conn()
        await dao.finalize_prediction_label(
            record_id=1, label="WIN", index_pct=1.0, benchmark_code="000300.SH", alpha=4.0
        )
        compiled = mock_conn.execute.call_args.args[0].compile()
        assert REVIEW_STATUS_COMPLETED in compiled.params.values()
        assert "prediction_result" in str(mock_conn.execute.call_args.args[0])

    @pytest.mark.asyncio
    async def test_backfill_t5_label_none_keeps_t1_done(self):
        """T5: 数值-only 回填（label=None，基准缺失解耦写入）status 停留 T1_DONE，
        不误判 COMPLETED——否则记录脱离 pending 池与补标签池，标签永久无人定稿。"""
        dao, mock_conn = self._make_dao_with_conn()
        await dao.backfill_t5_prediction(record_id=1, t5_pct=5.0, t5_price=10.5, label=None)
        mock_conn.execute.assert_called_once()
        compiled = mock_conn.execute.call_args.args[0].compile()
        assert REVIEW_STATUS_T1_DONE in compiled.params.values()
        assert REVIEW_STATUS_COMPLETED not in compiled.params.values()
        # label=None 不写 prediction_result（不在写入集，保持既有占位不覆盖）
        assert "prediction_result" not in str(mock_conn.execute.call_args.args[0])

    @pytest.mark.asyncio
    async def test_backfill_t5_label_present_writes_completed(self):
        """T5: label 非 None（同步定稿）→ status COMPLETED + prediction_result 写入。"""
        dao, mock_conn = self._make_dao_with_conn()
        await dao.backfill_t5_prediction(record_id=1, t5_pct=5.0, t5_price=10.5, label="WIN", index_pct=1.0, alpha=4.0)
        mock_conn.execute.assert_called_once()
        compiled = mock_conn.execute.call_args.args[0].compile()
        assert REVIEW_STATUS_COMPLETED in compiled.params.values()
        assert "prediction_result" in str(mock_conn.execute.call_args.args[0])

    @pytest.mark.asyncio
    async def test_unlabeled_predictions_sql_contract(self):
        """T7: B 类池（数值已齐、标签未定稿）过滤契约——T1_DONE + t5_pct IS NOT NULL +
        alpha IS NULL，独立 LIMIT 不与 A 类池挤占。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_unlabeled_predictions(limit=500)
        stmt = dao._read_db_select.call_args[0][0]
        sql = str(stmt)
        assert "t5_pct IS NOT NULL" in sql
        assert "alpha IS NULL" in sql
        compiled = stmt.compile()
        assert REVIEW_STATUS_T1_DONE in compiled.params.values()

    @pytest.mark.asyncio
    async def test_unfilled_horizon_predictions_sql_contract(self):
        """T7: A 类池过滤契约——T1_DONE + t5_pct IS NULL，与 B 类池互补不重叠。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_unfilled_horizon_predictions(limit=500)
        stmt = dao._read_db_select.call_args[0][0]
        sql = str(stmt)
        assert "t5_pct IS NULL" in sql
        compiled = stmt.compile()
        assert REVIEW_STATUS_T1_DONE in compiled.params.values()

    @pytest.mark.asyncio
    async def test_finalize_prediction_label_with_conn_executes_on_conn(self):
        """批量定稿路径（conn 由调用方事务持有）：语句直接在传入 conn 上执行，
        不再自建事务（与 _batch_finalize_labels 的单事务语义配套）。"""
        dao, mock_conn = self._make_dao_with_conn()
        await dao.finalize_prediction_label(
            record_id=7, label="WIN", index_pct=1.0, benchmark_code="000300.SH", alpha=4.0, conn=mock_conn
        )
        mock_conn.execute.assert_called_once()
        sql = str(mock_conn.execute.call_args.args[0])
        assert "alpha IS NULL" in sql

    @pytest.mark.asyncio
    async def test_finalize_prediction_label_tx_failure_logs_not_raises(self):
        """自建事务失败（非 disposed）→ 记 warning 不上抛（补标签通道次日重试兜底）。"""
        from contextlib import asynccontextmanager

        dao, _ = self._make_dao_with_conn()

        @asynccontextmanager
        async def failing_begin(conn=None):
            raise RuntimeError("tx failed")
            yield

        dao._guarded_begin = failing_begin
        # 不抛：单条失败由次日 backfill job 兜底重试
        await dao.finalize_prediction_label(
            record_id=1, label="WIN", index_pct=1.0, benchmark_code="000300.SH", alpha=4.0
        )

    @pytest.mark.asyncio
    async def test_finalize_prediction_label_disposed_raises(self):
        """R5: 自建事务遇 EngineDisposedError 上抛（disposed 引擎上不再静默吞没）。"""
        from contextlib import asynccontextmanager

        from data.persistence.daos.base_dao import EngineDisposedError

        dao, mock_conn = self._make_dao_with_conn()

        @asynccontextmanager
        async def disposed_begin(conn=None):
            raise EngineDisposedError("engine disposed")
            yield

        dao._guarded_begin = disposed_begin
        with pytest.raises(EngineDisposedError, match="engine disposed"):
            await dao.finalize_prediction_label(
                record_id=1, label="WIN", index_pct=1.0, benchmark_code="000300.SH", alpha=4.0
            )
        # disposed 引擎上 UPDATE 语句未执行
        mock_conn.execute.assert_not_called()


class TestScreenerDaoMarkReviewTerminal:
    """D3-10: 不可定稿记录转终态只改 review_status，并清理历史 DRAW 占位。"""

    @staticmethod
    def _make_dao_with_conn():
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))
        mock_conn = AsyncMock()

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin
        return dao, mock_conn

    @pytest.mark.asyncio
    async def test_marks_terminal_status_only(self):
        """UPDATE 只写 review_status，并带 T1_DONE + 未定稿守卫；不覆写数值/标签。"""
        dao, mock_conn = self._make_dao_with_conn()
        await dao.mark_review_terminal(1, REVIEW_STATUS_SUSPENDED_AT_T5)
        mock_conn.execute.assert_called_once()
        stmt = mock_conn.execute.call_args.args[0]
        sql = str(stmt)
        assert REVIEW_STATUS_T1_DONE in stmt.compile().params.values()
        assert "t5_pct IS NULL" in sql
        assert "alpha IS NULL" in sql
        # R21 存量清理：仅在 alpha IS NULL 时把历史 DRAW 占位置 NULL（DRAW 为绑定参数）。
        assert "DRAW" in stmt.compile().params.values()
        # 不写 t5_pct / t5_price / t1_pct 等数值列。
        assert "t5_pct" not in str(stmt.compile().params)

    @pytest.mark.asyncio
    async def test_rejects_non_terminal_status(self):
        dao, _ = self._make_dao_with_conn()
        with pytest.raises(ValueError, match="invalid terminal review status"):
            await dao.mark_review_terminal(1, REVIEW_STATUS_COMPLETED)

    @pytest.mark.asyncio
    async def test_with_conn_executes_on_conn(self):
        dao, mock_conn = self._make_dao_with_conn()
        await dao.mark_review_terminal(7, REVIEW_STATUS_DELISTED, conn=mock_conn)
        mock_conn.execute.assert_called_once()
        assert REVIEW_STATUS_DELISTED in mock_conn.execute.call_args.args[0].compile().params.values()

    @pytest.mark.asyncio
    async def test_disposed_engine_raises(self):
        from contextlib import asynccontextmanager

        dao, mock_conn = self._make_dao_with_conn()

        @asynccontextmanager
        async def disposed_begin(conn=None):
            raise EngineDisposedError("engine disposed")
            yield

        dao._guarded_begin = disposed_begin
        with pytest.raises(EngineDisposedError, match="engine disposed"):
            await dao.mark_review_terminal(1, REVIEW_STATUS_STALE_UNRESOLVED)
        mock_conn.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_tx_failure_logs_not_raises(self):
        from contextlib import asynccontextmanager

        dao, _ = self._make_dao_with_conn()

        @asynccontextmanager
        async def failing_begin(conn=None):
            raise RuntimeError("tx failed")
            yield

        dao._guarded_begin = failing_begin
        # 单条失败不抛：整批失败由 ReviewManager._batch_mark_terminal 逐条降级兜底。
        await dao.mark_review_terminal(1, REVIEW_STATUS_STALE_UNRESOLVED)

    @pytest.mark.asyncio
    async def test_missing_table_metadata_returns_early(self):
        """screening_history 未注册于 metadata → 记错误并安全返回，不执行 SQL。"""
        dao, mock_conn = self._make_dao_with_conn()
        with patch("data.persistence.daos.screener_dao.Base") as mock_base:
            mock_base.metadata.tables.get.return_value = None
            await dao.mark_review_terminal(1, REVIEW_STATUS_STALE_UNRESOLVED)
        mock_conn.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_clear_numeric_clears_t5_values(self):
        """B 类被停牌证据推翻时，t5_pct/t5_price/alpha/index_pct 一并置 NULL（R21）。"""
        dao, mock_conn = self._make_dao_with_conn()
        await dao.mark_review_terminal(1, REVIEW_STATUS_SUSPENDED_AT_T5, clear_numeric=True)
        stmt = mock_conn.execute.call_args.args[0]
        params = stmt.compile().params
        for col in ("t5_pct", "t5_price", "alpha", "index_pct"):
            assert col in params
            assert params[col] is None


class TestQuoteDaoGetSuspendFlags:
    """D3-10: 停牌证据按「股票 × 交易日」返回集合。"""

    @pytest.mark.asyncio
    async def test_returns_pairs(self):
        dao = QuoteDao(MagicMock())
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": [datetime.date(2024, 6, 17), datetime.date(2024, 6, 18)],
                }
            )
        )
        flags = await dao.get_suspend_flags(["000001.SZ", "000002.SZ"], [datetime.date(2024, 6, 17)])
        assert flags == {
            ("000001.SZ", datetime.date(2024, 6, 17)),
            ("000002.SZ", datetime.date(2024, 6, 18)),
        }
        assert dao._read_db_select.call_args.kwargs.get("suppress_errors") is False
        stmt = dao._read_db_select.call_args.args[0]
        assert "suspend_type" in str(stmt)
        assert "S" in stmt.compile().params.values()

    @pytest.mark.asyncio
    async def test_empty_input_skips_query(self):
        dao = QuoteDao(MagicMock())
        dao._read_db_select = AsyncMock()
        assert await dao.get_suspend_flags([], []) == set()
        dao._read_db_select.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_result_returns_empty_set(self):
        """查询无命中（空表）→ 空集，不得把空表当「全员停牌」。"""
        dao = QuoteDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_suspend_flags(["000001.SZ"], [datetime.date(2024, 6, 17)]) == set()


def _stub_guarded_begin(dao, conn=None, *, rollbacks: list | None = None):
    """D02-09: 以假事务上下文替换 _guarded_begin；异常穿出上下文即视为回滚。"""
    tx_conn = conn if conn is not None else MagicMock()

    @contextlib.asynccontextmanager
    async def _fake(conn_arg=None):
        try:
            yield tx_conn
        except Exception:
            if rollbacks is not None:
                rollbacks.append(True)
            raise

    dao._guarded_begin = _fake  # type: ignore[method-assign]  # 测试替身：隔离真实事务
    return tx_conn


def _fake_query_result(rows: list[tuple]):
    """构造 conn.exec_driver_sql 返回的类 CursorResult（keys + fetchall）。"""
    result = MagicMock()
    result.keys.return_value = ["id", "trade_date", "strategy_name", "ts_code", "run_id"]
    result.fetchall.return_value = rows
    return result


class TestScreenerDaoSaveScreeningResults:
    @staticmethod
    def _record(**overrides):
        base = {
            "run_id": "r1",
            "strategy_name": "strategy_ai_active_name",
            "ts_code": "000001.SZ",
            "trade_date": "20240615",
            "name": "Test",
        }
        base.update(overrides)
        return base

    @pytest.mark.asyncio
    async def test_empty_records(self):
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=0)
        assert await dao.save_screening_results([]) == 0
        dao._save_upsert.assert_not_called()

    @pytest.mark.asyncio
    async def test_none_records(self):
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=0)
        assert await dao.save_screening_results(None) == 0
        dao._save_upsert.assert_not_called()

    @pytest.mark.asyncio
    async def test_with_dict_records(self):
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=1)
        conn = _stub_guarded_begin(dao)
        await dao.save_screening_results([self._record()])
        dao._save_upsert.assert_awaited_once()
        assert dao._save_upsert.call_args.kwargs["conn"] is conn

    @pytest.mark.asyncio
    async def test_with_thinking(self):
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=1)
        conn = _stub_guarded_begin(dao)
        dao._save_thinking = AsyncMock()
        await dao.save_screening_results([self._record(thinking="AI analysis")])
        dao._save_thinking.assert_awaited_once()
        thinking_records, tx_conn = dao._save_thinking.call_args.args
        assert tx_conn is conn
        assert thinking_records == [
            {
                "trade_date": datetime.date(2024, 6, 15),
                "strategy_name": "strategy_ai_active_name",
                "ts_code": "000001.SZ",
                "run_id": "r1",
                "thinking": "AI analysis",
            }
        ]

    @pytest.mark.asyncio
    async def test_uses_three_field_pk_columns(self):
        """RV-03: save_screening_results 应以 (trade_date, strategy_name, ts_code, run_id) 为主键传参。"""
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=1)
        _stub_guarded_begin(dao)
        await dao.save_screening_results([self._record()])
        dao._save_upsert.assert_awaited_once()
        call_kwargs = dao._save_upsert.call_args.kwargs
        assert call_kwargs["pk_columns"] == ["trade_date", "strategy_name", "ts_code", "run_id"]

    @pytest.mark.asyncio
    async def test_batch_internal_duplicate_overwrite_keeps_last(self):
        """RV-03: append-only——批内同 (date,strategy,code,run_id) 预去重保留最新；
        不同 run_id 各自保留（不再覆盖）。"""
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=1)
        _stub_guarded_begin(dao)
        records = [
            self._record(run_id="r1", name="First"),
            self._record(run_id="r2", name="Latest"),
            # 同 (4 键) 重复行：预去重保留最新
            self._record(run_id="r2", name="Latest2"),
        ]
        await dao.save_screening_results(records)
        df = dao._save_upsert.call_args.kwargs["df"]
        # 不同 run_id 独立保留（2 行），同 4 键去重（r2 保留 Latest2）
        assert len(df) == 2
        by_run = {row.run_id: row.name for row in df.itertuples()}
        assert by_run == {"r1": "First", "r2": "Latest2"}

    @pytest.mark.asyncio
    async def test_same_key_dedup_returns_persisted_count(self):
        """D05-001: 批内同 4 键去重后，返回值必须取 _save_upsert 的实际落库数（1），
        而非输入条数（2）——调用方据此发「已保存 N 条」并推进完成标记。"""
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=1)
        _stub_guarded_begin(dao)
        records = [self._record(name="First"), self._record(name="Latest")]
        result = await dao.save_screening_results(records)
        assert len(dao._save_upsert.call_args.kwargs["df"]) == 1
        assert result == 1

    @pytest.mark.asyncio
    async def test_distinct_run_ids_return_persisted_count(self):
        """D05-001: 不同 run_id 各自成行，返回值等于 _save_upsert 的实际落库数（2）。"""
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=2)
        _stub_guarded_begin(dao)
        records = [self._record(run_id="r1", name="First"), self._record(run_id="r2", name="Second")]
        assert await dao.save_screening_results(records) == 2
        assert len(dao._save_upsert.call_args.kwargs["df"]) == 2

    @pytest.mark.asyncio
    async def test_sql_failure_propagates_without_count(self):
        """D05-001: 写库异常必须上抛，调用方不得拿到「已落库条数」而误判成功。"""
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(side_effect=RuntimeError("boom"))
        rollbacks: list[bool] = []
        _stub_guarded_begin(dao, rollbacks=rollbacks)
        with pytest.raises(RuntimeError, match="boom"):
            await dao.save_screening_results([self._record(name="First")])
        assert rollbacks == [True]

    @pytest.mark.asyncio
    async def test_same_run_id_two_strategies_link_own_history_id(self):
        """D02-09: 同 run_id + 同 ts_code 下两条不同 strategy_name 各自精准关联 history_id。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(side_effect=AssertionError("反查不得另起 _read_db 连接"))
        dao._save_upsert = AsyncMock(return_value=2)
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock(
            return_value=_fake_query_result(
                [
                    (11, datetime.date(2024, 6, 15), "strategy_a", "000001.SZ", "r1"),
                    (22, datetime.date(2024, 6, 15), "strategy_b", "000001.SZ", "r1"),
                ]
            )
        )
        _stub_guarded_begin(dao, conn)
        records = [
            self._record(strategy_name="strategy_a", thinking="A reasoning"),
            self._record(strategy_name="strategy_b", thinking="B reasoning"),
        ]
        assert await dao.save_screening_results(records) == 2

        assert dao._save_upsert.await_count == 2
        thinking_calls = [
            call for call in dao._save_upsert.call_args_list if call.kwargs["table_name"] == "screening_thinking"
        ]
        assert len(thinking_calls) == 1
        thinking_df = thinking_calls[0].kwargs["df"]
        assert thinking_calls[0].kwargs["conn"] is conn
        assert dict(zip(thinking_df["history_id"], thinking_df["thinking"], strict=True)) == {
            11: "A reasoning",
            22: "B reasoning",
        }
        sql, params = conn.exec_driver_sql.call_args.args
        assert "$1" in sql and "%s" not in sql
        assert params == (["r1"],)

    @pytest.mark.asyncio
    async def test_thinking_duplicate_four_keys_keep_last(self):
        """D02-09: 批内同 4 键的 thinking 预去重保留最新，不产生两条争抢同一 history_id。"""
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=1)
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock(
            return_value=_fake_query_result(
                [(7, datetime.date(2024, 6, 15), "strategy_ai_active_name", "000001.SZ", "r1")]
            )
        )
        _stub_guarded_begin(dao, conn)
        records = [self._record(thinking="first"), self._record(thinking="second")]
        await dao.save_screening_results(records)

        thinking_call = [
            call for call in dao._save_upsert.call_args_list if call.kwargs["table_name"] == "screening_thinking"
        ][0]
        thinking_df = thinking_call.kwargs["df"]
        assert thinking_df.to_dict("records") == [{"history_id": 7, "thinking": "second"}]

    @pytest.mark.asyncio
    async def test_thinking_write_failure_rolls_back_main_table(self):
        """D02-09: 思考表写入失败时异常穿出同一事务，主表写入同步回滚。"""
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(side_effect=[3, RuntimeError("thinking write failed")])
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock(
            return_value=_fake_query_result(
                [(5, datetime.date(2024, 6, 15), "strategy_ai_active_name", "000001.SZ", "r1")]
            )
        )
        rollbacks: list[bool] = []
        _stub_guarded_begin(dao, conn, rollbacks=rollbacks)
        with pytest.raises(RuntimeError, match="thinking write failed"):
            await dao.save_screening_results([self._record(thinking="analysis")])

        assert rollbacks == [True]
        main_call = dao._save_upsert.call_args_list[0]
        assert main_call.kwargs["table_name"] == "screening_history"
        assert main_call.kwargs["conn"] is conn


class TestScreenerDaoBuildScreeningSql:
    def test_build_sql_with_close_requirement(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql(require_close=True)
        assert "q.close IS NOT NULL" in sql
        # DAT-01: PIT 存活判定（含 list_status='D' 但 delist_date 晚于 as_of 的分支）
        assert "list_status = 'D' AND b.delist_date IS NOT NULL" in sql

    def test_build_sql_without_close_requirement(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql(require_close=False)
        assert "q.close IS NOT NULL" not in sql
        # DAT-01: PIT 存活判定（含 list_status='D' 但 delist_date 晚于 as_of 的分支）
        assert "list_status = 'D' AND b.delist_date IS NOT NULL" in sql

    def test_build_sql_contains_all_joins(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql()
        assert "LEFT JOIN daily_quotes q" in sql
        assert "LEFT JOIN daily_indicators i" in sql
        assert "LEFT JOIN suspend_d s" in sql
        assert "financial_reports" in sql

    def test_build_sql_contains_is_tradable(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql()
        assert "is_tradable" in sql

    def test_build_sql_filters_suspend_type(self):
        """D05-11: 停牌 LEFT JOIN 只认 S 行，复牌（R）行不得把可交易日误标为不可交易。"""
        dao = ScreenerDao(MagicMock())
        expected = "AND (s.suspend_type IS NULL OR s.suspend_type = 'S')"
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            assert expected in sql
            # 条件必须挂在 suspend_d JOIN 的 ON 子句内（先于后续 WHERE）
            join_idx = sql.index("LEFT JOIN suspend_d s")
            assert join_idx < sql.index(expected) < sql.index("WHERE ", join_idx)

    def test_build_sql_contains_financial_subquery(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql()
        assert "ROW_NUMBER() OVER" in sql
        assert "PARTITION BY ts_code" in sql

    def test_build_sql_financial_ordering_by_end_date(self):
        """DAT-03: 最新一期财报口径 end_date DESC, ann_date DESC，禁止回退到 ann_date DESC 优先。"""
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql()
        assert "ORDER BY end_date DESC, ann_date DESC" in sql
        assert "ORDER BY ann_date DESC, end_date DESC" not in sql
        sql_range = dao._build_screening_sql_range()
        assert "ORDER BY f_inner.end_date DESC, f_inner.ann_date DESC" in sql_range

    def test_build_sql_template_placeholder_replaced(self):
        """review03-C7: __CLOSE_COND__ 模板占位符必须被 require_close 完全替换，无残留。"""
        dao = ScreenerDao(MagicMock())
        sql_true = dao._build_screening_sql(require_close=True)
        sql_false = dao._build_screening_sql(require_close=False)
        assert "__CLOSE_COND__" not in sql_true
        assert "__CLOSE_COND__" not in sql_false
        assert "WHERE q.close IS NOT NULL" in sql_true
        # DAT-01: PIT 存活判定（含 list_status='D' 但 delist_date 晚于 as_of 的分支）
        assert "list_status = 'D' AND b.delist_date IS NOT NULL" in sql_false

    def test_build_sql_includes_ann_date_not_null(self):
        """DAT-06: 财务子查询必须显式 ann_date IS NOT NULL，防回退。"""
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql()
        assert "ann_date IS NOT NULL AND ann_date <=" in sql

    def test_build_sql_contains_sc03_columns(self):
        """SC-03: 模板必须提供 n_income（绝对盈利下限）与 gpm_prev（上年同期毛利率，增长质量判据）。"""
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql()
        assert "n_income" in sql
        assert "gpm_prev" in sql
        sql_range = dao._build_screening_sql_range()
        assert "n_income" in sql_range
        assert "gpm_prev" in sql_range

    def test_gpm_prev_uses_year_on_year_baseline(self):
        """MINOR-03: gpm_prev 必须锚定「上年同期」（INTERVAL '1 year'），不得回退为次新报告期。

        旧口径 `pr = 2` 在最新期为一季报时取上年年报毛利率，跨期不可比；
        本用例以模板结构守护回退。
        """
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            assert "INTERVAL '1 year'" in sql
            assert "pr = 2" not in sql

    def test_build_sql_contains_fin_end_date(self):
        """CRIT-01: 两模板都必须透出最新报告期 fin_end_date（供累计口径 ROE 年化与期间提示）。"""
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            assert "f_inner.end_date AS fin_end_date" in sql, f"缺少 fin_end_date 派生:\n{sql}"
            assert "f.fin_end_date," in sql, f"缺少 fin_end_date 输出列:\n{sql}"


class TestScreenerDaoSwIndustryJoin:
    """DAT-08③：验证 screener_dao SQL 使用 LEFT JOIN sw_industry_member 拆分为两列。

    拆列语义：申万二级行业经 LATERAL join 计算为 industry_sw_l2（无映射为 NULL）；
    stock_basic.industry 保留 Tushare 原始值输出为 industry_tushare；不再 COALESCE 混列。
    """

    def test_screener_sql_uses_sw_industry(self):
        """_build_screening_sql 必须包含 sw_industry_member JOIN 与双列拆分。"""
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql()
        assert "sw_industry_member" in sql
        assert "AS industry_sw_l2" in sql
        assert "AS industry_tushare" in sql
        assert "COALESCE(m.l2_name, b.industry)" not in sql
        assert "LEFT JOIN LATERAL" in sql

    def test_screener_sql_range_uses_sw_industry(self):
        """_build_screening_sql_range 必须包含 sw_industry_member JOIN 与双列拆分。"""
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql_range()
        assert "sw_industry_member" in sql
        assert "AS industry_sw_l2" in sql
        assert "AS industry_tushare" in sql
        assert "COALESCE(m.l2_name, b.industry)" not in sql
        assert "LEFT JOIN LATERAL" in sql

    def test_industry_split_no_coalesce(self):
        """双列拆分契约：单日/区间模板均输出 industry_sw_l2 与 industry_tushare 两列，
        且不再存在 COALESCE(m.l2_name, b.industry) 单列混合（评审 m1：含
        fundamental 模板，经 require_close 参数复用的同一静态模板）。"""
        dao = ScreenerDao(MagicMock())
        for sql in (
            dao._build_screening_sql(),
            dao._build_screening_sql_range(),
            dao._build_screening_sql(require_close=False),
            dao._build_screening_sql_range(require_close=False),
        ):
            assert "m.l2_name AS industry_sw_l2" in sql, f"缺少 industry_sw_l2:\n{sql}"
            assert "b.industry AS industry_tushare" in sql, f"缺少 industry_tushare:\n{sql}"
            assert "COALESCE(m.l2_name, b.industry) AS industry" not in sql, f"残留 COALESCE 混列:\n{sql}"

    @staticmethod
    def _extract_sw_industry_lateral(sql: str) -> str:
        """提取 sw_industry_member 的 LATERAL 子查询片段（含 LIMIT 1）。

        以 LEFT JOIN LATERAL (SELECT l2_name FROM sw_industry_member 起头、
        ") m ON TRUE" 收尾，因此只捕获行业子查询，不会误捕财务子查询。
        """
        m = re.search(
            r"LEFT JOIN LATERAL \(\s*SELECT l2_name\s*FROM sw_industry_member.*?LIMIT 1\s*\) m ON TRUE",
            sql,
            re.S,
        )
        assert m is not None, f"SQL 中未找到 sw_industry_member LATERAL 子查询:\n{sql}"
        return m.group(0)

    def test_industry_lateral_deterministic_order(self):
        """DAT-08① + DATA-04 L2: 行业 LATERAL 子查询 LIMIT 1 前必须有 ORDER BY l2_code。

        sw_industry_member 主键为 (ts_code, l3_code, in_date)，同 ts_code 当前有效行
        (out_date IS NULL) 由 LATERAL 的 WHERE 限定为唯一归属；ORDER BY l2_code
        保证无 ORDER BY 时不随执行计划漂移。单日/区间两模板都必须满足。
        """
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            lateral = self._extract_sw_industry_lateral(sql)
            assert "ORDER BY l2_code" in lateral, f"行业 LATERAL 缺少 ORDER BY:\n{lateral}"
            assert "LIMIT 1" in lateral
            assert lateral.index("ORDER BY l2_code") < lateral.index("LIMIT 1")

    def test_industry_lateral_asof_condition(self):
        """DATA-04 L2: 行业 LATERAL 子查询必须按 as-of 时点过滤，消除回测行业前视偏差。

        单日模板 as-of 为 $5（trade_date，与 stock_alive_condition 复用同一参数）；
        区间模板 as-of 为 cal.cal_date（逐交易日，与财务子查询 ann_date <= cal.cal_date
        同模式）。as-of 语义为「纳入日 <= as_of 且（未剔除或剔除日 > as_of）」，
        回测历史时点取当时生效的行业归属，而非当前快照（裸 out_date IS NULL）。
        """
        dao = ScreenerDao(MagicMock())
        sql_daily = dao._build_screening_sql()
        lateral_daily = self._extract_sw_industry_lateral(sql_daily)
        assert "in_date <= $5" in lateral_daily, f"单日模板缺少 in_date as-of 条件:\n{lateral_daily}"
        assert "(out_date IS NULL OR out_date > $5)" in lateral_daily, (
            f"单日模板缺少 out_date as-of 条件:\n{lateral_daily}"
        )

        sql_range = dao._build_screening_sql_range()
        lateral_range = self._extract_sw_industry_lateral(sql_range)
        assert "in_date <= cal.cal_date" in lateral_range, f"区间模板缺少 in_date as-of 条件:\n{lateral_range}"
        assert "(out_date IS NULL OR out_date > cal.cal_date)" in lateral_range, (
            f"区间模板缺少 out_date as-of 条件:\n{lateral_range}"
        )

        # 行业子查询必须保留 out_date 的双态判断（IS NULL 或 > as_of），不得退回裸当前快照
        for lateral in (lateral_daily, lateral_range):
            assert lateral.count("out_date") == 2, f"行业 LATERAL 应含 2 处 out_date 判断:\n{lateral}"
            assert "AND out_date IS NULL" not in lateral, f"行业 LATERAL 不得退回裸当前快照:\n{lateral}"


class TestScreenerDaoStockNameHistory:
    """DS-02（ST 时点还原链路）：name-history LATERAL JOIN + is_st 派生列。

    - name 列经 COALESCE(nh.name, b.name) 按 as-of 时点还原历史名称，无历史回退当前名称；
    - is_st 派生列（UPPER(name) LIKE '%ST%'，覆盖 *ST/S*ST）供数据层行过滤/as-of 涨跌停判定；
    - ST 排除不做在 DAO 层（SQL 无 WHERE 过滤，留存完整数据供回测 data_provider 直读）。
    """

    def test_daily_sql_uses_stock_name_history(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql()
        assert "stock_name_history" in sql
        assert "COALESCE(nh.name, b.name) AS name" in sql
        assert "AS is_st" in sql
        assert "UPPER(nh.name) LIKE '%ST%'" in sql

    def test_daily_name_lateral_asof_uses_param5(self):
        """单日版 name-history LATERAL 以 $5 为 as-of，且先于 suspend_d JOIN。"""
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql()
        assert "start_date <= $5" in sql
        assert "(end_date IS NULL OR end_date > $5)" in sql
        assert sql.index("LEFT JOIN LATERAL (") < sql.index("LEFT JOIN suspend_d s")

    def test_range_sql_uses_stock_name_history(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql_range()
        assert "stock_name_history" in sql
        assert "COALESCE(nh.name, b.name) AS name" in sql
        assert "AS is_st" in sql
        assert "UPPER(nh.name) LIKE '%ST%'" in sql

    def test_range_name_lateral_asof_uses_cal_date(self):
        """区间版 name-history LATERAL 按 cal.cal_date 逐交易日 as-of，先于 suspend_d JOIN。"""
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql_range()
        assert "start_date <= cal.cal_date" in sql
        assert "(end_date IS NULL OR end_date > cal.cal_date)" in sql
        assert sql.index("LEFT JOIN LATERAL (") < sql.index("LEFT JOIN suspend_d s")

    def test_st_exclude_not_in_sql(self):
        """DS-02: ST 排除在数据层行过滤而非 SQL WHERE，两份模板不留 ST 过滤条件。"""
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            assert "WHERE is_st" not in sql
            assert "__CLOSE_COND__" not in sql  # 模板占位符已被替换

    def test_parameter_count_unchanged(self):
        """DS-02: 两份模板参数位不变（单日仍 $1-$6，区间仍 $1-$2）。"""
        daily_sql = ScreenerDao(MagicMock())._build_screening_sql()
        range_sql = ScreenerDao(MagicMock())._build_screening_sql_range()
        assert daily_sql.count("$1") and max(int(x) for x in re.findall(r"\$(\d)", daily_sql)) == 6
        assert max(int(x) for x in re.findall(r"\$(\d)", range_sql)) == 2


class TestScreenerDaoExcludeSt:
    """SC-01: 筛选 SQL 层 as-of ST 判定（stock_name_history LATERAL + is_st 派生列）。

    合并 DS-02 后，单日版 as-of 统一以 $5（恒等于 trade_date，与 m 行业子查询及
    stock_alive_condition 的 as_of 自洽）；is_st 派生列采用 UPPER(COALESCE(...)) 写法。
    """

    @staticmethod
    def _extract_name_lateral(sql: str) -> str:
        """提取 stock_name_history 的 LATERAL 子查询片段（含 LIMIT 1）。"""
        m = re.search(
            r"LEFT JOIN LATERAL \(\s*SELECT name\s*FROM stock_name_history.*?LIMIT 1\s*\) nh ON TRUE",
            sql,
            re.S,
        )
        assert m is not None, f"SQL 中未找到 stock_name_history LATERAL 子查询:\n{sql}"
        return m.group(0)

    def test_single_day_template_has_asof_name_lateral(self):
        """SC-01: 单日模板必须经 stock_name_history 做 as-of 名称还原（as-of 为 $5）。"""
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql()
        lateral = self._extract_name_lateral(sql)
        assert "start_date <= $5" in lateral, f"单日模板缺少 start_date as-of 条件:\n{lateral}"
        assert "(end_date IS NULL OR end_date > $5)" in lateral, f"单日模板缺少 end_date as-of 条件:\n{lateral}"

    def test_range_template_has_asof_name_lateral(self):
        """SC-01: 区间模板必须逐交易日做 as-of 名称还原（as-of 为 cal.cal_date）。"""
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql_range()
        lateral = self._extract_name_lateral(sql)
        assert "start_date <= cal.cal_date" in lateral, f"区间模板缺少 start_date as-of 条件:\n{lateral}"
        assert "(end_date IS NULL OR end_date > cal.cal_date)" in lateral, (
            f"区间模板缺少 end_date as-of 条件:\n{lateral}"
        )

    def test_name_lateral_deterministic_order(self):
        """SC-01: LATERAL LIMIT 1 前必须有 ORDER BY start_date DESC（防执行计划漂移）。"""
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            lateral = self._extract_name_lateral(sql)
            assert "ORDER BY start_date DESC" in lateral, f"名称 LATERAL 缺少 ORDER BY:\n{lateral}"
            assert "LIMIT 1" in lateral
            assert lateral.index("ORDER BY start_date DESC") < lateral.index("LIMIT 1")

    def test_name_column_coalesce_asof_fallback(self):
        """SC-01: name 列 COALESCE(nh.name, b.name)——名称表空/无记录时回退当前名称。"""
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            assert "COALESCE(nh.name, b.name) AS name" in sql

    def test_is_st_upper_derived_column(self):
        """is_st 派生列在 name-history 命中时取 UPPER(nh.name) LIKE '%ST%'（D12-002 三态）。

        UPPER 覆盖 *ST/S*ST，其 ST 名称匹配方式与 utils.limit_status.get_limit_pct 的 ST 识别一致；
        无 as-of 覆盖行时返回 NULL（未知），不得回退当前名称冒充历史取值（R21）。
        注意 is_st 为全板块名称标记，不等价于 get_limit_pct 的涨跌停幅度（后者 ST→5% 仅限主板，
        创业板/科创板 ST 仍为 20%），限幅判定须经 utils.limit_status.get_limit_pct 按板块区分。
        """
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            assert "CASE WHEN nh.name IS NOT NULL THEN (UPPER(nh.name) LIKE '%ST%') ELSE NULL END AS is_st" in sql
            assert "CASE WHEN UPPER(COALESCE(nh.name, b.name)) LIKE '%ST%' THEN TRUE ELSE FALSE END" not in sql

    def test_st_name_source_column_exposed(self):
        """D12-002: SQL 必须透出 ST 判定的名称来源（history / current_snapshot）。"""
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            assert "CASE WHEN nh.name IS NOT NULL THEN 'history' ELSE 'current_snapshot' END AS st_name_source" in sql

    def test_is_st_current_snapshot_column_exposed(self):
        """D12-002: 当前快照名称标记单独成列，供实盘 as_of=当前快照时补齐 is_st（回测不得使用）。"""
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            assert (
                "CASE WHEN b.name IS NOT NULL THEN (UPPER(b.name) LIKE '%ST%') ELSE NULL END"
                " AS is_st_current_snapshot" in sql
            )

    def test_st_columns_identical_between_daily_and_range(self):
        """D12-002: 单日与区间模板的 ST 三列必须同源（同一 _st_columns_sql 正本，逐字节一致）。"""
        dao = ScreenerDao(MagicMock())
        daily = dao._build_screening_sql()
        range_sql = dao._build_screening_sql_range()

        def _st_block(sql: str) -> str:
            start = sql.index("CASE WHEN nh.name IS NOT NULL THEN (UPPER(nh.name) LIKE '%ST%')")
            end = sql.index("AS is_st_current_snapshot", start) + len("AS is_st_current_snapshot")
            return sql[start:end]

        assert _st_block(daily) == _st_block(range_sql)


class TestScreenerDaoDelistingFlag:
    """review09-24-dim01-major01: is_delisting 派生列（退市整理期/已公告退市）。

    - 单日/区间模板均输出 is_delisting，且表达式同时含名称项（LIKE '%退%'，PIT 安全兜底）
      与 delist_date 窗口项；
    - as-of 时点：单日版复用 $5（恒等于 trade_date），区间版为 cal.cal_date（逐交易日），
      区间版不得以 $5 作为退市窗口时点（PIT 反例）。
    """

    def test_both_templates_output_is_delisting_column(self):
        """两模板都必须在 is_st 之后输出 is_delisting 派生列（占位符已替换）。"""
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            assert "AS is_delisting" in sql, f"缺少 is_delisting 派生列:\n{sql}"
            assert "__DELISTING_FLAG__" not in sql, f"占位符未替换:\n{sql}"
            assert sql.index("AS is_st") < sql.index("AS is_delisting")

    def test_delisting_expr_has_name_and_delist_date_branches(self):
        """表达式必须同时含名称项（LIKE '%退%'）与 delist_date 窗口项（双兜底）。"""
        dao = ScreenerDao(MagicMock())
        for sql in (dao._build_screening_sql(), dao._build_screening_sql_range()):
            assert "UPPER(COALESCE(nh.name, b.name)) LIKE '%退%'" in sql, f"缺少名称项:\n{sql}"
            assert "b.delist_date IS NOT NULL" in sql, f"缺少 delist_date 非空判断:\n{sql}"
            assert "b.delist_date > " in sql, f"缺少 delist_date 下界:\n{sql}"
            assert "b.delist_date <= " in sql, f"缺少 delist_date 上界:\n{sql}"

    def test_single_day_delisting_asof_uses_param5(self):
        """单日版退市窗口 as-of 为 $5（恒等于 trade_date），窗口上界为其加 N 天。"""
        sql = ScreenerDao(MagicMock())._build_screening_sql()
        assert "b.delist_date > $5" in sql, f"单日版退市窗口下界应复用 $5:\n{sql}"
        assert "b.delist_date <= $5 + INTERVAL '30 days'" in sql, f"单日版退市窗口上界错误:\n{sql}"

    def test_range_delisting_asof_uses_cal_date(self):
        """区间版退市窗口 as-of 为 cal.cal_date（逐交易日 PIT），不得复用单日版 $5。"""
        sql = ScreenerDao(MagicMock())._build_screening_sql_range()
        assert "b.delist_date > cal.cal_date" in sql, f"区间版退市窗口下界应为 cal.cal_date:\n{sql}"
        assert "b.delist_date <= cal.cal_date + INTERVAL '30 days'" in sql, f"区间版退市窗口上界错误:\n{sql}"
        # PIT 反例：区间模板不存在 $5 参数位，退市窗口不得以 $5 为时点（否则参数越界/前视）
        assert "$5" not in sql, f"区间版不得出现 $5:\n{sql}"

    def test_delisting_flag_rendered_only_in_select_list(self):
        """占位符已全部替换；is_delisting 的 CASE 派生列文本落在 SELECT 列表，且不进入 WHERE。

        鉴别力：断言渲染后的完整 CASE 片段（名称项 + delist_date 窗口 + 30 天 INTERVAL）
        逐字出现在 SQL 中——表达式结构或窗口天数被改错、或把派生列挪进 WHERE 时会失败；
        故不使用「SELECT 在 WHERE 之前」这类近乎恒真的位置断言。
        退市排除落在数据层行过滤（见 data_processor），SQL 侧仅派生该列。
        """
        dao = ScreenerDao(MagicMock())
        for sql, as_of in (
            (dao._build_screening_sql(), "$5"),
            (dao._build_screening_sql_range(), "cal.cal_date"),
        ):
            for placeholder in ("__CLOSE_COND__", "__STOCK_ALIVE_CONDITION__", "__DELISTING_FLAG__"):
                assert placeholder not in sql, f"占位符 {placeholder} 未替换:\n{sql}"
            expected = (
                "CASE WHEN UPPER(COALESCE(nh.name, b.name)) LIKE '%退%'"
                f" OR (b.delist_date IS NOT NULL AND b.delist_date > {as_of}"
                f" AND b.delist_date <= {as_of} + INTERVAL '30 days')"
                " THEN TRUE ELSE FALSE END AS is_delisting"
            )
            assert expected in sql, f"SELECT 列表缺少逐字 CASE 派生列（as-of={as_of}）:\n{sql}"
            where_idx = sql.find("WHERE")
            assert where_idx != -1, f"模板缺少 WHERE 子句:\n{sql}"
            assert "is_delisting" not in sql[where_idx:], f"is_delisting 不应进入 WHERE 子句:\n{sql}"

    def test_parameter_count_still_unchanged(self):
        """新增 is_delisting 复用既有 as-of 参数位，不新增参数（单日 $1-$6，区间 $1-$2）。"""
        daily_sql = ScreenerDao(MagicMock())._build_screening_sql()
        range_sql = ScreenerDao(MagicMock())._build_screening_sql_range()
        assert max(int(x) for x in re.findall(r"\$(\d)", daily_sql)) == 6
        assert max(int(x) for x in re.findall(r"\$(\d)", range_sql)) == 2


class TestScreenerDaoGetLatestClosedTradeDate:
    @pytest.mark.asyncio
    async def test_returns_date_string(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"max_td": ["20240615"]}))
        result = await dao._get_latest_closed_trade_date()
        assert result == "20240615"

    @pytest.mark.asyncio
    async def test_returns_none_when_empty(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"max_td": [None]}))
        result = await dao._get_latest_closed_trade_date()
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_nan(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"max_td": [float("nan")]}))
        result = await dao._get_latest_closed_trade_date()
        assert result is None


class TestScreenerDaoGetScreeningDataNoTradeDate:
    @pytest.mark.asyncio
    async def test_no_trade_date_and_db_empty(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"max_td": [None]}))
        result = await dao.get_screening_data()
        assert isinstance(result, pd.DataFrame)
        assert result.empty


class TestScreenerDaoGetFundamentalScreeningData:
    @pytest.mark.asyncio
    async def test_with_trade_date(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        result = await dao.get_fundamental_screening_data(trade_date="20240615")
        assert isinstance(result, pd.DataFrame)
        assert "ts_code" in result.columns

    @pytest.mark.asyncio
    async def test_without_trade_date_auto_resolve(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(
            side_effect=[
                pd.DataFrame({"max_td": ["20240615"]}),
                pd.DataFrame({"ts_code": ["000001.SZ"]}),
            ]
        )
        result = await dao.get_fundamental_screening_data()
        assert isinstance(result, pd.DataFrame)
        assert "ts_code" in result.columns

    @pytest.mark.asyncio
    async def test_no_trade_date_and_db_empty(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"max_td": [None]}))
        result = await dao.get_fundamental_screening_data()
        assert isinstance(result, pd.DataFrame)
        assert result.empty


class TestScreenerDaoUpdatePredictionResultEdgeCases:
    @pytest.mark.asyncio
    async def test_table_not_in_metadata(self):
        dao = ScreenerDao(MagicMock())
        dao._check_engine = MagicMock()
        with patch("data.persistence.daos.screener_dao.Base") as mock_base:
            mock_base.metadata.tables.get.return_value = None
            await dao.update_prediction_result(record_id=1, pct=5.0, label="WIN")
        mock_base.metadata.tables.get.assert_called_once_with("screening_history")

    @pytest.mark.asyncio
    async def test_engine_not_initialized(self):
        dao = ScreenerDao(MagicMock())
        dao.engine = None
        with patch("data.persistence.daos.screener_dao.sa.update") as mock_update:
            mock_update.return_value.where.return_value.values.return_value = MagicMock()
            with pytest.raises(RuntimeError, match="Engine not initialized"):
                await dao.update_prediction_result(record_id=1, pct=5.0, label="WIN")

    @pytest.mark.asyncio
    async def test_default_status_t1_done_when_no_t5(self):
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))

        mock_conn = AsyncMock()

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin

        with patch("data.persistence.daos.screener_dao.sa.update") as mock_update:
            mock_update.return_value.where.return_value.values.return_value = MagicMock()
            await dao.update_prediction_result(record_id=1, pct=5.0, label="WIN")
        mock_conn.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_prediction_result_conn_path_rechecks_engine_after_wait(self):
        """DAT-01: conn 路径维护事件放行后若引擎已释放，须抛 EngineDisposedError 而非执行 conn。

        覆盖 update_prediction_result 的 conn 直执行分支：入口 _check_engine 通过 →
        阻塞于维护事件 → 期间 mark_disposed(True) → 放行后 _wait_maintenance_guard
        复查必须抛出 EngineDisposedError，且不得调用 conn.execute。
        """
        from data.persistence import engine_provider
        from data.persistence.daos.base_dao import EngineDisposedError

        engine_provider.reset_engine_provider()
        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        engine_provider.set_engine(mock_engine)

        evt = asyncio.Event()
        evt.clear()
        dao._get_maintenance_event = MagicMock(return_value=evt)

        mock_conn = AsyncMock()
        with (
            patch(
                "data.persistence.daos.screener_dao.Base.metadata.tables",
                new=MagicMock(get=MagicMock(return_value=MagicMock())),
            ),
            patch("data.persistence.daos.screener_dao.sa.update") as mock_update,
        ):
            mock_update.return_value.where.return_value.values.return_value = MagicMock()
            task = asyncio.create_task(dao.update_prediction_result(record_id=1, pct=5.0, label="WIN", conn=mock_conn))
            # 让任务停留在维护事件等待处
            await asyncio.sleep(0.05)
            assert not task.done()
            engine_provider.mark_disposed(True)
            evt.set()

        with pytest.raises(EngineDisposedError, match="post-maintenance"):
            await task
        mock_conn.execute.assert_not_called()
        engine_provider.reset_engine_provider()


class TestScreenerDaoSaveScreeningResultsTuple:
    @pytest.mark.asyncio
    async def test_with_tuple_records(self):
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=1)
        with patch(
            "data.persistence.daos.screener_dao.get_model_columns",
            return_value=["run_id", "ts_code", "name", "trade_date", "strategy_name"],
        ):
            # LIFE-03: tuple 形式记录须包含新主键列 strategy_name（drop_duplicates 依赖三列）。
            records = [("r1", "000001.SZ", "Test", "20240615", "test_strategy")]
            await dao.save_screening_results(records)
            dao._save_upsert.assert_called_once()


class TestScreenerDaoSaveThinking:
    @pytest.mark.asyncio
    async def test_save_thinking_empty_input_skips_query(self):
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=0)
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock()
        await dao._save_thinking([], conn)
        conn.exec_driver_sql.assert_not_awaited()
        dao._save_upsert.assert_not_called()

    @staticmethod
    def _thinking_record(**overrides):
        base = {
            "trade_date": datetime.date(2024, 6, 15),
            "strategy_name": "strategy_ai_active_name",
            "ts_code": "000001.SZ",
            "run_id": "r1",
            "thinking": "analysis",
        }
        base.update(overrides)
        return base

    @pytest.mark.asyncio
    async def test_save_thinking_with_matching_ids(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(side_effect=AssertionError("_save_thinking 必须复用事务连接"))
        dao._save_upsert = AsyncMock(return_value=1)
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock(
            return_value=_fake_query_result(
                [(11, datetime.date(2024, 6, 15), "strategy_ai_active_name", "000001.SZ", "r1")]
            )
        )
        await dao._save_thinking([self._thinking_record()], conn)
        dao._save_upsert.assert_awaited_once()
        kwargs = dao._save_upsert.call_args.kwargs
        assert kwargs["conn"] is conn
        assert kwargs["df"].to_dict("records") == [{"history_id": 11, "thinking": "analysis"}]
        sql, params = conn.exec_driver_sql.call_args.args
        assert "$1" in sql and "%s" not in sql
        assert params == (["r1"],)

    @pytest.mark.asyncio
    async def test_save_thinking_no_matching_ids(self):
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=0)
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock(
            return_value=_fake_query_result(
                [(12, datetime.date(2024, 6, 15), "strategy_ai_active_name", "000002.SZ", "r2")]
            )
        )
        await dao._save_thinking([self._thinking_record()], conn)
        dao._save_upsert.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_thinking_empty_read(self):
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=0)
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock(return_value=_fake_query_result([]))
        await dao._save_thinking([self._thinking_record()], conn)
        dao._save_upsert.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_thinking_distinguishes_same_run_id_strategies(self):
        """D02-09: 同 run_id + 同 ts_code 的两策略必须按 strategy_name 关联到各自 history_id。"""
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=2)
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock(
            return_value=_fake_query_result(
                [
                    (21, datetime.date(2024, 6, 15), "strategy_a", "000001.SZ", "r1"),
                    (22, datetime.date(2024, 6, 15), "strategy_b", "000001.SZ", "r1"),
                ]
            )
        )
        records = [
            self._thinking_record(strategy_name="strategy_a", thinking="A"),
            self._thinking_record(strategy_name="strategy_b", thinking="B"),
        ]
        await dao._save_thinking(records, conn)
        df = dao._save_upsert.call_args.kwargs["df"]
        assert dict(zip(df["history_id"], df["thinking"], strict=True)) == {21: "A", 22: "B"}


class TestScreenerDaoBuildScreeningSqlRange:
    def test_build_sql_with_close_requirement(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql_range(require_close=True)
        assert "q.close IS NOT NULL" in sql
        # DAT-01: PIT 存活判定（含 list_status='D' 但 delist_date 晚于 as_of 的分支）
        assert "list_status = 'D' AND b.delist_date IS NOT NULL" in sql
        assert "trade_cal" in sql

    def test_build_sql_without_close_requirement(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql_range(require_close=False)
        assert "q.close IS NOT NULL" not in sql
        # DAT-01: PIT 存活判定（含 list_status='D' 但 delist_date 晚于 as_of 的分支）
        assert "list_status = 'D' AND b.delist_date IS NOT NULL" in sql

    def test_build_sql_contains_lateral_join(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql_range()
        assert "LATERAL" in sql

    def test_build_sql_contains_date_range_params(self):
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql_range()
        assert "cal_date >= $1" in sql
        assert "cal_date <= $2" in sql

    def test_build_sql_range_includes_ann_date_not_null(self):
        """DAT-06: 区间模板财务子查询必须显式 ann_date IS NOT NULL，防回退。"""
        dao = ScreenerDao(MagicMock())
        sql = dao._build_screening_sql_range()
        assert "f_inner.ann_date IS NOT NULL" in sql

    def test_build_sql_range_template_placeholder_replaced(self):
        """review03-C7: __CLOSE_COND__ 模板占位符必须被 require_close 完全替换，无残留。"""
        dao = ScreenerDao(MagicMock())
        sql_true = dao._build_screening_sql_range(require_close=True)
        sql_false = dao._build_screening_sql_range(require_close=False)
        assert "__CLOSE_COND__" not in sql_true
        assert "__CLOSE_COND__" not in sql_false
        assert "WHERE q.close IS NOT NULL" in sql_true
        # DAT-01: PIT 存活判定（含 list_status='D' 但 delist_date 晚于 as_of 的分支）
        assert "list_status = 'D' AND b.delist_date IS NOT NULL" in sql_false


class TestScreenerDaoPitCondition:
    """DAT-01: 选股主路径 PIT 存活判定（生存者偏差修复）。"""

    @staticmethod
    def _normalize(sql: str) -> str:
        return "".join(sql.split())

    @staticmethod
    def _extract_pit_fragment(sql: str) -> str:
        """提取 SQL 中的 PIT 存活条件片段（((...)) 括号对），供全等断言。"""
        m = re.search(r"\(\(.*?list_status = 'D'.*?\)\)", sql, re.S)
        assert m is not None, f"SQL 中未找到 PIT 存活条件片段:\n{sql}"
        return m.group(0)

    def test_screening_sql_includes_pit_condition(self):
        """两模板渲染后必须包含 list_status='D' 分支（退市后仍有数据）与 delist_date 比较。"""
        dao = ScreenerDao(MagicMock())
        sql_single = dao._build_screening_sql(require_close=True)
        sql_range = dao._build_screening_sql_range(require_close=True)
        assert "list_status = 'D'" in sql_single
        assert "delist_date > $5" in sql_single
        assert "list_status = 'D'" in sql_range
        assert "delist_date > cal.cal_date" in sql_range

    def test_build_sql_no_stock_alive_placeholder_residue(self):
        """DAT-01: __STOCK_ALIVE_CONDITION__ 占位符必须被完全替换，无残留。"""
        dao = ScreenerDao(MagicMock())
        sqls = (
            dao._build_screening_sql(require_close=True),
            dao._build_screening_sql(require_close=False),
            dao._build_screening_sql_range(require_close=True),
            dao._build_screening_sql_range(require_close=False),
        )
        for sql in sqls:
            assert "__STOCK_ALIVE_CONDITION__" not in sql
            assert "__CLOSE_COND__" not in sql

    @pytest.mark.asyncio
    async def test_all_stock_pool_sqls_reference_shared_condition(self):
        """DAT-01 (M2): 四个股票池 SQL 的 PIT 片段必须与 stock_alive_condition() 唯一正本全等。

        逐态断言（alias/as_of 两态 × 单日/区间），规范化空白后全等，防止任何调用方
        内联复制或改写条件（含 quote_dao 原"保持同步"docstring 约定已被证伪的情况）。
        """
        screener = ScreenerDao(MagicMock())
        quote = QuoteDao(MagicMock())

        # screener 单日模板 → alias="b.", as_of="$5"
        single = screener._build_screening_sql(require_close=False)
        assert self._normalize(self._extract_pit_fragment(single)) == self._normalize(
            stock_alive_condition(alias="b.", as_of="$5")
        )

        # screener 区间模板 → alias="b.", as_of="cal.cal_date"
        rng = screener._build_screening_sql_range(require_close=False)
        assert self._normalize(self._extract_pit_fragment(rng)) == self._normalize(
            stock_alive_condition(alias="b.", as_of="cal.cal_date")
        )

        # quote 单日 → alias="", as_of="$1"
        quote._read_db = AsyncMock(return_value=pd.DataFrame({"is_trade_day": [1], "cnt": [10]}))
        await quote.get_expected_stock_count("20240101")
        q_single_sql = quote._read_db.call_args[0][0]
        assert self._normalize(self._extract_pit_fragment(q_single_sql)) == self._normalize(
            stock_alive_condition(alias="", as_of="$1")
        )

        # quote 区间 → alias="", as_of="$1"
        quote._read_db = AsyncMock(return_value=pd.DataFrame({"trade_date": ["20240102"], "expected_count": [1]}))
        await quote.get_bulk_expected_stock_counts("20240101", "20240105")
        q_rng_sql = quote._read_db.call_args[0][0]
        assert self._normalize(self._extract_pit_fragment(q_rng_sql)) == self._normalize(
            stock_alive_condition(alias="", as_of="$1")
        )


class TestScreenerDaoGetScreeningDataRange:
    @pytest.mark.asyncio
    async def test_with_date_range(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        result = await dao.get_screening_data_range("20240601", "20240615")
        assert isinstance(result, pd.DataFrame)
        assert "ts_code" in result.columns
        dao._read_db.assert_called_once()

    @pytest.mark.asyncio
    async def test_empty_result(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        result = await dao.get_screening_data_range("20240601", "20240615")
        assert isinstance(result, pd.DataFrame)
        assert result.empty


class TestScreenerDaoGetFundamentalScreeningDataRange:
    @pytest.mark.asyncio
    async def test_with_date_range(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        result = await dao.get_fundamental_screening_data_range("20240601", "20240615")
        assert isinstance(result, pd.DataFrame)
        assert "ts_code" in result.columns
        dao._read_db.assert_called_once()

    @pytest.mark.asyncio
    async def test_empty_result(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        result = await dao.get_fundamental_screening_data_range("20240601", "20240615")
        assert isinstance(result, pd.DataFrame)
        assert result.empty


class TestScreenerDaoGetPendingReviewsNone:
    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=None)
        result = await dao.get_pending_reviews()
        assert result == []


class TestScreenerDaoGetHistoryTreeNoneLimit:
    @pytest.mark.asyncio
    async def test_none_limit_defaults_to_30(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "run_id": ["r1"],
                    "trade_date": ["20240615"],
                    "strategy_name": ["test"],
                    "cnt": [5],
                }
            )
        )
        result = await dao.get_history_tree(offset=0, limit=None)
        assert isinstance(result, pd.DataFrame)
        call_args = dao._read_db.call_args
        params = call_args[0][1]
        assert params[0] == 30  # effective_limit defaults to 30 when limit is None


class TestScreenerDaoGetUnfilledHorizonPredictions:
    """D2-4: 回填候选查询 —— 只含 T1_DONE 且 t5_pct 为 NULL，升序 + LIMIT 封顶。"""

    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "id": [1, 2],
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240601", "20240610"],
                }
            )
        )
        result = await dao.get_unfilled_horizon_predictions()
        assert isinstance(result, list)
        assert len(result) == 2
        assert result[0]["ts_code"] == "000001.SZ"

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        result = await dao.get_unfilled_horizon_predictions()
        assert result == []

    @pytest.mark.asyncio
    async def test_sql_encoding(self):
        """SQL 必须限定 review_status='T1_DONE' + t5_pct IS NULL，且升序、LIMIT 封顶。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_unfilled_horizon_predictions(limit=2000)
        stmt = dao._read_db_select.call_args[0][0]
        sql = str(stmt)
        assert "review_status" in sql
        assert "t5_pct IS NULL" in sql
        assert "ORDER BY" in sql
        assert "trade_date" in sql
        compiled = stmt.compile()
        assert REVIEW_STATUS_T1_DONE in compiled.params.values()
        assert compiled.params.get("param_1") == 2000 or compiled.params.get("limit_1") == 2000


class TestScreenerDaoGetUnfilledT1Predictions:
    """BIZ-03: T+1 回填候选查询 —— 只含 PENDING/NULL 且 t1_pct IS NULL，升序 + LIMIT 封顶。"""

    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "id": [1, 2],
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240601", "20240610"],
                }
            )
        )
        result = await dao.get_unfilled_t1_predictions()
        assert isinstance(result, list)
        assert len(result) == 2
        assert result[0]["ts_code"] == "000001.SZ"

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        result = await dao.get_unfilled_t1_predictions()
        assert result == []

    @pytest.mark.asyncio
    async def test_sql_encoding(self):
        """SQL 必须限定 review_status IN (PENDING, NULL) + t1_pct IS NULL，且升序、LIMIT 封顶。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_unfilled_t1_predictions(limit=2000)
        stmt = dao._read_db_select.call_args[0][0]
        sql = str(stmt)
        assert "review_status" in sql
        assert "t1_pct IS NULL" in sql
        assert "ORDER BY" in sql
        assert "trade_date" in sql
        compiled = stmt.compile()
        assert REVIEW_STATUS_PENDING in compiled.params.values()
        assert compiled.params.get("param_1") == 2000 or compiled.params.get("limit_1") == 2000


class TestScreenerDaoBackfillT5Prediction:
    """D2-4: 幂等回填 —— WHERE 带 t5_pct IS NULL；RV-04 起 status 按标签成熟度推进。"""

    @staticmethod
    def _make_dao_with_conn():
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))
        mock_conn = AsyncMock()

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin
        return dao, mock_conn

    @pytest.mark.asyncio
    async def test_basic_update(self):
        dao, mock_conn = self._make_dao_with_conn()
        await dao.backfill_t5_prediction(1, 3.0, 10.3)
        stmt = mock_conn.execute.call_args.args[0]
        sql = str(stmt)
        assert "t5_pct" in sql
        assert "t5_price" in sql
        assert "t5_pct IS NULL" in sql
        compiled = stmt.compile()
        # RV-04: label=None（数值-only 解耦写入）→ 停留 T1_DONE 留在补标签通道，
        # 不再无条件 COMPLETED（否则记录脱离补标签池，标签永久无人定稿）。
        assert compiled.params.get("review_status") == REVIEW_STATUS_T1_DONE
        assert compiled.params.get("t5_pct") == 3.0

    @pytest.mark.asyncio
    async def test_in_conn_batch(self):
        """支持在外部 conn（engine.begin() 事务）中批量执行，不自行开新事务。"""
        dao, mock_conn = self._make_dao_with_conn()
        await dao.backfill_t5_prediction(1, 3.0, 10.3, conn=mock_conn)
        mock_conn.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_table_not_in_metadata(self):
        dao, _ = self._make_dao_with_conn()
        with patch("data.persistence.daos.screener_dao.Base") as mock_base:
            mock_base.metadata.tables.get.return_value = None
            await dao.backfill_t5_prediction(1, 3.0, 10.3)
        mock_base.metadata.tables.get.assert_called_once_with("screening_history")
        dao._check_engine.assert_called_once()  # noqa: weak-assertion 无参调用，仅确认引擎前置检查已执行

    @pytest.mark.asyncio
    async def test_engine_disposed_raised(self):
        """_guarded_begin 抛 EngineDisposedError → 必须上抛（R5），不可被 except Exception 吞没。"""
        from data.persistence.daos.base_dao import EngineDisposedError as EDE
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))

        @asynccontextmanager
        async def raise_on_begin(conn=None):
            raise EDE("engine disposed")
            yield None  # pragma: no cover 确保除非被异常跳过否则不产生额外分支

        dao._guarded_begin = raise_on_begin
        with pytest.raises(EDE, match="engine disposed"):
            await dao.backfill_t5_prediction(1, 3.0, 10.3)

    @pytest.mark.asyncio
    async def test_other_exception_warned_not_raised(self, caplog):
        """_guarded_begin 抛普通异常 → 记 WARNING 降级，不向上抛。"""
        from contextlib import asynccontextmanager
        import logging

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))

        @asynccontextmanager
        async def raise_on_begin(conn=None):
            raise RuntimeError("db down")
            yield None  # pragma: no cover 确保除非被异常跳过否则不产生额外分支

        dao._guarded_begin = raise_on_begin
        with caplog.at_level(logging.WARNING, logger="data.persistence.daos.screener_dao"):
            await dao.backfill_t5_prediction(1, 3.0, 10.3)
        assert any("Failed to backfill T+5" in r.message for r in caplog.records)


class TestScreenerDaoGetStrategyReviewStats:
    """UX-05: get_strategy_review_stats 覆盖语义去重 SQL 结构化断言。

    schema 唯一键 (trade_date, strategy_name, ts_code) 禁止新数据同 key 多快照共存，
    DISTINCT ON ... ORDER BY run_id DESC 取最新快照仅为迁移 0024 前旧唯一键
    (run_id, ts_code) 遗留数据的防御逻辑（生命周期：当前 schema 覆盖语义下不可经 INSERT
    造出多快照，须以结构化单测锁定该防御 SQL，防止回归，四审 L1）。
    """

    @pytest.mark.asyncio
    async def test_latest_snapshot_dedup_distinct_on_and_run_id_desc(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_strategy_review_stats()
        stmt = dao._read_db_select.call_args.args[0]
        from sqlalchemy.dialects import postgresql

        sql = str(stmt.compile(dialect=postgresql.dialect()))
        # RV-03: DISTINCT ON 三列（(trade_date, strategy_name, ts_code) 最新运行口径）
        assert "DISTINCT ON" in sql
        assert ("screening_history.trade_date, screening_history.strategy_name, screening_history.ts_code") in sql
        # RV-03: 快照确定性改按 id DESC（id 单调 = 最近一次运行；run_id 随机 hex 非时间序）
        assert "screening_history.id DESC" in sql
        assert "screening_history.run_id DESC" not in sql

    @pytest.mark.asyncio
    async def test_windows_days_bindparam_and_grouping(self):
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_strategy_review_stats()
        stmt = dao._read_db_select.call_args.args[0]
        from sqlalchemy.dialects import postgresql

        sql = str(stmt.compile(dialect=postgresql.dialect()))
        # 窗口走 bindparam 而非字符串拼接常量（R4 参数化）
        assert "window_days" in sql
        assert "GROUP BY" in sql
        assert "screening_history.benchmark_code" in sql

    @pytest.mark.asyncio
    async def test_rejected_scope_applied_outside_latest_snapshot(self):
        """D3-01：策略复盘统计在「最近运行」去重之后隔离 AI 否决行。"""
        from sqlalchemy.dialects import postgresql

        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_strategy_review_stats()
        stmt = dao._read_db_select.call_args.args[0]
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        snapshot_sql, sep, outer_sql = sql.partition(") AS latest_review_stats")
        assert sep, "统计查询必须基于 latest_review_stats 快照关系"
        assert "IS DISTINCT FROM" not in snapshot_sql
        assert "latest_review_stats.ai_status IS DISTINCT FROM" in outer_sql
        assert "latest_review_stats.conclusion_label IS DISTINCT FROM" in outer_sql
        assert {"rejected", "reject"} <= set(stmt.compile().params.values())


class TestScreenerDaoGetAiAttributionStats:
    """BIZ-04 第二层: get_ai_attribution_stats 聚合 SQL 构建 (mock 读通道)。"""

    @pytest.mark.asyncio
    async def test_builds_ai_attribution_aggregation_sql(self) -> None:
        """构建 DISTINCT ON 最新快照 + ai_score 判定 has_ai + WIN/LOSS 计数聚合。"""
        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_ai_attribution_stats()

        stmt = dao._read_db_select.call_args[0][0]
        sql = str(stmt)
        # DISTINCT ON 最新快照覆盖语义在 latest 子查询内 (外层 str 不内联), 其正确性由集成测试对真实库验证。
        assert "window_days" in sql  # R4 参数化绑定, 无拼接注入
        assert "win_cnt" in sql
        assert "loss_cnt" in sql
        assert "group by" in sql.lower()
        dao._read_db_select.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rejected_scope_applied_outside_latest_snapshot(self) -> None:
        """D3-01：AI 归因在「最近运行」去重之后隔离否决行，避免 0 分否决拉低 AI 组。"""
        from sqlalchemy.dialects import postgresql

        dao = ScreenerDao(MagicMock())
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        await dao.get_ai_attribution_stats()
        stmt = dao._read_db_select.call_args[0][0]
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        snapshot_sql, sep, outer_sql = sql.partition(") AS latest_ai_attribution")
        assert sep, "AI 归因查询必须基于 latest_ai_attribution 快照关系"
        assert "IS DISTINCT FROM" not in snapshot_sql
        assert "latest_ai_attribution.ai_status IS DISTINCT FROM" in outer_sql
        assert "latest_ai_attribution.conclusion_label IS DISTINCT FROM" in outer_sql


class TestScreenerDaoScreeningDerivation:
    """DS-05: screening_data 由 fundamental_screening_data 派生（同模板唯差 close 条件）。

    语义：SQL ``q.close IS NOT NULL`` ↔ pandas ``close.notna()``；缺 close 列/None/空表
    原样返回（防御路径，真实模板恒含 close 列）。
    """

    def _fund_df(self, closes):
        return pd.DataFrame(
            {
                "ts_code": [f"{i:06d}.SZ" for i in range(1, len(closes) + 1)],
                "close": list(closes),
            }
        )

    def test_all_close_non_null_returns_all(self):
        """close 全非 NULL → 派生结果与输入行集相同。"""
        fund = self._fund_df([10.0, 20.0, 30.0])
        out = _derive_screening_from_fundamental(fund)
        assert len(out) == 3
        assert list(out["ts_code"]) == ["000001.SZ", "000002.SZ", "000003.SZ"]

    def test_null_close_rows_removed_and_index_reset(self):
        """部分 close 为 NULL（无报价/停牌）→ 剔除该行且 index 连续。"""
        fund = self._fund_df([10.0, None, 30.0])
        out = _derive_screening_from_fundamental(fund)
        assert list(out["ts_code"]) == ["000001.SZ", "000003.SZ"]
        assert list(out.index) == [0, 1]  # reset_index(drop=True)

    def test_all_null_close_returns_empty(self):
        fund = self._fund_df([None, None])
        out = _derive_screening_from_fundamental(fund)
        assert out.empty

    def test_missing_close_column_returns_original(self):
        """缺 close 列（防御路径）→ 原样返回，不做不可预期裁剪。"""
        fund = pd.DataFrame({"ts_code": ["000001.SZ"]})
        out = _derive_screening_from_fundamental(fund)
        assert out is fund

    def test_none_and_empty_passthrough(self):
        assert _derive_screening_from_fundamental(None) is None
        empty = pd.DataFrame()
        assert _derive_screening_from_fundamental(empty) is empty


class TestRv03AppendOnlySemantics:
    """RV-03: 研究记录 append-only 语义——同日多次运行互不覆盖、统计取最新运行。"""

    @pytest.mark.asyncio
    async def test_same_day_two_runs_both_kept(self):
        """同日不同 run_id 的两批写入各自落库（不再互斥覆盖）。"""
        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=1)
        records = [
            {
                "run_id": "run_a",
                "strategy_name": "strat",
                "ts_code": "000001.SZ",
                "trade_date": "20240615",
                "params_snapshot": {"pe": 20},
                "name": "A",
            },
            {
                "run_id": "run_b",
                "strategy_name": "strat",
                "ts_code": "000001.SZ",
                "trade_date": "20240615",
                "params_snapshot": {"pe": 15},
                "name": "B",
            },
        ]
        await dao.save_screening_results(records)
        df = dao._save_upsert.call_args.kwargs["df"]
        pk = dao._save_upsert.call_args.kwargs["pk_columns"]
        # 两 run 各自独立成行（append-only）
        assert len(df) == 2
        assert set(df["run_id"]) == {"run_a", "run_b"}
        # 唯一键含 run_id
        assert pk == ["trade_date", "strategy_name", "ts_code", "run_id"]

    @pytest.mark.asyncio
    async def test_replay_does_not_reset_review_status(self):
        """D03-F05: 同四键重放不得把已推进的复盘状态重置为 PENDING。

        ``_save_upsert`` 的 UPDATE 集合 = 写入 columns - 冲突键 - created_at，
        故 review_status 不在 columns 中即不会出现在 ON CONFLICT DO UPDATE，
        重放保留既有进度；首次插入由模型 ``server_default='PENDING'`` 生成。
        """
        from data.constants import REVIEW_STATUS_UNTRADABLE
        from data.persistence.models import ScreeningHistory

        dao = ScreenerDao(MagicMock())
        dao._save_upsert = AsyncMock(return_value=1)
        for advanced in (
            REVIEW_STATUS_T1_DONE,
            REVIEW_STATUS_COMPLETED,
            REVIEW_STATUS_UNTRADABLE,
            REVIEW_STATUS_EXPIRED,
        ):
            records = [
                {
                    "run_id": "run_c",
                    "strategy_name": "strat",
                    "ts_code": "000001.SZ",
                    "trade_date": "20240615",
                    "name": "C",
                    # 调用方即使带旧状态，也不得进入写入列而覆盖库内已推进状态
                    "review_status": advanced,
                }
            ]
            await dao.save_screening_results(records)
            kwargs = dao._save_upsert.call_args.kwargs
            assert "review_status" not in kwargs["columns"]
            assert "review_status" not in kwargs["df"].columns
            update_cols = [c for c in kwargs["columns"] if c not in set(kwargs["pk_columns"])]
            assert "review_status" not in update_cols

        # tuple 输入：仍按模型全列顺序对齐（含 review_status），但写入列同样排除它
        from data.persistence.models import get_model_columns as _gmc

        tuple_cols = _gmc(ScreeningHistory, exclude={"id", "updated_at", "created_at"})
        tuple_row = tuple(REVIEW_STATUS_T1_DONE if c == "review_status" else None for c in tuple_cols)
        await dao.save_screening_results([tuple_row])
        kwargs = dao._save_upsert.call_args.kwargs
        assert "review_status" not in kwargs["columns"]
        assert "review_status" not in kwargs["df"].columns

        # 首次插入仍为 PENDING：由模型 server_default 生成
        assert ScreeningHistory.__table__.c.review_status.server_default.arg == REVIEW_STATUS_PENDING


class TestExpireStalePending:
    """RV-11: 常驻过期清扫 expire_stale_pending（DAO 层）。"""

    @pytest.mark.asyncio
    async def test_returns_rowcount(self):
        """execute 返回 rowcount，方法原样透传清理条数。"""
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))
        mock_conn = AsyncMock()
        mock_conn.execute.return_value.rowcount = 5

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin
        count = await dao.expire_stale_pending()
        assert count == 5
        mock_conn.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_sql_updates_status_and_anchors_lookback(self):
        """UPDATE 置 EXPIRED；WHERE 含 PENDING/NULL、t1_pct IS NULL、trade_date < 交易日锚。"""
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))
        mock_conn = AsyncMock()

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin
        await dao.expire_stale_pending(lookback_trade_days=60)
        stmt = mock_conn.execute.call_args.args[0]
        sql = str(stmt)
        compiled = stmt.compile()
        # 语义对齐迁移 0026：置 EXPIRED、只动 PENDING/NULL、t1_pct IS NULL、
        # trade_date < 最近 lookback 个交易日的锚点（trade_cal 子查询，OFFSET 参数化）。
        assert "screening_history" in sql
        assert "trade_cal" in sql
        assert "t1_pct IS NULL" in sql
        assert any(v == REVIEW_STATUS_EXPIRED for v in compiled.params.values())
        assert any(v == REVIEW_STATUS_PENDING for v in compiled.params.values())
        # 参数化：OFFSET 绑定参数（值=lookback-1=59，非字符串拼接，R4）
        assert any(v == 59 for v in compiled.params.values())
        assert "OFFSET" in sql

    @pytest.mark.asyncio
    async def test_engine_disposed_raises(self):
        """R5: disposed 引擎上 expire 必须上抛 EngineDisposedError（不吞没）。"""
        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))
        # R5 守卫路径：_check_engine 检测到 disposed 引擎即上抛（与既有 DAO 行为一致）
        dao._check_engine = MagicMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError, match="disposed") as exc_info:
            await dao.expire_stale_pending()
        # 强断言：异常类型 + message 均验证（weak-assertion 要求 raises 后须有断言）
        assert isinstance(exc_info.value, EngineDisposedError)

    @pytest.mark.asyncio
    async def test_engine_disposed_inside_try_raises(self):
        """R5: 事务内（_guarded_begin/execute）抛 EngineDisposedError 也要重新上抛，不降级为 0。"""
        from contextlib import asynccontextmanager

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = EngineDisposedError("disposed mid-write")

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin
        with pytest.raises(EngineDisposedError, match="disposed mid-write") as exc_info:
            await dao.expire_stale_pending()
        # 强断言：异常类型 + message 均验证（weak-assertion 要求 raises 后须有断言）
        assert isinstance(exc_info.value, EngineDisposedError)
        assert "disposed mid-write" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_db_exception_returns_zero_warns(self, caplog):
        """外部 DB 异常 → 记 WARNING 返回 0（幂等，次日重试），不向上抛（RV-11 容错语义）。"""
        from contextlib import asynccontextmanager
        import logging

        mock_engine = MagicMock()
        dao = ScreenerDao(mock_engine)
        dao._check_engine = MagicMock()
        dao._get_maintenance_event = MagicMock(return_value=MagicMock(wait=AsyncMock()))
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = RuntimeError("db down")

        @asynccontextmanager
        async def mock_guarded_begin(conn=None):
            yield mock_conn

        dao._guarded_begin = mock_guarded_begin
        with caplog.at_level(logging.WARNING, logger="data.persistence.daos.screener_dao"):
            count = await dao.expire_stale_pending()
        assert count == 0
        assert any("Stale pending expiry failed" in r.message for r in caplog.records)


class TestScreenerDaoGetLatestAiReviewsBulk:
    """UX-09 MAJOR-04: 关注列表按 ts_code 批量取最近一次 AI 评分（仅非 NULL，R21）。"""

    @pytest.mark.asyncio
    async def test_empty_codes_returns_empty_df(self):
        dao = ScreenerDao(MagicMock())
        dao.chunked_in_query = AsyncMock()
        result = await dao.get_latest_ai_reviews_bulk([])
        assert result.empty
        dao.chunked_in_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_distinct_on_query_skips_null_scores(self):
        dao = ScreenerDao(MagicMock())
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_score": [85], "ai_reason": ["ok"]})
        dao.chunked_in_query = AsyncMock(return_value=df)
        result = await dao.get_latest_ai_reviews_bulk(["000001.SZ"])
        assert not result.empty
        sql_template = dao.chunked_in_query.call_args.args[1]
        assert "DISTINCT ON (ts_code)" in sql_template
        assert "ORDER BY ts_code, id DESC" in sql_template
        assert "ai_score IS NOT NULL" in sql_template
        assert dao.chunked_in_query.call_args.args[2] == ["000001.SZ"]
