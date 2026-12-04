# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import datetime
import sqlite3

import pytest
from unittest.mock import MagicMock, AsyncMock
import pandas as pd
from sqlalchemy.ext.asyncio import AsyncEngine

from data.persistence.daos.base_dao import EngineDisposedError
from data.persistence.daos.financial_dao import FinancialDao, _PLEDGE_PIT_LAG_DAYS

pytestmark = pytest.mark.unit


def _make_dao():
    dao = FinancialDao(MagicMock(spec=AsyncEngine))
    dao._save_upsert = AsyncMock(return_value=5)
    dao._read_db = AsyncMock(return_value=None)
    dao._write_db = AsyncMock(return_value=0)
    return dao


class TestSaveFinancialReports:
    @pytest.mark.asyncio
    async def test_save_none(self):
        dao = _make_dao()
        assert await dao.save_financial_reports(None) == 0

    @pytest.mark.asyncio
    async def test_save_empty(self):
        dao = _make_dao()
        assert await dao.save_financial_reports(pd.DataFrame()) == 0

    @pytest.mark.asyncio
    async def test_save_valid(self):
        dao = _make_dao()
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240630"]})
        result = await dao.save_financial_reports(df)
        assert result == 5
        dao._save_upsert.assert_called_once()


class TestGetCachedFinancialRecords:
    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        assert await dao.get_cached_financial_records() == set()

    @pytest.mark.asyncio
    async def test_empty_df(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_cached_financial_records() == set()

    @pytest.mark.asyncio
    async def test_with_period(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240630"],
                }
            )
        )
        result = await dao.get_cached_financial_records(period="20240630")
        assert ("000001.SZ", "20240630") in result

    @pytest.mark.asyncio
    async def test_without_period(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "end_date": ["20240630", "20240630"],
                }
            )
        )
        result = await dao.get_cached_financial_records()
        assert len(result) == 2


class TestGetLatestIndicators:
    @pytest.mark.asyncio
    async def test_no_trade_date_no_data(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_latest_indicators()
        assert result.empty

    @pytest.mark.asyncio
    async def test_no_trade_date_with_max(self):
        dao = _make_dao()
        call_count = 0

        async def mock_read(sql, params=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return pd.DataFrame({"max_td": ["20240615"]})
            return pd.DataFrame({"trade_date": ["20240615"], "ts_code": ["000001.SZ"]})

        dao._read_db = mock_read
        result = await dao.get_latest_indicators()
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_no_trade_date_max_is_none(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"max_td": [None]}))
        result = await dao.get_latest_indicators()
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_trade_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "trade_date": ["20240615"],
                    "ts_code": ["000001.SZ"],
                }
            )
        )
        result = await dao.get_latest_indicators(trade_date="20240615")
        assert len(result) == 1


class TestGetCachedIndicatorDates:
    @pytest.mark.asyncio
    async def test_none(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        assert await dao.get_cached_indicator_dates() == set()

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_cached_indicator_dates() == set()

    @pytest.mark.asyncio
    async def test_with_dates(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"trade_date": ["20240615", "20240614"]}))
        assert len(await dao.get_cached_indicator_dates()) == 2


class TestExtraSavers:
    @pytest.mark.asyncio
    async def test_save_fina_forecast_valid(self):
        dao = _make_dao()
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        assert await dao.save_fina_forecast(df) == 5

    @pytest.mark.asyncio
    async def test_save_fina_mainbz_valid(self):
        dao = _make_dao()
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        assert await dao.save_fina_mainbz(df) == 5

    @pytest.mark.asyncio
    async def test_save_fina_audit_valid(self):
        dao = _make_dao()
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        assert await dao.save_fina_audit(df) == 5

    @pytest.mark.asyncio
    async def test_save_pledge_stat_valid(self):
        dao = _make_dao()
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        assert await dao.save_pledge_stat(df) == 5

    @pytest.mark.asyncio
    async def test_save_repurchase_valid(self):
        dao = _make_dao()
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        assert await dao.save_repurchase(df) == 5

    @pytest.mark.asyncio
    async def test_save_dividend_valid(self):
        dao = _make_dao()
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        assert await dao.save_dividend(df) == 5


