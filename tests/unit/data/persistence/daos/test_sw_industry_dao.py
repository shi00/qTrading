"""Phase 3F-1：SwIndustryClassifyDao + SwIndustryMemberDao 单元测试。"""
# pyright: reportArgumentType=false, reportAttributeAccessIssue=false

import asyncio
import datetime

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from contextlib import asynccontextmanager

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncEngine

from data.persistence.daos.base_dao import EngineDisposedError
from data.persistence.daos.sw_industry_dao import (
    StockNameHistoryDao,
    SwIndustryClassifyDao,
    SwIndustryMemberDao,
)

pytestmark = pytest.mark.unit


def _make_classify_dao() -> SwIndustryClassifyDao:
    dao = SwIndustryClassifyDao(MagicMock(spec=AsyncEngine))
    dao._save_upsert = AsyncMock(return_value=5)
    return dao


def _make_member_dao() -> SwIndustryMemberDao:
    dao = SwIndustryMemberDao(MagicMock(spec=AsyncEngine))
    dao._save_upsert = AsyncMock(return_value=10)
    dao._read_db = AsyncMock(return_value=pd.DataFrame())

    @asynccontextmanager
    async def mock_begin(conn=None):
        yield "mock_conn"

    dao._guarded_begin = mock_begin
    return dao


def _make_name_history_dao() -> StockNameHistoryDao:
    dao = StockNameHistoryDao(MagicMock(spec=AsyncEngine))
    dao._save_upsert = AsyncMock(return_value=7)
    dao._read_db = AsyncMock(return_value=pd.DataFrame())
    return dao


class TestSaveSwIndustryClassify:
    @pytest.mark.asyncio
    async def test_none_returns_zero(self):
        """save_sw_industry_classify(None) 返回 0，不调用 _save_upsert。"""

        # 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, 动态属性访问（mock/stub/monkey-patch）。
        # pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
        # 测试行为由测试用例本身验证。

        dao = _make_classify_dao()
        assert await dao.save_sw_industry_classify(None) == 0
        dao._save_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_returns_zero(self):
        """save_sw_industry_classify 空 DataFrame 返回 0，不调用 _save_upsert。"""
        dao = _make_classify_dao()
        assert await dao.save_sw_industry_classify(pd.DataFrame()) == 0
        dao._save_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_valid_calls_save_upsert(self):
        """非空 DataFrame 调用 _save_upsert，传入表名 + PK 列。"""
        dao = _make_classify_dao()
        df = pd.DataFrame(
            {
                "index_code": ["801010.SI", "801020.SI"],
                "index_name": ["农林牧渔", "采掘"],
                "sw_level": ["L1", "L1"],
                "industry_code": ["110000", "220000"],
                "industry_name": ["农林牧渔", "采掘"],
                "parent_code": ["", ""],
                "is_sw": ["1", "1"],
            }
        )
        result = await dao.save_sw_industry_classify(df)
        assert result == 5
        dao._save_upsert.assert_awaited_once()
        call_args = dao._save_upsert.call_args
        assert call_args.args[1] == "sw_industry_classify"
        pk_columns = call_args.kwargs["pk_columns"]
        assert "index_code" in pk_columns
        assert "sw_level" in pk_columns


