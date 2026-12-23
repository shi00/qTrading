# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import datetime
import logging
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import polars as pl
import pytest

from data.constants import SENTIMENT_INDICES
from data.persistence.quality_gate import QualityGateError, QualityTier
from strategies.ai_mixin import PreFetchedContext
from strategies.backtest.data_provider import BacktestDataProvider
from strategies.oversold_strategy import OversoldStrategy, _compute_rsi_filter, _qfq_vol_expr
from utils.qfq import qfq_ratio_expr
from utils.thread_pool import TaskType, ThreadPoolManager

pytestmark = pytest.mark.unit


class TestOversoldRequiredHistoryDays(unittest.TestCase):
    def test_required_history_days(self):
        s = OversoldStrategy()
        self.assertEqual(s.required_history_days, 120)


def _make_dp_for_filter_deps():
    dp = MagicMock()
    dp._quality_tier = QualityTier.GOLD
    dp.cache = MagicMock()
    dp.trade_calendar = MagicMock()
    dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
    return dp


async def test_filter_unready_dependencies():
    s = OversoldStrategy()
    dp = _make_dp_for_filter_deps()
    context = {"data_processor": dp, "params": {}}
    with patch.object(
        s,
        "check_dependencies",
        return_value={
            "status": "unready",
            "missing_keys": ["screening_data"],
            "missing_tables": [],
        },
    ):
        result = await s.filter(context)
        assert result.empty


async def test_filter_degraded_dependencies():
    s = OversoldStrategy()
    dp = _make_dp_for_filter_deps()
    data = pd.DataFrame({"ts_code": ["000001.SZ"], "close": [10.0]})
    context = {"data_processor": dp, "screening_data": data, "params": {}}
    with patch.object(
        s,
        "check_dependencies",
        return_value={
            "status": "degraded",
            "empty_keys": ["northbound_data"],
            "missing_keys": [],
            "missing_tables": [],
        },
    ):
        with patch.object(s, "_math_filter", return_value=pd.DataFrame()):
            result = await s.filter(context)
            assert result.empty
            # D04-09: degraded 路径同样留下依赖状态证据（空结果可归因）。
            assert context["_dependency_status"]["status"] == "degraded"
            assert context["_dependency_status"]["empty_keys"] == ["northbound_data"]


def _make_screening_snapshot() -> pd.DataFrame:
    return pd.DataFrame({"ts_code": ["000001.SZ"], "close": [10.0]})


async def test_filter_initializes_execution_context_channels():
    """D04-09/R21: 干净运行（无告警）后 warnings 为 []（=已记录且无告警）而非缺失的 None。

    缺失的 None 会落库为 SQL NULL，历史回看据此渲染「未记录执行上下文」，把「确实无告警」
    伪装成「未记录」。
    """
    s = OversoldStrategy()
    dp = _make_dp_for_filter_deps()
    context = {"data_processor": dp, "screening_data": _make_screening_snapshot(), "params": {}}
    with patch.object(s, "_math_filter", return_value=pd.DataFrame()):
        result = await s.filter(context)

    assert result.empty
    assert context["warnings"] == []
    assert context["_empty_reason"] == "no_match"
    assert context["_dependency_status"]["status"] == "ready"


async def test_filter_resets_stale_execution_context():
    """D04-09: 复用带上一策略残留原因的 context 时，入口重置为初始态（不串味）。"""
    s = OversoldStrategy()
    dp = _make_dp_for_filter_deps()
    context = {
        "data_processor": dp,
        "screening_data": _make_screening_snapshot(),
        "params": {},
        "_empty_reason": "fundamental_data_missing",
        "warnings": ["stale_warning"],
        "_dependency_status": {"status": "unready", "missing_keys": ["screening_data"]},
    }
    with patch.object(s, "_math_filter", return_value=pd.DataFrame()):
        result = await s.filter(context)

    assert result.empty
    assert context["_empty_reason"] == "no_match"
    assert context["warnings"] == []
    assert context["_dependency_status"]["status"] == "ready"


async def test_filter_unready_records_dependency_status():
    """D04-09: 依赖 unready 时 _dependency_status 必须被写入且 missing_keys 可见。"""
    s = OversoldStrategy()
    dp = _make_dp_for_filter_deps()
    dep_result = {
        "ready": False,
        "status": "unready",
        "missing_keys": ["screening_data"],
        "missing_tables": ["daily_quotes"],
        "missing_apis": [],
        "empty_keys": [],
    }
    context = {"data_processor": dp, "params": {}}
    with patch.object(s, "check_dependencies", return_value=dep_result):
        result = await s.filter(context)

    assert result.empty
    assert context["_dependency_status"]["status"] == "unready"
    assert context["_dependency_status"]["missing_keys"] == ["screening_data"]
    assert context["warnings"] == []


def _make_dp_for_math_filter():
    dp = MagicMock()
    dp.cache = MagicMock()
    dp.trade_calendar = MagicMock()
    dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
    dp.trade_calendar.get_start_date_by_trade_days = AsyncMock(return_value=datetime.date(2024, 1, 15))
    return dp


async def test_no_snapshot_data():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    context = {"data_processor": dp, "params": {}}
    result = await s._math_filter(context, 14, 30, 1.5)
    assert result.empty


async def test_no_data_processor():
    s = OversoldStrategy()
    context = {"screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}), "params": {}}
    result = await s._math_filter(context, 14, 30, 1.5)
    assert result.empty


async def test_trade_date_string_parse():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"]})
    context = {
        "screening_data": snapshot,
        "data_processor": dp,
        "trade_date": "20240614",
        "params": {},
    }
    await s._math_filter(context, 14, 30, 1.5)
    dp.trade_calendar.get_latest_trade_date.assert_not_called()


async def test_trade_date_dash_format():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"]})
    context = {
        "screening_data": snapshot,
        "data_processor": dp,
        "trade_date": "2024-06-14",
        "params": {},
    }
    await s._math_filter(context, 14, 30, 1.5)


async def test_trade_date_invalid_string():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"]})
    context = {
        "screening_data": snapshot,
        "data_processor": dp,
        "trade_date": "invalid",
        "params": {},
    }
    result = await s._math_filter(context, 14, 30, 1.5)
    assert result.empty


async def test_trade_date_date_object():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"]})
    context = {
        "screening_data": snapshot,
        "data_processor": dp,
        "trade_date": datetime.date(2024, 6, 14),
        "params": {},
    }
    await s._math_filter(context, 14, 30, 1.5)


async def test_no_trade_date_auto_resolve():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"]})
    context = {"screening_data": snapshot, "data_processor": dp, "params": {}}
    await s._math_filter(context, 14, 30, 1.5)
    dp.trade_calendar.get_latest_trade_date.assert_called_once()


async def test_no_end_date_returns_empty():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=None)
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"]})
    context = {"screening_data": snapshot, "data_processor": dp, "params": {}}
    result = await s._math_filter(context, 14, 30, 1.5)
    assert result.empty


async def test_no_start_date_fallback():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.trade_calendar.get_start_date_by_trade_days = AsyncMock(return_value=None)
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"]})
    context = {
        "screening_data": snapshot,
        "data_processor": dp,
        "trade_date": datetime.date(2024, 6, 14),
        "params": {},
    }
    await s._math_filter(context, 14, 30, 1.5)


async def test_no_historical_data():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"]})
    context = {
        "screening_data": snapshot,
        "data_processor": dp,
        "trade_date": datetime.date(2024, 6, 14),
        "params": {},
    }
    result = await s._math_filter(context, 14, 30, 1.5)
    assert result.empty


async def test_quality_gate_error_reraises():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(side_effect=QualityGateError("quality too low"))
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"]})
    context = {
        "screening_data": snapshot,
        "data_processor": dp,
        "trade_date": datetime.date(2024, 6, 14),
        "params": {},
    }
    with pytest.raises(QualityGateError):
        await s._math_filter(context, 14, 30, 1.5)


async def test_generic_exception_reraises():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(side_effect=ValueError("test error"))
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"]})
    context = {
        "screening_data": snapshot,
        "data_processor": dp,
        "trade_date": datetime.date(2024, 6, 14),
        "params": {},
    }
    with pytest.raises(RuntimeError):
        await s._math_filter(context, 14, 30, 1.5)