class TestGetFinancialReportsHistory:
    @pytest.mark.asyncio
    async def test_success(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240630"],
                }
            )
        )
        result = await dao.get_financial_reports_history("000001.SZ")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_financial_reports_history("000001.SZ")
        assert result.empty

    @pytest.mark.asyncio
    async def test_exception(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("db error"))
        result = await dao.get_financial_reports_history("000001.SZ")
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240630"],
                }
            )
        )
        result = await dao.get_financial_reports_history("000001.SZ", as_of_date="20240701")
        assert not result.empty
        call_args = dao._read_db.call_args
        sql = call_args[0][0]
        assert "ann_date <=" in sql
        assert call_args[0][1] == ("000001.SZ", datetime.date(2024, 7, 1), 8)

    @pytest.mark.asyncio
    async def test_without_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240630"],
                }
            )
        )
        result = await dao.get_financial_reports_history("000001.SZ", as_of_date=None)
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" not in sql


class TestGetFinancialReportsHistoryBatch:
    @pytest.mark.asyncio
    async def test_empty_codes(self):
        dao = _make_dao()
        result = await dao.get_financial_reports_history_batch([])
        assert result.empty

    @pytest.mark.asyncio
    async def test_success(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240630"],
                    "rn": [1],
                }
            )
        )
        result = await dao.get_financial_reports_history_batch(["000001.SZ"])
        assert "rn" not in result.columns

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_financial_reports_history_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_exception(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("db error"))
        result = await dao.get_financial_reports_history_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240630"],
                    "rn": [1],
                }
            )
        )
        result = await dao.get_financial_reports_history_batch(["000001.SZ"], as_of_date="20240701")
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_without_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240630"],
                    "rn": [1],
                }
            )
        )
        result = await dao.get_financial_reports_history_batch(["000001.SZ"], as_of_date=None)
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" not in sql


class TestGetFinaAuditBatch:
    @pytest.mark.asyncio
    async def test_empty_codes(self):
        dao = _make_dao()
        result = await dao.get_fina_audit_batch([])
        assert result.empty

    @pytest.mark.asyncio
    async def test_success(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "audit_result": ["标准无保留意见"],
                }
            )
        )
        result = await dao.get_fina_audit_batch(["000001.SZ"])
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_fina_audit_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_exception(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("db error"))
        result = await dao.get_fina_audit_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "audit_result": ["标准无保留意见"],
                }
            )
        )
        result = await dao.get_fina_audit_batch(["000001.SZ"], as_of_date="20240701")
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_without_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "audit_result": ["标准无保留意见"],
                }
            )
        )
        result = await dao.get_fina_audit_batch(["000001.SZ"], as_of_date=None)
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" not in sql


class TestGetDividendBatch:
    @pytest.mark.asyncio
    async def test_empty_codes(self):
        dao = _make_dao()
        result = await dao.get_dividend_batch([])
        assert result.empty

    @pytest.mark.asyncio
    async def test_success(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "cash_div": [0.5],
                }
            )
        )
        result = await dao.get_dividend_batch(["000001.SZ"])
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_dividend_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_exception(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("db error"))
        result = await dao.get_dividend_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "cash_div": [0.5],
                }
            )
        )
        result = await dao.get_dividend_batch(["000001.SZ"], as_of_date="20240701")
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_without_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "cash_div": [0.5],
                }
            )
        )
        result = await dao.get_dividend_batch(["000001.SZ"], as_of_date=None)
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" not in sql


class TestGetFinaForecastBatch:
    @pytest.mark.asyncio
    async def test_empty_codes(self):
        dao = _make_dao()
        result = await dao.get_fina_forecast_batch([])
        assert result.empty

    @pytest.mark.asyncio
    async def test_success(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["2024-09-30"],
                    "ann_date": ["2024-10-15"],
                    "type": ["预增"],
                    "p_change_min": [50.0],
                    "p_change_max": [70.0],
                    "net_profit_min": [None],
                    "net_profit_max": [None],
                }
            )
        )
        result = await dao.get_fina_forecast_batch(["000001.SZ"])
        assert len(result) == 1
        assert result.iloc[0]["type"] == "预增"

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_fina_forecast_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_exception(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("db error"))
        result = await dao.get_fina_forecast_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["2024-09-30"],
                    "ann_date": ["2024-10-15"],
                    "type": ["预增"],
                }
            )
        )
        result = await dao.get_fina_forecast_batch(["000001.SZ"], as_of_date="20241020")
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_without_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["2024-09-30"],
                    "ann_date": ["2024-10-15"],
                    "type": ["预增"],
                }
            )
        )
        result = await dao.get_fina_forecast_batch(["000001.SZ"], as_of_date=None)
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" not in sql


