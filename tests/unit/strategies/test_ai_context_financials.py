"""D04-13：多期财务趋势必须按 report end_date 降序取值，增减持格式化缺列不得中断。"""

from unittest.mock import MagicMock

import pandas as pd
import pytest

from strategies.ai_context import _build_multi_period_financials, _format_holder_trade_section

pytestmark = pytest.mark.unit


class TestMultiPeriodFinancialsOrdering:
    @pytest.mark.asyncio
    async def test_trend_uses_latest_periods_when_input_ascending(self):
        """升序（旧→新）输入时仍取最新 4 期，并按最新在前降序排列。"""
        df = pd.DataFrame(
            {
                "end_date": ["20230331", "20230630", "20230930", "20231231", "20240331"],
                "roe": [9.2, 10.5, 11.8, 12.5, 13.0],
            }
        )
        # 升序输入直接交给预取通道，模拟未排序的缓存帧
        result_text, result_valid = await _build_multi_period_financials(
            "000001.SZ", MagicMock(), prefetched={"000001.SZ": {"financial_history": df}}
        )
        assert result_valid is True
        assert "13.00, 12.50, 11.80, 10.50" in result_text
        assert "9.20" not in result_text

    @pytest.mark.asyncio
    async def test_ordering_ignores_input_rows_with_missing_end_date(self):
        """乱序且含 NaT 报告期时，缺失期排在末尾，不挤占最新 4 期。"""
        df = pd.DataFrame(
            {
                "end_date": ["20231231", None, "20230630", "20230930", "20230331"],
                "roe": [12.5, 99.0, 10.5, 11.8, 9.2],
            }
        )
        result_text, result_valid = await _build_multi_period_financials(
            "000001.SZ", MagicMock(), prefetched={"000001.SZ": {"financial_history": df}}
        )
        assert result_valid is True
        assert "12.50, 11.80, 10.50, 9.20" in result_text
        assert "99.00" not in result_text

    @pytest.mark.asyncio
    async def test_missing_end_date_column_keeps_input_order(self):
        """缺 end_date 列时退化为输入行序，不抛异常。"""
        df = pd.DataFrame({"roe": [10.0, 12.0]})
        result_text, result_valid = await _build_multi_period_financials(
            "000001.SZ", MagicMock(), prefetched={"000001.SZ": {"financial_history": df}}
        )
        assert result_valid is True
        assert "10.00, 12.00" in result_text


class TestHolderTradeSection:
    def test_missing_ann_date_column_renders_without_error(self):
        """缺 ann_date 列时回退到前 3 行，不得抛 KeyError 丢失整段辅助上下文。"""
        df = pd.DataFrame(
            {
                "holder_name": ["张三", "李四", "王五", "赵六"],
                "in_de": ["IN", "DE", "IN", "DE"],
                "change_vol": [10000.0, 20000.0, 30000.0, 40000.0],
            }
        )
        text = _format_holder_trade_section(df)
        assert "股东增减持" in text
        assert "张三" in text
        assert "李四" in text
        assert "王五" in text
        assert "赵六" not in text
        # change_vol 为 Tushare 原始单位「股」，与实现一致
        assert "10000.00 股" in text

    def test_sorts_by_ann_date_when_column_present(self):
        df = pd.DataFrame(
            {
                "ann_date": ["2024-06-01", "2024-07-01"],
                "holder_name": ["张三", "李四"],
                "in_de": ["IN", "DE"],
                "change_vol": [10000.0, 20000.0],
            }
        )
        text = _format_holder_trade_section(df)
        assert text.index("李四") < text.index("张三")
