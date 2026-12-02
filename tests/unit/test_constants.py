# pyright: reportOptionalMemberAccess=false, reportOptionalSubscript=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 Optional 成员访问（mock 返回 None）, Optional 下标访问。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import pandas as pd
import pytest

from data.constants import (
    BOARD_BENCHMARK_CHINEXT,
    BOARD_BENCHMARK_STAR,
    CRITICAL_EMPTY_TABLES,
    DEFAULT_BENCHMARK_INDEX,
    EARNINGS_SEASON_MONTHS,
    FINANCIAL_BATCH_TABLES,
    FINANCIAL_STOCK_TABLES,
    HEALTH_CHECK_TABLES,
    HEALTH_REPORT_ORDER,
    MAJOR_INDICES,
    SENTIMENT_INDEX_NAMES,
    SENTIMENT_INDICES,
    REVIEW_STATUS_PENDING,
    REVIEW_STATUS_T1_DONE,
    REVIEW_STATUS_COMPLETED,
    REVIEW_STATUS_EXPIRED,
    SYNC_RESULT_EMPTY,
    SYNC_RESULT_FETCH_FAILED,
    SYNC_RESULT_HAS_DATA,
    SYNC_RESULT_SAVE_FAILED,
    TOP_LIST_COLUMN_UNITS,
    indices_to_sync,
    TOP_LIST_COLUMN_UNIT_SOURCES,
    TOP_LIST_NET_AMOUNT_UNIT,
    TOP_INST_AMOUNT_UNIT,
    TOP_INST_COLUMN_UNITS,
    attach_column_units,
    attach_column_unit_sources,
    attach_daily_quotes_column_units,
    attach_top_inst_column_units,
    attach_top_list_column_units,
    board_benchmark_for,
    get_column_unit,
    get_column_unit_source,
    get_health_depth_full_trade_days,
)

pytestmark = pytest.mark.unit


class TestAttachColumnUnits:
    def test_none_df(self):
        assert attach_column_units(None, {"col": "yuan"}) is None

    def test_attach_to_empty_df(self):
        df = pd.DataFrame()
        result = attach_column_units(df, {"net_amount": "yuan"})
        assert result.attrs["column_units"]["net_amount"] == "yuan"

    def test_attach_preserves_existing(self):
        df = pd.DataFrame()
        df.attrs["column_units"] = {"col1": "kg"}
        result = attach_column_units(df, {"col2": "yuan"})
        assert result.attrs["column_units"]["col1"] == "kg"
        assert result.attrs["column_units"]["col2"] == "yuan"

    def test_attach_overwrites_existing(self):
        df = pd.DataFrame()
        df.attrs["column_units"] = {"col1": "kg"}
        result = attach_column_units(df, {"col1": "yuan"})
        assert result.attrs["column_units"]["col1"] == "yuan"


class TestAttachColumnUnitSources:
    def test_none_df(self):
        assert attach_column_unit_sources(None, {"col": {"provider": "test"}}) is None

    def test_attach_to_empty_df(self):
        df = pd.DataFrame()
        source = {"provider": "tushare", "doc_url": "https://example.com"}
        result = attach_column_unit_sources(df, {"net_amount": source})
        assert result.attrs["column_unit_sources"]["net_amount"]["provider"] == "tushare"

    def test_preserves_existing(self):
        df = pd.DataFrame()
        df.attrs["column_unit_sources"] = {"col1": {"provider": "a"}}
        result = attach_column_unit_sources(df, {"col2": {"provider": "b"}})
        assert result.attrs["column_unit_sources"]["col1"]["provider"] == "a"
        assert result.attrs["column_unit_sources"]["col2"]["provider"] == "b"


class TestAttachTopListColumnUnits:
    def test_attaches_units_and_sources(self):
        df = pd.DataFrame({"net_amount": [100.0]})
        result = attach_top_list_column_units(df)
        assert result.attrs["column_units"]["net_amount"] == "yuan"
        assert "net_amount" in result.attrs["column_unit_sources"]


class TestAttachTopInstColumnUnits:
    def test_attaches_yuan_units_and_sources(self):
        """top_inst 官方单位是元（doc_id=107），三个金额列均标注 yuan。"""
        df = pd.DataFrame({"buy": [1.0], "sell": [2.0], "net_buy": [3.0]})
        result = attach_top_inst_column_units(df)
        assert TOP_INST_AMOUNT_UNIT == "yuan"
        assert TOP_INST_COLUMN_UNITS == {"buy": "yuan", "sell": "yuan", "net_buy": "yuan"}
        assert result.attrs["column_units"]["net_buy"] == "yuan"
        assert result.attrs["column_unit_sources"]["net_buy"]["provider"] == "tushare.top_inst"