class TestGetPledgeStatBatch:
    @pytest.mark.asyncio
    async def test_empty_codes(self):
        dao = _make_dao()
        result = await dao.get_pledge_stat_batch([])
        assert result.empty

    @pytest.mark.asyncio
    async def test_success(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "pledge_ratio": [10.5],
                }
            )
        )
        result = await dao.get_pledge_stat_batch(["000001.SZ"])
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_pledge_stat_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_exception(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("db error"))
        result = await dao.get_pledge_stat_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "pledge_ratio": [10.5],
                }
            )
        )
        result = await dao.get_pledge_stat_batch(["000001.SZ"], as_of_date="20240701")
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert f"end_date + INTERVAL '{_PLEDGE_PIT_LAG_DAYS} days' <=" in sql

    @pytest.mark.asyncio
    async def test_without_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "pledge_ratio": [10.5],
                }
            )
        )
        result = await dao.get_pledge_stat_batch(["000001.SZ"], as_of_date=None)
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "end_date <=" not in sql
        assert "ann_date" not in sql


class TestGetFinaMainbz:
    @pytest.mark.asyncio
    async def test_success(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "bz_item": ["主营业务"],
                }
            )
        )
        result = await dao.get_fina_mainbz("000001.SZ")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_fina_mainbz("000001.SZ")
        assert result.empty

    @pytest.mark.asyncio
    async def test_exception(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("db error"))
        result = await dao.get_fina_mainbz("000001.SZ")
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "bz_item": ["主营业务"],
                }
            )
        )
        result = await dao.get_fina_mainbz("000001.SZ", as_of_date="20240701")
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_without_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "bz_item": ["主营业务"],
                }
            )
        )
        result = await dao.get_fina_mainbz("000001.SZ", as_of_date=None)
        assert not result.empty
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" not in sql

    @pytest.mark.asyncio
    async def test_order_by_bz_sales_nulls_last_both_branches(self):
        """D02-11: 两个分支的 ORDER BY 均须 NULLS LAST，避免 bz_sales IS NULL 行挤占 LIMIT 10。"""
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_fina_mainbz("000001.SZ", as_of_date="20240701")
        assert "ORDER BY bz_sales DESC NULLS LAST" in dao._read_db.call_args.args[0]
        await dao.get_fina_mainbz("000001.SZ", as_of_date=None)
        assert "ORDER BY bz_sales DESC NULLS LAST" in dao._read_db.call_args.args[0]

    @pytest.mark.asyncio
    async def test_limit_confined_to_latest_period(self):
        """最新期行数不足 LIMIT 10 时不得混入次新报告期行（与 batch 版 DENSE_RANK dr=1 语义对齐）。"""
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "bz_item": ["主营业务"],
                }
            )
        )
        await dao.get_fina_mainbz("000001.SZ")
        sql = dao._read_db.call_args[0][0]
        assert "DENSE_RANK() OVER (PARTITION BY ts_code ORDER BY end_date DESC)" in sql
        assert "sub.dr = 1" in sql
        await dao.get_fina_mainbz("000001.SZ", as_of_date="20240701")
        sql_as_of = dao._read_db.call_args[0][0]
        assert "DENSE_RANK() OVER (PARTITION BY ts_code ORDER BY end_date DESC)" in sql_as_of
        assert "sub.dr = 1" in sql_as_of