class TestSaveSwIndustryMember:
    @pytest.mark.asyncio
    async def test_none_returns_zero(self):
        """save_sw_industry_member(None) 返回 0，不调用 _save_upsert。"""
        dao = _make_member_dao()
        assert await dao.save_sw_industry_member(None) == 0
        dao._save_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_returns_zero(self):
        """save_sw_industry_member 空 DataFrame 返回 0，不调用 _save_upsert。"""
        dao = _make_member_dao()
        assert await dao.save_sw_industry_member(pd.DataFrame()) == 0
        dao._save_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_valid_calls_save_upsert(self):
        """非空 DataFrame 调用 _save_upsert，传入表名 + PK 列（DATA-04 L2 新主键）。"""
        dao = _make_member_dao()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "l3_code": ["110101.SI"],
                "in_date": ["20200101"],
                "l1_code": ["110000.SI"],
                "l1_name": ["农林牧渔"],
                "l2_code": ["110100.SI"],
                "l2_name": ["种植业"],
                "l3_name": ["玉米"],
                "name": ["平安银行"],
                "out_date": [None],
                "is_new": ["Y"],
            }
        )
        result = await dao.save_sw_industry_member(df)
        assert result == 10
        dao._save_upsert.assert_awaited_once()
        call_args = dao._save_upsert.call_args
        assert call_args.args[1] == "sw_industry_member"
        pk_columns = call_args.kwargs["pk_columns"]
        assert "ts_code" in pk_columns
        assert "l3_code" in pk_columns
        assert "in_date" in pk_columns


class TestGetSwIndustryByTsCode:
    @pytest.mark.asyncio
    async def test_empty_ts_code_returns_empty_df(self):
        """ts_code 为空字符串直接返回空 DataFrame，不发起查询。"""
        dao = _make_member_dao()
        result = await dao.get_sw_industry_by_ts_code("")
        assert result.empty
        dao._read_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_valid_ts_code_calls_read_db_with_dollar_placeholder(self):
        """ts_code 非空时调用 _read_db，SQL 使用 $1 占位符（R4）。"""
        dao = _make_member_dao()
        expected = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "l1_code": ["110000.SI"],
                "l1_name": ["农林牧渔"],
                "l2_code": ["110100.SI"],
                "l2_name": ["种植业"],
                "l3_code": ["110101.SI"],
                "l3_name": ["玉米"],
                "name": ["平安银行"],
                "in_date": ["20200101"],
                "out_date": [None],
                "is_new": ["Y"],
            }
        )
        dao._read_db = AsyncMock(return_value=expected)

        result = await dao.get_sw_industry_by_ts_code("000001.SZ")

        pd.testing.assert_frame_equal(result, expected)
        dao._read_db.assert_awaited_once()
        sql_arg = dao._read_db.call_args.args[0]
        # R4：asyncpg 占位符必须是 $1 而非 %s
        assert "$1" in sql_arg
        assert "%s" not in sql_arg
        params_arg = dao._read_db.call_args.args[1]
        assert params_arg == ("000001.SZ",)

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        """asyncio.CancelledError 必须传播（R2），不返回空 DataFrame。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await dao.get_sw_industry_by_ts_code("000001.SZ")

    @pytest.mark.asyncio
    async def test_engine_disposed_propagates(self):
        """EngineDisposedError 必须传播（R5），不返回空 DataFrame。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock(side_effect=EngineDisposedError("disposed"))

        with pytest.raises(EngineDisposedError):
            await dao.get_sw_industry_by_ts_code("000001.SZ")

    @pytest.mark.asyncio
    async def test_other_exception_returns_empty_df(self):
        """非 Cancelled/EngineDisposed 异常 sanitize 后返回空 DataFrame。"""
        dao = _make_member_dao()
        original_error = RuntimeError("db error with sensitive: password=123")
        dao._read_db = AsyncMock(side_effect=original_error)

        # DataSanitizer.sanitize_error 应被调用（验证日志脱敏）
        with patch("data.persistence.daos.sw_industry_dao.DataSanitizer") as mock_sanitizer:
            mock_sanitizer.sanitize_error = MagicMock(return_value="sanitized error")
            result = await dao.get_sw_industry_by_ts_code("000001.SZ")

        assert result.empty
        mock_sanitizer.sanitize_error.assert_called_once_with(original_error)