class TestAttachHsgtColumnUnits:
    def test_attaches_units_and_sources(self):
        from data.constants import (
            attach_hsgt_column_units,
            DATAFRAME_ATTR_COLUMN_UNITS,
            DATAFRAME_ATTR_COLUMN_UNIT_SOURCES,
        )

        df = pd.DataFrame({"north_money": [100.0, 200.0]})
        df = attach_hsgt_column_units(df)
        assert df.attrs[DATAFRAME_ATTR_COLUMN_UNITS]["north_money"] == "million_cny"
        assert df.attrs[DATAFRAME_ATTR_COLUMN_UNIT_SOURCES]["north_money"]["provider"] == "tushare.moneyflow_hsgt"


class TestAttachDailyQuotesColumnUnits:
    def test_attaches_units_and_sources(self):
        from data.constants import (
            attach_daily_quotes_column_units,
            DATAFRAME_ATTR_COLUMN_UNITS,
            DATAFRAME_ATTR_COLUMN_UNIT_SOURCES,
        )

        df = pd.DataFrame({"vol": [100, 200]})
        df = attach_daily_quotes_column_units(df)
        assert df.attrs[DATAFRAME_ATTR_COLUMN_UNITS]["vol"] == "lot"
        assert df.attrs[DATAFRAME_ATTR_COLUMN_UNIT_SOURCES]["vol"]["provider"] == "tushare.daily"

    def test_none_df(self):
        assert attach_daily_quotes_column_units(None) is None


class TestGetColumnUnit:
    def test_none_df(self):
        assert get_column_unit(None, "col") is None

    def test_none_df_with_default(self):
        assert get_column_unit(None, "col", "default") == "default"

    def test_existing_column(self):
        df = pd.DataFrame()
        df.attrs["column_units"] = {"net_amount": "yuan"}
        assert get_column_unit(df, "net_amount") == "yuan"

    def test_missing_column(self):
        df = pd.DataFrame()
        df.attrs["column_units"] = {}
        assert get_column_unit(df, "missing") is None

    def test_missing_column_with_default(self):
        df = pd.DataFrame()
        df.attrs["column_units"] = {}
        assert get_column_unit(df, "missing", "default") == "default"


class TestGetColumnUnitSource:
    def test_none_df(self):
        assert get_column_unit_source(None, "col") is None

    def test_none_df_with_default(self):
        assert get_column_unit_source(None, "col", {"default": True}) == {"default": True}

    def test_existing_source(self):
        df = pd.DataFrame()
        df.attrs["column_unit_sources"] = {"net_amount": {"provider": "tushare"}}
        result = get_column_unit_source(df, "net_amount")
        assert result["provider"] == "tushare"

    def test_missing_source(self):
        df = pd.DataFrame()
        df.attrs["column_unit_sources"] = {}
        assert get_column_unit_source(df, "missing") is None

    def test_returns_copy(self):
        df = pd.DataFrame()
        original = {"provider": "tushare"}
        df.attrs["column_unit_sources"] = {"net_amount": original}
        result = get_column_unit_source(df, "net_amount")
        assert result is not original


class TestGetHealthDepthFullTradeDays:
    def test_returns_int(self):
        with pytest.MonkeyPatch.context() as m:
            m.setattr("utils.config_handler.ConfigHandler.get_init_history_years", lambda: 3)
            result = get_health_depth_full_trade_days()
            assert result == 750

    def test_different_years(self):
        with pytest.MonkeyPatch.context() as m:
            m.setattr("utils.config_handler.ConfigHandler.get_init_history_years", lambda: 5)
            result = get_health_depth_full_trade_days()
            assert result == 1250