async def test_rsi_filter_with_data():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    n_days = 60
    dates = [datetime.date(2024, 6, 14) - datetime.timedelta(days=i) for i in range(n_days)]
    dates.reverse()
    history_data = {
        "ts_code": ["000001.SZ"] * n_days,
        "trade_date": [d.strftime("%Y%m%d") for d in dates],
        "open": [10.0] * n_days,
        "high": [10.5] * n_days,
        "low": [9.5] * n_days,
        "close": [10.0 - i * 0.05 for i in range(n_days)],
        "vol": [1000.0 + i * 50 for i in range(n_days)],
        "adj_factor": [1.0] * n_days,
        "amount": [10000.0 + i * 500 for i in range(n_days)],
        "pct_chg": [-0.5] * n_days,
    }
    history_pdf = pd.DataFrame(history_data)
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=history_pdf)
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})
    context = {
        "screening_data": snapshot,
        "data_processor": dp,
        "trade_date": datetime.date(2024, 6, 14),
        "params": {},
    }
    result = await s._math_filter(context, 14, 30, 0.5)
    assert isinstance(result, pd.DataFrame)


async def test_rsi_filter_no_candidates():
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    n_days = 60
    dates = [datetime.date(2024, 6, 14) - datetime.timedelta(days=i) for i in range(n_days)]
    dates.reverse()
    history_data = {
        "ts_code": ["000001.SZ"] * n_days,
        "trade_date": [d.strftime("%Y%m%d") for d in dates],
        "open": [10.0] * n_days,
        "high": [10.5] * n_days,
        "low": [9.5] * n_days,
        "close": [10.0 + i * 0.05 for i in range(n_days)],
        "vol": [1000.0] * n_days,
        "adj_factor": [1.0] * n_days,
        "amount": [10000.0] * n_days,
        "pct_chg": [0.5] * n_days,
    }
    history_pdf = pd.DataFrame(history_data)
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=history_pdf)
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [13.0]})
    context = {
        "screening_data": snapshot,
        "data_processor": dp,
        "trade_date": datetime.date(2024, 6, 14),
        "params": {},
    }
    result = await s._math_filter(context, 14, 30, 1.5)
    assert result.empty


def test_vol_ratio_excludes_current_day_from_denominator():
    """D2-m1: vol_ratio_5d 分母应为前 5 日均量（shift(1) 排除当日）。

    构造前 59 日 vol=100、当日 vol=300 的数据：
    新口径 ratio = 300 / mean(前5日=100) = 3.0；
    旧口径（含当日）会得到 300 / mean([300,100,100,100,100]) ≈ 2.14。
    """
    n_days = 60
    dates = [datetime.date(2024, 6, 14) - datetime.timedelta(days=i) for i in range(n_days)]
    dates.reverse()
    vols = [100.0] * (n_days - 1) + [300.0]
    # R21: close 必须非恒定——全平盘时 RSI 无定义（rs = 0/0）会以缺失被显式排除，
    # 无法靠 rsi_threshold=101「放行」；此处用缓变价格使 RSI 可计算，聚焦量比口径断言。
    closes = [10.0 + (i % 7) * 0.1 for i in range(n_days)]
    history_data = {
        "ts_code": ["000001.SZ"] * n_days,
        "trade_date": [d.strftime("%Y%m%d") for d in dates],
        "open": [10.0] * n_days,
        "high": [10.5] * n_days,
        "low": [9.5] * n_days,
        "close": closes,
        "vol": vols,
        "adj_factor": [1.0] * n_days,
        "amount": [10000.0] * n_days,
        "pct_chg": [-0.5] * n_days,
    }
    history_pdf = pd.DataFrame(history_data)
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})
    # rsi_threshold=101 放行全部股票，聚焦量比口径断言
    result = _compute_rsi_filter(history_pdf, snapshot, datetime.date(2024, 6, 14), 2, 101, 1.0)
    assert not result.empty
    ratio = result.iloc[0]["vol_ratio_5d"]
    assert ratio == pytest.approx(3.0), f"vol_ratio_5d 应为 3.0（前5日均量不含当日），实际 {ratio}"


@pytest.mark.parametrize("dirty", [float("nan"), float("inf"), float("-inf"), 0.0, -3.0])
def test_qfq_vol_null_not_raw_vol_when_adj_factor_invalid(dirty):
    """D04-01 / R21: adj_factor 非有限或 <= 0 时 qfq_vol 为 null，不回退未复权 vol。

    前导脏因子经清洗后 ``qfq_ratio`` 为 null（该行无历史因子可前向填充），此时不得
    把未复权 ``vol`` 回退成复权量；次日因子有效则正常缩放。
    """
    df = pl.DataFrame(
        {
            "ts_code": ["000001.SZ", "000001.SZ"],
            "adj_factor": [dirty, 2.0],
            "vol": [100.0, 200.0],
        }
    )
    result = df.with_columns(qfq_ratio_expr("adj_factor", "ts_code")).with_columns(_qfq_vol_expr())

    assert result["qfq_ratio"].to_list() == [None, 1.0]
    qfq_vol = result["qfq_vol"].to_list()
    assert qfq_vol[0] is None
    assert qfq_vol[0] != result["vol"].to_list()[0]
    assert qfq_vol[1] == pytest.approx(200.0)


def test_qfq_vol_null_when_all_adj_factors_invalid():
    """D04-01: 整组因子无有效值（NaN + 0）时 qfq_vol 全 null，不等于原始 vol。"""
    df = pl.DataFrame(
        {
            "ts_code": ["000001.SZ", "000001.SZ"],
            "adj_factor": [float("nan"), 0.0],
            "vol": [100.0, 200.0],
        }
    )
    result = df.with_columns(qfq_ratio_expr("adj_factor", "ts_code")).with_columns(_qfq_vol_expr())

    assert result["qfq_ratio"].to_list() == [None, None]
    assert result["qfq_vol"].to_list() == [None, None]


def test_qfq_vol_treats_nan_and_non_positive_ratio_as_missing():
    """D04-01 防御性：qfq_ratio 直接为 NaN/±inf/<=0 时同样置 null（Polars 中 NaN > 0 为 True）。"""
    df = pl.DataFrame(
        {
            "qfq_ratio": [float("nan"), float("inf"), float("-inf"), -1.0, 0.0, 2.0],
            "vol": [100.0] * 6,
        }
    )
    result = df.with_columns(_qfq_vol_expr())

    assert result["qfq_vol"].to_list()[:5] == [None] * 5
    assert result["qfq_vol"].to_list()[5] == pytest.approx(50.0)


@pytest.mark.parametrize("dirty_vol", [float("nan"), float("inf"), float("-inf")])
def test_qfq_vol_null_when_vol_not_finite(dirty_vol):
    """D04-05 / R21: ``vol`` 自身非有限（NaN/±inf）时 qfq_vol 置 null，不回退脏量。

    与 ``qfq_ratio`` 脏值同级：``inf`` 除有限比率仍为 ``inf``，Polars 中 ``inf >= 阈值``
    为 True，脏量会穿透下游量比门槛。此用例在 Polars 原生 DataFrame 上构造 NaN
    （``pl.from_pandas`` 默认 ``nan_to_null=True`` 会把 pandas NaN 转 null，掩盖该分支）。
    """
    df = pl.DataFrame(
        {
            "qfq_ratio": [1.0, 1.0],
            "vol": [dirty_vol, 200.0],
        }
    )
    result = df.with_columns(_qfq_vol_expr())

    assert result["qfq_vol"].to_list() == [None, pytest.approx(200.0)]


def _make_volume_gate_history(
    *,
    n_days: int = 10,
    adj_factor_first: float | None = 1.0,
    vol_overrides: dict[int, float] | None = None,
) -> pd.DataFrame:
    """构造 rsi_period=2（day_count 门槛 10）下的缓变价格 + 末日放量历史。

    ``adj_factor_first=None`` 模拟前导复权因子缺口（数据库 NULL → pandas NaN → Polars null）；
    ``vol_overrides`` 按下标覆盖成交量，用于注入 ``inf``/``NaN`` 脏量。
    """
    end_date = datetime.date(2024, 6, 14)
    dates = [end_date - datetime.timedelta(days=i) for i in range(n_days)]
    dates.reverse()
    vols = [100.0] * (n_days - 1) + [300.0]
    for idx, value in (vol_overrides or {}).items():
        vols[idx] = value
    adj_factors: list[float | None] = [1.0] * n_days
    if adj_factor_first is None:
        adj_factors[0] = None
    return pd.DataFrame(
        {
            "ts_code": ["000001.SZ"] * n_days,
            "trade_date": [d.strftime("%Y%m%d") for d in dates],
            "open": [10.0] * n_days,
            "high": [10.5] * n_days,
            "low": [9.5] * n_days,
            "close": [10.0 - i * 0.1 for i in range(n_days)],
            "vol": vols,
            "adj_factor": adj_factors,
        }
    )