class TestGetSwL2Mapping:
    """get_sw_l2_mapping 三分支（None / 空 list / 非空 list）+ 异常分层 + 结果构造。"""

    @pytest.mark.asyncio
    async def test_none_ts_codes_queries_full_table(self):
        """ts_codes=None 时走全表查询分支（无 IN 子句），返回 dict 映射。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "l2_name": ["种植业", "房地产开发"],
                }
            )
        )

        result = await dao.get_sw_l2_mapping(None)

        assert result == {"000001.SZ": "种植业", "000002.SZ": "房地产开发"}
        dao._read_db.assert_awaited_once()
        sql_arg = dao._read_db.call_args.args[0]
        # None 分支：SQL 不含 IN ({placeholders}) 占位符
        assert "{placeholders}" not in sql_arg
        # as_of_date=None 回退当前有效语义（兼容），不引入时点参数
        assert "out_date IS NULL" in sql_arg
        assert "in_date" not in sql_arg
        # 全表查询无 WHERE 参数：_read_db 仅接收 SQL 一个位置参数
        assert len(dao._read_db.call_args.args) == 1

    @pytest.mark.asyncio
    async def test_empty_list_returns_empty_dict_without_query(self):
        """ts_codes=[] 时直接返回 {}，不发起查询。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock()

        result = await dao.get_sw_l2_mapping([])

        assert result == {}
        dao._read_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_specific_ts_codes_uses_chunked_in_query(self):
        """ts_codes 非空时走 chunked_in_query 分支（IN 子句 + 分块）。"""
        dao = _make_member_dao()
        expected_df = pd.DataFrame({"ts_code": ["000001.SZ"], "l2_name": ["种植业"]})
        # chunked_in_query 是 staticmethod，通过实例属性覆盖以拦截调用
        dao.chunked_in_query = AsyncMock(return_value=expected_df)

        result = await dao.get_sw_l2_mapping(["000001.SZ", "000002.SZ"])

        assert result == {"000001.SZ": "种植业"}
        dao.chunked_in_query.assert_awaited_once()
        # 第一个参数是 _read_db 可调用对象，第二个是 SQL 模板（含 {placeholders}）
        sql_template = dao.chunked_in_query.call_args.args[1]
        assert "{placeholders}" in sql_template
        assert "ts_code IN" in sql_template
        # 第三个参数是 ts_codes 列表
        assert dao.chunked_in_query.call_args.args[2] == ["000001.SZ", "000002.SZ"]
        # _read_db 不应被直接调用（由 chunked_in_query 内部调用）
        dao._read_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_none_ts_codes_with_as_of_date_binds_asof_param(self):
        """传 as_of_date 时按生效区间还原历史时点行业，日期归一为 date 后参数化绑定。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "l2_name": ["种植业"]}))

        result = await dao.get_sw_l2_mapping(None, as_of_date="20240701")

        assert result == {"000001.SZ": "种植业"}
        sql_arg = dao._read_db.call_args.args[0]
        assert "in_date <= $1" in sql_arg
        assert "(out_date IS NULL OR out_date > $1)" in sql_arg
        # 8 位日期串经 _to_db_date 归一为 datetime.date 后绑定
        assert dao._read_db.call_args.args[1] == (datetime.date(2024, 7, 1),)

    @pytest.mark.asyncio
    async def test_chunked_query_passes_as_of_date_via_extra_params(self):
        """非空 ts_codes + as_of_date：分块查询以 extra_params 前置时点参数（$1）。"""
        dao = _make_member_dao()
        expected_df = pd.DataFrame({"ts_code": ["000001.SZ"], "l2_name": ["种植业"]})
        dao.chunked_in_query = AsyncMock(return_value=expected_df)

        result = await dao.get_sw_l2_mapping(["000001.SZ"], as_of_date=datetime.date(2024, 7, 1))

        assert result == {"000001.SZ": "种植业"}
        sql_template = dao.chunked_in_query.call_args.args[1]
        assert "in_date <= $1" in sql_template
        assert "(out_date IS NULL OR out_date > $1)" in sql_template
        assert "ts_code IN ({placeholders})" in sql_template
        assert dao.chunked_in_query.call_args.kwargs["extra_params"] == [datetime.date(2024, 7, 1)]

    @pytest.mark.asyncio
    async def test_duplicate_ts_code_takes_first_l2_deterministically(self):
        """同一 ts_code 多行时按 ts_code, l2_code 排序取首个 l2_name（确定性，不随机覆盖）。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000001.SZ"],
                    "l2_name": ["种植业", "渔业"],
                }
            )
        )

        result = await dao.get_sw_l2_mapping(None)

        assert result == {"000001.SZ": "种植业"}

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        """asyncio.CancelledError 必须传播（R2），不返回空 dict。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await dao.get_sw_l2_mapping(None)

    @pytest.mark.asyncio
    async def test_engine_disposed_propagates(self):
        """EngineDisposedError 必须传播（R5），不返回空 dict。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock(side_effect=EngineDisposedError("disposed"))

        with pytest.raises(EngineDisposedError):
            await dao.get_sw_l2_mapping(None)

    @pytest.mark.asyncio
    async def test_other_exception_returns_empty_dict_with_sanitization(self):
        """非 Cancelled/EngineDisposed 异常 sanitize 后返回空 dict。"""
        dao = _make_member_dao()
        original_error = RuntimeError("db error with sensitive: token=abc")
        dao._read_db = AsyncMock(side_effect=original_error)

        with patch("data.persistence.daos.sw_industry_dao.DataSanitizer") as mock_sanitizer:
            mock_sanitizer.sanitize_error = MagicMock(return_value="sanitized error")
            result = await dao.get_sw_l2_mapping(None)

        assert result == {}
        mock_sanitizer.sanitize_error.assert_called_once_with(original_error)

    @pytest.mark.asyncio
    async def test_none_df_result_returns_empty_dict(self):
        """_read_db 返回 None 时返回空 dict。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock(return_value=None)

        result = await dao.get_sw_l2_mapping(None)

        assert result == {}

    @pytest.mark.asyncio
    async def test_empty_df_result_returns_empty_dict(self):
        """_read_db 返回空 DataFrame 时返回空 dict。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())

        result = await dao.get_sw_l2_mapping(None)

        assert result == {}

    @pytest.mark.asyncio
    async def test_dict_zip_preserves_ts_code_to_l2_mapping(self):
        """返回的 dict 通过 zip(ts_code, l2_name) 构造，保留多行映射。"""
        dao = _make_member_dao()
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "600000.SH"],
                    "l2_name": ["种植业", "房地产开发", "股份制银行"],
                }
            )
        )

        result = await dao.get_sw_l2_mapping(None)

        assert result == {
            "000001.SZ": "种植业",
            "000002.SZ": "房地产开发",
            "600000.SH": "股份制银行",
        }