class TestGetFinaMainbzBatch:
    @pytest.mark.asyncio
    async def test_empty_codes(self):
        dao = _make_dao()
        result = await dao.get_fina_mainbz_batch([])
        assert result.empty

    @pytest.mark.asyncio
    async def test_success(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "bz_item": ["主营业务"],
                    "dr": [1],
                }
            )
        )
        result = await dao.get_fina_mainbz_batch(["000001.SZ"])
        assert "dr" not in result.columns

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_fina_mainbz_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_exception(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("db error"))
        result = await dao.get_fina_mainbz_batch(["000001.SZ"])
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "bz_item": ["主营业务"],
                    "dr": [1],
                }
            )
        )
        result = await dao.get_fina_mainbz_batch(["000001.SZ"], as_of_date="20240701")
        assert "dr" not in result.columns
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_without_as_of_date(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "bz_item": ["主营业务"],
                    "dr": [1],
                }
            )
        )
        result = await dao.get_fina_mainbz_batch(["000001.SZ"], as_of_date=None)
        assert "dr" not in result.columns
        sql = dao._read_db.call_args[0][0]
        assert "ann_date <=" not in sql

    @pytest.mark.asyncio
    async def test_order_by_bz_sales_nulls_last_both_branches(self):
        """D02-11: 两个分支的 ORDER BY 均须 NULLS LAST，避免下游 head(3) 被 NULL 行挤占。"""
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "dr": [1]}))
        await dao.get_fina_mainbz_batch(["000001.SZ"], as_of_date="20240701")
        assert "ORDER BY ts_code, bz_sales DESC NULLS LAST" in dao._read_db.call_args.args[0]
        await dao.get_fina_mainbz_batch(["000001.SZ"], as_of_date=None)
        assert "ORDER BY ts_code, bz_sales DESC NULLS LAST" in dao._read_db.call_args.args[0]