_DAY_COUNT_SNAPSHOT = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [9.0]})
_DAY_COUNT_END = datetime.date(2024, 6, 14)


def test_day_count_counts_finite_qfq_close_not_raw_close():
    """D04-05 / R21: day_count 须按复权口径可用 K 线根数计，前导缺口不放大门槛通过性。

    rsi_period=2 → 门槛 10；10 根 K 线中首根无复权因子（qfq_close 为 null）时，可用根数
    仅 9 → 标的必须被排除。修复前用未复权 ``close.count()`` 计满 10 根，未收敛的 RSI
    被当作超跌放行。
    """
    gap_hist = _make_volume_gate_history(adj_factor_first=None)
    assert _compute_rsi_filter(gap_hist, _DAY_COUNT_SNAPSHOT, _DAY_COUNT_END, 2, 101, 1.0).empty

    # 正对照：同行情但复权因子完整（10 根可用）应入选，且量比为 300 / 100 = 3.0
    control = _compute_rsi_filter(_make_volume_gate_history(), _DAY_COUNT_SNAPSHOT, _DAY_COUNT_END, 2, 101, 1.0)
    assert control["ts_code"].tolist() == ["000001.SZ"]
    assert control["vol_ratio_5d"].iloc[0] == pytest.approx(3.0)


@pytest.mark.parametrize("dirty_vol", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_volume_denies_selection(dirty_vol):
    """D04-05 / R21: 当日量能为 NaN/±inf 时量比缺失 → 标的不得入选（Polars 比较恒 True）。

    修复前 ``inf >= vol_ratio_threshold`` 为 True，放量脏数据直接穿透门槛。
    """
    dirty_hist = _make_volume_gate_history(vol_overrides={9: dirty_vol})
    assert _compute_rsi_filter(dirty_hist, _DAY_COUNT_SNAPSHOT, _DAY_COUNT_END, 2, 101, 1.0).empty


@pytest.mark.parametrize("dirty_vol", [float("nan"), float("inf")])
def test_partial_volume_window_marks_ratio_untrustworthy(dirty_vol):
    """D04-05 / R21: 分母 5 日窗口内任一根量能不可信即整体不可信，不用部分窗口算均值。

    倒数第 2 根量能脏（落在末日 shift(1) 的 5 日窗口内，但当日量本身正常）：窗口缺失
    即为 null，量比随之缺失 → 显式排除。修复前 ``inf`` 在窗口内会算出 0 量比（300/inf），
    仅因量比 < 阈值被排除；``NaN``/缺失则依赖 rolling_mean 窗口语义，此处一并锁定。
    """
    partial_hist = _make_volume_gate_history(vol_overrides={8: dirty_vol})
    assert _compute_rsi_filter(partial_hist, _DAY_COUNT_SNAPSHOT, _DAY_COUNT_END, 2, 101, 1.0).empty

    # 正对照：同位置换成正常量应入选（防误杀）
    assert not _compute_rsi_filter(
        _make_volume_gate_history(vol_overrides={8: 100.0}), _DAY_COUNT_SNAPSHOT, _DAY_COUNT_END, 2, 101, 1.0
    ).empty


def test_dirty_adj_factor_leading_row_blocks_vol_ratio():
    """D04-01 集成：前导脏因子所在行进入量比窗口时，vol_ratio_5d 为 null → 标的被排除。

    6 日窗口、RSI 周期 1（门槛 day_count >= 5）：首行 adj_factor 为 NaN，旧实现把该行
    成交量回退为未复权 100，末日量比 = 300 / mean(前5日 100) = 3.0 → 被误选；修复后
    首行 qfq_vol 为 null，rolling_mean 窗口含 null → 量比缺失 → 显式排除。
    """
    n_days = 6
    dates = [datetime.date(2024, 6, 14) - datetime.timedelta(days=i) for i in range(n_days)]
    dates.reverse()
    history_pdf = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"] * n_days,
            "trade_date": [d.strftime("%Y%m%d") for d in dates],
            "open": [10.0] * n_days,
            "high": [10.5] * n_days,
            "low": [9.5] * n_days,
            "close": [10.0 + (i % 7) * 0.1 for i in range(n_days)],
            "vol": [100.0] * (n_days - 1) + [300.0],
            "adj_factor": [float("nan")] + [1.0] * (n_days - 1),
            "amount": [10000.0] * n_days,
            "pct_chg": [-0.5] * n_days,
        }
    )
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [10.5]})

    result = _compute_rsi_filter(history_pdf, snapshot, datetime.date(2024, 6, 14), 1, 101, 1.0)

    assert result.empty


def test_flat_close_rsi_missing_is_excluded_not_admitted_as_neutral():
    """R21（检视 09-24 §3.5）: 全平盘 → RSI 无定义，按缺失显式排除而非填中性 50。

    阈值取 101（> 50）构造「填中性 50 会被当作超跌放行」的场景：
    修复前 fill_nan(50.0) 使全平盘标的以 RSI = 50 通过 `< 101` 被误选为超跌股；
    修复后 RSI 为 null，经 _compute_rsi_filter 的显式 ``is_not_null()`` 过滤被排除——
    无法计算 RSI 的标的既不算超跌也不算中性，不因阈值高低而放行。
    """
    n_days = 60
    dates = [datetime.date(2024, 6, 14) - datetime.timedelta(days=i) for i in range(n_days)]
    dates.reverse()
    history_pdf = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"] * n_days,
            "trade_date": [d.strftime("%Y%m%d") for d in dates],
            "open": [10.0] * n_days,
            "high": [10.0] * n_days,
            "low": [10.0] * n_days,
            "close": [10.0] * n_days,  # 全平盘：无涨无跌 → rs = 0/0 → RSI 无定义
            "vol": [100.0] * n_days,
            "adj_factor": [1.0] * n_days,
            "amount": [10000.0] * n_days,
            "pct_chg": [0.0] * n_days,
        }
    )
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [10.0]})

    flat_result = _compute_rsi_filter(history_pdf, snapshot, datetime.date(2024, 6, 14), 2, 101, 0.5)
    assert flat_result.empty

    # 正对照：同参数下价格缓变（RSI 可计算）应选出该标的，证明空集源于 RSI 缺失
    history_pdf["close"] = [10.0 + (i % 7) * 0.1 for i in range(n_days)]
    control = _compute_rsi_filter(history_pdf, snapshot, datetime.date(2024, 6, 14), 2, 101, 0.5)
    assert len(control) == 1
    assert control.iloc[0]["ts_code"] == "000001.SZ"


def _make_dp_for_prefetch():
    dp = MagicMock()
    dp.cache = MagicMock()
    dp.trade_calendar = MagicMock()
    dp.trade_calendar.get_start_date_by_trade_days = AsyncMock(return_value=datetime.date(2024, 5, 15))
    return dp


async def test_no_dp_returns_early():
    s = OversoldStrategy()
    prefetched = PreFetchedContext()
    result = await s._prefetch_strategy_specific(pd.DataFrame(), {}, prefetched)
    assert result is prefetched


async def test_prefetch_indicators():
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    dp.cache.get_daily_indicators_bulk = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = datetime.date(2024, 6, 14)
    context = {"data_processor": dp}
    result = await s._prefetch_strategy_specific(candidates, context, prefetched)
    assert result.indicators is not None


async def test_prefetch_indicators_no_start_date():
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    dp.trade_calendar.get_start_date_by_trade_days = AsyncMock(return_value=None)
    dp.cache.get_daily_indicators_bulk = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = datetime.date(2024, 6, 14)
    context = {"data_processor": dp}
    await s._prefetch_strategy_specific(candidates, context, prefetched)


async def test_prefetch_indicators_exception():
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    dp.cache.get_daily_indicators_bulk = AsyncMock(side_effect=Exception("db error"))
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = datetime.date(2024, 6, 14)
    context = {"data_processor": dp}
    await s._prefetch_strategy_specific(candidates, context, prefetched)


