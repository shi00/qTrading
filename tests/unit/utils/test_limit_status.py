"""utils.limit_status 正本单测（MAJOR-02：涨跌停幅度与涨跌停状态判定）。"""

import datetime
import math

import pytest

from utils.limit_status import (
    PRICE_TOLERANCE,
    classify_limit_status,
    get_limit_pct,
    is_at_limit_down,
    is_at_limit_up,
)

pytestmark = pytest.mark.unit


class TestGetLimitPct:
    """降级路径涨跌停幅度：板块分支优先于 ST 分支，无法判定返回 None。"""

    @pytest.mark.parametrize(
        ("ts_code", "name", "expected"),
        [
            # 创业板（300/301）：注册制 20%，ST 同为 20%（非主板 5%）
            ("300001.SZ", "ST某某", 20.0),
            ("301001.SZ", "", 20.0),
            ("300750.SZ", "*ST宁德", 20.0),
            # 科创板（688/689）：20%，ST 同为 20%
            ("688001.SH", "ST某某", 20.0),
            ("689009.SH", "", 20.0),
            # 主板：风险警示 5%，一般 10%
            ("600001.SH", "ST某某", 5.0),
            ("000001.SZ", "*ST平安", 5.0),
            ("600001.SH", "", 10.0),
            ("601001.SH", "", 10.0),
            ("603001.SH", "", 10.0),
            ("605001.SH", "", 10.0),
            ("000001.SZ", "平安银行", 10.0),
            ("001001.SZ", "", 10.0),
            ("002001.SZ", "ST某某", 5.0),
            ("003001.SZ", "", 10.0),
            # 北交所：按 .BJ 后缀 30%，覆盖 8/4/920 开头（含 ST）
            ("920001.BJ", "", 30.0),
            ("430001.BJ", "", 30.0),
            ("830001.BJ", "ST某某", 30.0),
            # 无法判定：不猜（R21）
            ("", "", None),
            ("000001", "", None),
            ("688001", "", None),
            ("000001.XX", "", None),
            # 非法「代码 × 交易所」组合 → None（不得按前缀单独判板块）
            ("688001.SZ", "", None),
            ("689009.SZ", "", None),
            ("600001.SZ", "", None),
            ("000001.SH", "", None),
            ("300001.SH", "", None),
            ("001001.BJ", "", None),
            ("600001.BJ", "", None),
            ("12345.SH", "", None),
            ("1234567.SH", "", None),
            ("abcdef.SH", "", None),
        ],
    )
    def test_limit_pct(self, ts_code, name, expected):
        assert get_limit_pct(ts_code, name) == expected

    def test_none_ts_code_returns_none(self):
        assert get_limit_pct(None) is None  # type: ignore[arg-type]  # 显式验证 None 入参（脏数据防御）


