import datetime

import numpy as np
import pandas as pd

from core.i18n import I18n
from strategies.ai_context import _build_history_text
from strategies.ai_context.history import (
    _build_limit_lookup,
    _is_valid_limit_price,
    _normalize_trade_date_key,
    _resolve_name_as_of,
)
import pytest


pytestmark = pytest.mark.unit


def test_ai_macro():
    size = 1250
    dates = [f"2020{(i % 12) + 1:02}{(i % 28) + 1:02}" for i in range(size)]
    close_prices = np.linspace(10, 50, size) + np.random.normal(0, 1, size)

    data = {
        "trade_date": dates,
        "close": close_prices.tolist(),
        "open": close_prices.tolist(),
        "high": (close_prices + 1).tolist(),
        "low": (close_prices - 1).tolist(),
        "vol": np.random.randint(1000, 10000, size=size).tolist(),
        "pct_chg": np.random.normal(0, 2, size=size).tolist(),
    }

    for k, v in data.items():
        assert len(v) == size, f"Mismatch: {k} length is {len(v)}, expected {size}"

    df = pd.DataFrame(data)

    result = _build_history_text(df)
    assert isinstance(result, str)
    assert len(result) > 0
    print("AI STRATEGY PROMPT TEXT:")
    print("-" * 50)
    print(result)
    print("-" * 50)


def test_history_tail_nan_renders_na_not_flat():
    """D04-08/R21：尾日 close 缺失时累计/5 日收益渲染 N/A，不伪装成 +0.00%。"""
    n = 30
    closes = list(np.linspace(10.0, 12.0, n - 5)) + [float("nan")] * 5
    df = pd.DataFrame(
        {
            "trade_date": [datetime.date(2024, 1, 1) + datetime.timedelta(days=i) for i in range(n)],
            "close": closes,
            "open": closes,
            "high": closes,
            "low": closes,
            "vol": [1000] * n,
            "pct_chg": [0.0] * (n - 1) + [float("nan")],
        }
    )
    labels: list[str] = []

    result = _build_history_text(df, ts_code="000001.SZ", stock_name="测试", labels_out=labels)

    assert "nan" not in result.lower()
    # 累计收益 / 5 日收益两行须显式为 N/A，而不是 +0.00%（K 线逐日 pct_chg=0.0
    # 是真实平盘，不属于缺失伪装，故只校验这两个汇总字段）。
    assert f"{I18n.get('ai_total_return')} N/A" in result
    assert f"{I18n.get('ai_5d_return')} N/A" in result


def _make_history_df(trade_dates, last_pct_chg):
    """构造 >5 行历史 DataFrame，最后一天 pct_chg=last_pct_chg（其余为 0），trade_date 为 date 对象。"""
    n = len(trade_dates)
    closes = list(np.linspace(10, 12, n))
    data = {
        "trade_date": [datetime.date.fromisoformat(d) for d in trade_dates],
        "close": closes,
        "open": closes,
        "high": [c + 1 for c in closes],
        "low": [c - 1 for c in closes],
        "vol": [1000] * n,
        "pct_chg": [0.0] * (n - 1) + [last_pct_chg],
    }
    return pd.DataFrame(data)


class TestResolveNameAsOf:
    """DS-02 P3：_{resolve_name_as_of} 在升序无重叠区间的 as-of 名称解析。"""

    def test_returns_current_for_in_range(self):
        ranges = [
            (datetime.date(2024, 1, 1), datetime.date(2024, 7, 1), "平安银行"),
            (datetime.date(2024, 7, 1), None, "ST平安"),
        ]
        assert _resolve_name_as_of(ranges, datetime.date(2024, 3, 15)) == "平安银行"
        assert _resolve_name_as_of(ranges, datetime.date(2024, 9, 10)) == "ST平安"
        # end 排他：恰在生效起始日归属新区间
        assert _resolve_name_as_of(ranges, datetime.date(2024, 7, 1)) == "ST平安"

    def test_returns_none_for_missing_or_before(self):
        ranges = [
            (datetime.date(2024, 1, 1), datetime.date(2024, 7, 1), "平安银行"),
            (datetime.date(2024, 7, 1), None, "ST平安"),
        ]
        assert _resolve_name_as_of(ranges, datetime.date(2023, 12, 31)) is None
        assert _resolve_name_as_of(ranges, None) is None
        assert _resolve_name_as_of(ranges, "20240101") is None  # 非 date（str）无法解析

    def test_datetime_as_of_is_normalized_to_date(self):
        # datetime 实例先归一化为 date（覆盖 as_of = as_of.date() 分支）
        ranges = [(datetime.date(2024, 1, 1), None, "平安银行")]
        assert _resolve_name_as_of(ranges, datetime.datetime(2024, 6, 15, 10, 0)) == "平安银行"

    def test_last_in_range_after_end_none(self):
        # 多段区间，end 封口后无匹配
        ranges = [
            (datetime.date(2024, 1, 1), datetime.date(2024, 3, 1), "普通一"),
            (datetime.date(2024, 3, 1), datetime.date(2024, 5, 1), "普通二"),
        ]
        assert _resolve_name_as_of(ranges, datetime.date(2024, 4, 15)) == "普通二"
        assert _resolve_name_as_of(ranges, datetime.date(2024, 5, 15)) is None