async def test_prefetch_sector_stats():
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    screening_data = pd.DataFrame({"ts_code": ["000001.SZ"], "industry_sw_l2": ["电子"], "pct_chg": [-2.0]})
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = datetime.date(2024, 6, 14)
    context = {"data_processor": dp, "screening_data": screening_data}
    result = await s._prefetch_strategy_specific(candidates, context, prefetched)
    assert result.sector_stats is not None


async def test_prefetch_market_data():
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    idx_df = pd.DataFrame(
        {
            "ts_code": [
                "000001.SH",
                "000001.SH",
                "399001.SZ",
                "399001.SZ",
                "399006.SZ",
                "399006.SZ",
            ],
            "trade_date": [
                "20240613",
                "20240614",
                "20240613",
                "20240614",
                "20240613",
                "20240614",
            ],
            "close": [3100.0, 3120.0, 9500.0, 9520.0, 2100.0, 2110.0],
            "pct_chg": [0.5, 0.6, -0.3, 0.2, 1.0, 0.5],
        }
    )
    dp.cache.get_index_daily_range = AsyncMock(return_value=idx_df)
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = datetime.date(2024, 6, 14)
    context = {"data_processor": dp}
    result = await s._prefetch_strategy_specific(candidates, context, prefetched)
    assert result.market_context is not None


async def test_prefetch_market_data_empty_index():
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    dp.cache.get_index_daily_range = AsyncMock(return_value=pd.DataFrame())
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = datetime.date(2024, 6, 14)
    context = {"data_processor": dp}
    await s._prefetch_strategy_specific(candidates, context, prefetched)


async def test_prefetch_market_data_exception():
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    dp.cache.get_index_daily_range = AsyncMock(side_effect=Exception("db error"))
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = datetime.date(2024, 6, 14)
    context = {"data_processor": dp}
    await s._prefetch_strategy_specific(candidates, context, prefetched)


async def test_prefetch_market_no_start_date():
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    dp.trade_calendar.get_start_date_by_trade_days = AsyncMock(return_value=None)
    idx_df = pd.DataFrame(
        {
            "ts_code": ["000001.SH"],
            "trade_date": ["20240614"],
            "close": [3100.0],
            "pct_chg": [0.5],
        }
    )
    dp.cache.get_index_daily_range = AsyncMock(return_value=idx_df)
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = datetime.date(2024, 6, 14)
    context = {"data_processor": dp}
    await s._prefetch_strategy_specific(candidates, context, prefetched)


async def test_prefetch_calendar_fallback_with_yyyymmdd_trade_date():
    """D04-03: 日历查询返回 None 时，YYYYMMDD 字符串须归一为 date 再减 50 日历日。"""
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    dp.trade_calendar.get_start_date_by_trade_days = AsyncMock(return_value=None)
    dp.cache.get_daily_indicators_bulk = AsyncMock(return_value=pd.DataFrame())
    dp.cache.get_index_daily_range = AsyncMock(return_value=pd.DataFrame())
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = "20250410"
    context = {"data_processor": dp}

    await s._prefetch_strategy_specific(candidates, context, prefetched)

    expected_start = datetime.date(2025, 2, 19)
    dp.cache.get_daily_indicators_bulk.assert_awaited_once_with(
        ts_code_list=["000001.SZ"],
        start_date=expected_start,
        end_date="20250410",
    )
    dp.cache.get_index_daily_range.assert_awaited_once_with(
        ts_code_list=list(SENTIMENT_INDICES),
        start_date=expected_start,
        end_date="20250410",
    )
    assert context["_metadata"]["calendar_fallback"] is True


async def test_prefetch_market_trend_bullish():
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    idx_data = []
    for i in range(25):
        idx_data.append(
            {
                "ts_code": "000001.SH",
                "trade_date": f"202406{10 + i:02d}",
                "close": 3000.0 + i * 5,
                "pct_chg": 0.3,
            }
        )
    idx_df = pd.DataFrame(idx_data)
    dp.cache.get_index_daily_range = AsyncMock(return_value=idx_df)
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = datetime.date(2024, 6, 14)
    context = {"data_processor": dp}
    result = await s._prefetch_strategy_specific(candidates, context, prefetched)
    if result.market_context and "000001.SH" in result.market_context:
        assert result.market_context["000001.SH"]["trend"] in [
            "多头趋势",
            "空头趋势",
            "震荡整理",
            "未知",
        ]


async def test_prefetch_no_trade_date():
    s = OversoldStrategy()
    dp = _make_dp_for_prefetch()
    candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
    prefetched = PreFetchedContext()
    prefetched.trade_date = None
    context = {"data_processor": dp}
    await s._prefetch_strategy_specific(candidates, context, prefetched)


class TestOversoldComputeSectorStats(unittest.TestCase):
    def test_normal(self):
        s = OversoldStrategy()
        data = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "industry_sw_l2": ["电子", "电子", "银行"],
                "pct_chg": [1.0, -2.0, 0.5],
            }
        )
        result = s._compute_sector_stats(data)
        self.assertIn("电子", result)
        self.assertEqual(result["电子"]["up_count"], 1)
        self.assertEqual(result["电子"]["down_count"], 1)
        self.assertIn("银行", result)

    def test_missing_columns(self):
        s = OversoldStrategy()
        data = pd.DataFrame({"ts_code": ["000001.SZ"]})
        result = s._compute_sector_stats(data)
        self.assertEqual(result, {})

    def test_sector_stats_with_sw_industry(self):
        """DAT-08③：screening_data 的 industry_sw_l2 列来自 screener_dao LATERAL join 的
        申万二级行业，_compute_sector_stats 应按申万二级行业名分组统计。"""
        s = OversoldStrategy()
        data = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "600519.SH"],
                "industry_sw_l2": ["银行Ⅱ", "银行Ⅱ", "白酒Ⅱ"],
                "pct_chg": [1.0, -0.5, 2.0],
            }
        )
        result = s._compute_sector_stats(data)
        self.assertIn("银行Ⅱ", result)
        self.assertEqual(result["银行Ⅱ"]["count"], 2)
        self.assertEqual(result["银行Ⅱ"]["up_count"], 1)
        self.assertEqual(result["银行Ⅱ"]["down_count"], 1)
        self.assertIn("白酒Ⅱ", result)
        self.assertEqual(result["白酒Ⅱ"]["up_count"], 1)

    def test_null_industry_grouped_as_unknown(self):
        """D2-m2: industry_sw_l2 为 NULL 的样本不应被 groupby dropna=True 静默丢弃，
        应归入「未知」组，使行业计数口径完整。"""
        s = OversoldStrategy()
        data = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "industry_sw_l2": ["电子", None, float("nan")],
                "pct_chg": [1.0, -2.0, 0.5],
            }
        )
        result = s._compute_sector_stats(data)
        self.assertIn("电子", result)
        self.assertIn("未知", result)
        self.assertEqual(result["未知"]["count"], 2)
        self.assertEqual(result["未知"]["up_count"], 1)
        self.assertEqual(result["未知"]["down_count"], 1)
        # 总样本数不丢失：电子 1 + 未知 2 = 3
        total_count = sum(stats["count"] for stats in result.values())
        self.assertEqual(total_count, 3)