class TestGetLimitPctTradeDate:
    """R003-D03-08 / R24：创业板涨跌停幅度按交易日区分注册制（2020-08-24）前后。"""

    def test_chinext_before_registration_is_10(self):
        # 2020-08-21（周五，注册制前最后一个交易日）→ 旧制 ±10%
        assert get_limit_pct("300001.SZ", "", trade_date=datetime.date(2020, 8, 21)) == 10.0

    def test_chinext_on_registration_day_is_20(self):
        # 2020-08-24（首批注册制创业板股票上市日）当日即新制 ±20%
        assert get_limit_pct("300001.SZ", "", trade_date=datetime.date(2020, 8, 24)) == 20.0

    def test_chinext_day_before_registration_boundary(self):
        # 边界前一日仍为旧制（防止把 >= 写成 >）
        assert get_limit_pct("301001.SZ", "", trade_date=datetime.date(2020, 8, 23)) == 10.0

    @pytest.mark.parametrize(
        ("name", "trade_date", "expected"),
        [
            ("*ST某某", datetime.date(2020, 8, 21), 5.0),  # 旧制风险警示 ±5%
            ("ST某某", datetime.date(2020, 8, 24), 20.0),  # 新制 ST 与板块一致 ±20%
            ("普通股份", datetime.date(2020, 8, 24), 20.0),
            ("普通股份", datetime.date(2021, 3, 1), 20.0),
        ],
    )
    def test_chinext_st_by_regime(self, name, trade_date, expected):
        assert get_limit_pct("300750.SZ", name, trade_date=trade_date) == expected

    @pytest.mark.parametrize("trade_date", ["20200821", "2020-08-21", "2020-08-21T09:30:00"])
    def test_chinext_accepts_string_trade_date(self, trade_date):
        assert get_limit_pct("300001.SZ", "", trade_date=trade_date) == 10.0

    def test_chinext_accepts_datetime_trade_date(self):
        assert get_limit_pct("300001.SZ", "", trade_date=datetime.datetime(2020, 8, 25, 15, 0)) == 20.0

    @pytest.mark.parametrize("trade_date", ["", "not-a-date", object()])
    def test_chinext_invalid_trade_date_returns_none(self, trade_date):
        # R21：制度无法确定时不按现行制度猜历史日
        assert get_limit_pct("300001.SZ", "", trade_date=trade_date) is None

    def test_chinext_none_trade_date_keeps_current_regime(self):
        # 向后兼容：不传交易日 → 维持既有「按现行制度」语义
        assert get_limit_pct("300001.SZ", "") == 20.0
        assert get_limit_pct("300001.SZ", "ST某某", trade_date=None) == 20.0

    @pytest.mark.parametrize(
        ("ts_code", "name", "trade_date", "expected"),
        [
            # 主板制度不随时点变化（旧日期同样 10%/5%）
            ("000001.SZ", "", datetime.date(2015, 1, 5), 10.0),
            ("600001.SH", "ST某某", datetime.date(2015, 1, 5), 5.0),
            # 科创板开板（2019-07-22）即注册制 ±20%，无注册制前区间
            ("688001.SH", "", datetime.date(2019, 8, 1), 20.0),
            ("689009.SH", "ST某某", datetime.date(2019, 8, 1), 20.0),
            # 北交所不随时点变化
            ("830001.BJ", "", datetime.date(2022, 1, 4), 30.0),
            # 非法组合仍返回 None（与不传交易日时一致）
            ("688001.SZ", "", datetime.date(2020, 8, 24), None),
        ],
    )
    def test_other_boards_unaffected_by_trade_date(self, ts_code, name, trade_date, expected):
        assert get_limit_pct(ts_code, name, trade_date=trade_date) == expected


class TestClassifyLimitStatus:
    """以交易所公布价判定涨跌停，容差按「分」计价 0.005 元。"""

    def test_close_at_up_limit(self):
        assert classify_limit_status(11.0, 11.0, 9.0) == "up"

    def test_close_at_down_limit(self):
        assert classify_limit_status(9.0, 11.0, 9.0) == "down"

    def test_within_cent_tolerance_is_up(self):
        # close = up_limit - 0.004 → 分计价容差内视为涨停
        assert classify_limit_status(10.996, 11.0, 9.0) == "up"

    def test_beyond_tolerance_is_none(self):
        # close = up_limit - 0.01 明显未封板 → 不判涨停（旧 0.5 个百分点容差会误标）
        assert classify_limit_status(10.99, 11.0, 9.0) is None

    def test_gain_9_6pct_not_limit_up(self):
        # 主板涨 9.6%（close=10.96, up_limit=11.0, down_limit=9.0）不得判涨停
        assert classify_limit_status(10.96, 11.0, 9.0) is None

    @pytest.mark.parametrize(
        ("close", "up_limit", "down_limit"),
        [
            (None, 11.0, 9.0),
            (11.0, None, 9.0),
            (11.0, 11.0, None),
            (float("nan"), 11.0, 9.0),
            (11.0, float("nan"), 9.0),
            (11.0, 11.0, float("nan")),
            (math.inf, 11.0, 9.0),
        ],
    )
    def test_missing_or_invalid_returns_none(self, close, up_limit, down_limit):
        assert classify_limit_status(close, up_limit, down_limit) is None

    @pytest.mark.parametrize(
        ("close", "up_limit", "down_limit"),
        [
            (0.0, 11.0, 9.0),  # F3：停牌占位收盘价 → 不得被误判为跌停
            (-1.0, 11.0, 9.0),  # F3：异常负价
            (10.0, 0.0, 0.0),  # H1：占位涨跌停价 → 不得被误判为涨停
            (10.0, 11.0, 0.0),  # H1：跌停价占位 0
            (10.0, -11.0, 9.0),  # H1：负涨停价
        ],
    )
    def test_non_positive_prices_return_none(self, close, up_limit, down_limit):
        # F3/H1：close 与 up_limit/down_limit 任一 ≤0 均属无效价，不判定涨跌停
        assert classify_limit_status(close, up_limit, down_limit) is None