class TestBuildHistoryTextStLimit:
    """DS-02 P3：_build_history_text 用 as-of 名称判定 ST 涨跌停（ST=5% vs 主板=10%）。"""

    def test_st_name_day_triggers_limit_up_at_5pct(self):
        df = _make_history_df(
            ["2024-06-10", "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14", "2024-06-17"],
            last_pct_chg=5.2,
        )
        # 最后一天 2024-06-17 处于 ST 名称生效区间 → 5% 涨停判定应触发
        name_ranges = [
            (datetime.date(2024, 6, 1), datetime.date(2024, 6, 17), "XX股份"),
            (datetime.date(2024, 6, 17), None, "STXX"),
        ]
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="STXX", name_ranges=name_ranges)
        assert isinstance(result, str)
        # ST 名 → limit=5，5.2 >= 5-0.5 → 涨停 tag
        assert "涨停" in result or "limit_up" in result or "🔴" in result

    def test_non_st_same_5pct_does_not_trigger_limit(self):
        # 主板（000001.SZ）非 ST，同日 5.2% 距 10% 涨停很远，不应标涨停
        df = _make_history_df(
            ["2024-06-10", "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14", "2024-06-17"],
            last_pct_chg=5.2,
        )
        name_ranges = [
            (datetime.date(2024, 6, 1), None, "普通股份"),
        ]
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", name_ranges=name_ranges)
        assert isinstance(result, str)
        assert "涨停" not in result and "🔴" not in result

    def test_name_ranges_none_falls_back_to_stock_name(self):
        # name_ranges=None 时回退当前 stock_name；stock_name 含 ST 仍按 5% 判定
        df = _make_history_df(
            ["2024-06-10", "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14", "2024-06-17"],
            last_pct_chg=5.2,
        )
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="ST当前")
        assert isinstance(result, str)
        assert "涨停" in result or "limit_up" in result or "🔴" in result