class TestOversoldBuildTurnoverContextBranches(unittest.TestCase):
    def test_shrink_trend(self):
        s = OversoldStrategy()
        indicators = []
        for i in range(20):
            indicators.append(
                {
                    "ts_code": "000001.SZ",
                    "trade_date": f"202403{1 + i:02d}",
                    "turnover_rate": 1.0 + i * 0.1,
                }
            )
        indicators[-1]["turnover_rate"] = 0.5
        indicators_df = pd.DataFrame(indicators)
        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_turnover_context(row, prefetched)
        self.assertIn("缩量下跌", result[0])

    def test_expand_trend(self):
        s = OversoldStrategy()
        indicators = []
        for i in range(20):
            indicators.append(
                {
                    "ts_code": "000001.SZ",
                    "trade_date": f"202403{1 + i:02d}",
                    "turnover_rate": 1.0 + i * 0.1,
                }
            )
        indicators[-1]["turnover_rate"] = 5.0
        indicators_df = pd.DataFrame(indicators)
        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_turnover_context(row, prefetched)
        self.assertIn("放量下跌", result[0])

    def test_stable_turnover(self):
        s = OversoldStrategy()
        indicators = []
        for i in range(20):
            indicators.append(
                {
                    "ts_code": "000001.SZ",
                    "trade_date": f"202403{1 + i:02d}",
                    "turnover_rate": 3.0,
                }
            )
        indicators_df = pd.DataFrame(indicators)
        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_turnover_context(row, prefetched)
        self.assertIn("相对平稳", result[0])

    def test_nan_values(self):
        s = OversoldStrategy()
        indicators_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000001.SZ"],
                "trade_date": ["20240301", "20240302", "20240303"],
                "turnover_rate": [float("nan"), float("nan"), float("nan")],
            }
        )
        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_turnover_context(row, prefetched)
        self.assertIn("无效值", result[0])

    def test_no_stock_data(self):
        s = OversoldStrategy()
        indicators_df = pd.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "trade_date": ["20240301"],
                "turnover_rate": [3.0],
            }
        )
        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_turnover_context(row, prefetched)
        self.assertIn("当日无记录", result[0])


class TestOversoldBuildSupportContextExtended(unittest.TestCase):
    def test_full_120_day_support(self):
        s = OversoldStrategy()
        history_data = []
        base = datetime.date(2024, 1, 1)
        for i in range(130):
            d = base + datetime.timedelta(days=i)
            history_data.append(
                {
                    "trade_date": d.strftime("%Y%m%d"),
                    "open": 10.0 + i * 0.01,
                    "high": 10.5 + i * 0.01,
                    "low": 9.5 + i * 0.01,
                    "close": 10.0 + i * 0.01,
                    "vol": 1000.0 + i * 10,
                    "adj_factor": 1.0,
                }
            )
        history_df = pd.DataFrame(history_data)
        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}
        row = {"ts_code": "000001.SZ", "close": 11.5}
        result = s._build_support_context(row, prefetched)
        self.assertIn("布林下轨", result[0])

    def test_max_volume_support(self):
        s = OversoldStrategy()
        history_data = []
        for i in range(65):
            vol = 5000.0 if i == 30 else 1000.0
            history_data.append(
                {
                    "trade_date": f"202403{str(i % 28 + 1).zfill(2)}",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "close": 10.0,
                    "vol": vol,
                    "adj_factor": 1.0,
                }
            )
        history_df = pd.DataFrame(history_data)
        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}
        row = {"ts_code": "000001.SZ", "close": 10.5}
        result = s._build_support_context(row, prefetched)
        self.assertIsInstance(result, tuple)

    def test_empty_history_dict(self):
        s = OversoldStrategy()
        prefetched = PreFetchedContext()
        prefetched.history = {}
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_support_context(row, prefetched)
        self.assertIn("暂不可用", result[0])

    def test_close_zero_or_negative(self):
        s = OversoldStrategy()
        history_df = pd.DataFrame(
            {
                "trade_date": [f"202403{i:02d}" for i in range(1, 26)],
                "open": [10.0] * 25,
                "high": [10.5] * 25,
                "low": [9.5] * 25,
                "close": [10.0] * 25,
                "vol": [1000.0] * 25,
            }
        )
        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}
        row = {"ts_code": "000001.SZ", "close": 0}
        result = s._build_support_context(row, prefetched)
        self.assertIn("无效", result[0])

    def test_data_less_than_20(self):
        s = OversoldStrategy()
        history_df = pd.DataFrame(
            {
                "trade_date": [f"202403{i:02d}" for i in range(1, 10)],
                "open": [10.0] * 9,
                "high": [10.5] * 9,
                "low": [9.5] * 9,
                "close": [10.0] * 9,
                "vol": [1000.0] * 9,
            }
        )
        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_support_context(row, prefetched)
        self.assertIsInstance(result, tuple)


class TestOversoldBuildMarketContextBranches(unittest.TestCase):
    def test_market_context_str_precedence(self):
        s = OversoldStrategy()
        prefetched = PreFetchedContext()
        prefetched.market_context_str = "大盘环境: 自定义大盘文本"
        prefetched.market_context = {"000001.SH": {"pct_chg": 1.0, "trend": "多头趋势"}}
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_market_context(row, prefetched)
        self.assertIn("自定义大盘文本", result[0])

    def test_market_context_non_dict_entry(self):
        s = OversoldStrategy()
        prefetched = PreFetchedContext()
        prefetched.market_context = {"000001.SH": "not a dict"}
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_market_context(row, prefetched)
        self.assertIn("大盘环境", result)

    def test_market_context_down_trend(self):
        s = OversoldStrategy()
        prefetched = PreFetchedContext()
        prefetched.market_context = {
            "000001.SH": {"pct_chg": -1.5, "trend": "空头趋势"},
        }
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_market_context(row, prefetched)
        self.assertIn("下跌", result[0])

    def test_market_context_flat(self):
        s = OversoldStrategy()
        prefetched = PreFetchedContext()
        prefetched.market_context = {
            "000001.SH": {"pct_chg": 0.0, "trend": "震荡整理"},
        }
        row = {"ts_code": "000001.SZ", "close": 10.0}
        result = s._build_market_context(row, prefetched)
        self.assertIn("平盘", result[0])


class TestOversoldGetDynamicDescription(unittest.TestCase):
    def test_default_params(self):
        s = OversoldStrategy()
        result = s.get_dynamic_description({})
        self.assertEqual(result.key, "strategy_oversold_dynamic_desc")
        self.assertEqual(result.params["period"], 14)
        self.assertEqual(result.params["threshold"], 30)

    def test_custom_params(self):
        s = OversoldStrategy()
        result = s.get_dynamic_description({"rsi_period": 7, "rsi_threshold": 25})
        self.assertEqual(result.key, "strategy_oversold_dynamic_desc")
        self.assertEqual(result.params["period"], 7)
        self.assertEqual(result.params["threshold"], 25)


class TestOversoldSortForAI(unittest.TestCase):
    def test_empty_df(self):
        s = OversoldStrategy()
        result = s._sort_for_ai(pd.DataFrame())
        self.assertTrue(result.empty)

    def test_sort_with_rsi_and_amount(self):
        s = OversoldStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "rsi_14": [25, 20],
                "amount": [5000, 10000],
            }
        )
        result = s._sort_for_ai(df)
        self.assertEqual(result.iloc[0]["ts_code"], "000002.SZ")

    def test_sort_with_vol_no_amount(self):
        s = OversoldStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "rsi_14": [25, 20],
                "vol": [5000, 10000],
            }
        )
        result = s._sort_for_ai(df)
        self.assertEqual(len(result), 2)

    def test_sort_with_total_mv(self):
        s = OversoldStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "rsi_14": [25, 25],
                "amount": [5000, 5000],
                "total_mv": [1000, 2000],
            }
        )
        result = s._sort_for_ai(df)
        self.assertEqual(len(result), 2)

    def test_sort_no_sort_cols(self):
        s = OversoldStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "close": [10.0, 20.0],
            }
        )
        result = s._sort_for_ai(df)
        self.assertEqual(len(result), 2)


class TestOversoldGetAiContext(unittest.TestCase):
    def test_with_rsi_feature(self):
        s = OversoldStrategy()
        row = {
            "ts_code": "000001.SZ",
            "_rsi_period": 14,
            "rsi_14": 25,
            "_rsi_threshold": 30,
            "_vol_ratio_threshold": 1.5,
            "_rsi_feature_text": "连续超卖3天",
        }
        result = s.get_ai_context(row)
        self.assertIn("超跌", result)
        self.assertIn("形态反馈", result)

    def test_without_rsi_feature(self):
        s = OversoldStrategy()
        row = {
            "ts_code": "000001.SZ",
            "_rsi_period": 14,
            "rsi_14": 25,
            "_rsi_threshold": 30,
        }
        result = s.get_ai_context(row)
        self.assertIn("超跌", result)
        self.assertNotIn("形态反馈", result)

    def test_rsi_feature_excluded_text(self):
        s = OversoldStrategy()
        row = {
            "ts_code": "000001.SZ",
            "_rsi_period": 14,
            "rsi_14": 25,
            "_rsi_threshold": 30,
            "_rsi_feature_text": "暂不解读",
        }
        result = s.get_ai_context(row)
        self.assertNotIn("形态反馈", result)

    def test_rsi_feature_insufficient_history(self):
        s = OversoldStrategy()
        row = {
            "ts_code": "000001.SZ",
            "_rsi_period": 14,
            "rsi_14": 25,
            "_rsi_threshold": 30,
            "_rsi_feature_text": "历史数据不足",
        }
        result = s.get_ai_context(row)
        self.assertNotIn("形态反馈", result)