class TestPriceTolerance:
    """005-D05-04：容差为「分」计价 0.005 元（半分），且对外公开为唯一正本。"""

    def test_tolerance_is_half_cent(self):
        assert PRICE_TOLERANCE == 0.005


class TestIsAtLimitUp:
    """005-D05-04：单边涨停判定——只依赖涨停价，未知（None）与真值严格区分。"""

    def test_price_equal_to_up_limit_is_true(self):
        assert is_at_limit_up(11.0, 11.0) is True

    @pytest.mark.parametrize(
        ("price", "expected"),
        [
            (10.996, True),  # 限价 - 0.004 元（半分以内）
            (10.995, True),  # 限价 - 0.005 元（正好等于容差，含边界）
            (10.994, False),  # 限价 - 0.006 元（超出半分）
            (11.01, True),  # 高于限价（异常数据，仍属封板）
        ],
    )
    def test_half_cent_tolerance(self, price, expected):
        assert is_at_limit_up(price, 11.0) is expected

    @pytest.mark.parametrize(
        ("price", "up_limit"),
        [
            (None, 11.0),
            (11.0, None),
            (float("nan"), 11.0),
            (11.0, float("nan")),
            (math.inf, 11.0),
            (11.0, math.inf),
            (11.0, -math.inf),
            (0.0, 11.0),
            (-1.0, 11.0),
            (11.0, 0.0),  # 占位涨停价 0 → 未知，不得判涨停
            (11.0, -1.0),
            ("abc", 11.0),
            (11.0, "abc"),
            (object(), 11.0),
            (True, 11.0),  # bool 不是合法价格
            (11.0, False),
        ],
    )
    def test_unknown_inputs_return_none(self, price, up_limit):
        assert is_at_limit_up(price, up_limit) is None

    def test_numeric_string_and_numpy_and_decimal_accepted(self):
        import decimal

        import numpy as np

        assert is_at_limit_up("11.0", "11.0") is True
        assert is_at_limit_up(np.float64(11.0), np.float64(11.0)) is True
        assert is_at_limit_up(decimal.Decimal("10.996"), decimal.Decimal("11.0")) is True

    def test_only_up_side_needed(self):
        # 单边语义：不要求跌停价参与（对侧缺失不影响涨停判定）
        assert is_at_limit_up(10.996, 11.0) is True


class TestIsAtLimitDown:
    """005-D05-04：单边跌停判定——只依赖跌停价。"""

    def test_price_equal_to_down_limit_is_true(self):
        assert is_at_limit_down(9.0, 9.0) is True

    @pytest.mark.parametrize(
        ("price", "expected"),
        [
            (9.004, True),  # 跌停价 + 0.004 元
            (9.005, True),  # 跌停价 + 0.005 元（含边界）
            (9.006, False),  # 超出半分容差
            (8.99, True),  # 低于跌停价（异常数据，仍属跌停）
        ],
    )
    def test_half_cent_tolerance(self, price, expected):
        assert is_at_limit_down(price, 9.0) is expected

    @pytest.mark.parametrize(
        ("price", "down_limit"),
        [
            (None, 9.0),
            (9.0, None),
            (float("nan"), 9.0),
            (9.0, float("nan")),
            (9.0, math.inf),
            (0.0, 9.0),
            (9.0, 0.0),  # 占位跌停价 0 → 未知，不得判跌停（否则任意正价都「跌停」）
            (9.0, -1.0),
            (9.0, "abc"),
            (False, 9.0),
        ],
    )
    def test_unknown_inputs_return_none(self, price, down_limit):
        assert is_at_limit_down(price, down_limit) is None

    def test_st_and_star_board_prices_use_published_limit(self):
        # ST 5% 与科创板 20% 的门票价差由交易所公布价承载，本函数只看与公布价的距离
        assert is_at_limit_up(10.5, 10.5) is True  # ST 涨停价 10.5（10.0 × 1.05）
        assert is_at_limit_up(10.49, 10.5) is False  # 差 0.01 元 > 半分，未封板
        assert is_at_limit_up(12.0, 12.0) is True  # 科创板涨停价 12.0（10.0 × 1.2）
