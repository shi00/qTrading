"""D04-13/D04-03：多期财务趋势按报告期对齐、ROE 按季度年化，增减持格式化缺列不得中断。"""

import re
from unittest.mock import MagicMock

import pandas as pd
import pytest

from core.i18n import I18n
from strategies.ai_context import _build_multi_period_financials, _format_holder_trade_section

pytestmark = pytest.mark.unit


def _text_of_line(text: str, header: str) -> str:
    """取出以 header 开头的那一行（缺列返回空串）。"""
    for line in text.splitlines():
        if line.startswith(header):
            return line
    return ""


class TestMultiPeriodFinancialsOrdering:
    @pytest.mark.asyncio
    async def test_trend_uses_latest_periods_when_input_ascending(self):
        """升序（旧→新）输入时仍取最新 4 期，且每项带 YYYYQn 标签、按最新在前降序。"""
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
        # Q1 累计 ROE 13.0 年化为 52.00（×4），Q4 年报为原值，Q3 为 ×4/3，Q2 为 ×2
        assert "2024Q1:52.00%" in result_text
        assert "2023Q4:12.50%" in result_text
        assert "2023Q3:15.73%" in result_text
        assert "2023Q2:21.00%" in result_text
        assert result_text.index("2024Q1") < result_text.index("2023Q4")
        assert "36.80" not in result_text  # 最旧一期（2023Q1）被裁掉

    @pytest.mark.asyncio
    async def test_ordering_ignores_input_rows_with_missing_end_date(self):
        """乱序且含 NaT 报告期时，缺失期不参与期间排序，不挤占最新 4 期。"""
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
        assert "2023Q4:12.50%" in result_text
        assert "2023Q1:36.80%" in result_text
        assert "99.00" not in result_text

    @pytest.mark.asyncio
    async def test_missing_end_date_column_keeps_input_order(self):
        """缺 end_date 列时退化为输入行序，并标注「未年化」而非静默年化。"""
        df = pd.DataFrame({"roe": [10.0, 12.0]})
        result_text, result_valid = await _build_multi_period_financials(
            "000001.SZ", MagicMock(), prefetched={"000001.SZ": {"financial_history": df}}
        )
        assert result_valid is True
        unknown = I18n.get("ai_unknown")
        assert f"{unknown}:10.00%" in result_text
        assert f"{unknown}:12.00%" in result_text
        assert I18n.get("ai_not_annualized") in result_text
        assert "(年化)" not in result_text

    @pytest.mark.asyncio
    async def test_unparsable_end_date_falls_back_unnannualized(self):
        """end_date 全部无法解析时不静默年化，保留原值并标注未年化。"""
        df = pd.DataFrame({"end_date": ["abc", "xyz"], "roe": [10.0, 12.0]})
        result_text, result_valid = await _build_multi_period_financials(
            "000001.SZ", MagicMock(), prefetched={"000001.SZ": {"financial_history": df}}
        )
        assert result_valid is True
        assert I18n.get("ai_not_annualized") in result_text
        assert "10.00" in result_text
        assert "40.00" not in result_text  # 未按 ×4 静默年化