# --- TestOversoldMathFilterCPUOffload (R16: offload CPU ops to thread pool) ---


def _make_history_pdf_for_rsi():
    """Build 75-day descending-price history so RSI(14) < 30 is satisfied for one ts_code.

    SC-05: day_count 门槛 period*5=70，60 天数据会被全过滤，故扩到 75 天。
    """
    n_days = 75
    dates = [datetime.date(2024, 6, 14) - datetime.timedelta(days=i) for i in range(n_days)]
    dates.reverse()
    return pd.DataFrame(
        {
            "ts_code": ["000001.SZ"] * n_days,
            "trade_date": [d.strftime("%Y%m%d") for d in dates],
            "open": [10.0] * n_days,
            "high": [10.5] * n_days,
            "low": [9.5] * n_days,
            "close": [10.0 - i * 0.05 for i in range(n_days)],
            "vol": [1000.0 + i * 50 for i in range(n_days)],
            "adj_factor": [1.0] * n_days,
            "amount": [10000.0 + i * 500 for i in range(n_days)],
            "pct_chg": [-0.5] * n_days,
        }
    )


def _make_context_for_math_filter(dp, snapshot, trade_date=None):
    ctx = {
        "screening_data": snapshot,
        "data_processor": dp,
        "params": {},
    }
    if trade_date is not None:
        ctx["trade_date"] = trade_date
    return ctx


async def test_math_filter_run_async_called_with_cpu_task_type():
    """_math_filter should call run_async(TaskType.CPU, ...) for the CPU pipeline."""
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})
    context = _make_context_for_math_filter(dp, snapshot, datetime.date(2024, 6, 14))

    with patch.object(ThreadPoolManager, "run_async", new_callable=AsyncMock) as mock_run_async:
        mock_run_async.return_value = pd.DataFrame()
        await s._math_filter(context, 14, 30, 0.5)

        assert mock_run_async.call_count == 1
        call_args = mock_run_async.call_args
        assert call_args[0][0] == TaskType.CPU


async def test_math_filter_from_pandas_offloaded_to_thread_pool():
    """pl.from_pandas must run inside the run_async callable, not in the event loop (R16)."""
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})
    context = _make_context_for_math_filter(dp, snapshot, datetime.date(2024, 6, 14))

    called_before_run_async = [False]
    run_async_called = [False]
    real_from_pandas = pl.from_pandas

    def tracking_from_pandas(*args, **kwargs):
        if not run_async_called[0]:
            called_before_run_async[0] = True
        return real_from_pandas(*args, **kwargs)

    async def mock_run_async(task_type, func, *args, **kwargs):
        run_async_called[0] = True
        try:
            return func()
        except Exception:
            return pd.DataFrame()

    with patch("strategies.oversold_strategy.pl.from_pandas", side_effect=tracking_from_pandas):
        with patch.object(ThreadPoolManager, "run_async", side_effect=mock_run_async):
            await s._math_filter(context, 14, 30, 0.5)

    assert not called_before_run_async[0], (
        "pl.from_pandas must be offloaded to thread pool (called inside run_async callable), not in the event loop"
    )


async def test_math_filter_merge_offloaded_to_thread_pool():
    """pd.merge must run inside the run_async callable, not in the event loop (R16)."""
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})
    context = _make_context_for_math_filter(dp, snapshot, datetime.date(2024, 6, 14))

    captured_callable = None
    captured_args: tuple = ()
    merge_called = [False]
    real_merge = pd.merge

    def tracking_merge(*args, **kwargs):
        merge_called[0] = True
        return real_merge(*args, **kwargs)

    async def mock_run_async(task_type, func, *args, **kwargs):
        nonlocal captured_callable, captured_args
        captured_callable = func
        captured_args = args
        # Do NOT execute func here; return empty pandas DataFrame to short-circuit
        return pd.DataFrame()

    with patch("pandas.merge", side_effect=tracking_merge):
        with patch.object(ThreadPoolManager, "run_async", side_effect=mock_run_async):
            await s._math_filter(context, 14, 30, 0.5)

        assert captured_callable is not None, "run_async should have been called with a callable"
        # Before invoking the callable, merge must not have been called in event loop
        assert not merge_called[0], "pd.merge must not be called in event loop before run_async callable executes"
        # Invoke the callable with its captured args (simulating thread pool execution).
        # Must run inside the pandas.merge patch so tracking_merge can observe the call.
        captured_callable(*captured_args)
        # After invoking, merge must have been called (proves it's inside the callable)
        assert merge_called[0], "pd.merge must be called inside the run_async callable"


async def test_math_filter_sort_values_offloaded_to_thread_pool():
    """DataFrame.sort_values must run inside the run_async callable, not in the event loop (R16)."""
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})
    context = _make_context_for_math_filter(dp, snapshot, datetime.date(2024, 6, 14))

    captured_callable = None
    captured_args: tuple = ()
    sort_values_called = [False]
    real_sort_values = pd.DataFrame.sort_values

    def tracking_sort_values(self, *args, **kwargs):
        sort_values_called[0] = True
        return real_sort_values(self, *args, **kwargs)

    async def mock_run_async(task_type, func, *args, **kwargs):
        nonlocal captured_callable, captured_args
        captured_callable = func
        captured_args = args
        return pd.DataFrame()

    with patch("pandas.DataFrame.sort_values", tracking_sort_values):
        with patch.object(ThreadPoolManager, "run_async", side_effect=mock_run_async):
            await s._math_filter(context, 14, 30, 0.5)

        assert captured_callable is not None, "run_async should have been called with a callable"
        assert not sort_values_called[0], (
            "sort_values must not be called in event loop before run_async callable executes"
        )
        # Invoke inside the sort_values patch so tracking_sort_values can observe the call.
        captured_callable(*captured_args)
        assert sort_values_called[0], "sort_values must be called inside the run_async callable"


async def test_math_filter_cancelled_error_propagates():
    """CancelledError raised by run_async must propagate, not be swallowed by except Exception (R2)."""
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})
    context = _make_context_for_math_filter(dp, snapshot, datetime.date(2024, 6, 14))

    async def raise_cancelled(*args, **kwargs):
        raise asyncio.CancelledError()

    with patch.object(ThreadPoolManager, "run_async", side_effect=raise_cancelled):
        with pytest.raises(asyncio.CancelledError):
            await s._math_filter(context, 14, 30, 0.5)


async def test_math_filter_result_columns_and_sort_preserved():
    """After offload, result must keep expected columns and remain sorted by RSI ascending."""
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
    snapshot = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"],
            "name": ["Test"],
            "close": [7.0],
            "industry": ["电子"],
        }
    )
    context = _make_context_for_math_filter(dp, snapshot, datetime.date(2024, 6, 14))

    result = await s._math_filter(context, 14, 30, 0.5)
    assert isinstance(result, pd.DataFrame)
    assert not result.empty
    # Required columns from snapshot + RSI computation
    for col in ("ts_code", "rsi_14", "vol_ratio_5d"):
        assert col in result.columns, f"Missing expected column: {col}"
    # Sorted by rsi_14 ascending
    rsi_values = result["rsi_14"].tolist()
    assert rsi_values == sorted(rsi_values), "Result must be sorted by rsi_14 ascending"


# --- SC-01: OversoldStrategy（非 Polars 基类）经 filter_exclude_st 统一排除 ST ---


def _fake_compute_rsi_filter(history_pdf, snapshot_df, *args, **kwargs):
    """接线测试替身：直接透传（已过滤的）snapshot_df，绕过真实 RSI 计算。"""
    return snapshot_df