class TestBuildHistoryTextLimitStatus:
    """MAJOR-02：涨跌停判定优先用交易所公布价（stk_limit），缺失才降级板块规则。"""

    _DATES = ["2024-06-10", "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14", "2024-06-17"]
    _LAST3 = _DATES[-3:]

    @staticmethod
    def _df(closes: list[float], last_pct_chg: float) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "trade_date": [datetime.date.fromisoformat(d) for d in TestBuildHistoryTextLimitStatus._DATES],
                "close": closes,
                "open": closes,
                "high": closes,
                "low": closes,
                "vol": [1000.0] * len(closes),
                "pct_chg": [0.0] * (len(closes) - 1) + [last_pct_chg],
            }
        )

    @staticmethod
    def _limit_df(rows: list[tuple[str, float, float]]) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": datetime.date.fromisoformat(d),
                    "up_limit": up,
                    "down_limit": down,
                }
                for d, up, down in rows
            ]
        )

    def test_gain_9_6pct_not_limit_up_with_exchange_price(self):
        # 核心回归：主板涨 9.6% 未封板（close 低于交易所公布涨停价）不得打涨停标签
        closes = [10.4, 10.5, 10.6, 10.7, 10.8, 10.96]
        df = self._df(closes, last_pct_chg=9.6)
        limit_df = self._limit_df([(d, 99.0, 0.01) for d in self._LAST3])
        # 最后一天涨停价为 11.0 > close(10.96)+0.005 → 未封板
        limit_df.loc[limit_df["trade_date"] == datetime.date.fromisoformat(self._LAST3[-1]), "up_limit"] = 11.0
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=limit_df)
        assert f"🔴{I18n.get('ai_limit_up')}" not in result
        assert I18n.get("ai_limit_price_missing") not in result

    def test_exchange_price_close_at_limit_is_limit_up(self):
        # 同一 9.6% 行情，若交易所公布价显示已封板（close >= up_limit-0.005）→ 打涨停标签
        closes = [10.4, 10.5, 10.6, 10.7, 10.8, 10.96]
        df = self._df(closes, last_pct_chg=9.6)
        limit_df = self._limit_df([(d, 99.0, 0.01) for d in self._LAST3])
        limit_df.loc[limit_df["trade_date"] == datetime.date.fromisoformat(self._LAST3[-1]), "up_limit"] = 10.96
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=limit_df)
        assert f"🔴{I18n.get('ai_limit_up')}" in result

    def test_missing_limit_row_skips_tag_and_notifies(self):
        # stk_limit 非空但该日无记录 → 该日不打标签，段落只追加一次缺失提示（R21）
        closes = [10.4, 10.5, 10.6, 10.7, 10.8, 10.96]
        df = self._df(closes, last_pct_chg=9.6)
        limit_df = self._limit_df([(d, 99.0, 0.01) for d in self._LAST3[:-1]])  # 缺最后一天
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=limit_df)
        assert f"🔴{I18n.get('ai_limit_up')}" not in result
        assert result.count(I18n.get("ai_limit_price_missing")) == 1

    def test_empty_limit_df_falls_back_to_board_rule(self):
        # limit_df 为 None/空 → 降级板块规则近似，真封板仍打标签，并整段追加一次近似提示
        closes = [10.4, 10.5, 10.6, 10.7, 10.8, 11.0]
        df = self._df(closes, last_pct_chg=10.0)
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert f"🔴{I18n.get('ai_limit_up')}" in result
        assert result.count(I18n.get("ai_limit_price_approx")) == 1
        assert I18n.get("ai_limit_price_missing") not in result

    def test_empty_limit_df_no_approx_when_insufficient(self):
        # 数据不足走哨兵时不注册标签，也不追加近似提示
        df = pd.DataFrame(
            {
                "trade_date": [datetime.date.fromisoformat(d) for d in self._DATES[:2]],
                "close": [10.4, 10.5],
                "vol": [1000.0, 1000.0],
                "pct_chg": [0.0, 10.0],
            }
        )
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert result == I18n.get("ai_history_insufficient")

    def test_window_ex_right_still_tags_historical_limit_up(self):
        """F1：窗口内除权（adj 1.0→1.05）时历史日仍能按名义价正确判定涨停。

        06-14 名义 close = 11.0（涨停价 11.0）；前复权后 close ≈ 11.0 × 0.952 = 10.476，
        若直接用复权 close 与名义涨停价比较会静默漏标（既无标签也无缺失提示）。
        """
        df = self._df([10.0, 10.0, 10.0, 10.0, 11.0, 10.5], last_pct_chg=-4.5)
        df.loc[4, "pct_chg"] = 10.0
        df["adj_factor"] = [1.0, 1.0, 1.0, 1.0, 1.0, 1.05]
        limit_df = self._limit_df([(d, 99.0, 0.01) for d in self._LAST3])
        limit_df.loc[limit_df["trade_date"] == datetime.date.fromisoformat("2024-06-14"), "up_limit"] = 11.0
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=limit_df)
        assert f"🔴{I18n.get('ai_limit_up')}" in result
        assert I18n.get("ai_limit_price_missing") not in result

    def test_low_price_board_rule_tolerance_tags_limit_up(self):
        """F2：降级路径容差按 0.5/close 反推后，仍能标注取整导致的真实封板（不得过度收紧）。

        pre_close 3.33 → 名义涨停价 3.663 按 0.01 元取整为 3.66 → 实际 pct_chg = 9.91% 略低于
        名义 10%；若容差收紧过度（如取近零值），该真实涨停会被漏标。此处钉住下界。
        """
        df = self._df([3.0, 3.1, 3.2, 3.3, 3.33, 3.66], last_pct_chg=9.91)
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert f"🔴{I18n.get('ai_limit_up')}" in result
        assert result.count(I18n.get("ai_limit_price_approx")) == 1

    def test_low_price_big_rise_not_tagged_limit_up(self):
        """封顶生效：低价股容差退化为 0.5 个百分点上限，6% 普涨不得误标涨停。

        名义 close = 0.1 元时无界容差 0.5 / close = 5 个百分点，阈值被降到 5，主板涨 6%
        即被误标涨停；封顶后 tol = min(0.6 / 0.1, 0.5) = 0.5，阈值 9.5 不触发。
        adj_factor 使前复权后仍能反推名义 close = 0.1 元（末行 ratio = 1 → 名义价 = 原始价）。
        """
        raw = [0.095, 0.095, 0.095, 0.095, 0.095, 0.1]
        df = self._df(raw, last_pct_chg=6.0)
        df["adj_factor"] = [0.95, 0.95, 0.95, 0.95, 0.95, 1.0]
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert f"🔴{I18n.get('ai_limit_up')}" not in result
        assert result.count(I18n.get("ai_limit_price_approx")) == 1

    def test_mid_price_true_limit_up_still_tagged(self):
        """封顶未造成漏标：名义 close 3.33（pre_close 3.03 → 涨停价 3.33）涨 9.91% 仍标涨停。

        tol = min(0.6 / 3.33, 0.5) ≈ 0.18 个百分点 → 阈值 ≈ 9.82，9.91 ≥ 9.82 触发。
        """
        df = self._df([3.0, 3.1, 3.2, 3.3, 3.31, 3.33], last_pct_chg=9.91)
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert f"🔴{I18n.get('ai_limit_up')}" in result
        assert result.count(I18n.get("ai_limit_price_approx")) == 1

    def test_invalid_nominal_close_uses_capped_tolerance(self):
        """F2：名义 close 无效（NaN）时容差回退为封顶值 0.5 个百分点（不得更松）。"""
        df_tag = self._df([10.4, 10.5, 10.6, 10.7, 10.8, 11.0], last_pct_chg=10.0)
        df_tag.loc[5, "close"] = float("nan")
        res_tag = _build_history_text(df_tag, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert f"🔴{I18n.get('ai_limit_up')}" in res_tag

        # 9.4 < 10 - 0.5 → 未达阈值，不标涨停（回退值封顶于 0.5）
        df_miss = self._df([10.4, 10.5, 10.6, 10.7, 10.8, 11.0], last_pct_chg=9.4)
        df_miss.loc[5, "close"] = float("nan")
        res_miss = _build_history_text(df_miss, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert f"🔴{I18n.get('ai_limit_up')}" not in res_miss

    def test_null_up_limit_row_treated_as_missing(self):
        """H2：该日有行但 up_limit 为 NULL → 按「无有效记录」处理（不打标签 + 缺失提示，R21）。

        修复前：entry 存在 → classify 返回 None → 既无标签也无缺失提示，等同把「数据缺失」
        伪装成「未涨停」。
        """
        df = self._df([10.4, 10.5, 10.6, 10.7, 10.8, 11.0], last_pct_chg=10.0)
        limit_df = self._limit_df([(d, 99.0, 0.01) for d in self._LAST3])
        last_day = datetime.date.fromisoformat(self._LAST3[-1])
        limit_df.loc[limit_df["trade_date"] == last_day, "up_limit"] = float("nan")
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=limit_df)
        assert f"🔴{I18n.get('ai_limit_up')}" not in result
        assert result.count(I18n.get("ai_limit_price_missing")) == 1

    def test_all_invalid_limit_rows_treated_as_missing(self):
        """三态③：limit_df 非空但整批行均为无效价（0）→ 归入缺失态，不降级为板块规则近似。

        修复前：lookup 因全部行被剔除而为空 → using_exchange_limit=False → 错走降级，
        把「数据缺失」伪装成按板块规则的近似涨停（主板涨 10% 会被打标签）。修复后应
        不打标签、追加缺失提示，且不得出现近似提示。
        """
        df = self._df([10.4, 10.5, 10.6, 10.7, 10.8, 11.0], last_pct_chg=10.0)
        limit_df = self._limit_df([(d, 0.0, 0.0) for d in self._LAST3])  # 占位/异常价，全部无效
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=limit_df)
        assert f"🔴{I18n.get('ai_limit_up')}" not in result
        assert result.count(I18n.get("ai_limit_price_missing")) == 1
        assert I18n.get("ai_limit_price_approx") not in result

    def test_empty_dataframe_limit_df_falls_back_to_board_rule(self):
        """三态①：limit_df 为空 DataFrame（查询未返回任何行）→ 降级板块规则近似并追加近似提示。

        与三态③（非空但行均无效）区分：仅「没有任何行」才降级。
        """
        df = self._df([10.4, 10.5, 10.6, 10.7, 10.8, 11.0], last_pct_chg=10.0)
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=pd.DataFrame())
        assert f"🔴{I18n.get('ai_limit_up')}" in result
        assert result.count(I18n.get("ai_limit_price_approx")) == 1
        assert I18n.get("ai_limit_price_missing") not in result