class TestMultiPeriodRoeAnnualization:
    @pytest.mark.asyncio
    async def test_q1_q4_mixed_series_has_no_halving_illusion(self):
        """D04-03：Q1 累计口径年化后与 Q4/H1/Q3 连续，不出现「腰斩」假象。"""
        df = pd.DataFrame(
            {
                "end_date": ["20260331", "20251231", "20250930", "20250630"],
                "roe": [4.10, 18.20, 13.50, 8.90],
            }
        )
        result_text, result_valid = await _build_multi_period_financials(
            "000001.SZ", MagicMock(), prefetched={"000001.SZ": {"financial_history": df}}
        )
        assert result_valid is True
        assert "2026Q1:16.40%(年化)" in result_text
        assert "2025Q4:18.20%(年化)" in result_text
        assert "2025Q3:18.00%(年化)" in result_text
        assert "2025Q2:17.80%(年化)" in result_text
        assert "4.10" not in result_text  # 累计原值不得直接进入 Prompt

        annualized = [float(v) for _, v in re.findall(r"(\d{4}Q\d):([\d.]+)%", result_text)]
        assert len(annualized) == 4
        assert max(annualized) / min(annualized) < 1.5

    @pytest.mark.asyncio
    async def test_non_calendar_quarter_end_and_duplicate_period(self):
        """非自然季末按月份归季（与基本面策略同口径），同一报告期只渲染一次。"""
        df = pd.DataFrame(
            {
                "end_date": ["2023-06-28", "2023-06-30", "2023-03-31"],
                "roe": [15.0, 12.0, 4.0],
            }
        )
        result_text, result_valid = await _build_multi_period_financials(
            "000001.SZ", MagicMock(), prefetched={"000001.SZ": {"financial_history": df}}
        )
        assert result_valid is True
        assert result_text.count("2023Q2") == 1
        assert "2023Q2:24.00%(年化)" in result_text  # 2023-06-30 的 12.0 × 2
        assert "2023Q1:16.00%(年化)" in result_text
        assert "15.00" not in result_text  # 同季修订版本未重复渲染


class TestMultiPeriodTrendAlignment:
    @pytest.mark.asyncio
    async def test_each_metric_carries_own_period_label(self):
        """各指标按自身报告期标注，缺值期省略，不跨列/跨期错配。"""
        df = pd.DataFrame(
            {
                "end_date": ["20260331", "20251231", "20250930"],
                "roe": [4.1, 18.2, float("nan")],
                "grossprofit_margin": [float("nan"), 30.0, 28.5],
                "or_yoy": [12.0, float("nan"), 8.0],
                "netprofit_yoy": [15.0, 14.0, 13.0],
            }
        )
        result_text, result_valid = await _build_multi_period_financials(
            "000001.SZ", MagicMock(), prefetched={"000001.SZ": {"financial_history": df}}
        )
        assert result_valid is True
        assert "2026Q1:16.40%(年化)" in result_text
        assert "2025Q4:18.20%(年化)" in result_text
        assert "2025Q4:30.00%" in result_text  # 毛利率只在 2025Q4 有值
        assert "2026Q1:12.00%" in result_text  # 营收增速只在 2026Q1 有值
        assert "30.00, 28.50" not in result_text  # 不允许无期间标签的并列

        margin_line = _text_of_line(result_text, I18n.get("ai_gross_margin_trend"))
        assert margin_line
        for item in margin_line.split(": ", 1)[1].split(", "):
            assert re.match(r"^\d{4}Q\d:[\d.]+%$", item), item

    @pytest.mark.asyncio
    async def test_roe_count_matches_rendered_items(self):
        """D04-03：count 传实际渲染条数，不再按未裁剪的原始值个数计算。"""
        full = pd.DataFrame(
            {
                "end_date": ["20260331", "20251231", "20250930", "20250630"],
                "roe": [16.4, 18.2, 18.0, 17.8],
            }
        )
        result_text, _ = await _build_multi_period_financials(
            "000001.SZ", MagicMock(), prefetched={"000001.SZ": {"financial_history": full}}
        )
        assert f"近4{I18n.get('ai_recent_quarters')}" in result_text

        partial = pd.DataFrame(
            {
                "end_date": ["20260331", "20251231", "20250930", "20250630"],
                "roe": [float("nan"), 18.2, 18.0, 17.8],
            }
        )
        result_text, _ = await _build_multi_period_financials(
            "000001.SZ", MagicMock(), prefetched={"000001.SZ": {"financial_history": partial}}
        )
        assert f"近3{I18n.get('ai_recent_quarters')}" in result_text
        assert "2026Q1" not in result_text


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