class TestOversoldExcludeSt:
    @staticmethod
    def _snapshot_with_st():
        return pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "600001.SS"],
                "name": ["平安银行", "万科A", "*ST 某某"],
                "close": [7.0, 8.0, 5.0],
                "is_st": [False, False, True],
            }
        )

    @staticmethod
    def _make_context(dp, snapshot):
        return _make_context_for_math_filter(dp, snapshot, datetime.date(2024, 6, 14))

    async def test_math_filter_excludes_st_and_reports_warning(self):
        """SC-01: _math_filter 先排除 ST 行再进入 RSI 管线，排除数量上报 D3-4 warnings。"""
        s = OversoldStrategy()
        dp = _make_dp_for_math_filter()
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
        snapshot = self._snapshot_with_st()
        context = self._make_context(dp, snapshot)

        with patch("strategies.oversold_strategy._compute_rsi_filter", side_effect=_fake_compute_rsi_filter):
            result = await s._math_filter(context, 14, 30, 0.5)

        assert "600001.SS" not in result["ts_code"].tolist()
        assert set(result["ts_code"].tolist()) == {"000001.SZ", "000002.SZ"}
        warnings = context.get("warnings", [])
        assert len(warnings) == 1
        assert warnings[0].key == "strategy_excluded_st"
        assert warnings[0].params == {"count": 1}

    async def test_math_filter_context_disable_keeps_st(self):
        """ctx["exclude_st"]=False 运行时关闭排除（与 PolarsBaseStrategy 语义一致）。"""
        s = OversoldStrategy()
        dp = _make_dp_for_math_filter()
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
        snapshot = self._snapshot_with_st()
        context = self._make_context(dp, snapshot)
        context["exclude_st"] = False

        with patch("strategies.oversold_strategy._compute_rsi_filter", side_effect=_fake_compute_rsi_filter):
            result = await s._math_filter(context, 14, 30, 0.5)

        assert len(result) == 3
        assert "600001.SS" in result["ts_code"].tolist()
        assert context.get("warnings") is None

    async def test_math_filter_no_st_no_warning(self):
        """无 ST 行时不产生警告（避免空噪音）。"""
        s = OversoldStrategy()
        dp = _make_dp_for_math_filter()
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
        snapshot = pd.DataFrame(
            {"ts_code": ["000001.SZ", "000002.SZ"], "name": ["平安银行", "万科A"], "close": [7.0, 8.0]}
        )
        context = self._make_context(dp, snapshot)

        with patch("strategies.oversold_strategy._compute_rsi_filter", side_effect=_fake_compute_rsi_filter):
            result = await s._math_filter(context, 14, 30, 0.5)

        assert len(result) == 2
        assert context.get("warnings") is None

    async def test_math_filter_null_is_st_treated_as_non_st(self):
        """NULL is_st（stock_basic.name 可空）按非 ST 保留且不计入排除数。"""
        s = OversoldStrategy()
        dp = _make_dp_for_math_filter()
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
        snapshot = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "600001.SS"],
                "name": ["平安银行", "万科A", "*ST 某某"],
                "close": [7.0, 8.0, 5.0],
                "is_st": [False, None, True],
            }
        )
        context = self._make_context(dp, snapshot)

        with patch("strategies.oversold_strategy._compute_rsi_filter", side_effect=_fake_compute_rsi_filter):
            result = await s._math_filter(context, 14, 30, 0.5)

        assert "000002.SZ" in result["ts_code"].tolist()
        assert "600001.SS" not in result["ts_code"].tolist()
        warnings = context.get("warnings", [])
        assert len(warnings) == 1
        assert warnings[0].params == {"count": 1}


# --- G1/G3: OversoldStrategy（pandas 路径）退市整理期排除接线（review09-24-dim01-major01） ---


class TestOversoldExcludeDelisting:
    """G1: 退市排除与 Polars 路径同源；G3: 端到端经 _math_filter 验证接线生效。"""

    @staticmethod
    def _make_context(dp, snapshot):
        return _make_context_for_math_filter(dp, snapshot, datetime.date(2024, 6, 14))

    async def test_math_filter_excludes_delisting_and_reports_warning(self):
        """_math_filter 紧随 ST 排除后接线退市排除，排除数经 D3-4 warnings 上报。"""
        s = OversoldStrategy()
        dp = _make_dp_for_math_filter()
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
        snapshot = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "600999.SS"],
                "name": ["平安银行", "万科A", "某某退"],
                "close": [7.0, 8.0, 5.0],
                "is_delisting": [False, False, True],
            }
        )
        context = self._make_context(dp, snapshot)

        with patch("strategies.oversold_strategy._compute_rsi_filter", side_effect=_fake_compute_rsi_filter):
            result = await s._math_filter(context, 14, 30, 0.5)

        assert "600999.SS" not in result["ts_code"].tolist(), "退市行必须经 _math_filter 接线被排除"
        assert set(result["ts_code"].tolist()) == {"000001.SZ", "000002.SZ"}
        warnings = context.get("warnings", [])
        assert len(warnings) == 1
        assert warnings[0].key == "strategy_excluded_delisting"
        assert warnings[0].params == {"count": 1}

    async def test_math_filter_delisting_excluded_even_when_st_disabled(self):
        """退市排除无用户开关：exclude_st=False 仅保留 ST 行，退市行仍被排除。"""
        s = OversoldStrategy()
        dp = _make_dp_for_math_filter()
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=_make_history_pdf_for_rsi())
        snapshot = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "600001.SS", "600999.SS"],
                "name": ["平安银行", "*ST 某某", "某某退"],
                "close": [7.0, 6.0, 5.0],
                "is_st": [False, True, False],
                "is_delisting": [False, False, True],
            }
        )
        context = self._make_context(dp, snapshot)
        context["exclude_st"] = False

        with patch("strategies.oversold_strategy._compute_rsi_filter", side_effect=_fake_compute_rsi_filter):
            result = await s._math_filter(context, 14, 30, 0.5)

        assert set(result["ts_code"].tolist()) == {"000001.SZ", "600001.SS"}
        assert [m.key for m in context.get("warnings", [])] == ["strategy_excluded_delisting"]


# --- MAJOR-02: 取数窗口随 RSI 周期驱动 + day_count 门槛空集诊断 ---


def _make_long_history_pdf(n_days: int, end_date: datetime.date = datetime.date(2024, 6, 14)) -> pd.DataFrame:
    """构造 n_days 根单调下跌日线（RSI 必然超跌），供窗口/门槛参数化测试复用。"""
    dates = [end_date - datetime.timedelta(days=i) for i in range(n_days)]
    dates.reverse()
    return pd.DataFrame(
        {
            "ts_code": ["000001.SZ"] * n_days,
            "trade_date": [d.strftime("%Y%m%d") for d in dates],
            "open": [10.0] * n_days,
            "high": [10.5] * n_days,
            "low": [9.5] * n_days,
            "close": [10.0 - i * 0.05 for i in range(n_days)],
            "vol": [1000.0 + i * 50 for i in range(n_days)],
            "adj_factor": [1.0] * n_days,
            "amount": [10000.0 + i * 500 for i in range(n_days)],
            "pct_chg": [-0.5] * n_days,
        }
    )


@pytest.mark.parametrize("rsi_period", [14, 20, 24, 25, 30])
async def test_math_filter_window_scales_with_rsi_period(rsi_period):
    """MAJOR-02: 取数窗口随 rsi_period 扩张，滑块各档（含死档 25/30）均能选出必然超跌标的。

    替身把日历窗口 [start, end] 真实施加到行情切片上，使 day_count 受窗口约束——
    修复前窗口固定 120，period>=25 门槛 125+ 恒不可满足，本用例在 25/30 档失败。
    """
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    end_date = datetime.date(2024, 6, 14)
    history_pdf = _make_long_history_pdf(200, end_date)

    dp.trade_calendar.get_start_date_by_trade_days = AsyncMock(
        side_effect=lambda end, n: end - datetime.timedelta(days=n)
    )

    def _slice_by_window(**kwargs):
        start_s = kwargs["start_date"].strftime("%Y%m%d")
        end_s = kwargs["end_date"].strftime("%Y%m%d")
        mask = (history_pdf["trade_date"] >= start_s) & (history_pdf["trade_date"] <= end_s)
        return history_pdf[mask].reset_index(drop=True)

    dp.cache.quote_dao.get_daily_quotes = AsyncMock(side_effect=_slice_by_window)
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})
    context = _make_context_for_math_filter(dp, snapshot, end_date)

    result = await s._math_filter(context, rsi_period, 30, 0.5)

    assert not result.empty, f"period={rsi_period} 未能选出必然超跌标的"
    assert result["ts_code"].tolist() == ["000001.SZ"]
    window_arg = dp.trade_calendar.get_start_date_by_trade_days.call_args[0][1]
    assert window_arg >= rsi_period * 5


