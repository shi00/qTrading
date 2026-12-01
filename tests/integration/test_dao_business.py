"""
Tests for DAO business logic.

验证具体 DAO 类的业务数据读写逻辑，包括复杂查询、UPSERT、批量操作等。
"""

import datetime
from datetime import date, timedelta

import pandas as pd
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

_TODAY = date.today()
_RECENT_DATE = _TODAY - timedelta(days=1)
_RECENT_DATE_MINUS_2 = _TODAY - timedelta(days=3)
_RECENT_DATE_MINUS_90 = _TODAY - timedelta(days=91)
_RECENT_DATE_STR = _RECENT_DATE.strftime("%Y%m%d")
_RECENT_DATE_MINUS_2_STR = _RECENT_DATE_MINUS_2.strftime("%Y%m%d")
_RECENT_DATE_MINUS_90_STR = _RECENT_DATE_MINUS_90.strftime("%Y%m%d")

from data.persistence.daos.financial_dao import FinancialDao
from data.persistence.daos.holder_dao import HolderDao
from data.persistence.daos.macro_dao import MacroDao
from data.persistence.daos.market_dao import MarketDao
from data.persistence.daos.quote_dao import QuoteDao
from data.persistence.daos.screener_dao import REVIEW_STATS_WINDOW_DAYS, ScreenerDao
from data.persistence.daos.sync_dao import SyncDao
from tests.integration.test_infra_base import make_clean_db_fixture

pytestmark = pytest.mark.integration

# 共享 clean_db fixture：表清单从 ORM metadata 动态生成（INT-P2-1）
clean_db = make_clean_db_fixture()


@pytest_asyncio.fixture
async def market_dao(test_engine: AsyncEngine):
    return MarketDao(test_engine)


@pytest_asyncio.fixture
async def screener_dao(test_engine: AsyncEngine):
    return ScreenerDao(test_engine)


@pytest_asyncio.fixture
async def quote_dao(test_engine: AsyncEngine):
    return QuoteDao(test_engine)


@pytest_asyncio.fixture
async def holder_dao(test_engine: AsyncEngine):
    return HolderDao(test_engine)


@pytest_asyncio.fixture
async def macro_dao(test_engine: AsyncEngine):
    return MacroDao(test_engine)


@pytest_asyncio.fixture
async def sync_dao(test_engine: AsyncEngine):
    return SyncDao(test_engine)


@pytest_asyncio.fixture
async def setup_stock_data(test_engine: AsyncEngine):
    """准备股票基础数据和日线数据用于复杂查询测试"""
    async with test_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date) "
                "VALUES ('000001.SZ', '000001', '平安银行', '银行', 'L', '2020-01-01')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date) "
                "VALUES ('000002.SZ', '000002', '万科A', '房地产', 'L', '2020-01-01')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO daily_quotes (ts_code, trade_date, close, pct_chg, vol, amount) "
                "VALUES ('000001.SZ', :trade_date, 10.0, 2.0, 1000000, 10000000)"
            ),
            {"trade_date": _RECENT_DATE},
        )
        await conn.execute(
            text(
                "INSERT INTO daily_indicators (ts_code, trade_date, pe_ttm, pb, total_mv, turnover_rate) "
                "VALUES ('000001.SZ', :trade_date, 5.0, 0.5, 1000000000, 1.5)"
            ),
            {"trade_date": _RECENT_DATE},
        )
        await conn.execute(
            text(
                "INSERT INTO financial_reports (ts_code, end_date, ann_date, roe, grossprofit_margin, debt_to_assets) "
                "VALUES ('000001.SZ', :end_date, :ann_date, 12.0, 30.0, 80.0)"
            ),
            {"end_date": _RECENT_DATE_MINUS_90, "ann_date": _RECENT_DATE_MINUS_2},
        )


@pytest_asyncio.fixture
async def financial_dao(test_engine: AsyncEngine):
    return FinancialDao(test_engine)


@pytest_asyncio.fixture
async def setup_supplementary_announcement(test_engine: AsyncEngine):
    """DAT-03: 补充公告场景造数（专用自包含 fixture，不依赖 setup_stock_data）。

    场景：Q3（end_date=2024-09-30）2024-10-28 首次公告；Q1（end_date=2024-03-31）
    2024-11-15 补充更正（ann_date 更新为更晚）。as_of=2024-11-20 时正确口径
    （end_date DESC）应选中 Q3，旧口径（ann_date DESC 优先）会选中 Q1。

    约束：本 fixture 内所有 financial_reports.end_date 必须 ≤ 2024-09-30，
    否则「最新=Q3」的断言会因新增更晚报告期而失效。
    """
    async with test_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date) "
                "VALUES ('000001.SZ', '000001', '平安银行', '银行', 'L', '2020-01-01')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO daily_quotes (ts_code, trade_date, close, pct_chg, vol, amount) "
                "VALUES ('000001.SZ', :d, 10.0, 2.0, 1000000, 10000000)"
            ),
            {"d": date(2024, 11, 20)},
        )
        await conn.execute(
            text("INSERT INTO trade_cal (cal_date, exchange, is_open) VALUES (:d, 'SSE', 1)"),
            {"d": date(2024, 11, 20)},
        )
        # Q3：2024-10-28 首次公告
        await conn.execute(
            text(
                "INSERT INTO financial_reports (ts_code, end_date, ann_date, roe, or_yoy, netprofit_yoy) "
                "VALUES ('000001.SZ', :end_date, :ann_date, 12.0, 20.0, 15.0)"
            ),
            {"end_date": date(2024, 9, 30), "ann_date": date(2024, 10, 28)},
        )
        # Q1 更正：2024-11-15 补充公告（ann_date 更新为更晚）
        await conn.execute(
            text(
                "INSERT INTO financial_reports (ts_code, end_date, ann_date, roe, or_yoy, netprofit_yoy) "
                "VALUES ('000001.SZ', :end_date, :ann_date, 5.0, -3.0, -5.0)"
            ),
            {"end_date": date(2024, 3, 31), "ann_date": date(2024, 11, 15)},
        )


@pytest.mark.asyncio
class TestMarketDao:
    """测试 MarketDao 业务方法"""

    async def test_save_and_get_daily_indicators(self, market_dao, clean_db):
        """保存并查询每日指标"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": _RECENT_DATE_STR,
                    "pe": 5.0,
                    "pe_ttm": 5.5,
                    "pb": 0.5,
                    "ps": 1.0,
                    "ps_ttm": 1.1,
                    "dv_ratio": 2.0,
                    "dv_ttm": 2.1,
                    "total_mv": 1000000000.0,
                    "circ_mv": 500000000.0,
                    "total_share": 100000000.0,
                    "float_share": 50000000.0,
                    "free_share": 40000000.0,
                    "turnover_rate": 1.5,
                    "turnover_rate_f": 1.6,
                    "volume_ratio": 1.2,
                }
            ]
        )

        saved = await market_dao.save_daily_indicators(df)
        assert saved == 1

        result = await market_dao.get_daily_indicators(ts_code="000001.SZ")
        assert not result.empty
        assert result["pe_ttm"].iloc[0] == 5.5

    async def test_daily_indicators_upsert(self, market_dao, clean_db):
        """相同主键记录更新"""
        df1 = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": _RECENT_DATE_STR,
                    "pe": 5.0,
                    "pe_ttm": 5.5,
                    "pb": 0.5,
                    "total_mv": 1000000000.0,
                    "turnover_rate": 1.5,
                }
            ]
        )
        await market_dao.save_daily_indicators(df1)

        df2 = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": _RECENT_DATE_STR,
                    "pe": 6.0,
                    "pe_ttm": 6.5,
                    "pb": 0.6,
                    "total_mv": 1100000000.0,
                    "turnover_rate": 1.6,
                }
            ]
        )
        await market_dao.save_daily_indicators(df2)

        result = await market_dao.get_daily_indicators(ts_code="000001.SZ")
        assert len(result) == 1
        assert result["pe_ttm"].iloc[0] == 6.5

    async def test_get_daily_indicators_bulk(self, market_dao, clean_db):
        """批量获取多只股票指标"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": _RECENT_DATE_STR,
                    "pe_ttm": 5.0,
                    "pb": 0.5,
                    "turnover_rate": 1.5,
                },
                {
                    "ts_code": "000002.SZ",
                    "trade_date": _RECENT_DATE_STR,
                    "pe_ttm": 10.0,
                    "pb": 1.0,
                    "turnover_rate": 2.0,
                },
                {
                    "ts_code": "000003.SZ",
                    "trade_date": _RECENT_DATE_STR,
                    "pe_ttm": 15.0,
                    "pb": 1.5,
                    "turnover_rate": 2.5,
                },
            ]
        )
        await market_dao.save_daily_indicators(df)

        result = await market_dao.get_daily_indicators_bulk(ts_code_list=["000001.SZ", "000002.SZ", "000003.SZ"])
        assert len(result) == 3

    async def test_get_daily_indicators_bulk_empty_list(self, market_dao, clean_db):
        """空代码列表返回空 DataFrame"""
        result = await market_dao.get_daily_indicators_bulk(ts_code_list=[])
        assert result.empty

    async def test_save_and_get_moneyflow_hsgt(self, market_dao, clean_db):
        """保存并查询北向资金"""
        df = pd.DataFrame(
            [
                {
                    "trade_date": _RECENT_DATE_STR,
                    "ggt_ss": "100000",
                    "ggt_sz": "200000",
                    "hgt": "50000",
                    "sgt": "60000",
                    "north_money": "110000",
                    "south_money": "300000",
                }
            ]
        )

        saved = await market_dao.save_moneyflow_hsgt(df)
        assert saved == 1

        result = await market_dao.get_moneyflow_hsgt(trade_date=_RECENT_DATE_STR)
        assert not result.empty
        assert result["north_money"].iloc[0] == 110000.0

    async def test_save_and_get_index_weights(self, market_dao, clean_db):
        """保存并查询指数权重"""
        df = pd.DataFrame(
            [
                {
                    "index_code": "000300.SH",
                    "con_code": "000001.SZ",
                    "trade_date": _RECENT_DATE_STR,
                    "weight": 1.5,
                },
                {
                    "index_code": "000300.SH",
                    "con_code": "000002.SZ",
                    "trade_date": _RECENT_DATE_STR,
                    "weight": 2.0,
                },
            ]
        )

        saved = await market_dao.save_index_weights(df)
        assert saved == 2

        result = await market_dao.get_index_weights(index_code="000300.SH", trade_date=_RECENT_DATE_STR)
        assert len(result) == 2

    async def test_get_latest_index_weight_date(self, market_dao, clean_db):
        """获取最新指数权重日期"""
        df = pd.DataFrame(
            [
                {
                    "index_code": "000300.SH",
                    "con_code": "000001.SZ",
                    "trade_date": _RECENT_DATE_MINUS_2_STR,
                    "weight": 1.5,
                },
                {
                    "index_code": "000300.SH",
                    "con_code": "000001.SZ",
                    "trade_date": _RECENT_DATE_STR,
                    "weight": 1.6,
                },
            ]
        )
        await market_dao.save_index_weights(df)

        result = await market_dao.get_latest_index_weight_date()
        assert result == _RECENT_DATE