class TestBuildHistoryTextChinextRegimeAsOf:
    """R003-D03-08 / R24：降级路径按行 ``trade_date`` 区分创业板注册制前后（2020-08-24）。"""

    _PRE_DATES = ["2020-08-14", "2020-08-17", "2020-08-18", "2020-08-19", "2020-08-20", "2020-08-21"]
    _POST_DATES = ["2020-08-24", "2020-08-25", "2020-08-26", "2020-08-27", "2020-08-28", "2020-08-31"]

    @staticmethod
    def _df(dates: list[str], last_pct_chg: float) -> pd.DataFrame:
        closes = [10.0] * (len(dates) - 1) + [11.0]
        return pd.DataFrame(
            {
                "trade_date": [datetime.date.fromisoformat(d) for d in dates],
                "close": closes,
                "open": closes,
                "high": closes,
                "low": closes,
                "vol": [1000.0] * len(dates),
                "pct_chg": [0.0] * (len(dates) - 1) + [last_pct_chg],
            }
        )

    def test_pre_regime_10pct_tagged_limit_up(self):
        # 2020-08-21 及以前：创业板旧制 ±10%，涨 10% 即封板
        df = self._df(self._PRE_DATES, last_pct_chg=10.0)
        result = _build_history_text(df, ts_code="300001.SZ", stock_name="创业板股票", limit_df=None)
        assert f"🔴{I18n.get('ai_limit_up')}" in result

    def test_post_regime_same_10pct_not_tagged(self):
        # 2020-08-24 起创业板 ±20%：同样涨 10% 不构成涨停（修复前会误标涨停）
        df = self._df(self._POST_DATES, last_pct_chg=10.0)
        result = _build_history_text(df, ts_code="300001.SZ", stock_name="创业板股票", limit_df=None)
        assert f"🔴{I18n.get('ai_limit_up')}" not in result
        assert result.count(I18n.get("ai_limit_price_approx")) == 1

    def test_pre_regime_st_5pct_tagged_limit_up(self):
        # 旧制创业板风险警示股 ±5%（与 ST 名称 as-of 解析联动）
        df = self._df(self._PRE_DATES, last_pct_chg=5.0)
        result = _build_history_text(df, ts_code="300001.SZ", stock_name="*ST某某", limit_df=None)
        assert f"🔴{I18n.get('ai_limit_up')}" in result

    def test_post_regime_st_5pct_not_tagged(self):
        # 新制创业板 ST 与板块一致 ±20%，涨 5% 不再封板
        df = self._df(self._POST_DATES, last_pct_chg=5.0)
        result = _build_history_text(df, ts_code="300001.SZ", stock_name="*ST某某", limit_df=None)
        assert f"🔴{I18n.get('ai_limit_up')}" not in result