@pytest.mark.parametrize("rsi_period", [25, 30])
async def test_math_filter_insufficient_history_diagnostic(rsi_period):
    """MAJOR-02: 窗口内 K 线不足门槛时，空集须给出「历史长度不足」归因，不得静默（R21）。"""
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    end_date = datetime.date(2024, 6, 14)
    history_pdf = _make_long_history_pdf(60, end_date)  # 60 < period*5
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=history_pdf)
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})
    context = _make_context_for_math_filter(dp, snapshot, end_date)

    result = await s._math_filter(context, rsi_period, 30, 0.5)

    assert result.empty
    warnings = context.get("warnings", [])
    assert len(warnings) == 1
    assert warnings[0].key == "strategy_oversold_insufficient_history"
    assert warnings[0].params == {"period": rsi_period, "required": rsi_period * 5, "max": 60}


async def test_math_filter_no_history_warning_when_bars_sufficient():
    """MAJOR-02: 窗口内 K 线充足、空集由 RSI/量比导致时，不应误报历史不足。"""
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    end_date = datetime.date(2024, 6, 14)
    n_days = 200
    dates = [end_date - datetime.timedelta(days=i) for i in range(n_days)]
    dates.reverse()
    history_pdf = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"] * n_days,
            "trade_date": [d.strftime("%Y%m%d") for d in dates],
            "open": [10.0] * n_days,
            "high": [10.5] * n_days,
            "low": [9.5] * n_days,
            "close": [10.0 + i * 0.05 for i in range(n_days)],  # 单调上涨 → RSI 高
            "vol": [1000.0] * n_days,
            "adj_factor": [1.0] * n_days,
            "amount": [10000.0] * n_days,
            "pct_chg": [0.5] * n_days,
        }
    )
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=history_pdf)
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [13.0]})
    context = _make_context_for_math_filter(dp, snapshot, end_date)

    result = await s._math_filter(context, 14, 30, 0.5)

    assert result.empty
    assert context.get("warnings") is None


def _make_default_path_cache(signal_date, history_pdf, start_date):
    """UIR-F11-001: 构造默认回测路径所需的 CacheManager 替身（无外部 API）。

    覆盖 BacktestDataProvider.build_context 的本地 DAO 调用面 + oversold 历史窗口取数。
    """
    cache = MagicMock()
    cache.screener_dao.get_screening_data = AsyncMock(
        return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0], "is_tradable": [True]})
    )
    cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
    cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_daily_quotes = AsyncMock(return_value=history_pdf)
    cache.stock_dao.get_start_date_by_trade_days = AsyncMock(return_value=start_date)
    return cache


async def test_default_path_oversold_math_filter_uses_cache_and_calendar():
    """UIR-F11-001: 默认回测路径（data_processor=None）下 oversold 能取历史窗口并出信号。

    provider 未注入 DataProcessor 时须以 cache + TradeCalendarService(cache, None)
    组装最小历史上下文；否则 _math_filter 在取数前访问 dp.cache / dp.trade_calendar
    会抛 AttributeError，回测在历史窗口前即失败。
    """
    signal_date = datetime.date(2024, 6, 14)
    history_pdf = _make_long_history_pdf(200, signal_date)
    history_pdf.loc[history_pdf.index[-1], "vol"] = 50_000.0  # 末日放量满足量比门槛
    cache = _make_default_path_cache(signal_date, history_pdf, datetime.date(2024, 1, 15))

    provider = BacktestDataProvider(cache)  # data_processor=None → 默认历史上下文
    context = await provider.build_context(signal_date)

    result = await OversoldStrategy()._math_filter(context, 14, 30, 1.5)

    dp = context.get("data_processor")
    assert dp is not None
    assert dp.cache is cache
    assert dp.trade_calendar is provider.history_context.trade_calendar
    assert dp.trade_calendar._api is None  # 无 live API（DB + 离线两级）
    cache.stock_dao.get_start_date_by_trade_days.assert_awaited_once_with(signal_date, 120)
    kwargs = cache.quote_dao.get_daily_quotes.await_args.kwargs
    assert kwargs["end_date"] == signal_date
    assert kwargs["ts_code_list"] == ["000001.SZ"]
    assert not result.empty
    assert result["ts_code"].tolist() == ["000001.SZ"]


async def test_calendar_unavailable_yields_explicit_insufficient_history_warning():
    """日历无法确定窗口起点（返回 None）时，默认路径须显式归因「历史不足」而非静默无匹配。"""
    signal_date = datetime.date(2024, 6, 14)
    history_pdf = _make_long_history_pdf(30, signal_date)  # 30 < period*5
    cache = _make_default_path_cache(signal_date, history_pdf, None)

    provider = BacktestDataProvider(cache)
    context = await provider.build_context(signal_date)

    result = await OversoldStrategy()._math_filter(context, 14, 30, 1.5)

    assert result.empty
    assert context.get("_metadata", {}).get("calendar_fallback") is True
    keys = [w.key for w in context.get("warnings", [])]
    assert "strategy_oversold_insufficient_history" in keys


# --- D04-10: datetime 型 trade_date 归一 + 缺 adj_factor 失败关闭 ---


def _make_date_dtype_history_pdf(n_days: int, end_date: datetime.date) -> pd.DataFrame:
    """构造 trade_date 为 ``datetime.date`` 的下跌行情，使 Polars 推断为 ``pl.Date``。"""
    dates = [end_date - datetime.timedelta(days=i) for i in range(n_days)]
    dates.reverse()
    return pd.DataFrame(
        {
            "ts_code": ["000001.SZ"] * n_days,
            "trade_date": dates,  # datetime.date → Polars 推断为 pl.Date
            "open": [10.0] * n_days,
            "high": [10.5] * n_days,
            "low": [9.5] * n_days,
            "close": [10.0 - i * 0.05 for i in range(n_days)],
            "vol": [1000.0 + i * 50 for i in range(n_days)],
            "adj_factor": [1.0] * n_days,
            "amount": [10000.0 + i * 500 for i in range(n_days)],
            "pct_chg": [-0.5] * n_days,
        }
    )


async def test_math_filter_datetime_trade_date_with_time_matches_date_column():
    """D04-10: datetime.datetime（date 子类且带时间部分）经 to_date 归一后正常匹配 pl.Date。

    修复前 ``datetime.datetime(2025, 4, 10, 15, 0)`` 直接与 ``pl.Date`` 列比较静默返回 0 行。
    """
    s = OversoldStrategy()
    dp = _make_dp_for_math_filter()
    end_date = datetime.date(2025, 4, 10)
    history_pdf = _make_date_dtype_history_pdf(75, end_date)
    assert pl.from_pandas(history_pdf)["trade_date"].dtype == pl.Date
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=history_pdf)
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})
    context = _make_context_for_math_filter(dp, snapshot, datetime.datetime(2025, 4, 10, 15, 0))

    result = await s._math_filter(context, 14, 30, 0.5)

    assert not result.empty, "datetime 型 trade_date 不应被归一缺失而过滤为空"
    assert result["ts_code"].tolist() == ["000001.SZ"]


def test_compute_rsi_filter_missing_adj_factor_returns_empty(caplog):
    """D04-10 / R21: 缺 adj_factor 列时按失败关闭返回空表，不得回退未复权价筛选。"""
    end_date = datetime.date(2024, 6, 14)
    history_pdf = _make_date_dtype_history_pdf(75, end_date)
    snapshot = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "close": [7.0]})

    # 正对照：含 adj_factor 时同一数据可选出超跌标的
    control = _compute_rsi_filter(history_pdf, snapshot, end_date, 14, 30, 0.5)
    assert not control.empty

    history_without_adj = history_pdf.drop(columns=["adj_factor"])
    with caplog.at_level(logging.WARNING, logger="strategies.oversold_strategy"):
        result = _compute_rsi_filter(history_without_adj, snapshot, end_date, 14, 30, 0.5)

    assert result.empty, "缺 adj_factor 时必须失败关闭，不得用未复权价计算 RSI"
    assert any("adj_factor" in rec.getMessage() for rec in caplog.records), "缺 adj_factor 须记录 warning"


if __name__ == "__main__":
    unittest.main()
