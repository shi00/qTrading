"""Phase 3D：ShareFloatDao 单元测试。"""
# pyright: reportArgumentType=false, reportAttributeAccessIssue=false

import asyncio
import datetime

import pytest
from unittest.mock import AsyncMock, MagicMock
from contextlib import asynccontextmanager

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncEngine

from data.persistence.daos.share_float_dao import ShareFloatDao
from utils.time_utils import get_now

pytestmark = pytest.mark.unit


def _make_dao() -> ShareFloatDao:
    dao = ShareFloatDao(MagicMock(spec=AsyncEngine))
    dao._save_upsert = AsyncMock(return_value=5)
    dao._read_db = AsyncMock(return_value=pd.DataFrame())
    dao.chunked_in_query = AsyncMock(return_value=pd.DataFrame())

    @asynccontextmanager
    async def mock_begin(conn=None):
        yield "mock_conn"

    dao._guarded_begin = mock_begin
    return dao


class TestSaveShareFloat:
    @pytest.mark.asyncio
    async def test_save_share_float_none_returns_zero(self):
        """save_share_float(None) 返回 0，不调用 _save_upsert。"""

        # 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, 动态属性访问（mock/stub/monkey-patch）。
        # pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
        # 测试行为由测试用例本身验证。

        dao = _make_dao()
        assert await dao.save_share_float(None) == 0
        dao._save_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_save_share_float_empty_returns_zero(self):
        """save_share_float 空 DataFrame 返回 0，不调用 _save_upsert。"""
        dao = _make_dao()
        assert await dao.save_share_float(pd.DataFrame()) == 0
        dao._save_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_save_share_float_valid_calls_save_upsert(self):
        """save_share_float 非空 DataFrame 调用 _save_upsert，传入表名 share_float + PK 列。"""
        dao = _make_dao()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "ann_date": [datetime.date(2024, 6, 1)],
                "float_date": [datetime.date(2024, 8, 15)],
                "float_share": [1000.0],
                "float_ratio": [5.2],
                "holder_name": ["张三"],
                "share_type": ["定向增发"],
            }
        )
        result = await dao.save_share_float(df)
        assert result == 5
        dao._save_upsert.assert_awaited_once()
        call_args = dao._save_upsert.call_args
        # 第一个位置参数是 df；第二个是表名
        assert call_args.args[1] == "share_float"
        # DAT-09：pk_columns 必须包含 ts_code/float_date/holder_name 三维主键
        pk_columns = call_args.kwargs["pk_columns"]
        for col in ("ts_code", "float_date", "holder_name"):
            assert col in pk_columns


class TestGetShareFloatUpcomingBatch:
    @pytest.mark.asyncio
    async def test_empty_ts_codes_returns_empty_df(self):
        """ts_codes 为空列表直接返回空 DataFrame，不发起查询。"""
        dao = _make_dao()
        result = await dao.get_share_float_upcoming_batch([])
        assert result.empty
        dao.chunked_in_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_with_as_of_date_passes_params(self):
        """as_of_date 非空时 params_fn 返回 [start_date, end_date, start_date]。

        第三参数为公告时点上界（PIT/R24）：ann_date <= as_of_date。
        """
        dao = _make_dao()
        expected = pd.DataFrame({"ts_code": ["000001.SZ"], "float_date": [datetime.date(2024, 8, 15)]})
        dao.chunked_in_query = AsyncMock(return_value=expected)

        result = await dao.get_share_float_upcoming_batch(["000001.SZ", "000002.SZ"], as_of_date="20240601", days=90)

        pd.testing.assert_frame_equal(result, expected)
        dao.chunked_in_query.assert_awaited_once()
        call_args = dao.chunked_in_query.call_args
        params_fn = call_args.kwargs["params_fn"]
        start_date, end_date, ann_upper_bound = params_fn(["000001.SZ"])
        assert start_date == datetime.date(2024, 6, 1)
        assert end_date == datetime.date(2024, 8, 30)
        assert ann_upper_bound == datetime.date(2024, 6, 1)
        # SQL 模板必须含 ann_date 上界过滤，且用 $N 占位符（R4）
        # placeholders="$1"、chunk_len=1、start_idx=2 → float_date $3/$4、ann_date $5
        sql_template = call_args.args[1]
        sql = sql_template("$1", 1, 2)
        assert "ann_date <= $5" in sql
        assert "%s" not in sql

    @pytest.mark.asyncio
    async def test_without_as_of_date_uses_today(self):
        """as_of_date 为 None 时以今天为起点与公告上界，params_fn 返回 3 个参数。"""
        dao = _make_dao()
        expected = pd.DataFrame({"ts_code": ["000001.SZ"]})
        dao.chunked_in_query = AsyncMock(return_value=expected)

        result = await dao.get_share_float_upcoming_batch(["000001.SZ"], as_of_date=None)

        pd.testing.assert_frame_equal(result, expected)
        dao.chunked_in_query.assert_awaited_once()
        call_kwargs = dao.chunked_in_query.call_args.kwargs
        params_fn = call_kwargs["params_fn"]
        start_date, end_date, ann_upper_bound = params_fn(["000001.SZ"])
        today = get_now().date()
        assert start_date == today
        assert end_date == today + datetime.timedelta(days=90)
        assert ann_upper_bound == today

    @pytest.mark.asyncio
    async def test_exception_returns_empty_df(self):
        """非 CancelledError/EngineDisposedError 异常返回空 DataFrame，不抛出。"""
        dao = _make_dao()
        dao.chunked_in_query = AsyncMock(side_effect=RuntimeError("db error"))

        result = await dao.get_share_float_upcoming_batch(["000001.SZ"])

        assert result.empty

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        """asyncio.CancelledError 必须传播（R2），不返回空 DataFrame。"""
        dao = _make_dao()
        dao.chunked_in_query = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await dao.get_share_float_upcoming_batch(["000001.SZ"])


class TestShareFloatAsOfNormalization:
    """sql_fn 对 YYYYMMDD 字符串与 datetime 输入的日期归一（PIT 起点/上界同源）。"""

    @pytest.mark.asyncio
    async def test_sql_fn_accepts_yyyymmdd_string(self):
        dao = _make_dao()
        dao._batch_get_with_as_of_date = AsyncMock(return_value=pd.DataFrame())

        await dao.get_share_float_upcoming_batch(["000001.SZ"], as_of_date="20240601", days=30)

        sql_fn = dao._batch_get_with_as_of_date.call_args.args[0]
        sql_template, params_fn = sql_fn("20240601")
        assert "float_date >= $3" in sql_template("$1", 1, 2)
        assert params_fn(["000001.SZ"]) == [
            datetime.date(2024, 6, 1),
            datetime.date(2024, 7, 1),
            datetime.date(2024, 6, 1),
        ]

    @pytest.mark.asyncio
    async def test_sql_fn_accepts_datetime(self):
        dao = _make_dao()
        dao._batch_get_with_as_of_date = AsyncMock(return_value=pd.DataFrame())

        await dao.get_share_float_upcoming_batch(["000001.SZ"], as_of_date=datetime.date(2024, 6, 1), days=30)

        sql_fn = dao._batch_get_with_as_of_date.call_args.args[0]
        _sql_template, params_fn = sql_fn(datetime.datetime(2024, 6, 15, 10, 30))
        assert params_fn(["000001.SZ"]) == [
            datetime.date(2024, 6, 15),
            datetime.date(2024, 7, 15),
            datetime.date(2024, 6, 15),
        ]