class TestSaveStockNameHistory:
    """save_stock_name_history：空/None 短路 + 非空 UPSERT 调用（主键 ts_code+start_date）。"""

    @pytest.mark.asyncio
    async def test_none_returns_zero(self):
        dao = _make_name_history_dao()
        assert await dao.save_stock_name_history(None) == 0
        dao._save_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_returns_zero(self):
        dao = _make_name_history_dao()
        assert await dao.save_stock_name_history(pd.DataFrame()) == 0
        dao._save_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_valid_calls_save_upsert_with_pk(self):
        dao = _make_name_history_dao()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "start_date": ["2020-06-30"],
                "name": ["*ST平安"],
                "end_date": [None],
                "ann_date": ["2020-06-29"],
                "change_reason": ["连续亏损实行退市风险警示"],
            }
        )
        result = await dao.save_stock_name_history(df)
        assert result == 7
        dao._save_upsert.assert_awaited_once()
        call_args = dao._save_upsert.call_args
        assert call_args.args[1] == "stock_name_history"
        pk_columns = call_args.kwargs["pk_columns"]
        assert "ts_code" in pk_columns
        assert "start_date" in pk_columns


class TestGetNameAsOf:
    """get_name_as_of：as-of 区间定位 + None 短路 + 异常分层（R2/R5/脱敏）。"""

    @pytest.mark.asyncio
    async def test_empty_ts_code_returns_none_without_query(self):
        dao = _make_name_history_dao()
        assert await dao.get_name_as_of("", "2021-01-01") is None
        dao._read_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_valid_query_binds_dollar_placeholders(self):
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"name": ["平安银行"]}))
        result = await dao.get_name_as_of("000001.SZ", "2021-01-01")
        assert result == "平安银行"
        dao._read_db.assert_awaited_once()
        sql_arg = dao._read_db.call_args.args[0]
        # R4：asyncpg 占位符必须是 $1/$2 而非 %s；as-of 区间过滤需存在
        assert "$1" in sql_arg
        assert "$2" in sql_arg
        assert "%s" not in sql_arg
        assert "start_date <= $2" in sql_arg
        assert "end_date" in sql_arg
        params_arg = dao._read_db.call_args.args[1]
        # DAT-26：DAO 边界把 as-of 日期归一为 date 对象（asyncpg DATE 列拒绝字符串）
        assert params_arg == ("000001.SZ", datetime.date(2021, 1, 1))

    @pytest.mark.asyncio
    async def test_eight_digit_as_of_date_normalized_to_date(self):
        """8 位 YYYYMMDD 串必须归一为 date 对象（DAT-26，base helper 已统一归一）。"""
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"name": ["平安银行"]}))

        await dao.get_name_as_of("000001.SZ", "20210101")

        params_arg = dao._read_db.call_args.args[1]
        assert params_arg == ("000001.SZ", datetime.date(2021, 1, 1))

    @pytest.mark.asyncio
    async def test_none_df_result_returns_none(self):
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(return_value=None)
        assert await dao.get_name_as_of("000001.SZ", "2021-01-01") is None

    @pytest.mark.asyncio
    async def test_empty_df_result_returns_none(self):
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_name_as_of("000001.SZ", "2021-01-01") is None

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await dao.get_name_as_of("000001.SZ", "2021-01-01")

    @pytest.mark.asyncio
    async def test_engine_disposed_propagates(self):
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_name_as_of("000001.SZ", "2021-01-01")

    @pytest.mark.asyncio
    async def test_other_exception_returns_none_with_sanitization(self):
        dao = _make_name_history_dao()
        original_error = RuntimeError("db error with sensitive: token=secret")
        dao._read_db = AsyncMock(side_effect=original_error)
        with patch("data.persistence.daos.sw_industry_dao.DataSanitizer") as mock_sanitizer:
            mock_sanitizer.sanitize_error = MagicMock(return_value="sanitized")
            result = await dao.get_name_as_of("000001.SZ", "2021-01-01")
        assert result is None
        mock_sanitizer.sanitize_error.assert_called_once_with(original_error)