@pytest.mark.asyncio
class TestScreenerDao:
    """测试 ScreenerDao 业务方法"""

    async def test_save_and_get_screening_history(self, screener_dao, clean_db):
        """保存并查询筛选历史"""
        records = [
            {
                "run_id": "RUN001",
                "trade_date": _RECENT_DATE,
                "strategy_name": "oversold",
                "ts_code": "000001.SZ",
                "name": "平安银行",
                "close": 10.0,
                "pct_chg": 2.0,
                "industry": "银行",
                "vol": 1000000,
                "amount": 10000000,
                "turnover_rate": 1.5,
                "pe_ttm": 5.0,
                "pb": 0.5,
                "ps_ttm": 1.0,
                "dv_ttm": 2.0,
                "total_mv": 1000000000.0,
                "circ_mv": 500000000.0,
                "roe": 12.0,
                "grossprofit_margin": 30.0,
                "debt_to_assets": 80.0,
                "or_yoy": 5.0,
                "netprofit_yoy": 8.0,
                "ai_score": 85,
                "ai_reason": "AI推荐理由",
                "thinking": "思考过程",
                "params_snapshot": None,
            }
        ]
        await screener_dao.save_screening_results(records)

        result = await screener_dao.get_screening_history(strategy_name="oversold")
        assert not result.empty
        assert result["ts_code"].iloc[0] == "000001.SZ"
        assert result["ai_score"].iloc[0] == 85

    async def test_save_screening_results_persists_block_metrics(self, screener_dao, clean_db):
        """D06-R02：大宗行落库两列原值；非大宗行两列为 NULL（不从 amount/vol 反推）。"""
        records = [
            {
                "run_id": "RUN_BLOCK",
                "trade_date": _RECENT_DATE,
                "strategy_name": "block_trade",
                "ts_code": "000001.SZ",
                "amount": 123456.0,
                "vol": 7890.0,
                "block_amount_wan": 123.4567,
                "block_vol_wanshare": 45.6789,
            },
            {
                "run_id": "RUN_BLOCK",
                "trade_date": _RECENT_DATE,
                "strategy_name": "block_trade",
                "ts_code": "000002.SZ",
                "amount": 654321.0,
                "vol": 4321.0,
            },
        ]
        await screener_dao.save_screening_results(records)

        result = await screener_dao.get_history_records(trade_date=_RECENT_DATE, strategy_name="block_trade")
        assert {"block_amount_wan", "block_vol_wanshare"} <= set(result.columns)
        by_code = result.set_index("ts_code")
        block_row = by_code.loc["000001.SZ"]
        assert float(block_row["block_amount_wan"]) == pytest.approx(123.4567)
        assert float(block_row["block_vol_wanshare"]) == pytest.approx(45.6789)
        # amount/vol 仍为日线快照值，未被大宗列覆盖
        assert float(block_row["amount"]) == pytest.approx(123456.0)
        assert float(block_row["vol"]) == pytest.approx(7890.0)

        non_block_row = by_code.loc["000002.SZ"]
        assert pd.isna(non_block_row["block_amount_wan"])
        assert pd.isna(non_block_row["block_vol_wanshare"])

    async def test_save_screening_results_null_protected_block_metrics(self, screener_dao, clean_db):
        """同键重放：显式 None 不得经 UPSERT 把已落库的大宗值覆盖为 NULL（null_protected）。"""
        base_record = {
            "run_id": "RUN_BLOCK_NP",
            "trade_date": _RECENT_DATE,
            "strategy_name": "block_trade",
            "ts_code": "000001.SZ",
        }
        await screener_dao.save_screening_results(
            [{**base_record, "block_amount_wan": 123.4567, "block_vol_wanshare": 45.6789}],
        )
        # 同键重放：两列显式为 None（非大宗策略/缺列路径的落库形态）
        await screener_dao.save_screening_results(
            [{**base_record, "block_amount_wan": None, "block_vol_wanshare": None}],
        )

        result = await screener_dao.get_history_records(
            trade_date=_RECENT_DATE,
            strategy_name="block_trade",
        )
        row = result.set_index("ts_code").loc["000001.SZ"]
        assert float(row["block_amount_wan"]) == pytest.approx(123.4567)
        assert float(row["block_vol_wanshare"]) == pytest.approx(45.6789)

    async def test_save_screening_results_persists_44_char_batch_run_id(
        self, screener_dao, clean_db, test_engine: AsyncEngine
    ):
        """F34/AC23：stock_batch_<32 hex>（44 字符）在迁移后的 PG 原样落库并可与账本回查。

        修复前 run_id 为 VARCHAR(16)，写入这 44 字符会因 value too long 失败，
        实时结果只留内存、夜间预测无复盘记录。扩列后同一批次身份既在
        screening_history 保存，也在 ai_invocation.run_id 保存，可双向关联。
        """
        batch_run_id = "stock_batch_" + "d" * 32
        assert len(batch_run_id) == 44
        await screener_dao.save_screening_results(
            [
                {
                    "run_id": batch_run_id,
                    "trade_date": _RECENT_DATE,
                    "strategy_name": "ai_selection",
                    "ts_code": "000001.SZ",
                }
            ]
        )

        history = await screener_dao.get_history_records(
            trade_date=_RECENT_DATE,
            strategy_name="ai_selection",
        )
        assert history["run_id"].tolist() == [batch_run_id]

        # 原账本 ai_invocation.run_id 无长度上限；与历史同值即同一批次可双向回查。
        async with test_engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO ai_invocation (
                        invocation_id, scenario_id, trigger, owner_session_id,
                        owner_epoch, owner_lease_expires_at, reservations, run_id
                    ) VALUES (
                        :iid, 'scn-batch-run-id', 'manual', 'sess-batch',
                        1, (now() AT TIME ZONE 'UTC'), CAST('[]' AS jsonb), :run_id
                    )
                    """
                ),
                {"iid": "inv-batch-run-id", "run_id": batch_run_id},
            )
            ledger_run_id = (
                await conn.execute(
                    text("SELECT run_id FROM ai_invocation WHERE invocation_id = :iid"),
                    {"iid": "inv-batch-run-id"},
                )
            ).scalar_one()
        assert ledger_run_id == batch_run_id

    async def test_get_history_tree(self, screener_dao, clean_db):
        """获取历史树形数据"""
        records = [
            (
                "RUN001",
                _RECENT_DATE,
                "oversold",
                "000001.SZ",
                "平安银行",
                10.0,
                2.0,
                "银行",
                1000000,
                10000000,
                1.5,
                5.0,
                0.5,
                1.0,
                2.0,
                1000000000.0,
                500000000.0,
                12.0,
                30.0,
                80.0,
                5.0,
                8.0,
                85,
                "理由",
                "思考",
                None,
            ),
            (
                "RUN001",
                _RECENT_DATE,
                "oversold",
                "000002.SZ",
                "万科A",
                20.0,
                1.0,
                "房地产",
                2000000,
                40000000,
                2.0,
                10.0,
                1.0,
                2.0,
                3.0,
                2000000000.0,
                1000000000.0,
                15.0,
                25.0,
                70.0,
                3.0,
                5.0,
                80,
                "理由",
                "思考",
                None,
            ),
        ]
        await screener_dao.save_screening_results(records)

        result = await screener_dao.get_history_tree()
        assert not result.empty
        assert len(result) == 1
        assert result["cnt"].iloc[0] == 2

    async def test_get_pending_reviews(self, screener_dao, clean_db):
        """获取待复盘记录"""
        records = [
            (
                "RUN001",
                _RECENT_DATE,
                "oversold",
                "000001.SZ",
                "平安银行",
                10.0,
                2.0,
                "银行",
                1000000,
                10000000,
                1.5,
                5.0,
                0.5,
                1.0,
                2.0,
                1000000000.0,
                500000000.0,
                12.0,
                30.0,
                80.0,
                5.0,
                8.0,
                85,
                "理由",
                "思考",
                None,
            ),
        ]
        await screener_dao.save_screening_results(records)

        result = await screener_dao.get_pending_reviews()
        assert len(result) == 1

    async def test_save_screening_results_sets_review_status_pending(self, screener_dao, clean_db):
        """保存筛选结果时，review_status 应自动设为 PENDING"""
        from data.constants import REVIEW_STATUS_PENDING

        records = [
            (
                "RUN001",
                _RECENT_DATE,
                "oversold",
                "000001.SZ",
                "平安银行",
                10.0,
                2.0,
                "银行",
                1000000,
                10000000,
                1.5,
                5.0,
                0.5,
                1.0,
                2.0,
                1000000000.0,
                500000000.0,
                12.0,
                30.0,
                80.0,
                5.0,
                8.0,
                85,
                "理由",
                "思考",
                None,
            ),
        ]
        await screener_dao.save_screening_results(records)

        history = await screener_dao.get_screening_history()
        assert history["review_status"].iloc[0] == REVIEW_STATUS_PENDING

    async def test_update_prediction_result_sets_review_status_t1_done(self, screener_dao, clean_db):
        """更新预测结果时，review_status 应设为 T1_DONE"""
        from data.constants import REVIEW_STATUS_PENDING, REVIEW_STATUS_T1_DONE

        records = [
            (
                "RUN001",
                _RECENT_DATE,
                "oversold",
                "000001.SZ",
                "平安银行",
                10.0,
                2.0,
                "银行",
                1000000,
                10000000,
                1.5,
                5.0,
                0.5,
                1.0,
                2.0,
                1000000000.0,
                500000000.0,
                12.0,
                30.0,
                80.0,
                5.0,
                8.0,
                85,
                "理由",
                "思考",
                None,
            ),
        ]
        await screener_dao.save_screening_results(records)

        history = await screener_dao.get_screening_history()
        record_id = history["id"].iloc[0]
        assert history["review_status"].iloc[0] == REVIEW_STATUS_PENDING

        await screener_dao.update_prediction_result(record_id, 5.0, "WIN", t1_price=10.5)

        history_updated = await screener_dao.get_screening_history()
        assert history_updated["review_status"].iloc[0] == REVIEW_STATUS_T1_DONE
        assert history_updated["t1_price"].iloc[0] == 10.5

    async def test_save_screening_results_replay_preserves_review_status(self, screener_dao, clean_db):
        """D03-F05: 同四键重放保留已推进的复盘进度；新 run_id 仍独立新增 PENDING 行。"""
        from data.constants import REVIEW_STATUS_PENDING, REVIEW_STATUS_T1_DONE

        base = {
            "run_id": "RUN_REPLAY",
            "trade_date": _RECENT_DATE,
            "strategy_name": "oversold",
            "ts_code": "000001.SZ",
            "name": "平安银行",
            "close": 10.0,
            "ai_score": 85,
        }
        await screener_dao.save_screening_results([dict(base)])
        history = await screener_dao.get_screening_history(strategy_name="oversold")
        record_id = int(history["id"].iloc[0])
        assert history["review_status"].iloc[0] == REVIEW_STATUS_PENDING

        await screener_dao.update_prediction_result(record_id, 5.0, "WIN", t1_price=10.5)
        advanced = await screener_dao.get_screening_history(strategy_name="oversold")
        assert advanced["review_status"].iloc[0] == REVIEW_STATUS_T1_DONE

        # 同四键重放：不得把 T1_DONE 打回 PENDING，也不得覆盖已回填的 computed 列
        await screener_dao.save_screening_results([dict(base)])
        replayed = await screener_dao.get_screening_history(strategy_name="oversold")
        assert len(replayed) == 1
        assert replayed["review_status"].iloc[0] == REVIEW_STATUS_T1_DONE
        assert float(replayed["t1_price"].iloc[0]) == 10.5

        # T1_DONE 且 T+5 未回填的记录重放后仍在 T+5 候选池
        horizon = await screener_dao.get_unfilled_horizon_predictions()
        assert [int(r["id"]) for r in horizon] == [record_id]

        # 新 run_id 新增独立 PENDING 行，不覆盖旧 run
        await screener_dao.save_screening_results([{**base, "run_id": "RUN_REPLAY_2"}])
        final = await screener_dao.get_screening_history(strategy_name="oversold")
        assert len(final) == 2
        status_by_run = dict(zip(final["run_id"], final["review_status"], strict=True))
        assert status_by_run == {"RUN_REPLAY": REVIEW_STATUS_T1_DONE, "RUN_REPLAY_2": REVIEW_STATUS_PENDING}

    async def test_update_prediction_result_sets_completed_with_t5_metrics(self, screener_dao, clean_db):
        """T+5 指标就绪后应落库并推进到 COMPLETED"""
        from data.constants import REVIEW_STATUS_COMPLETED

        records = [
            (
                "RUN001",
                _RECENT_DATE,
                "oversold",
                "000001.SZ",
                "平安银行",
                10.0,
                2.0,
                "银行",
                1000000,
                10000000,
                1.5,
                5.0,
                0.5,
                1.0,
                2.0,
                1000000000.0,
                500000000.0,
                12.0,
                30.0,
                80.0,
                5.0,
                8.0,
                85,
                "理由",
                "思考",
                None,
            ),
        ]
        await screener_dao.save_screening_results(records)

        history = await screener_dao.get_screening_history()
        record_id = history["id"].iloc[0]

        await screener_dao.update_prediction_result(
            record_id,
            5.0,
            "WIN",
            t1_price=10.5,
            t5_pct=12.0,
            t5_price=11.2,
            index_pct=1.4,
            alpha=3.6,
        )

        history_updated = await screener_dao.get_screening_history()
        assert history_updated["review_status"].iloc[0] == REVIEW_STATUS_COMPLETED
        assert float(history_updated["t5_price"].iloc[0]) == 11.2
        assert float(history_updated["t5_pct"].iloc[0]) == 12.0
        assert float(history_updated["index_pct"].iloc[0]) == 1.4
        assert float(history_updated["alpha"].iloc[0]) == 3.6

    async def test_get_pending_reviews_filters_by_review_status(self, screener_dao, clean_db):
        """get_pending_reviews 应返回未完成复盘的记录并排除 COMPLETED"""

        records_pending = [
            (
                "RUN001",
                _RECENT_DATE,
                "oversold",
                "000001.SZ",
                "平安银行",
                10.0,
                2.0,
                "银行",
                1000000,
                10000000,
                1.5,
                5.0,
                0.5,
                1.0,
                2.0,
                1000000000.0,
                500000000.0,
                12.0,
                30.0,
                80.0,
                5.0,
                8.0,
                85,
                "理由",
                "思考",
                None,
            ),
        ]
        await screener_dao.save_screening_results(records_pending)

        records_t1_done = [
            (
                "RUN002",
                _RECENT_DATE,
                "oversold",
                "000002.SZ",
                "万科A",
                15.0,
                3.0,
                "房地产",
                2000000,
                20000000,
                2.0,
                6.0,
                0.6,
                1.5,
                2.5,
                2000000000.0,
                1000000000.0,
                15.0,
                35.0,
                75.0,
                6.0,
                9.0,
                80,
                "理由2",
                "思考2",
                None,
            ),
        ]
        await screener_dao.save_screening_results(records_t1_done)

        records_completed = [
            (
                "RUN003",
                _RECENT_DATE,
                "oversold",
                "000003.SZ",
                "招商银行",
                18.0,
                1.5,
                "银行",
                1500000,
                15000000,
                1.8,
                5.8,
                0.7,
                1.4,
                2.2,
                1500000000.0,
                700000000.0,
                14.0,
                32.0,
                70.0,
                4.5,
                7.5,
                82,
                "理由3",
                "思考3",
                None,
            ),
        ]
        await screener_dao.save_screening_results(records_completed)

        history = await screener_dao.get_screening_history()
        t1_done_id = history[history["ts_code"] == "000002.SZ"]["id"].iloc[0]
        completed_id = history[history["ts_code"] == "000003.SZ"]["id"].iloc[0]
        await screener_dao.update_prediction_result(t1_done_id, 3.0, "LOSS", t1_price=15.4)
        await screener_dao.update_prediction_result(
            completed_id,
            4.0,
            "WIN",
            t1_price=18.5,
            t5_pct=9.0,
            t5_price=19.2,
            index_pct=1.0,
            alpha=3.0,
        )

        pending = await screener_dao.get_pending_reviews()
        pending_codes = [r["ts_code"] for r in pending]
        assert "000001.SZ" in pending_codes
        assert "000002.SZ" in pending_codes
        assert "000003.SZ" not in pending_codes

    async def test_get_screening_data_complex_join(self, screener_dao, clean_db, setup_stock_data):
        """测试复杂 JOIN 查询获取筛选数据"""
        result = await screener_dao.get_screening_data(trade_date=_RECENT_DATE)

        assert not result.empty
        assert result["ts_code"].iloc[0] == "000001.SZ"
        assert result["close"].iloc[0] == 10.0
        assert result["pe_ttm"].iloc[0] == 5.0
        assert result["roe"].iloc[0] == 12.0

    async def test_get_screening_data_sw_industry_override(
        self, screener_dao, clean_db, setup_stock_data, test_engine: AsyncEngine
    ):
        """DAT-08③：验证单日选股 SQL 将申万二级行业拆分为独立列。

        setup_stock_data 已注入 stock_basic.industry='银行'，此处追加
        sw_industry_member.sw_l2_name='银行II'，验证 industry_sw_l2='银行II'
        且 industry_tushare 保留 Tushare 原始值 '银行'，不再 COALESCE 混列。
        单元测试 test_screener_dao.py 仅做 SQL 字符串断言，本测试验证实际查询语义。
        """
        async with test_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO sw_industry_member "
                    "(ts_code, l3_code, in_date, l1_code, l1_name, l2_code, l2_name, l3_name, name, out_date, is_new) "
                    "VALUES ('000001.SZ', '801711.SI', '2015-01-01', "
                    "'801710.SI', '银行', '801711.SI', '银行II', '银行II', '平安银行', NULL, 'Y')"
                )
            )

        result = await screener_dao.get_screening_data(trade_date=_RECENT_DATE)
        assert not result.empty
        assert result["ts_code"].iloc[0] == "000001.SZ"
        # 拆列语义：industry_sw_l2 取申万二级，industry_tushare 保留 Tushare 原始值
        assert result["industry_sw_l2"].iloc[0] == "银行II"
        assert result["industry_tushare"].iloc[0] == "银行"

    async def test_save_screening_results_column_order(self, screener_dao, clean_db):
        """验证动态列推导与 tuple 顺序一致，防止列错位"""
        from data.persistence.models import ScreeningHistory, get_model_columns

        # computed 列由 get_model_columns 自动排除；review_status 首次插入由 server_default 置 PENDING
        all_cols = get_model_columns(
            ScreeningHistory,
            exclude={"id", "updated_at", "created_at"},
        )
        expected_order = [
            "run_id",
            "trade_date",
            "strategy_name",
            "ts_code",
            "name",
            "close",
            "pct_chg",
            "industry",
            "vol",
            "amount",
            "turnover_rate",
            "pe_ttm",
            "pb",
            "ps_ttm",
            "dv_ttm",
            "total_mv",
            "circ_mv",
            "roe",
            "grossprofit_margin",
            "debt_to_assets",
            "or_yoy",
            "netprofit_yoy",
            "ai_score",
            "ai_reason",
            "conclusion_label",
            "review_status",
            "params_snapshot",
            "exec_warnings",
            "filter_attribution",
            "execution_metadata",
            "block_amount_wan",
            "block_vol_wanshare",
            # D3-01：显式 AI 状态（analyzed/rejected）追加在业务列末尾，保持既有 tuple
            # 位置契约不被中间插入破坏。
            "ai_status",
        ]
        assert all_cols == expected_order, f"Column order mismatch: {all_cols}"

        records = [
            (
                "RUN001",
                _RECENT_DATE,
                "oversold",
                "000001.SZ",
                "平安银行",
                10.0,
                2.0,
                "银行",
                1000000,
                10000000,
                1.5,
                5.0,
                0.5,
                1.0,
                2.0,
                1000000000.0,
                500000000.0,
                12.0,
                30.0,
                80.0,
                5.0,
                8.0,
                85,
                "AI推荐理由",
                # MAJOR-01: 未提供结论标签 → SQL NULL（R21：缺失不伪装）
                None,
                None,
                None,
                # CRITICAL-02: 未提供执行上下文 → 三列落库 SQL NULL（R21：缺失不伪装）
                None,
                None,
                None,
            ),
        ]
        await screener_dao.save_screening_results(records)

        # R4：SQL 为固定字面量（列清单由 ORM 派生但不做运行时拼接），读全列后按列名精确断言
        result = await screener_dao._read_db(
            "SELECT * FROM screening_history WHERE strategy_name=$1",
            ["oversold"],
        )
        assert not result.empty
        assert result["name"].iloc[0] == "平安银行"
        assert result["close"].iloc[0] == 10.0
        assert result["industry"].iloc[0] == "银行"
        assert result["ai_score"].iloc[0] == 85
        assert result["ai_reason"].iloc[0] == "AI推荐理由"

    async def test_get_fundamental_screening_data_includes_suspended(self, screener_dao, clean_db, setup_stock_data):
        """基本面筛选数据应包含无行情/停牌股票，且包含is_tradable列"""
        result = await screener_dao.get_fundamental_screening_data(trade_date=_RECENT_DATE)

        assert not result.empty
        ts_codes = set(result["ts_code"].tolist())
        assert "000001.SZ" in ts_codes
        assert "000002.SZ" in ts_codes
        assert "is_tradable" in result.columns

    async def test_get_screening_data_gpm_prev_is_year_on_year_baseline(
        self, screener_dao, clean_db, test_engine: AsyncEngine
    ):
        """MINOR-03: gpm_prev 必须取「上年同期」（end_date 月日相同、年份 -1）。

        造数：最新报告期为 2025-03-31（一季报，毛利率 35.0），次新期为 2024-12-31
        （年报，毛利率 33.0），上年同期 2024-03-31 毛利率 41.0。旧口径（次新期）
        会返回 33.0，新口径必须返回 41.0。
        """
        async with test_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date) "
                    "VALUES ('600519.SH', '600519', '贵州茅台', '白酒', 'L', '2020-01-01')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO daily_quotes (ts_code, trade_date, close, pct_chg, vol, amount) "
                    "VALUES ('600519.SH', :d, 100.0, 1.0, 1000, 10000)"
                ),
                {"d": date(2025, 5, 6)},
            )
            for end_date, ann_date, gpm in (
                (date(2024, 3, 31), date(2024, 4, 25), 41.0),
                (date(2024, 6, 30), date(2024, 8, 25), 40.0),
                (date(2024, 9, 30), date(2024, 10, 25), 39.0),
                (date(2024, 12, 31), date(2025, 4, 25), 33.0),
                (date(2025, 3, 31), date(2025, 4, 28), 35.0),
            ):
                await conn.execute(
                    text(
                        "INSERT INTO financial_reports "
                        "(ts_code, end_date, ann_date, roe, grossprofit_margin, debt_to_assets) "
                        "VALUES ('600519.SH', :end_date, :ann_date, 15.0, :gpm, 20.0)"
                    ),
                    {"end_date": end_date, "ann_date": ann_date, "gpm": gpm},
                )

        result = await screener_dao.get_screening_data(trade_date="20250506")
        row = result[result["ts_code"] == "600519.SH"]
        assert len(row) == 1
        assert row["grossprofit_margin"].iloc[0] == 35.0
        assert row["gpm_prev"].iloc[0] == 41.0

    async def test_get_field_completeness(self, quote_dao, clean_db, setup_stock_data):
        """字段级基本面完整度查询"""
        result = await quote_dao.get_field_completeness(trade_date=_RECENT_DATE)

        assert isinstance(result, dict)
        assert "roe" in result
        assert result["roe"] > 0
        assert "pe_ttm" in result
        assert result["pe_ttm"] > 0
        assert "or_yoy" in result
        assert result["or_yoy"] == 0.0

    async def test_get_screening_data_pit_includes_recently_delisted(
        self, screener_dao, clean_db, test_engine: AsyncEngine
    ):
        """DAT-01: 单日选股 PIT 存活判定 — 已退市但 delist_date 晚于 as_of 的股票在 as_of 时可见。

        修复前 WHERE b.list_status='L' 硬编码会整行滤掉 list_status='D' 的股票，
        即使其退市日晚于回测日（生存者偏差）；PIT 守卫因此成为死代码。
        """
        async with test_engine.begin() as conn:
            # 2020-01-01 上市、2023-06-30 退市的股票
            await conn.execute(
                text(
                    "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date, delist_date) "
                    "VALUES ('600000.SH', '600000', '退市股', '银行', 'D', '2020-01-01', '2023-06-30')"
                )
            )
            # 对照组：始终在市股票，保证退市日后查询结果非空，断言"排除退市股"而非"整日无数据"
            await conn.execute(
                text(
                    "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date, delist_date) "
                    "VALUES ('000002.SZ', '000002', '在市股', '房地产', 'L', '2020-01-01', NULL)"
                )
            )
            # require_close=True 需要查询日当天的 close 数据
            # （600000.SH 仅退市前一日；000002.SZ 两日都在市）
            for d, code in (
                (date(2023, 1, 5), "600000.SH"),
                (date(2023, 1, 5), "000002.SZ"),
                (date(2024, 1, 5), "000002.SZ"),
            ):
                await conn.execute(
                    text(
                        "INSERT INTO daily_quotes (ts_code, trade_date, close, pct_chg, vol, amount) "
                        "VALUES (:code, :d, 12.0, 1.0, 500000, 5000000)"
                    ),
                    {"code": code, "d": d},
                )

        # 退市日前（2023-01-05 < delist_date=2023-06-30）→ PIT 存活，应包含
        result_before = await screener_dao.get_screening_data(trade_date="20230105")
        assert not result_before.empty
        assert "600000.SH" in set(result_before["ts_code"].tolist())

        # 退市日后（2024-01-05 > delist_date=2023-06-30）→ PIT 已退市，应排除（对照组在市股仍包含）
        result_after = await screener_dao.get_screening_data(trade_date="20240105")
        assert not result_after.empty
        assert "600000.SH" not in set(result_after["ts_code"].tolist())
        assert "000002.SZ" in set(result_after["ts_code"].tolist())

    async def test_get_screening_data_range_pit(self, screener_dao, clean_db, test_engine: AsyncEngine):
        """DAT-01: 区间选股 PIT 存活判定 — 区间内退市前日期包含、退市后日期不包含。"""
        async with test_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date, delist_date) "
                    "VALUES ('600000.SH', '600000', '退市股', '银行', 'D', '2020-01-01', '2023-06-30')"
                )
            )
            # 对照组：始终在市股票，保证退市后交易日查询结果非空
            await conn.execute(
                text(
                    "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date, delist_date) "
                    "VALUES ('000002.SZ', '000002', '在市股', '房地产', 'L', '2020-01-01', NULL)"
                )
            )
            # 区间查询依赖 trade_cal 的 is_open=1 交易日（setup_stock_data 未插 trade_cal，须补插）
            for d in (date(2023, 1, 5), date(2024, 1, 5)):
                await conn.execute(
                    text("INSERT INTO trade_cal (cal_date, exchange, is_open) VALUES (:d, 'SSE', 1)"),
                    {"d": d},
                )
            # require_close=True 需要查询日当天的 close 数据
            # （600000.SH 仅退市前一日；000002.SZ 两日都在市）
            for d, code in (
                (date(2023, 1, 5), "600000.SH"),
                (date(2023, 1, 5), "000002.SZ"),
                (date(2024, 1, 5), "000002.SZ"),
            ):
                await conn.execute(
                    text(
                        "INSERT INTO daily_quotes (ts_code, trade_date, close, pct_chg, vol, amount) "
                        "VALUES (:code, :d, 12.0, 1.0, 500000, 5000000)"
                    ),
                    {"code": code, "d": d},
                )

        # 区间覆盖退市前（2023-01-05）与退市后（2024-01-05）
        result = await screener_dao.get_screening_data_range("20230101", "20240131")
        assert not result.empty
        # 退市前交易日 → PIT 存活，包含该股票
        rows_before = result[result["trade_date"] == date(2023, 1, 5)]
        assert not rows_before.empty
        assert "600000.SH" in set(rows_before["ts_code"].tolist())
        # 退市后交易日 → PIT 已退市，不包含该股票（对照组在市股仍包含）
        rows_after = result[result["trade_date"] == date(2024, 1, 5)]
        assert not rows_after.empty
        assert "600000.SH" not in set(rows_after["ts_code"].tolist())
        assert "000002.SZ" in set(rows_after["ts_code"].tolist())

    async def test_get_screening_data_no_param_excludes_delisted(
        self, screener_dao, clean_db, test_engine: AsyncEngine
    ):
        """DAT-01: 实盘无参路径 — 最近交易日 as_of 不包含已退市股票。

        get_screening_data() 无参时 as_of = MAX(daily_quotes.trade_date)（最近交易日）。
        退市股 delist_date < as_of → PIT 排除；对照组在市股仍包含。
        """
        async with test_engine.begin() as conn:
            # 2020-01-01 上市、2023-06-30 退市的股票
            await conn.execute(
                text(
                    "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date, delist_date) "
                    "VALUES ('600000.SH', '600000', '退市股', '银行', 'D', '2020-01-01', '2023-06-30')"
                )
            )
            # 对照组：始终在市股票，保证最近交易日查询结果非空
            await conn.execute(
                text(
                    "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date, delist_date) "
                    "VALUES ('000002.SZ', '000002', '在市股', '房地产', 'L', '2020-01-01', NULL)"
                )
            )
            # 最近交易日 2024-01-05（晚于退市日）：仅在市股有行情
            await conn.execute(
                text(
                    "INSERT INTO daily_quotes (ts_code, trade_date, close, pct_chg, vol, amount) "
                    "VALUES ('000002.SZ', :d, 12.0, 1.0, 500000, 5000000)"
                ),
                {"d": date(2024, 1, 5)},
            )

        result = await screener_dao.get_screening_data()
        assert not result.empty
        assert "600000.SH" not in set(result["ts_code"].tolist())
        assert "000002.SZ" in set(result["ts_code"].tolist())


@pytest.mark.asyncio
class TestHolderDao:
    """测试 HolderDao 业务方法"""

    async def test_save_holder_number(self, holder_dao, clean_db):
        """保存股东人数（仅一条记录时change/ratio为NULL）"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "end_date": _RECENT_DATE_MINUS_90_STR,
                    "ann_date": _RECENT_DATE_STR,
                    "holder_num": 100000,
                }
            ]
        )

        saved = await holder_dao.save_holder_number(df)
        assert saved == 1

        result = await holder_dao.get_stk_holdernumber("000001.SZ")
        assert len(result) == 1
        assert pd.isna(result["holder_num_change"].iloc[0])
        assert pd.isna(result["holder_num_ratio"].iloc[0])

    async def test_save_top10_holders(self, holder_dao, clean_db):
        """保存前十大股东"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "end_date": _RECENT_DATE_MINUS_90_STR,
                    "ann_date": _RECENT_DATE_STR,
                    "holder_name": "中国平安保险",
                    "hold_amount": 1000000000,
                    "hold_ratio": 10.0,
                    "holder_type": "公司",
                }
            ]
        )

        saved = await holder_dao.save_top10_holders(df)
        assert saved == 1

    async def test_holder_number_change_calculation(self, holder_dao, clean_db):
        """测试股东户数变化计算逻辑"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "end_date": "20230930",
                    "ann_date": "20231025",
                    "holder_num": 100000,
                },
                {
                    "ts_code": "000001.SZ",
                    "end_date": _RECENT_DATE_MINUS_90_STR,
                    "ann_date": _RECENT_DATE_STR,
                    "holder_num": 95000,
                },
                {
                    "ts_code": "000001.SZ",
                    "end_date": _RECENT_DATE_STR,
                    "ann_date": _RECENT_DATE_STR,
                    "holder_num": 90000,
                },
            ]
        )

        saved = await holder_dao.save_holder_number(df)
        assert saved == 3

        result = await holder_dao.get_stk_holdernumber("000001.SZ")
        assert len(result) == 3

        result = result.sort_values("end_date", ascending=True)

        assert result["holder_num_change"].iloc[0] is None or pd.isna(result["holder_num_change"].iloc[0])
        assert result["holder_num_change"].iloc[1] == -5000
        assert result["holder_num_change"].iloc[2] == -5000

        assert result["holder_num_ratio"].iloc[0] is None or pd.isna(result["holder_num_ratio"].iloc[0])
        assert abs(float(result["holder_num_ratio"].iloc[1]) - (-5.0)) < 0.01
        assert abs(float(result["holder_num_ratio"].iloc[2]) - (-5.26)) < 0.1

    async def test_holder_number_change_multi_stock(self, holder_dao, clean_db):
        """测试多股票股东户数变化计算互不干扰"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "end_date": "20230930",
                    "ann_date": "20231025",
                    "holder_num": 100000,
                },
                {
                    "ts_code": "000001.SZ",
                    "end_date": _RECENT_DATE_MINUS_90_STR,
                    "ann_date": _RECENT_DATE_STR,
                    "holder_num": 90000,
                },
                {
                    "ts_code": "000002.SZ",
                    "end_date": "20230930",
                    "ann_date": "20231025",
                    "holder_num": 50000,
                },
                {
                    "ts_code": "000002.SZ",
                    "end_date": _RECENT_DATE_MINUS_90_STR,
                    "ann_date": _RECENT_DATE_STR,
                    "holder_num": 60000,
                },
            ]
        )

        saved = await holder_dao.save_holder_number(df)
        assert saved == 4

        result_1 = await holder_dao.get_stk_holdernumber("000001.SZ")
        result_1 = result_1.sort_values("end_date", ascending=True)
        assert result_1["holder_num_change"].iloc[1] == -10000
        assert abs(float(result_1["holder_num_ratio"].iloc[1]) - (-10.0)) < 0.01

        result_2 = await holder_dao.get_stk_holdernumber("000002.SZ")
        result_2 = result_2.sort_values("end_date", ascending=True)
        assert result_2["holder_num_change"].iloc[1] == 10000
        assert abs(float(result_2["holder_num_ratio"].iloc[1]) - 20.0) < 0.01

    async def test_holder_number_change_incremental_update(self, holder_dao, clean_db):
        """测试增量更新时历史数据的变化率被正确重算"""
        df1 = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "end_date": "20230930",
                    "ann_date": "20231025",
                    "holder_num": 100000,
                },
            ]
        )
        await holder_dao.save_holder_number(df1)

        result = await holder_dao.get_stk_holdernumber("000001.SZ")
        assert len(result) == 1
        assert pd.isna(result["holder_num_change"].iloc[0])
        assert pd.isna(result["holder_num_ratio"].iloc[0])

        df2 = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "end_date": _RECENT_DATE_MINUS_90_STR,
                    "ann_date": _RECENT_DATE_STR,
                    "holder_num": 90000,
                },
            ]
        )
        await holder_dao.save_holder_number(df2)

        result = await holder_dao.get_stk_holdernumber("000001.SZ")
        result = result.sort_values("end_date", ascending=True)
        assert len(result) == 2
        assert pd.isna(result["holder_num_change"].iloc[0])
        assert result["holder_num_change"].iloc[1] == -10000
        assert abs(float(result["holder_num_ratio"].iloc[1]) - (-10.0)) < 0.01


@pytest.mark.asyncio
class TestMacroDao:
    """测试 MacroDao 业务方法"""

    async def test_save_and_get_macro_economy(self, macro_dao, clean_db):
        """保存并查询宏观经济数据"""
        df = pd.DataFrame(
            [
                {
                    "period": _RECENT_DATE_MINUS_90,
                    "m2": 3000000.0,
                    "m2_yoy": 8.0,
                    "m1": 1000000.0,
                    "m1_yoy": 5.0,
                    "m0": 500000.0,
                    "m0_yoy": 3.0,
                    "cpi": 0.5,
                    "ppi": -1.0,
                }
            ]
        )

        saved = await macro_dao.save_macro_economy(df)
        assert saved == 1

        result = await macro_dao.get_macro_latest_date()
        assert result == (_TODAY - timedelta(days=91))

    async def test_save_shibor_daily(self, macro_dao, clean_db):
        """保存 Shibor 利率"""
        # R17（迁移 0015）：列名 record_date/on_rate/week_1/... 均非保留字，属性名与列名一致
        df = pd.DataFrame(
            [
                {
                    "record_date": _RECENT_DATE,
                    "on_rate": 1.5,
                    "week_1": 1.8,
                    "week_2": 2.0,
                    "month_1": 2.2,
                    "month_3": 2.5,
                    "month_6": 2.7,
                    "month_9": 2.8,
                    "year_1": 2.9,
                }
            ]
        )

        saved = await macro_dao.save_shibor_daily(df)
        assert saved == 1

        result = await macro_dao.get_shibor_latest_date()
        assert result == (_TODAY - timedelta(days=1))


@pytest.mark.asyncio
class TestSyncDao:
    """测试 SyncDao 业务方法"""

    async def test_update_and_get_sync_status(self, sync_dao, clean_db):
        """更新并获取同步状态"""
        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=5000,
            status="success",
        )

        result = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result is not None
        assert result["table_name"] == "daily_quotes"
        assert result["record_count"] == 5000

    async def test_sync_status_upsert(self, sync_dao, clean_db):
        """同步状态更新"""
        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE_MINUS_2,
            record_count=4000,
            status="success",
        )

        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=5000,
            status="success",
        )

        result = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result["record_count"] == 5000

    async def test_sync_status_monotonic_date_protection(self, sync_dao, clean_db):
        """last_data_date 单调递增保护：旧日期不应覆盖新日期"""
        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=5000,
            status="success",
        )

        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE_MINUS_90,
            record_count=3000,
            status="success",
        )

        result = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result["last_data_date"] == _RECENT_DATE
        assert result["record_count"] == 5000

    async def test_sync_status_same_date_updates_count(self, sync_dao, clean_db):
        """同日重跑：last_data_date 不变，record_count 应更新"""
        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=5000,
            status="success",
        )

        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=5500,
            status="success",
        )

        result = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result["last_data_date"] == _RECENT_DATE
        assert result["record_count"] == 5500

    async def test_sync_status_null_recovery(self, sync_dao, clean_db):
        """last_data_date 为 NULL 时，新日期应能正常写入（COALESCE 保护）"""
        await sync_dao._write_db(
            'INSERT INTO sync_status ("table_name","last_sync_date","last_data_date","record_count","status","updated_at") '
            "VALUES ($1, $2, NULL, NULL, 'error', $3)",
            (
                "daily_quotes",
                _RECENT_DATE_MINUS_2,
                datetime.datetime.combine(_RECENT_DATE_MINUS_2, datetime.time()),
            ),
        )

        result_before = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result_before["last_data_date"] is pd.NaT or result_before["last_data_date"] is None

        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=5000,
            status="success",
        )

        result_after = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result_after["last_data_date"] == _RECENT_DATE
        assert result_after["record_count"] == 5000
        assert result_after["status"] == "success"

    async def test_sync_status_error_does_not_overwrite_success(self, sync_dao, clean_db):
        """失败状态写入时，last_data_date 和 record_count 应保留上次成功的值"""
        await sync_dao.update_sync_status(
            table_name="daily_indicators",
            last_data_date=_RECENT_DATE,
            record_count=5000,
            status="success",
        )

        await sync_dao.update_sync_status(
            table_name="daily_indicators",
            last_data_date=_TODAY,
            record_count=0,
            status="permission_denied",
        )

        result = await sync_dao.get_sync_status(table_name="daily_indicators")
        assert result["last_data_date"] == _RECENT_DATE
        assert result["record_count"] == 5000
        assert result["status"] == "permission_denied"

    async def test_sync_status_error_on_null_keeps_null_date(self, sync_dao, clean_db):
        """DB 中 last_data_date 为 NULL 时，失败状态不应推进日期"""
        await sync_dao._write_db(
            'INSERT INTO sync_status ("table_name","last_sync_date","last_data_date","record_count","status","updated_at") '
            "VALUES ($1, $2, NULL, NULL, 'error', $3)",
            (
                "moneyflow_daily",
                _RECENT_DATE_MINUS_2,
                datetime.datetime.combine(_RECENT_DATE_MINUS_2, datetime.time()),
            ),
        )

        await sync_dao.update_sync_status(
            table_name="moneyflow_daily",
            last_data_date=_TODAY,
            record_count=0,
            status="permission_denied",
        )

        result = await sync_dao.get_sync_status(table_name="moneyflow_daily")
        assert result["last_data_date"] is pd.NaT or result["last_data_date"] is None
        assert result["status"] == "permission_denied"

    async def test_get_all_sync_status(self, sync_dao, clean_db):
        """获取所有同步状态"""
        await sync_dao.update_sync_status("daily_quotes", _RECENT_DATE, 5000)
        await sync_dao.update_sync_status("stock_basic", _RECENT_DATE, 5000)

        result = await sync_dao.get_sync_status()
        assert not result.empty
        assert len(result) == 2

    async def test_stock_sync_status(self, sync_dao, clean_db):
        """测试股票同步状态"""
        await sync_dao.mark_stock_step4_completed("000001.SZ", sync_version=1)
        await sync_dao.mark_stock_step4_completed("000002.SZ", sync_version=1)

        completed = await sync_dao.get_completed_step4_stocks(sync_version=1)
        assert "000001.SZ" in completed
        assert "000002.SZ" in completed

        await sync_dao.clear_step4_sync_status()
        completed = await sync_dao.get_completed_step4_stocks(sync_version=1)
        assert len(completed) == 0

    async def test_sync_status_last_result_status_has_data(self, sync_dao, clean_db):
        """成功同步有数据时，last_result_status 应为 HAS_DATA"""
        from data.constants import SYNC_RESULT_HAS_DATA

        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=5000,
            status="success",
        )

        result = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result["last_result_status"] == SYNC_RESULT_HAS_DATA

    async def test_sync_status_last_result_status_empty(self, sync_dao, clean_db):
        """成功同步空数据时，last_result_status 应为 EMPTY"""
        from data.constants import SYNC_RESULT_EMPTY

        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=0,
            status="success",
        )

        result = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result["last_result_status"] == SYNC_RESULT_EMPTY

    async def test_sync_status_last_result_status_fetch_failed(self, sync_dao, clean_db):
        """获取失败时，last_result_status 应为 FETCH_FAILED"""
        from data.constants import SYNC_RESULT_FETCH_FAILED

        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=0,
            status="fetch_failed",
        )

        result = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result["last_result_status"] == SYNC_RESULT_FETCH_FAILED

    async def test_sync_status_last_result_status_save_failed(self, sync_dao, clean_db):
        """保存失败时，last_result_status 应为 SAVE_FAILED"""
        from data.constants import SYNC_RESULT_SAVE_FAILED

        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=0,
            status="save_failed",
        )

        result = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result["last_result_status"] == SYNC_RESULT_SAVE_FAILED

    async def test_sync_status_empty_status_does_not_advance_watermark(self, sync_dao, clean_db):
        """D2-02: empty（收盘前未出数/无权限空返回）不得推进 last_data_date 或覆写历史 record_count。"""
        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_RECENT_DATE,
            record_count=5000,
            status="success",
        )

        await sync_dao.update_sync_status(
            table_name="daily_quotes",
            last_data_date=_TODAY,
            record_count=0,
            status="empty",
        )

        result = await sync_dao.get_sync_status(table_name="daily_quotes")
        assert result["last_data_date"] == _RECENT_DATE
        assert result["record_count"] == 5000
        assert result["status"] == "empty"
        assert result["last_sync_date"] == _TODAY

    async def test_sync_status_failed_first_insert_has_null_watermark(self, sync_dao, clean_db):
        """D2-02: 非成功态首插只记最近尝试日，last_data_date 为 NULL。"""
        await sync_dao.update_sync_status(
            table_name="moneyflow_daily",
            last_data_date=_RECENT_DATE,
            record_count=0,
            status="fetch_failed",
        )

        result = await sync_dao.get_sync_status(table_name="moneyflow_daily")
        assert result["last_data_date"] is pd.NaT or result["last_data_date"] is None
        assert result["last_sync_date"] == _RECENT_DATE


class TestScreenerDaoDynamicCols:
    """Tests for ScreenerDao dynamic column reflection"""

    def test_sh_base_cols_excludes_thinking(self):
        """Verify SH_BASE_COLS dynamically reflects columns and excludes 'thinking'"""
        from data.persistence.daos.screener_dao import ScreenerDao

        dao = ScreenerDao.__new__(ScreenerDao)
        cols_str = dao.SH_BASE_COLS

        col_list = [c.strip() for c in cols_str.split(",")]

        assert "sh.thinking" not in col_list
        assert "sh.id" in col_list
        assert "sh.trade_date" in col_list
        assert "sh.ts_code" in col_list
        assert "sh.ai_score" in col_list
        assert "sh.prediction_result" in col_list

    def test_sh_full_cols_includes_thinking(self):
        """Verify SH_FULL_COLS includes 'thinking' via JOIN and 'params_snapshot'"""
        from data.persistence.daos.screener_dao import ScreenerDao

        dao = ScreenerDao.__new__(ScreenerDao)
        full_cols = dao.SH_FULL_COLS

        assert "st.thinking" in full_cols
        assert "sh.params_snapshot" in full_cols

    def test_sh_base_cols_matches_model(self):
        """Verify SH_BASE_COLS count matches ScreeningHistory columns minus excluded fields"""
        from data.persistence.daos.screener_dao import ScreenerDao
        from data.persistence.models import ScreeningHistory

        dao = ScreenerDao.__new__(ScreenerDao)
        col_list = [c.strip() for c in dao.SH_BASE_COLS.split(",")]

        # SH_BASE_COLS 直接从 __table__.columns 获取，包含 computed 列（用于 SELECT 查询）
        expected_cols = [
            c.name
            for c in ScreeningHistory.__table__.columns
            if c.name not in {"updated_at", "created_at", "params_snapshot"}
        ]
        assert len(col_list) == len(expected_cols)

    def test_sh_base_cols_cached(self):
        """Verify cached_property only computes once"""
        from data.persistence.daos.screener_dao import ScreenerDao

        dao = ScreenerDao.__new__(ScreenerDao)
        result1 = dao.SH_BASE_COLS
        result2 = dao.SH_BASE_COLS

        assert result1 is result2


@pytest.mark.asyncio
class TestSupplementaryAnnouncementOrdering:
    """DAT-03: 补充公告场景下，选股主路径与 AI 财务上下文必须取同一报告期（end_date 最新）。

    旧口径（ORDER BY ann_date DESC 优先）在补充公告（ann_date 更新为更晚）场景会
    选中更早报告期；本组测试在修复前必失败，用于捕获回归。
    """

    async def test_screening_and_financial_history_agree(
        self, screener_dao, financial_dao, clean_db, setup_supplementary_announcement
    ):
        """单日选股主路径与 AI 财务上下文返回同一报告期（Q3，end_date 最新）。"""
        # as_of=2024-11-20：Q1 更正（ann_date=11-15）比 Q3 首次公告（ann_date=10-28）更晚，
        # 旧口径会选中 Q1（roe=5.0）；正确口径（end_date DESC）选中 Q3（roe=12.0）。
        result = await screener_dao.get_screening_data("20241120")
        assert not result.empty
        assert float(result["roe"].iloc[0]) == 12.0

        batch = await financial_dao.get_financial_reports_history_batch(["000001.SZ"], as_of_date=date(2024, 11, 20))
        assert not batch.empty
        first = batch.iloc[0]
        assert first["end_date"] == date(2024, 9, 30)
        assert float(first["roe"]) == 12.0

    async def test_screening_range_supplementary_announcement(
        self, screener_dao, clean_db, setup_supplementary_announcement
    ):
        """区间选股模板同样按 end_date 口径取最新报告期（Q3）。"""
        result = await screener_dao.get_screening_data_range("20241101", "20241130")
        assert not result.empty
        row = result[result["trade_date"] == date(2024, 11, 20)]
        assert not row.empty
        assert float(row["roe"].iloc[0]) == 12.0

    async def test_get_field_completeness_supplementary_announcement(
        self, quote_dao, clean_db, test_engine: AsyncEngine
    ):
        """get_field_completeness 必须按 end_date 口径取最新报告期。

        A 股：Q3 roe 非空 + Q1 更正 roe=NULL（ann_date 更晚）；B 股：仅 Q1 roe=3.0。
        正确口径（end_date DESC）→ A 股计入 Q3 的 roe，roe 覆盖率 2/2=1.0；
        旧口径（ann_date DESC 优先）→ A 股选 Q1 更正行（roe=NULL），roe 覆盖率 1/2=0.5。
        """
        async with test_engine.begin() as conn:
            for code in ("000001.SZ", "000002.SZ"):
                await conn.execute(
                    text(
                        "INSERT INTO stock_basic (ts_code, symbol, name, industry, list_status, list_date) "
                        "VALUES (:code, :symbol, :name, '银行', 'L', '2020-01-01')"
                    ),
                    {"code": code, "symbol": code[:6], "name": code[:6]},
                )
            # A 股：Q3 roe 非空（首次公告）
            await conn.execute(
                text(
                    "INSERT INTO financial_reports (ts_code, end_date, ann_date, roe) "
                    "VALUES ('000001.SZ', :e, :a, 12.0)"
                ),
                {"e": date(2024, 9, 30), "a": date(2024, 10, 28)},
            )
            # A 股：Q1 更正 roe=NULL（补充公告，ann_date 更晚）
            await conn.execute(
                text(
                    "INSERT INTO financial_reports (ts_code, end_date, ann_date, roe) "
                    "VALUES ('000001.SZ', :e, :a, NULL)"
                ),
                {"e": date(2024, 3, 31), "a": date(2024, 11, 15)},
            )
            # B 股：仅 Q1 roe 非空
            await conn.execute(
                text(
                    "INSERT INTO financial_reports (ts_code, end_date, ann_date, roe) VALUES ('000002.SZ', :e, :a, 3.0)"
                ),
                {"e": date(2024, 3, 31), "a": date(2024, 11, 15)},
            )

        result = await quote_dao.get_field_completeness(trade_date=date(2024, 11, 20))
        assert result["roe"] == 1.0


@pytest.mark.asyncio
class TestGetStrategyReviewStats:
    """UX-05: get_strategy_review_stats 复盘聚合统计（四审 v5 口径）。"""

    @staticmethod
    async def _seed_reviews(test_engine: AsyncEngine, rows: list[dict]) -> None:
        async with test_engine.begin() as conn:
            for r in rows:
                await conn.execute(
                    text(
                        "INSERT INTO screening_history (run_id, trade_date, strategy_name, ts_code, "
                        " t1_pct, t5_pct, alpha, benchmark_code, prediction_result, review_status) "
                        "VALUES (:run, :td, :strat, :code, :t1, :t5, :alpha, :bm, :res, 'COMPLETED')"
                    ),
                    {
                        "run": r["run"],
                        "td": r["td"],
                        "strat": r["strat"],
                        "code": r["code"],
                        "t1": r["t1"],
                        "t5": r["t5"],
                        "alpha": r["alpha"],
                        "bm": r["bm"],
                        "res": r["res"],
                    },
                )

    async def test_daily_mean_independent_n_and_winrate(self, screener_dao, clean_db, test_engine: AsyncEngine):
        """日组合均值/指标独立 N/胜率计数（当前 schema 单快照聚合，四审 M4/M2）。

        覆盖去重（DISTINCT ON ... ORDER BY run_id DESC 取最新快照）针对迁移 0024 前
        旧唯一键 (run_id, ts_code) 遗留数据；当前 schema 唯一键 (trade_date,strategy_name,ts_code)
        已禁止同 key 多快照共存，故多快照去重路径由结构化单测守护（见 test_screener_dao.py）。
        """
        d0 = _RECENT_DATE  # today-1，窗口内
        await self._seed_reviews(
            test_engine,
            [
                # LIFE-03 覆盖语义：每个 (trade_date, strategy_name, ts_code) 仅一行（唯一约束保障）
                {
                    "run": "r_new",
                    "td": d0,
                    "strat": "sA",
                    "code": "000001.SZ",
                    "t1": 2.0,
                    "t5": 1.0,
                    "alpha": 1.0,
                    "bm": "sh000001",
                    "res": "WIN",
                },
                {
                    "run": "r1",
                    "td": d0,
                    "strat": "sA",
                    "code": "000002.SZ",
                    "t1": 3.0,
                    "t5": 2.0,
                    "alpha": -0.5,
                    "bm": "sh000001",
                    "res": "LOSS",
                },
                # sB 无基准：alpha NULL（指标独立 N：t1_n=1 但 alpha_n=0）
                {
                    "run": "r2",
                    "td": d0,
                    "strat": "sB",
                    "code": "000003.SZ",
                    "t1": 5.0,
                    "t5": 4.0,
                    "alpha": None,
                    "bm": None,
                    "res": None,
                },
            ],
        )

        result = await screener_dao.get_strategy_review_stats()
        assert not result.empty

        # 同 strategy/benchmark/trade_date 聚成一行
        sa = result[(result["strategy_name"] == "sA") & (result["benchmark_code"] == "sh000001")]
        assert len(sa) == 1
        row = sa.iloc[0]
        assert row["daily_cnt"] == 2
        assert float(row["t1_mean"]) == 2.5  # (2.0+3.0)/2
        assert row["t1_n"] == 2
        assert float(row["t5_mean"]) == 1.5  # (1.0+2.0)/2
        assert row["t5_n"] == 2
        assert float(row["alpha_mean"]) == 0.25  # (1.0 + -0.5)/2
        assert row["alpha_n"] == 2
        assert row["win_cnt"] == 1
        assert row["loss_cnt"] == 1

        # NULL 基准拆组：benchmark_code IS NULL，alpha 组独立 N 为 0（四审 M4/L3）
        sb = result[(result["strategy_name"] == "sB") & result["benchmark_code"].isna()]
        assert len(sb) == 1
        sb_row = sb.iloc[0]
        assert sb_row["daily_cnt"] == 1
        assert float(sb_row["t1_mean"]) == 5.0
        assert sb_row["t1_n"] == 1
        assert sb_row["alpha_n"] == 0
        assert pd.isna(sb_row["alpha_mean"])  # 空组均值 None/NaN
        assert sb_row["win_cnt"] == 0 and sb_row["loss_cnt"] == 0

    async def test_window_filter(self, screener_dao, clean_db, test_engine: AsyncEngine):
        """180 天窗口过滤：超 REVIEW_STATS_WINDOW_DAYS 天的行不纳入。"""
        d0 = _RECENT_DATE
        old = _TODAY - timedelta(days=REVIEW_STATS_WINDOW_DAYS + 10)
        await self._seed_reviews(
            test_engine,
            [
                {
                    "run": "r1",
                    "td": d0,
                    "strat": "sA",
                    "code": "000001.SZ",
                    "t1": 2.0,
                    "t5": 1.0,
                    "alpha": 1.0,
                    "bm": "sh000001",
                    "res": "WIN",
                },
                {
                    "run": "r2",
                    "td": old,
                    "strat": "sA",
                    "code": "000009.SZ",
                    "t1": 9.0,
                    "t5": 9.0,
                    "alpha": 8.0,
                    "bm": "sh000001",
                    "res": "WIN",
                },
            ],
        )

        result = await screener_dao.get_strategy_review_stats()
        assert not result.empty
        assert set(result["trade_date"]) == {d0}  # 仅窗口内 d0，超窗 old 被过滤


@pytest.mark.asyncio
class TestGetAiAttributionStats:
    """BIZ-04 第二层: get_ai_attribution_stats AI 结论快照回放归因（ADR-0009 口径）。"""

    @staticmethod
    async def _seed_reviews(test_engine: AsyncEngine, rows: list[dict]) -> None:
        async with test_engine.begin() as conn:
            for r in rows:
                await conn.execute(
                    text(
                        "INSERT INTO screening_history (run_id, trade_date, strategy_name, ts_code, "
                        " t1_pct, t5_pct, alpha, benchmark_code, prediction_result, ai_score, review_status) "
                        "VALUES (:run, :td, :strat, :code, :t1, :t5, :alpha, :bm, :res, :ai, 'COMPLETED')"
                    ),
                    {
                        "run": r["run"],
                        "td": r["td"],
                        "strat": r["strat"],
                        "code": r["code"],
                        "t1": r["t1"],
                        "t5": r["t5"],
                        "alpha": r["alpha"],
                        "bm": r["bm"],
                        "res": r["res"],
                        "ai": r.get("ai"),  # ai_score 代理口径: 非空=AI 组
                    },
                )

    async def test_has_ai_split_and_aggregation(self, screener_dao, clean_db, test_engine: AsyncEngine):
        """has_ai 拆分 + 日级聚合：ai_score 非空归 AI 组，NULL 归无 AI 组，指标独立 N/胜率正确。"""
        d0 = _RECENT_DATE
        await self._seed_reviews(
            test_engine,
            [
                # sA/sh000001: 2 只 AI 股 + 1 只无 AI 股（同 trade_date 拆两组）
                {
                    "run": "r1",
                    "td": d0,
                    "strat": "sA",
                    "code": "000001.SZ",
                    "t1": 2.0,
                    "t5": 1.0,
                    "alpha": 1.0,
                    "bm": "sh000001",
                    "res": "WIN",
                    "ai": 0.8,
                },
                {
                    "run": "r2",
                    "td": d0,
                    "strat": "sA",
                    "code": "000002.SZ",
                    "t1": 3.0,
                    "t5": 2.0,
                    "alpha": -0.5,
                    "bm": "sh000001",
                    "res": "LOSS",
                    "ai": 0.9,
                },
                {
                    "run": "r3",
                    "td": d0,
                    "strat": "sA",
                    "code": "000003.SZ",
                    "t1": 5.0,
                    "t5": 4.0,
                    "alpha": 2.0,
                    "bm": "sh000001",
                    "res": "WIN",
                    "ai": None,
                },
            ],
        )

        result = await screener_dao.get_ai_attribution_stats()
        assert not result.empty

        ai = result[(result["strategy_name"] == "sA") & (result["benchmark_code"] == "sh000001") & (result["has_ai"])]
        no_ai = result[
            (result["strategy_name"] == "sA") & (result["benchmark_code"] == "sh000001") & (~result["has_ai"])
        ]
        assert len(ai) == 1 and len(no_ai) == 1
        ai_row = ai.iloc[0]
        assert ai_row["daily_cnt"] == 2
        assert float(ai_row["t1_mean"]) == 2.5
        assert ai_row["t1_n"] == 2
        assert float(ai_row["alpha_mean"]) == 0.25  # (1.0 + -0.5)/2
        assert ai_row["win_cnt"] == 1 and ai_row["loss_cnt"] == 1
        no_ai_row = no_ai.iloc[0]
        assert no_ai_row["daily_cnt"] == 1
        assert float(no_ai_row["t1_mean"]) == 5.0
        assert no_ai_row["win_cnt"] == 1 and no_ai_row["loss_cnt"] == 0

    async def test_window_filter(self, screener_dao, clean_db, test_engine: AsyncEngine):
        """180 天窗口过滤：超窗行不进入归因样本。"""
        d0 = _RECENT_DATE
        old = _TODAY - timedelta(days=REVIEW_STATS_WINDOW_DAYS + 10)
        await self._seed_reviews(
            test_engine,
            [
                {
                    "run": "r1",
                    "td": d0,
                    "strat": "sA",
                    "code": "000001.SZ",
                    "t1": 2.0,
                    "t5": 1.0,
                    "alpha": 1.0,
                    "bm": "sh000001",
                    "res": "WIN",
                    "ai": 0.8,
                },
                {
                    "run": "r2",
                    "td": old,
                    "strat": "sA",
                    "code": "000009.SZ",
                    "t1": 9.0,
                    "t5": 9.0,
                    "alpha": 8.0,
                    "bm": "sh000001",
                    "res": "WIN",
                    "ai": 0.9,
                },
            ],
        )

        result = await screener_dao.get_ai_attribution_stats()
        assert not result.empty
        assert set(result["trade_date"]) == {d0}  # 仅窗口内 d0，超窗 old 被过滤