def test_kline_header_declares_price_and_volume_units():
    """D6-10: 近 3 日 K 线表头须标明价格（元）与成交量（手）单位，避免裸数值被误读。"""
    df = _make_history_df(
        ["2024-06-10", "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14", "2024-06-17"],
        last_pct_chg=1.0,
    )
    result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)

    header = I18n.get("ai_kline_header")
    assert header in result
    assert "收盘(元)" in header
    assert "成交量(手)" in header


class TestNormalizeTradeDateKey:
    """stk_limit 查表键归一化：不同日期表示必须收敛到同一 ``datetime.date``。"""

    def test_none_returns_none(self):
        assert _normalize_trade_date_key(None) is None

    def test_datetime_and_timestamp_normalized_to_date(self):
        assert _normalize_trade_date_key(datetime.datetime(2024, 6, 14, 15, 0)) == datetime.date(2024, 6, 14)
        assert _normalize_trade_date_key(pd.Timestamp("2024-06-14 00:00:00")) == datetime.date(2024, 6, 14)

    def test_date_passthrough(self):
        assert _normalize_trade_date_key(datetime.date(2024, 6, 14)) == datetime.date(2024, 6, 14)

    def test_iso_string_parsed(self):
        assert _normalize_trade_date_key("2024-06-14") == datetime.date(2024, 6, 14)

    def test_compact_string_parsed_via_pandas(self):
        # "YYYYMMDD" 无法被 date.fromisoformat 解析 → 回退 pd.to_datetime
        assert _normalize_trade_date_key("20240614") == datetime.date(2024, 6, 14)

    def test_blank_string_returns_none(self):
        assert _normalize_trade_date_key("   ") is None

    def test_unparseable_string_returns_none(self):
        assert _normalize_trade_date_key("not-a-date") is None

    def test_unsupported_type_returns_none(self):
        assert _normalize_trade_date_key(20240614) is None