class TestConstantsValues:
    def test_critical_empty_tables(self):
        assert "daily_quotes" in CRITICAL_EMPTY_TABLES
        assert "daily_indicators" in CRITICAL_EMPTY_TABLES

    def test_major_indices(self):
        assert "000001.SH" in MAJOR_INDICES
        assert "399001.SZ" in MAJOR_INDICES
        assert len(MAJOR_INDICES) >= 5

    def test_default_benchmark_single_source(self):
        """D2-5：单一基准正本统一为 000300.SH（沪深 300，已在同步列表且积分门槛低）。"""
        assert DEFAULT_BENCHMARK_INDEX == "000300.SH"

    def test_sentiment_indices_are_major_subset(self):
        """SC-06: oversold 大盘环境指数必须是 MAJOR_INDICES 子集（否则不同步→静默缺失）。"""
        assert set(SENTIMENT_INDICES) <= set(MAJOR_INDICES)
        assert len(SENTIMENT_INDICES) == 3

    def test_sentiment_index_names_aligned(self):
        """SC-06: 情绪指数中文名与代码一一对应（防列表变更两处同改遗漏）。"""
        assert set(SENTIMENT_INDEX_NAMES) == set(SENTIMENT_INDICES)
        for name in SENTIMENT_INDEX_NAMES.values():
            assert isinstance(name, str) and name

    def test_default_benchmark_in_sync_target(self):
        """DS-01：配置的默认基准必然出现在 index_daily 同步目标集合中（CI 防同类错配）。

        默认基准 000300.SH 落在 MAJOR_INDICES 内，此断言在任何 config 状态下恒真，
        用来永久挡住「基准与同步列表错配」导致的健康检查盲区复发。
        """
        assert DEFAULT_BENCHMARK_INDEX in MAJOR_INDICES
        assert DEFAULT_BENCHMARK_INDEX in indices_to_sync()
        assert indices_to_sync()[0] == MAJOR_INDICES[0]  # 保持监控列表顺序优先

    def test_sync_result_constants(self):
        assert SYNC_RESULT_HAS_DATA == "HAS_DATA"
        assert SYNC_RESULT_EMPTY == "EMPTY"
        assert SYNC_RESULT_FETCH_FAILED == "FETCH_FAILED"
        assert SYNC_RESULT_SAVE_FAILED == "SAVE_FAILED"

    def test_review_status_constants(self):
        assert REVIEW_STATUS_PENDING == "PENDING"
        assert REVIEW_STATUS_T1_DONE == "T1_DONE"
        assert REVIEW_STATUS_COMPLETED == "COMPLETED"
        assert REVIEW_STATUS_EXPIRED == "EXPIRED"

    def test_earnings_season_months(self):
        assert EARNINGS_SEASON_MONTHS == [1, 4, 7, 10]

    def test_top_list_net_amount_unit(self):
        assert TOP_LIST_NET_AMOUNT_UNIT == "yuan"

    def test_top_list_column_units(self):
        assert "net_amount" in TOP_LIST_COLUMN_UNITS
        assert TOP_LIST_COLUMN_UNITS["net_amount"] == "yuan"

    def test_top_list_column_unit_sources(self):
        assert "net_amount" in TOP_LIST_COLUMN_UNIT_SOURCES
        assert "provider" in TOP_LIST_COLUMN_UNIT_SOURCES["net_amount"]

    def test_financial_batch_tables_keys(self):
        assert "fina_forecast" in FINANCIAL_BATCH_TABLES
        assert "dividend" in FINANCIAL_BATCH_TABLES
        assert "repurchase" in FINANCIAL_BATCH_TABLES

    def test_financial_stock_tables_keys(self):
        assert "fina_mainbz" in FINANCIAL_STOCK_TABLES
        assert "fina_audit" in FINANCIAL_STOCK_TABLES

    def test_health_check_tables_combined(self):
        assert set(HEALTH_CHECK_TABLES.keys()) == (
            set(FINANCIAL_BATCH_TABLES.keys())
            | set(FINANCIAL_STOCK_TABLES.keys())
            | {
                "financial_reports",
                "daily_indicators",
                "moneyflow_daily",
                "margin_daily",
                "suspend_d",
            }
            | {
                "stk_holdernumber",
                "top10_holders",
                "macro_economy",
                "shibor_daily",
                "moneyflow_hsgt",
            }
        )

    def test_health_report_order_covers_all(self):
        assert set(HEALTH_CHECK_TABLES.keys()).issubset(set(HEALTH_REPORT_ORDER))

    def test_financial_batch_tables_have_required_keys(self):
        for name, cfg in FINANCIAL_BATCH_TABLES.items():
            assert "api" in cfg, f"{name} missing api"
            assert "date_col" in cfg, f"{name} missing date_col"
            assert "key" in cfg, f"{name} missing key"
            assert "desc" in cfg, f"{name} missing desc"


class TestBoardBenchmarkFor:
    """MAJOR-02 + D3-13：按板块选择复盘基准，含科创板 CDR（689）。"""

    @pytest.mark.parametrize(
        ("ts_code", "expected"),
        [
            ("300001.SZ", BOARD_BENCHMARK_CHINEXT),
            ("301001.SZ", BOARD_BENCHMARK_CHINEXT),
            ("688001.SH", BOARD_BENCHMARK_STAR),
            ("689009.SH", BOARD_BENCHMARK_STAR),
            ("600000.SH", DEFAULT_BENCHMARK_INDEX),
            ("000001.SZ", DEFAULT_BENCHMARK_INDEX),
            ("830001.BJ", DEFAULT_BENCHMARK_INDEX),
        ],
    )
    def test_board_benchmark(self, ts_code, expected):
        assert board_benchmark_for(ts_code, DEFAULT_BENCHMARK_INDEX) == expected