class TestGetNameRanges:
    """get_name_ranges：批量区间读取（P3/DS-02），升序 + $1 参数化 + 异常分层（R4/R2/R5）。"""

    @pytest.mark.asyncio
    async def test_empty_ts_code_returns_empty_list_without_query(self):
        dao = _make_name_history_dao()
        assert await dao.get_name_ranges("") == []
        dao._read_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_sorted_ranges(self):
        dao = _make_name_history_dao()
        d1, d2 = datetime.date(2020, 1, 1), datetime.date(2021, 6, 1)
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "start_date": [d1, d2],
                    "end_date": [datetime.date(2021, 5, 31), None],
                    "name": ["ST平安", "平安银行"],
                }
            )
        )
        result = await dao.get_name_ranges("000001.SZ")
        assert result == [
            (d1, datetime.date(2021, 5, 31), "ST平安"),
            (d2, None, "平安银行"),
        ]
        sql_arg = dao._read_db.call_args.args[0]
        # R4：占位符必须是 $1 而非 %s；区间按 start_date 升序
        assert "$1" in sql_arg
        assert "%s" not in sql_arg
        assert "ORDER BY start_date" in sql_arg
        assert dao._read_db.call_args.args[1] == ("000001.SZ",)

    @pytest.mark.asyncio
    async def test_empty_df_returns_empty_list(self):
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_name_ranges("000001.SZ") == []

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await dao.get_name_ranges("000001.SZ")

    @pytest.mark.asyncio
    async def test_engine_disposed_propagates(self):
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_name_ranges("000001.SZ")

    @pytest.mark.asyncio
    async def test_other_exception_returns_empty_list(self):
        """非 Cancelled/EngineDisposed 异常 sanitize 后返回空 list。"""
        dao = _make_name_history_dao()
        original_error = RuntimeError("db error with sensitive: token=secret")
        dao._read_db = AsyncMock(side_effect=original_error)
        with patch("data.persistence.daos.sw_industry_dao.DataSanitizer") as mock_sanitizer:
            mock_sanitizer.sanitize_error = MagicMock(return_value="sanitized")
            result = await dao.get_name_ranges("000001.SZ")
        assert result == []
        mock_sanitizer.sanitize_error.assert_called_once_with(original_error)