class TestFinaMainbzNullsLastOrdering:
    """D02-11: 用内存 SQLite 执行 DAO 实际产出的 SQL，验证 NULL 排最后（无 PG 时的最小替身）。

    注意：SQLite 对 ``DESC`` 的默认 NULL 顺序恰好是 NULLS LAST，与 PostgreSQL 的
    NULLS FIRST 相反，故直接执行无法区分修复前后。这里额外以 ``NULLS FIRST`` 显式模拟
    PG 默认语义，证明本用例在缺少 ``NULLS LAST`` 时能观察到 NULL 挤占首位。
    仅验证排序语义与窗口/LIMIT 组合效果，不替代 PG 集成测试。
    """

    @staticmethod
    def _bind(params) -> dict[str, object]:
        # SQLite 以 ``$N`` 命名参数绑定时用 ``{"N": value}``；date 转为 YYYYMMDD 文本比较。
        return {str(i + 1): p.strftime("%Y%m%d") if isinstance(p, datetime.date) else p for i, p in enumerate(params)}

    @staticmethod
    def _seed(conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE fina_mainbz ("
            "ts_code TEXT, end_date TEXT, ann_date TEXT, bz_item TEXT, "
            "bz_sales REAL, bz_profit REAL, bz_cost REAL, curr_type TEXT)"
        )
        null_row = (None, None, None, None, "CNY")
        rows = [
            ("000001.SZ", "20240630", "20240630", *null_row),
            ("000001.SZ", "20240630", "20240630", "B", 500.0, None, None, "CNY"),
            ("000001.SZ", "20240630", "20240630", "C", 0.0, None, None, "CNY"),
            ("000001.SZ", "20240630", "20240630", "D", -5.0, None, None, "CNY"),
            ("000001.SZ", "20240630", "20240630", "E", 300.0, None, None, "CNY"),
            # 次新报告期的大额营收不得混入（DENSE_RANK dr=1 过滤）
            ("000001.SZ", "20240331", "20240331", "OLD", 9999.0, None, None, "CNY"),
            ("000002.SZ", "20240630", "20240630", *null_row),
            ("000002.SZ", "20240630", "20240630", "F", 200.0, None, None, "CNY"),
        ]
        conn.executemany(
            "INSERT INTO fina_mainbz "
            "(ts_code, end_date, ann_date, bz_item, bz_sales, bz_profit, bz_cost, curr_type) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("as_of_date", ["20240701", None])
    async def test_single_stock_nulls_last(self, as_of_date):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_fina_mainbz("000001.SZ", as_of_date=as_of_date)
        sql, params = dao._read_db.call_args.args

        conn = sqlite3.connect(":memory:")
        try:
            self._seed(conn)
            sales = [row[4] for row in conn.execute(sql, self._bind(params)).fetchall()]
            # 模拟 PG 的 DESC 默认 NULLS FIRST：若排序缺 NULLS LAST，NULL 会挤占首位。
            pg_default_sql = sql.replace(" NULLS LAST", " NULLS FIRST")
            pg_default_sales = [row[4] for row in conn.execute(pg_default_sql, self._bind(params)).fetchall()]
        finally:
            conn.close()

        assert sales[0] == 500.0
        assert sales[-1] is None
        assert 9999.0 not in sales
        assert sales.index(300.0) < sales.index(0.0) < sales.index(-5.0)
        assert pg_default_sales[0] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("as_of_date", ["20240701", None])
    async def test_batch_nulls_last_per_ts_code(self, as_of_date):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_fina_mainbz_batch(["000001.SZ", "000002.SZ"], as_of_date=as_of_date)
        sql, params = dao._read_db.call_args.args

        conn = sqlite3.connect(":memory:")
        try:
            self._seed(conn)
            rows = conn.execute(sql, self._bind(params)).fetchall()
            pg_default_sql = sql.replace(" NULLS LAST", " NULLS FIRST")
            pg_default_rows = conn.execute(pg_default_sql, self._bind(params)).fetchall()
        finally:
            conn.close()

        by_code: dict[str, list[float | None]] = {}
        for row in rows:
            by_code.setdefault(row[0], []).append(row[4])
        assert by_code["000001.SZ"] == [500.0, 300.0, 0.0, -5.0, None]
        assert by_code["000002.SZ"] == [200.0, None]
        assert 9999.0 not in by_code["000001.SZ"]
        # 模拟 PG 默认 NULLS FIRST 时，每组首条均为 NULL，说明 NULLS LAST 是本用例的判别项。
        assert [row[4] for row in pg_default_rows if row[0] == "000001.SZ"][0] is None


class TestVerifyStockFinancialIntegrity:
    @pytest.mark.asyncio
    async def test_valid(self):
        dao = _make_dao()
        call_count = 0

        async def mock_read(sql, params=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return pd.DataFrame({"periods": [5]})
            return pd.DataFrame({"cnt": [10]})

        dao._read_db = mock_read
        result = await dao.verify_stock_financial_integrity("000001.SZ")
        assert result["valid"] is True
        assert result["periods"] == 5

    @pytest.mark.asyncio
    async def test_insufficient_periods(self):
        dao = _make_dao()
        call_count = 0

        async def mock_read(sql, params=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return pd.DataFrame({"periods": [2]})
            return pd.DataFrame({"cnt": [10]})

        dao._read_db = mock_read
        result = await dao.verify_stock_financial_integrity("000001.SZ", min_periods=4)
        assert result["valid"] is False
        assert "报告期不足" in result["reason"]

    @pytest.mark.asyncio
    async def test_zero_count(self):
        dao = _make_dao()
        call_count = 0

        async def mock_read(sql, params=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return pd.DataFrame({"periods": [5]})
            return pd.DataFrame({"cnt": [0]})

        dao._read_db = mock_read
        result = await dao.verify_stock_financial_integrity("000001.SZ")
        assert result["valid"] is False

    @pytest.mark.asyncio
    async def test_exception(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("db error"))
        result = await dao.verify_stock_financial_integrity("000001.SZ")
        assert result["valid"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_exception_error_sanitized(self):
        """R9: 异常消息写入 error 字段前必须经 DataSanitizer 脱敏。"""
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("connect failed: password=SuperSecret123"))
        result = await dao.verify_stock_financial_integrity("000001.SZ")
        assert result["valid"] is False
        assert "SuperSecret123" not in result["error"]

    @pytest.mark.asyncio
    async def test_audit_exception(self):
        dao = _make_dao()
        call_count = 0

        async def mock_read(sql, params=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return pd.DataFrame({"periods": [5]})
            if call_count == 2:
                return pd.DataFrame({"cnt": [10]})
            raise Exception("audit error")

        dao._read_db = mock_read
        result = await dao.verify_stock_financial_integrity("000001.SZ")
        assert result["tables"]["fina_audit"] == 0


class TestGetIncompleteFinancialStocks:
    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"]}))
        result = await dao.get_incomplete_financial_stocks()
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_incomplete_financial_stocks()
        assert result == set()

    @pytest.mark.asyncio
    async def test_exception(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=Exception("db error"))
        result = await dao.get_incomplete_financial_stocks()
        assert result == set()


class TestEngineDisposedErrorPropagation:
    """R5: EngineDisposedError 必须原样传播，不可被 except Exception 吞为空值返回。"""

    @pytest.mark.asyncio
    async def test_get_financial_reports_history_propagates_engine_disposed(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_financial_reports_history("000001.SZ")

    @pytest.mark.asyncio
    async def test_get_financial_reports_history_batch_propagates_engine_disposed(self):
        dao = _make_dao()
        dao.chunked_in_query = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_financial_reports_history_batch(["000001.SZ"])

    @pytest.mark.asyncio
    async def test_get_fina_audit_batch_propagates_engine_disposed(self):
        dao = _make_dao()
        dao.chunked_in_query = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_fina_audit_batch(["000001.SZ"])

    @pytest.mark.asyncio
    async def test_get_dividend_batch_propagates_engine_disposed(self):
        dao = _make_dao()
        dao.chunked_in_query = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_dividend_batch(["000001.SZ"])

    @pytest.mark.asyncio
    async def test_get_pledge_stat_batch_propagates_engine_disposed(self):
        dao = _make_dao()
        dao.chunked_in_query = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_pledge_stat_batch(["000001.SZ"])

    @pytest.mark.asyncio
    async def test_get_fina_forecast_batch_propagates_engine_disposed(self):
        dao = _make_dao()
        dao.chunked_in_query = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_fina_forecast_batch(["000001.SZ"])

    @pytest.mark.asyncio
    async def test_get_fina_mainbz_propagates_engine_disposed(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_fina_mainbz("000001.SZ")

    @pytest.mark.asyncio
    async def test_get_fina_mainbz_batch_propagates_engine_disposed(self):
        dao = _make_dao()
        dao.chunked_in_query = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_fina_mainbz_batch(["000001.SZ"])

    @pytest.mark.asyncio
    async def test_verify_stock_financial_integrity_propagates_engine_disposed(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.verify_stock_financial_integrity("000001.SZ")

    @pytest.mark.asyncio
    async def test_get_incomplete_financial_stocks_propagates_engine_disposed(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_incomplete_financial_stocks()

    @pytest.mark.asyncio
    async def test_database_query_error_still_degrades_to_empty(self):
        """普通 DatabaseQueryError 仍走降级路径，返回空 DataFrame（不破坏原行为）。"""
        from data.persistence.daos.base_dao import DatabaseQueryError

        dao = _make_dao()
        dao._read_db = AsyncMock(side_effect=DatabaseQueryError("db error"))
        result = await dao.get_financial_reports_history("000001.SZ")
        assert result.empty


class TestHasAnnDateNulls:
    """DAT-06: has_ann_date_nulls() EXISTS 语义检查（非零即告警）。"""

    @pytest.mark.asyncio
    async def test_returns_true_when_nulls_exist(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"has_nulls": [True]}))
        assert await dao.has_ann_date_nulls() is True
        sql = dao._read_db.call_args[0][0]
        assert "EXISTS" in sql
        assert "ann_date IS NULL" in sql

    @pytest.mark.asyncio
    async def test_returns_false_when_no_nulls(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"has_nulls": [False]}))
        assert await dao.has_ann_date_nulls() is False

    @pytest.mark.asyncio
    async def test_returns_false_when_none_result(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=None)
        assert await dao.has_ann_date_nulls() is False

    @pytest.mark.asyncio
    async def test_returns_false_when_empty(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        assert await dao.has_ann_date_nulls() is False


class TestDat06AnnDateNotNullPredicates:
    """DAT-06: financial 相关查询双分支（as-of/非 as-of）必须显式 ann_date IS NOT NULL。

    防回退：若谓词被移除，下列断言将失败，确保「NULL 剔除成为明写规则」不被静默回退。
    """

    @pytest.mark.asyncio
    async def test_get_financial_reports_history_as_of(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        await dao.get_financial_reports_history("000001.SZ", as_of_date="20240701")
        sql = dao._read_db.call_args[0][0]
        assert "ann_date IS NOT NULL AND ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_get_financial_reports_history_non_as_of(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        await dao.get_financial_reports_history("000001.SZ", as_of_date=None)
        sql = dao._read_db.call_args[0][0]
        assert "ann_date IS NOT NULL" in sql
        assert "ann_date <=" not in sql

    @pytest.mark.asyncio
    async def test_get_financial_reports_history_batch_as_of(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "rn": [1]}))
        await dao.get_financial_reports_history_batch(["000001.SZ"], as_of_date="20240701")
        sql = dao._read_db.call_args[0][0]
        assert "ann_date IS NOT NULL AND ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_get_financial_reports_history_batch_non_as_of(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "rn": [1]}))
        await dao.get_financial_reports_history_batch(["000001.SZ"], as_of_date=None)
        sql = dao._read_db.call_args[0][0]
        assert "ann_date IS NOT NULL" in sql
        assert "ann_date <=" not in sql

    @pytest.mark.asyncio
    async def test_get_fina_audit_batch_as_of(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        await dao.get_fina_audit_batch(["000001.SZ"], as_of_date="20240701")
        sql = dao._read_db.call_args[0][0]
        assert "audit_result IS NOT NULL" in sql
        assert "ann_date IS NOT NULL" in sql
        assert "ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_get_fina_audit_batch_non_as_of(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        await dao.get_fina_audit_batch(["000001.SZ"], as_of_date=None)
        sql = dao._read_db.call_args[0][0]
        assert "audit_result IS NOT NULL" in sql
        assert "ann_date IS NOT NULL" in sql
        assert "ann_date <=" not in sql

    @pytest.mark.asyncio
    async def test_get_fina_mainbz_as_of(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        await dao.get_fina_mainbz("000001.SZ", as_of_date="20240701")
        sql = dao._read_db.call_args[0][0]
        assert "ann_date IS NOT NULL AND ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_get_fina_mainbz_non_as_of(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        await dao.get_fina_mainbz("000001.SZ", as_of_date=None)
        sql = dao._read_db.call_args[0][0]
        assert "ann_date IS NOT NULL" in sql
        assert "ann_date <=" not in sql

    @pytest.mark.asyncio
    async def test_get_fina_mainbz_batch_as_of(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "dr": [1]}))
        await dao.get_fina_mainbz_batch(["000001.SZ"], as_of_date="20240701")
        sql = dao._read_db.call_args[0][0]
        assert "ann_date IS NOT NULL AND ann_date <=" in sql

    @pytest.mark.asyncio
    async def test_get_fina_mainbz_batch_non_as_of(self):
        dao = _make_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "dr": [1]}))
        await dao.get_fina_mainbz_batch(["000001.SZ"], as_of_date=None)
        sql = dao._read_db.call_args[0][0]
        assert "ann_date IS NOT NULL" in sql
        assert "ann_date <=" not in sql


class TestFinancialDaoGetLatestFinancialsBulk:
    """UX-09 MAJOR-04: 详情财务区按 ts_code 批量取最新报告期（同报告期多版本按公告日取最新）。"""

    @pytest.mark.asyncio
    async def test_empty_codes_returns_empty_df(self):
        dao = _make_dao()
        dao.chunked_in_query = AsyncMock()
        result = await dao.get_latest_financials_bulk([])
        assert result.empty
        dao.chunked_in_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_distinct_on_query_shape(self):
        dao = _make_dao()
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "roe": [10.2]})
        dao.chunked_in_query = AsyncMock(return_value=df)
        result = await dao.get_latest_financials_bulk(["000001.SZ"])
        assert not result.empty
        sql_template = dao.chunked_in_query.call_args.args[1]
        assert "DISTINCT ON (ts_code)" in sql_template
        assert "ORDER BY ts_code, end_date DESC, ann_date DESC" in sql_template
        assert "ann_date IS NOT NULL" in sql_template
        assert dao.chunked_in_query.call_args.args[2] == ["000001.SZ"]