class TestIsValidLimitPrice:
    """涨跌停价有效性：有限且 >0 才算有效（0/负/NaN/Inf/非数值均无效）。"""

    def test_valid_positive_finite(self):
        assert _is_valid_limit_price(11.0) is True

    def test_invalid_values(self):
        assert _is_valid_limit_price(0) is False
        assert _is_valid_limit_price(-1.0) is False
        assert _is_valid_limit_price(float("nan")) is False
        assert _is_valid_limit_price(float("inf")) is False

    def test_non_numeric_returns_false(self):
        assert _is_valid_limit_price("abc") is False


class TestBuildLimitLookup:
    """stk_limit 区间数据 → O(1) 查表；缺列/日期不可解析/无效价须剔除。"""

    def test_missing_columns_returns_empty(self):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": [datetime.date(2024, 6, 14)]})
        assert _build_limit_lookup(df) == {}

    def test_unparseable_trade_date_row_skipped(self):
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [object()],
                "up_limit": [11.0],
                "down_limit": [9.0],
            }
        )
        assert _build_limit_lookup(df) == {}

    def test_invalid_price_row_skipped_and_valid_row_kept(self):
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [datetime.date(2024, 6, 13), datetime.date(2024, 6, 14)],
                "up_limit": [0.0, 11.0],
                "down_limit": [0.0, 9.0],
            }
        )
        lookup = _build_limit_lookup(df)
        assert lookup == {("000001.SZ", datetime.date(2024, 6, 14)): (11.0, 9.0)}


class TestHistoryTextMissingValueDegradation:
    """R21：pct_chg / vol 缺失时降级为占位或跳过，不产出 "nan" 或伪造平盘。"""

    def test_nan_pct_gap_breaks_consecutive_streak(self):
        # 末日涨 2%，前一日 pct_chg 为 NaN → 连涨计数在缺口处终止（不得跨缺口累计）
        n = 6
        closes = list(np.linspace(10.0, 11.0, n))
        df = pd.DataFrame(
            {
                "trade_date": [datetime.date(2024, 6, 10) + datetime.timedelta(days=i) for i in range(n)],
                "close": closes,
                "open": closes,
                "high": closes,
                "low": closes,
                "vol": [1000.0] * n,
                "pct_chg": [1.0, 1.0, 1.0, 1.0, float("nan"), 2.0],
            }
        )
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert "nan" not in result.lower()
        assert I18n.get("ai_sideways") in result

    def test_all_nan_volume_renders_unavailable(self):
        # vol 全 NaN → 两端均量均非有限，量比无业务含义：输出缺失文案（D04-07/R21），
        # 不得回填 1.0 伪装成「量能平稳（量比 1.00）」或输出 "nan" 比值
        n = 6
        closes = list(np.linspace(10.0, 11.0, n))
        df = pd.DataFrame(
            {
                "trade_date": [datetime.date(2024, 6, 10) + datetime.timedelta(days=i) for i in range(n)],
                "close": closes,
                "open": closes,
                "high": closes,
                "low": closes,
                "vol": [float("nan")] * n,
                "pct_chg": [1.0] * n,
            }
        )
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert "nan" not in result.lower()
        assert I18n.get("ai_vol_unavailable") in result
        assert I18n.get("ai_vol_stable") not in result
        assert I18n.get("ai_vol_ratio_label") not in result