class TestGetNameHistoryCoverageSummary:
    """get_name_history_coverage_summary：覆盖度汇总 + 空/None + 异常分层（R4/R2/R5）。"""

    @pytest.mark.asyncio
    async def test_returns_coverage_dict(self):
        """非空 df 时返回 {total_rows, st_rows}，无参数化占位符（R4）。"""
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"total_rows": [120], "st_rows": [8]}))
        result = await dao.get_name_history_coverage_summary()
        assert result == {"total_rows": 120, "st_rows": 8}
        dao._read_db.assert_awaited_once()
        sql_arg = dao._read_db.call_args.args[0]
        assert "%s" not in sql_arg
        assert "total_rows" in sql_arg
        assert "st_rows" in sql_arg
        assert len(dao._read_db.call_args.args) == 1

    @pytest.mark.asyncio
    async def test_none_df_returns_zero_dict(self):
        """_read_db 返回 None 时返回全 0 覆盖度。"""
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(return_value=None)
        assert await dao.get_name_history_coverage_summary() == {"total_rows": 0, "st_rows": 0}

    @pytest.mark.asyncio
    async def test_empty_df_returns_zero_dict(self):
        """_read_db 返回空 DataFrame 时返回全 0 覆盖度。"""
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_name_history_coverage_summary() == {"total_rows": 0, "st_rows": 0}

    @pytest.mark.asyncio
    async def test_none_values_coerced_to_zero(self):
        """df 中存在 None 值时以 0 兜底（'或 0' 分支）。"""
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"total_rows": [None], "st_rows": [None]}))
        assert await dao.get_name_history_coverage_summary() == {"total_rows": 0, "st_rows": 0}

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        """asyncio.CancelledError 必须传播（R2），不返回 0 dict。"""
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await dao.get_name_history_coverage_summary()
        dao._read_db.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_engine_disposed_propagates(self):
        """EngineDisposedError 必须传播（R5），不返回 0 dict。"""
        dao = _make_name_history_dao()
        dao._read_db = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError):
            await dao.get_name_history_coverage_summary()
        dao._read_db.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_other_exception_returns_zero_dict(self):
        """非 Cancelled/EngineDisposed 异常 sanitize 后返回全 0 覆盖度。"""
        dao = _make_name_history_dao()
        original_error = RuntimeError("db error with sensitive: password=456")
        dao._read_db = AsyncMock(side_effect=original_error)
        with patch("data.persistence.daos.sw_industry_dao.DataSanitizer") as mock_sanitizer:
            mock_sanitizer.sanitize_error = MagicMock(return_value="sanitized")
            result = await dao.get_name_history_coverage_summary()
        assert result == {"total_rows": 0, "st_rows": 0}
        mock_sanitizer.sanitize_error.assert_called_once_with(original_error)