class TestHistoryTextVolumeAndDrawdownMissingValue:
    """D04-07/R21：量比、末日涨跌、短周期最大回撤的缺失值不得伪装成合法业务值。"""

    @staticmethod
    def _df(
        n: int,
        *,
        closes: list[float] | None = None,
        vols: list[float] | None = None,
        pct_chg: list[float] | None = None,
    ) -> pd.DataFrame:
        c = closes if closes is not None else list(np.linspace(10.0, 11.0, n))
        return pd.DataFrame(
            {
                "trade_date": [datetime.date(2024, 6, 10) + datetime.timedelta(days=i) for i in range(n)],
                "close": c,
                "open": c,
                "high": c,
                "low": c,
                "vol": vols if vols is not None else [1000.0] * n,
                "pct_chg": pct_chg if pct_chg is not None else [1.0] * n,
            }
        )

    def test_five_bars_volume_unavailable_not_stable(self):
        """5 根 K 线无基准窗口 → 不得输出「量能平稳（量比 1.00）」。"""
        df = self._df(5, vols=[1000.0] * 5)
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert I18n.get("ai_vol_unavailable") in result
        assert I18n.get("ai_vol_stable") not in result
        assert I18n.get("ai_vol_ratio_label") not in result

    def test_last_pct_chg_nan_renders_na_not_sideways(self):
        """末日 pct_chg 缺失 → 连续性描述 N/A，不得伪装成「横盘整理」。"""
        df = self._df(6, pct_chg=[1.0] * 5 + [float("nan")])
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert "nan" not in result.lower()
        assert f"{I18n.get('ai_current')} N/A" in result
        assert I18n.get("ai_sideways") not in result

    def test_zero_close_mdd_renders_na_not_nan(self):
        """close 全 0 → drawdown 为 0/0=NaN，最大回撤须渲染 N/A 而非 "nan%"。

        macro 行与短周期行同时为 N/A（本用例按 6 根 K 线构造，两处合计 2 次）。
        """
        df = self._df(6, closes=[0.0] * 6)
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert "nan" not in result.lower()
        assert result.count(f"{I18n.get('ai_max_drawdown')} N/A") == 2

    def test_nan_close_in_mdd_window_renders_na_not_nan(self):
        """close 含 NaN 且 cummax 基准为 0 → 回撤非有限，同样渲染 N/A。"""
        df = self._df(6, closes=[0.0, 0.0, float("nan"), 0.0, 0.0, 0.0])
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)
        assert "nan" not in result.lower()
        assert result.count(f"{I18n.get('ai_max_drawdown')} N/A") == 2

    def test_normal_volume_still_rendered(self):
        """正向防误杀：有效数据下仍输出平稳 / 放量 / 缩量与连涨天数。"""
        n = 30

        def _run(last5_vol: float) -> str:
            vols = [1000.0] * (n - 5) + [last5_vol] * 5
            df = self._df(n, vols=vols, pct_chg=[0.0] * (n - 3) + [2.0, 2.0, 1.0])
            return _build_history_text(df, ts_code="000001.SZ", stock_name="普通股份", limit_df=None)

        stable = _run(1000.0)
        assert I18n.get("ai_vol_stable") in stable
        assert "1.00" in stable
        assert I18n.get("ai_vol_unavailable") not in stable

        expand = _run(2000.0)
        assert I18n.get("ai_vol_significant_expand") in expand
        assert "2.00" in expand

        shrink = _run(500.0)
        assert I18n.get("ai_vol_significant_shrink") in shrink
        assert "0.50" in shrink

        # 末日涨跌有效 → 连涨天数照常渲染（不得因本次修复退化为 N/A）
        assert f"{I18n.get('ai_consecutive_up')} 3 {I18n.get('ai_day_unit')}" in stable
        assert f"{I18n.get('ai_current')} N/A" not in stable


if __name__ == "__main__":
    test_ai_macro()
