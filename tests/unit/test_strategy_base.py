# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from core.i18n import Message

from data.persistence.quality_gate import QualityTier
from strategies.ai_mixin import AIStrategyMixin
from strategies.all_strategies import StrategyManager
from strategies.fundamental import (
    CashFlowStrategy,
    DividendStrategy,
    GrowthStrategy,
    LargePEStrategy,
    ValueStrategy,
)
from strategies.market import (
    BlockTradeStrategy,
    InstitutionalStrategy,
    NorthboundFlowStrategy,
    NorthboundHoldingStrategy,
    VolumeBreakoutStrategy,
)
from strategies.oversold_strategy import OversoldStrategy
from strategies.utils import fmt_val, safe_float

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _legacy_admission_allowed(monkeypatch):
    """旧链测试前提显式化（F05 fail-closed）：准入读取必须成功且为 allowed
    （pending 未开启迁移）才走旧链——读取异常现在安静停接，不再 fail-open。
    测试环境配置文件不存在触发 ConfigFreshReadError -> read_failed 停接，
    导致 run_ai_analysis 批量路径用例 mock 断言失败。"""
    from services.ai_service import scenario_dispatch

    config_service = MagicMock()
    config_service.get_snapshot = AsyncMock(
        return_value=MagicMock(migration_state="pending", migration_transition=None, scenario_routes=())
    )
    monkeypatch.setattr(scenario_dispatch, "_new_config_service", lambda: config_service)


@pytest.fixture
def strategies_ctx():
    mgr = StrategyManager()

    base_data = pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
            "name": ["Stock A", "Stock B", "Stock C"],
            "industry_sw_l2": ["Bank", "Real Estate", "Tech"],
            "pe_ttm": [10.0, 50.0, 5.0],
            "pb": [1.0, 5.0, 0.8],
            "dv_ttm": [3.0, 0.5, 4.5],
            "pct_chg": [3.0, 8.0, -4.0],
            "close": [10.0, 20.0, 15.0],
            "turnover_rate": [5.0, 1.0, 2.0],
            "total_mv": [6000000, 100000, 200000],
            "or_yoy": [25.0, 10.0, 5.0],
            "netprofit_yoy": [30.0, 5.0, -10.0],
            "roe": [16.0, 8.0, 5.0],
            "debt_to_assets": [40.0, 80.0, 60.0],
            "n_income": [5000.0, 2000.0, 1000.0],
            "grossprofit_margin": [40.0, 35.0, 30.0],
            "gpm_prev": [38.0, 33.0, 28.0],
        },
    )

    dp_mock = MagicMock()
    dp_mock._quality_tier = QualityTier.GOLD

    context = {
        "screening_data": base_data,
        "fundamental_screening_data": base_data,
        "data_processor": dp_mock,
    }

    return SimpleNamespace(mgr=mgr, base_data=base_data, dp_mock=dp_mock, context=context)


def test_manager(strategies_ctx):
    s = strategies_ctx.mgr.get_strategy("value")
    assert isinstance(s, ValueStrategy)
    assert strategies_ctx.mgr.get_strategy("growth") is not None
    assert len(strategies_ctx.mgr.get_all_names()) > 0


def test_get_dynamic_description(strategies_ctx):
    s = strategies_ctx.mgr.get_strategy("value")
    desc = s.get_dynamic_description({})
    from core.i18n import Message

    assert isinstance(desc, Message)
    # D2-M4: 默认实现从 get_parameters() 派生，value 有可调参数且已提供 _desc_dynamic 模板
    assert desc.key == "strategy_value_desc_dynamic"
    assert desc.params == {"pe_min": 5, "pe_max": 20, "pb_max": 3, "dv_min": 2}


async def test_value_strategy(strategies_ctx):
    s = ValueStrategy()
    res = await s.filter(strategies_ctx.context)
    assert "000001.SZ" in res["ts_code"].values
    assert "000002.SZ" not in res["ts_code"].values


async def test_growth_strategy(strategies_ctx):
    s = GrowthStrategy()
    res = await s.filter(strategies_ctx.context)
    assert "000001.SZ" in res["ts_code"].values
    assert len(res) == 1


async def test_dividend_strategy(strategies_ctx):
    s = DividendStrategy()
    res = await s.filter(strategies_ctx.context)
    assert "000003.SZ" in res["ts_code"].values
    assert "000001.SZ" not in res["ts_code"].values


async def test_volume_breakout(strategies_ctx):
    s = VolumeBreakoutStrategy()
    res = await s.filter(strategies_ctx.context)
    assert "000001.SZ" in res["ts_code"].values
    assert "000002.SZ" not in res["ts_code"].values


async def test_northbound(strategies_ctx):
    nb_data = pd.DataFrame(
        {"ts_code": ["000001.SZ", "000002.SZ"], "ratio": [6.0, 1.0]},
    )
    ctx = {
        "northbound_data": nb_data,
        "screening_data": strategies_ctx.base_data,
        "data_processor": strategies_ctx.dp_mock,
    }
    s = NorthboundHoldingStrategy()
    res = await s.filter(ctx)
    assert "000001.SZ" in res["ts_code"].values
    assert "000002.SZ" not in res["ts_code"].values
    assert (await s.filter({"data_processor": strategies_ctx.dp_mock})).empty


async def test_oversold(strategies_ctx):
    s = OversoldStrategy()
    dp_mock = MagicMock()
    dp_mock._quality_tier = 2
    trade_calendar_mock = MagicMock()
    trade_calendar_mock.get_latest_trade_date = AsyncMock(return_value=datetime.date(2023, 1, 1))
    trade_calendar_mock.get_start_date_by_trade_days = AsyncMock(return_value=datetime.date(2022, 8, 1))
    dp_mock.trade_calendar = trade_calendar_mock
    cache_mock = MagicMock()
    cache_mock.get_latest_trade_date = AsyncMock(return_value="20230101")
    # SC-05: day_count 门槛 rsi_period*5=70，30 天会被全过滤，扩到 75 天
    dates = pd.date_range(end="20230101", periods=75).strftime("%Y%m%d").tolist()
    c_prices = list(range(35, 35 - 75, -1))
    history_data = []
    for i, (d, p) in enumerate(zip(dates, c_prices, strict=True)):
        vol = 3000 if i == 74 else 1000
        history_data.append(
            {
                "ts_code": "000003.SZ",
                "trade_date": d,
                "close": p,
                "adj_factor": 1.0,
                "vol": vol,
            }
        )
    history_df = pd.DataFrame(history_data)
    cache_mock.quote_dao.get_daily_quotes = AsyncMock(return_value=history_df)
    dp_mock.cache = cache_mock
    ctx = strategies_ctx.context.copy()
    ctx["data_processor"] = dp_mock
    res = await s.filter(ctx)
    assert "000003.SZ" in res["ts_code"].values


async def test_oversold_volume_threshold_filters_candidates(strategies_ctx):
    # D2-m1: 当日放量 1.6 倍（160 / 前5日均量100），新口径 ratio=1.6 恰落在
    # 阈值 1.5（通过）与 1.7（过滤）之间，验证 shift(1) 口径下阈值语义。
    s = OversoldStrategy()
    dp_mock = MagicMock()
    dp_mock._quality_tier = 2
    trade_calendar_mock = MagicMock()
    trade_calendar_mock.get_latest_trade_date = AsyncMock(return_value=datetime.date(2023, 1, 30))
    trade_calendar_mock.get_start_date_by_trade_days = AsyncMock(return_value=datetime.date(2022, 8, 1))
    dp_mock.trade_calendar = trade_calendar_mock

    # SC-05: day_count 门槛 rsi_period*5=70，30 天会被全过滤，扩到 75 天
    dates = pd.date_range(end="2023-01-30", periods=75).strftime("%Y%m%d").tolist()
    history_data = []
    for d, p, vol in zip(dates, range(80, 5, -1), [100] * 74 + [160], strict=True):
        history_data.append(
            {
                "ts_code": "000003.SZ",
                "trade_date": d,
                "close": p,
                "adj_factor": 1.0,
                "vol": vol,
            }
        )
    history_df = pd.DataFrame(history_data)

    cache_mock = MagicMock()
    cache_mock.quote_dao.get_daily_quotes = AsyncMock(return_value=history_df)
    dp_mock.cache = cache_mock

    ctx = strategies_ctx.context.copy()
    ctx["data_processor"] = dp_mock
    ctx["params"] = {"vol_ratio_threshold": 1.5}
    res_lo = await s.filter(ctx)
    assert "000003.SZ" in res_lo["ts_code"].values

    ctx["params"] = {"vol_ratio_threshold": 1.7}
    res_hi = await s.filter(ctx)
    assert res_hi.empty


async def test_institutional(strategies_ctx):
    lhb_data = pd.DataFrame(
        # DATA-02: net_amount 单位为元；35000000元=3500万 > 默认 3000万, 1000000元=100万 < 3000万
        # D3-04: 仅单日窗口记录参与当日净额阈值比较。
        {
            "ts_code": ["000001.SZ", "000002.SZ"],
            "net_amount": [35000000.0, 1000000.0],
            "reason": ["日涨幅偏离值达到7%的前五只证券", "日换手率达到20%的前五只证券"],
        },
    )
    lhb_data.attrs["column_units"] = {"net_amount": "yuan"}
    ctx = {
        "top_list": lhb_data,
        "screening_data": strategies_ctx.base_data,
        "data_processor": strategies_ctx.dp_mock,
    }
    s = InstitutionalStrategy()
    res = await s.filter(ctx)
    assert "000001.SZ" in res["ts_code"].values
    assert "000002.SZ" not in res["ts_code"].values


async def test_block_trade(strategies_ctx):
    # SC-04: amount≈price×vol（万元=元×万股）自洽构造：1200万=10元×120万股；
    # base close=10.0（000001.SZ）→ VWAP=10 元，折价率 0%，未超默认 10% 剔除线 → 入选
    block_data_pass = pd.DataFrame(
        {"ts_code": ["000001.SZ"], "amount": [1200], "vol": [120], "price": [10]},
    )
    ctx = {
        "block_trade": block_data_pass,
        "screening_data": strategies_ctx.base_data,
        "data_processor": strategies_ctx.dp_mock,
    }
    s = BlockTradeStrategy()
    res = await s.filter(ctx)
    assert "000001.SZ" in res["ts_code"].values


async def test_cashflow(strategies_ctx):
    s = CashFlowStrategy()
    res = await s.filter(strategies_ctx.context)
    assert "000001.SZ" in res["ts_code"].values


async def test_large_pe(strategies_ctx):
    s = LargePEStrategy()
    res = await s.filter(strategies_ctx.context)
    assert "000001.SZ" in res["ts_code"].values


async def test_empty_input(strategies_ctx):
    s = ValueStrategy()
    assert (await s.filter({"data_processor": strategies_ctx.dp_mock})).empty
    assert (await s.filter({"screening_data": None, "data_processor": strategies_ctx.dp_mock})).empty
    assert (await s.filter({"screening_data": pd.DataFrame(), "data_processor": strategies_ctx.dp_mock})).empty


class TestAIIntegration(unittest.TestCase):
    STRATEGY_CLASSES = [
        ValueStrategy,
        GrowthStrategy,
        DividendStrategy,
        CashFlowStrategy,
        LargePEStrategy,
        VolumeBreakoutStrategy,
        NorthboundHoldingStrategy,
        InstitutionalStrategy,
        BlockTradeStrategy,
    ]

    MARKET_STRATEGY_CLASSES = [
        VolumeBreakoutStrategy,
        NorthboundHoldingStrategy,
        InstitutionalStrategy,
        BlockTradeStrategy,
    ]

    FUNDAMENTAL_STRATEGY_CLASSES = [
        ValueStrategy,
        GrowthStrategy,
        DividendStrategy,
        CashFlowStrategy,
        LargePEStrategy,
    ]

    def test_all_strategies_inherit_ai_mixin(self):
        for cls in self.STRATEGY_CLASSES:
            with self.subTest(strategy=cls.__name__):
                instance = cls()
                self.assertIsInstance(
                    instance,
                    AIStrategyMixin,
                    f"{cls.__name__} should inherit AIStrategyMixin",
                )

    def test_fundamental_strategies_have_get_ai_context(self):
        for cls in self.FUNDAMENTAL_STRATEGY_CLASSES:
            with self.subTest(strategy=cls.__name__):
                instance = cls()
                self.assertTrue(
                    hasattr(instance, "get_ai_context"),
                    f"{cls.__name__} should have get_ai_context()",
                )
                ctx = instance.get_ai_context({"pe_ttm": 10, "pb": 1.5})
                self.assertIsInstance(ctx, str)
                self.assertTrue(
                    len(ctx) > 0,
                    f"{cls.__name__}.get_ai_context() should return non-empty string",
                )

    def test_market_strategies_use_default_get_ai_context(self):
        # D2-M3: 仅「未启用 AI」的 market 策略才应走基类默认空实现；
        # InstitutionalStrategy（enable_ai_analysis=True）已覆写 get_ai_context，
        # 按 Mixin 契约必须注入策略上下文，故从「默认空」断言中排除。
        for cls in self.MARKET_STRATEGY_CLASSES:
            if getattr(cls, "enable_ai_analysis", False):
                continue
            with self.subTest(strategy=cls.__name__):
                instance = cls()
                ctx = instance.get_ai_context({"pe_ttm": 10})
                self.assertEqual(ctx, "", f"{cls.__name__} should use default empty get_ai_context()")

    def test_oversold_inherits_ai_mixin(self):
        instance = OversoldStrategy()
        self.assertIsInstance(instance, AIStrategyMixin)
        self.assertTrue(hasattr(instance, "enable_ai_analysis"))
        self.assertTrue(instance.enable_ai_analysis)
        self.assertTrue(hasattr(instance, "_sort_for_ai"))

    def test_mro_includes_ai_mixin(self):
        for cls in self.STRATEGY_CLASSES:
            with self.subTest(strategy=cls.__name__):
                mro_names = [c.__name__ for c in cls.__mro__]
                self.assertIn(
                    "AIStrategyMixin",
                    mro_names,
                    f"{cls.__name__} MRO missing AIStrategyMixin",
                )
                self.assertIn(
                    "PolarsBaseStrategy",
                    mro_names,
                    f"{cls.__name__} MRO missing PolarsBaseStrategy",
                )

    def test_quality_tier_defaults(self):
        for cls in self.STRATEGY_CLASSES:
            with self.subTest(strategy=cls.__name__):
                instance = cls()
                tier = instance.required_quality_tier
                self.assertIsInstance(tier, QualityTier)
                if cls in (
                    ValueStrategy,
                    GrowthStrategy,
                    DividendStrategy,
                    CashFlowStrategy,
                ):
                    # DS-03: 四大基本面策略要求 GOLD（字段完整性/新鲜度达标才放行），
                    # 避免基本面不足全局降级到 SILVER 恰等于旧默认要求而被放行。
                    self.assertEqual(tier, QualityTier.GOLD)
                elif cls in (
                    VolumeBreakoutStrategy,
                    LargePEStrategy,
                ):
                    self.assertEqual(tier, QualityTier.SILVER)
                else:
                    self.assertEqual(tier, QualityTier.BRONZE)

    def test_market_strategies_disable_ai(self):
        for cls in self.MARKET_STRATEGY_CLASSES:
            with self.subTest(strategy=cls.__name__):
                instance = cls()
                # Phase 3C：InstitutionalStrategy 已激活 AI（依赖 top_inst 数据，§4.2.3）
                if cls is InstitutionalStrategy:
                    self.assertTrue(
                        instance.enable_ai_analysis,
                        f"{cls.__name__} should have enable_ai_analysis=True (Phase 3C)",
                    )
                else:
                    self.assertFalse(
                        instance.enable_ai_analysis,
                        f"{cls.__name__} should have enable_ai_analysis=False",
                    )

    def test_fundamental_strategies_enable_ai(self):
        for cls in self.FUNDAMENTAL_STRATEGY_CLASSES:
            with self.subTest(strategy=cls.__name__):
                instance = cls()
                self.assertTrue(
                    instance.enable_ai_analysis,
                    f"{cls.__name__} should have enable_ai_analysis=True",
                )

    def test_enable_ai_analysis_source_is_mixin(self):
        self.assertTrue(hasattr(AIStrategyMixin, "enable_ai_analysis"))
        self.assertTrue(AIStrategyMixin.enable_ai_analysis)
        self.assertTrue(hasattr(AIStrategyMixin, "_sort_for_ai"))

    def test_sort_for_ai_default(self):
        s = ValueStrategy()
        df = pd.DataFrame({"ts_code": ["C", "A", "B"], "pe_ttm": [10, 5, 8]})
        result = s._sort_for_ai(df)
        self.assertEqual(list(result["ts_code"]), ["C", "A", "B"])

    def test_get_ai_context_nan_handling(self):
        s = ValueStrategy()
        row_with_nan = {
            "pe_ttm": float("nan"),
            "pb": None,
            "dv_ttm": 3.0,
            "roe": float("nan"),
            "debt_to_assets": 40.0,
        }
        ctx = s.get_ai_context(row_with_nan)
        self.assertNotIn("nan", ctx.lower())
        self.assertIn("N/A", ctx)


class TestFundamentalCoverageGate:
    """DS-04: 基本面策略「数据缺失」覆盖率守卫（行数守卫因 LEFT JOIN 恒非空而失效）。

    构造「stock_basic 基表有数据、财报关键列全 NULL」场景，断言：
    - 覆盖率 < FUNDAMENTAL_MIN_COVERAGE → 空返回 + strategy_fundamental_data_missing 警告
      + _empty_reason=fundamental_data_missing（供 VM 抑制「无匹配」空态提示）；
    - 覆盖率足够 → 正常执行，不误拦。
    """

    @staticmethod
    def _fundamental_df(rows: int, *, null_key_cols: bool = False) -> pd.DataFrame:
        """构造 fundamental_screening_data：rows 行，可选财报关键列全 NULL。"""
        data: dict = {"ts_code": [f"{i:06d}.SZ" for i in range(rows)]}
        if null_key_cols:
            data.update(
                {c: [None] * rows for c in ("roe", "or_yoy", "netprofit_yoy", "debt_to_assets")},
            )
        else:
            data.update(
                {
                    "pe_ttm": [10.0] * rows,
                    "pb": [1.0] * rows,
                    "dv_ttm": [5.0] * rows,
                    "roe": [16.0] * rows,
                    "or_yoy": [25.0] * rows,
                    "netprofit_yoy": [30.0] * rows,
                    "debt_to_assets": [40.0] * rows,
                },
            )
        return pd.DataFrame(data)

    @pytest.mark.asyncio
    async def test_low_coverage_blocks_with_warning(self, strategies_ctx):
        """财报关键列全 NULL（LEFT JOIN 行数守卫失效场景）→ 拦截 + 数据缺失警告。"""
        ctx = strategies_ctx.context.copy()
        ctx["fundamental_screening_data"] = self._fundamental_df(100, null_key_cols=True)
        s = ValueStrategy()
        res = await s.filter(ctx)
        assert res.empty
        assert ctx["_empty_reason"] == "fundamental_data_missing"
        keys = [m.key for m in ctx["warnings"]]
        assert keys == ["strategy_fundamental_data_missing"]
        assert ctx["warnings"][0].params["coverage"] == 0.0

    @pytest.mark.asyncio
    async def test_missing_key_columns_blocks(self, strategies_ctx):
        """数据框缺全部关键列（旧列集合/异常形状）→ 覆盖率按 0 处理 → 拦截。"""
        ctx = strategies_ctx.context.copy()
        ctx["fundamental_screening_data"] = pd.DataFrame(
            {"ts_code": [f"{i:06d}.SZ" for i in range(50)], "pe_ttm": [1.0] * 50},
        )
        s = ValueStrategy()
        res = await s.filter(ctx)
        assert res.empty
        assert ctx["_empty_reason"] == "fundamental_data_missing"

    @pytest.mark.asyncio
    async def test_empty_df_blocked(self, strategies_ctx):
        """真·空表（degraded 路径）→ 拦截 + 数据缺失原因。"""
        ctx = strategies_ctx.context.copy()
        ctx["fundamental_screening_data"] = pd.DataFrame()
        s = ValueStrategy()
        res = await s.filter(ctx)
        assert res.empty
        assert ctx["_empty_reason"] == "fundamental_data_missing"

    @pytest.mark.asyncio
    async def test_sufficient_coverage_allows_execution(self, strategies_ctx):
        """覆盖率足够（2/3 行有关键列）→ 正常执行（不误拦），空因保持默认。"""
        ctx = strategies_ctx.context.copy()
        fd = self._fundamental_df(3)
        for c in ("roe", "or_yoy", "netprofit_yoy", "debt_to_assets"):
            fd.loc[fd.index[0], c] = None
        ctx["fundamental_screening_data"] = fd
        s = ValueStrategy()
        res = await s.filter(ctx)
        assert not res.empty
        assert "000001.SZ" in res["ts_code"].values
        assert ctx["_empty_reason"] == "no_match"
        assert all(m.key != "strategy_fundamental_data_missing" for m in ctx["warnings"])

    @pytest.mark.asyncio
    async def test_boundary_coverage_at_threshold_allows(self, strategies_ctx):
        """覆盖率恰好等于阈值（0.3）→ 放行（>= 语义）。"""
        ctx = strategies_ctx.context.copy()
        fd = pd.DataFrame(
            {
                "ts_code": [f"{i:06d}.SZ" for i in range(100)],
                "pe_ttm": [10.0] * 100,
                "pb": [1.0] * 100,
                "dv_ttm": [5.0] * 100,
                "roe": [16.0] * 30 + [None] * 70,
                "or_yoy": [25.0] * 30 + [None] * 70,
                "netprofit_yoy": [30.0] * 30 + [None] * 70,
                "debt_to_assets": [40.0] * 30 + [None] * 70,
            },
        )
        ctx["fundamental_screening_data"] = fd
        s = DividendStrategy()
        res = await s.filter(ctx)
        assert not res.empty
        assert ctx["_empty_reason"] == "no_match"

    @pytest.mark.asyncio
    async def test_warnings_channel_reset_on_early_exit(self, strategies_ctx):
        """守卫早退显式赋新 list：不残留同 context 前序策略警告（对抗检视 A1）。"""
        ctx = strategies_ctx.context.copy()
        ctx["warnings"] = [Message("strategy_param_auto_adjusted", {"min": 1, "adjusted_max": 2})]
        ctx["fundamental_screening_data"] = self._fundamental_df(100, null_key_cols=True)
        s = GrowthStrategy()
        res = await s.filter(ctx)
        assert res.empty
        keys = [m.key for m in ctx["warnings"]]
        assert keys == ["strategy_fundamental_data_missing"], f"应只含本策略警告, 实际 {keys}"


async def test_phase2_bypassed_when_ai_not_configured():
    s = ValueStrategy()
    candidates = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"],
            "name": ["Stock A"],
            "pe_ttm": [10.0],
            "pb": [1.0],
            "dv_ttm": [3.0],
        },
    )
    context = {"params": {}}
    with patch("strategies.ai_mixin.AIService") as mock_ai:
        mock_instance = MagicMock()
        mock_instance.is_cloud_available.return_value = False
        mock_ai.return_value = mock_instance
        result = await s.run_ai_analysis(candidates, context)
        assert len(result) == 1
        assert "ts_code" in result.columns
        assert "ai_score" not in result.columns


async def test_phase2_triggered_when_ai_available():
    s = ValueStrategy()
    candidates = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"],
            "name": ["Stock A"],
            "pe_ttm": [10.0],
            "pb": [1.0],
            "dv_ttm": [3.0],
        },
    )
    dp_mock = MagicMock()
    dp_mock.is_cancelled.return_value = False
    dp_mock.cache = MagicMock()
    dp_mock.get_latest_trade_date = AsyncMock(return_value=None)
    context = {"data_processor": dp_mock, "params": {}}
    with patch("strategies.ai_mixin.AIService") as mock_ai:
        mock_instance = MagicMock()
        mock_instance.is_cloud_available.return_value = True
        mock_ai.return_value = mock_instance
        with patch("strategies.ai_mixin.NewsFetcher") as mock_news:
            mock_news.get_us_major_moves = AsyncMock(return_value="")
            mock_news.get_stock_news = AsyncMock(return_value=[])
        with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
            mock_rm_instance = MagicMock()
            mock_rm_instance.get_learning_context_with_meta = AsyncMock(return_value=("", {}))
            mock_rm.return_value = mock_rm_instance
        with (
            patch("strategies.ai_mixin.ConfigHandler.get_ai_max_candidates", return_value=30),
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.ConfigHandler.get_llm_provider", return_value="deepseek"),
        ):
            with patch.object(s, "_mixin_analyze_single", new_callable=AsyncMock) as mock_analyze:
                mock_analyze.return_value = {
                    "score": 75,
                    "summary": "Good",
                    "thinking": "",
                    "confidence": 80,
                    "uncertainty_factors": [],
                }
                result = await s.run_ai_analysis(candidates, context)
                assert result is not None
                mock_analyze.assert_called_once()
                assert "ai_score" in result.columns


async def test_market_strategy_skips_ai_analysis():
    s = VolumeBreakoutStrategy()
    data = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"],
            "name": ["Stock A"],
            "pct_chg": [5.0],
            "turnover_rate": [6.0],
        },
    )
    dp_mock = MagicMock()
    dp_mock._quality_tier = QualityTier.GOLD
    context = {"screening_data": data, "params": {}, "data_processor": dp_mock}
    with patch("strategies.ai_mixin.AIService") as mock_ai:
        _ = await s.filter(context)
        mock_ai.assert_not_called()


async def test_market_strategy_no_progress_callback():
    s = VolumeBreakoutStrategy()
    data = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"],
            "name": ["Stock A"],
            "pct_chg": [5.0],
            "turnover_rate": [6.0],
        },
    )
    dp_mock = MagicMock()
    dp_mock._quality_tier = QualityTier.GOLD
    progress_mock = MagicMock()
    context = {
        "screening_data": data,
        "params": {},
        "on_progress": progress_mock,
        "data_processor": dp_mock,
    }
    await s.filter(context)
    progress_mock.assert_not_called()


async def test_phase2_bypassed_when_dp_missing():
    s = ValueStrategy()
    candidates = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"],
            "name": ["Stock A"],
            "pe_ttm": [10.0],
            "pb": [1.0],
            "dv_ttm": [3.0],
        },
    )
    context = {"params": {}}
    with (
        patch("strategies.ai_mixin.AIService") as mock_ai,
        patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
        patch("strategies.ai_mixin.ConfigHandler.get_llm_provider", return_value="deepseek"),
    ):
        mock_instance = MagicMock()
        mock_instance.is_cloud_available.return_value = True
        mock_ai.return_value = mock_instance
        result = await s.run_ai_analysis(candidates, context)
        assert len(result) == 1
        assert "ai_score" not in result.columns


class TestUtils(unittest.TestCase):
    def test_safe_float_normal(self):
        self.assertEqual(safe_float(3.14), 3.14)

    def test_safe_float_none(self):
        self.assertEqual(safe_float(None), 0.0)

    def test_safe_float_nan(self):
        self.assertEqual(safe_float(float("nan")), 0.0)

    def test_safe_float_string(self):
        self.assertEqual(safe_float("abc"), 0.0)

    def test_safe_float_custom_default(self):
        self.assertEqual(safe_float(None, -1.0), -1.0)

    def test_safe_float_inf(self):
        self.assertEqual(safe_float(float("inf")), 0.0)

    def test_safe_float_negative_inf(self):
        self.assertEqual(safe_float(float("-inf")), 0.0)

    def test_safe_float_inf_none_default(self):
        self.assertIsNone(safe_float(float("inf"), default=None))

    def test_fmt_val_normal(self):
        self.assertEqual(fmt_val(3.14), "3.14")

    def test_fmt_val_integer(self):
        self.assertEqual(fmt_val(16.0), "16")

    def test_fmt_val_none(self):
        self.assertEqual(fmt_val(None), "N/A")

    def test_fmt_val_nan(self):
        self.assertEqual(fmt_val(float("nan")), "N/A")

    def test_fmt_val_inf(self):
        self.assertEqual(fmt_val(float("inf")), "N/A")

    def test_fmt_val_negative_inf(self):
        self.assertEqual(fmt_val(float("-inf")), "N/A")

    def test_fmt_val_string(self):
        self.assertEqual(fmt_val("abc"), "N/A")

    def test_fmt_val_custom_spec(self):
        self.assertEqual(fmt_val(3.14159, ".4f"), "3.1416")

    def test_fmt_val_negative_integer(self):
        self.assertEqual(fmt_val(-5.0), "-5")

    def test_fmt_val_zero(self):
        self.assertEqual(fmt_val(0.0), "0")


class TestDependencyCheck(unittest.TestCase):
    def test_northbound_declares_dependencies(self):
        s = NorthboundHoldingStrategy()
        self.assertIn("northbound_data", s.required_context_keys)
        self.assertIn("northbound_holding", s.required_tables)

    def test_institutional_declares_dependencies(self):
        s = InstitutionalStrategy()
        self.assertIn("top_list", s.required_context_keys)
        self.assertIn("top_list", s.required_tables)

    def test_block_trade_declares_dependencies(self):
        s = BlockTradeStrategy()
        self.assertIn("block_trade", s.required_context_keys)
        self.assertIn("block_trade", s.required_tables)

    def test_market_strategies_keep_base_screening_dependencies(self):
        """D04-08: 覆写 required_* 的 4 个市场策略不得丢掉基类默认的行情依赖。"""
        for s in (
            NorthboundHoldingStrategy(),
            NorthboundFlowStrategy(),
            InstitutionalStrategy(),
            BlockTradeStrategy(),
        ):
            with self.subTest(strategy=s.name):
                self.assertIn("screening_data", s.required_context_keys)
                self.assertIn("daily_quotes", s.required_tables)

    def test_northbound_flow_declares_daily_indicators(self):
        """D04-08: _filter_logic 依赖 total_mv/pe_ttm（daily_indicators 来源）须声明。"""
        s = NorthboundFlowStrategy()
        self.assertIn("northbound_flow_data", s.required_context_keys)
        self.assertIn("moneyflow_hsgt", s.required_tables)
        self.assertIn("daily_indicators", s.required_tables)

    def test_oversold_declares_dependencies(self):
        s = OversoldStrategy()
        self.assertIn("screening_data", s.required_context_keys)
        self.assertIn("daily_quotes", s.required_tables)
        self.assertNotIn("data_processor", s.required_context_keys)

    def test_check_dependencies_missing_key(self):
        s = NorthboundHoldingStrategy()
        result = s.check_dependencies({})
        self.assertEqual(result["status"], "unready")
        self.assertIn("northbound_data", result["missing_keys"])

    def test_check_dependencies_empty_key(self):
        s = NorthboundHoldingStrategy()
        result = s.check_dependencies(
            {"northbound_data": pd.DataFrame(), "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]})}
        )
        self.assertEqual(result["status"], "degraded")
        self.assertIn("northbound_data", result["empty_keys"])

    def test_check_dependencies_ok(self):
        s = NorthboundHoldingStrategy()
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ratio": [5.0]})
        result = s.check_dependencies(
            {"northbound_data": df, "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]})}
        )
        self.assertEqual(result["status"], "ready")

    def test_check_dependencies_missing_screening_data_is_unready(self):
        """D04-08: 行情票池缺失时不得判 ready（否则回测/实盘会跑在空票池上出 0 信号）。"""
        s = BlockTradeStrategy()
        result = s.check_dependencies({"block_trade": pd.DataFrame({"ts_code": ["000001.SZ"]})})
        self.assertEqual(result["status"], "unready")
        self.assertIn("screening_data", result["missing_keys"])

    def test_value_strategy_declares_fundamental_deps(self):
        s = ValueStrategy()
        self.assertIn("screening_data", s.required_context_keys)
        self.assertIn("fundamental_screening_data", s.required_context_keys)
        self.assertIn("daily_quotes", s.required_tables)
        self.assertIn("financial_reports", s.required_tables)

    def test_polars_base_default_deps(self):
        s = VolumeBreakoutStrategy()
        self.assertIn("screening_data", s.required_context_keys)
        self.assertIn("daily_quotes", s.required_tables)

    def test_check_dependencies_table_missing(self):
        s = ValueStrategy()
        result = s.check_dependencies({"screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]})})
        self.assertEqual(result["status"], "unready")
        self.assertIn("fundamental_screening_data", result["missing_keys"])

    def test_ai_selection_declares_dependencies(self):
        from strategies.ai_strategy import AISelectionStrategy

        s = AISelectionStrategy()
        self.assertIn("screening_data", s.required_context_keys)
        self.assertIn("daily_quotes", s.required_tables)
        self.assertIn("daily_indicators", s.required_tables)

    def test_growth_strategy_declares_deps(self):
        s = GrowthStrategy()
        self.assertIn("screening_data", s.required_context_keys)
        self.assertIn("fundamental_screening_data", s.required_context_keys)

    def test_dividend_strategy_declares_deps(self):
        s = DividendStrategy()
        self.assertIn("screening_data", s.required_context_keys)
        self.assertIn("fundamental_screening_data", s.required_context_keys)

    def test_cashflow_strategy_declares_deps(self):
        s = CashFlowStrategy()
        self.assertIn("screening_data", s.required_context_keys)
        self.assertIn("fundamental_screening_data", s.required_context_keys)

    def test_check_dependencies_returns_missing_tables(self):
        s = NorthboundHoldingStrategy()
        result = s.check_dependencies({})
        self.assertIn("northbound_holding", result["missing_tables"])


def _make_dp():
    dp = MagicMock()
    dp._quality_tier = QualityTier.GOLD
    dp.cache = MagicMock()
    return dp


def _make_strategy(**kwargs):
    from strategies.polars_base import PolarsBaseStrategy

    class TestStrategy(PolarsBaseStrategy):
        key = "test_polars"

        def __init__(self):
            super().__init__("test_name", "test_desc")
            for k, v in kwargs.items():
                setattr(self, k, v)

        def _filter_logic(self, lf, context):
            return lf

    return TestStrategy()


async def test_degraded_dependency():
    s = _make_strategy()
    data = pd.DataFrame({"ts_code": ["000001.SZ"], "close": [10.0]})
    dp = _make_dp()
    context = {
        "screening_data": data,
        "data_processor": dp,
        "params": {},
        "_dependency_status": {"status": "degraded", "empty_keys": ["northbound_data"]},
    }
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
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = False
            result = await s.filter(context)
            assert len(result) == 1


async def test_fundamental_coverage_unavailable():
    s = _make_strategy(requires_fundamental_coverage=True)
    dp = _make_dp()
    context = {"data_processor": dp, "params": {}}
    with patch.object(
        s,
        "check_dependencies",
        return_value={"status": "ok", "missing_keys": [], "missing_tables": []},
    ):
        result = await s.filter(context)
        assert result.empty


async def test_fundamental_coverage_available():
    s = _make_strategy(requires_fundamental_coverage=True)
    # DS-04: 覆盖率守卫要求财报关键列存在且覆盖达标。原数据仅 ts_code/close 列
    # （无关键列 ⇒ 覆盖率 0 拦截），补关键列以表达「财务数据可用」语义。
    data = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"],
            "close": [10.0],
            "roe": [16.0],
            "or_yoy": [25.0],
            "netprofit_yoy": [30.0],
            "debt_to_assets": [40.0],
        },
    )
    dp = _make_dp()
    context = {"fundamental_screening_data": data, "data_processor": dp, "params": {}}
    with patch.object(
        s,
        "check_dependencies",
        return_value={"status": "ok", "missing_keys": [], "missing_tables": []},
    ):
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = False
            result = await s.filter(context)
            assert len(result) == 1


async def test_screening_data_fallback_to_data_key():
    s = _make_strategy()
    data = pd.DataFrame({"ts_code": ["000001.SZ"], "close": [10.0]})
    dp = _make_dp()
    context = {"data": data, "data_processor": dp, "params": {}}
    with patch.object(
        s,
        "check_dependencies",
        return_value={"status": "ok", "missing_keys": [], "missing_tables": []},
    ):
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = False
            result = await s.filter(context)
            assert len(result) == 1


async def test_filter_logic_exception_reraises():
    from strategies.polars_base import PolarsBaseStrategy

    class FailStrategy(PolarsBaseStrategy):
        key = "fail_polars"

        def __init__(self):
            super().__init__("fail_name", "fail_desc")

        def _filter_logic(self, lf, context):
            raise ValueError("test error")

    s = FailStrategy()
    data = pd.DataFrame({"ts_code": ["000001.SZ"], "close": [10.0]})
    dp = _make_dp()
    context = {"screening_data": data, "data_processor": dp, "params": {}}
    with patch.object(
        s,
        "check_dependencies",
        return_value={"status": "ok", "missing_keys": [], "missing_tables": []},
    ):
        with pytest.raises(RuntimeError) as cm:
            await s.filter(context)
        assert "test error" in str(cm.value)


async def test_empty_candidates_returns_empty():
    from strategies.polars_base import PolarsBaseStrategy

    class EmptyStrategy(PolarsBaseStrategy):
        key = "empty_polars"

        def __init__(self):
            super().__init__("empty_name", "empty_desc")

        def _filter_logic(self, lf, context):
            return lf.filter(pl.lit(False))

    import polars as pl

    s = EmptyStrategy()
    data = pd.DataFrame({"ts_code": ["000001.SZ"], "close": [10.0]})
    dp = _make_dp()
    context = {"screening_data": data, "data_processor": dp, "params": {}}
    with patch.object(
        s,
        "check_dependencies",
        return_value={"status": "ok", "missing_keys": [], "missing_tables": []},
    ):
        result = await s.filter(context)
        assert result.empty


async def test_no_screening_data_returns_empty():
    s = _make_strategy()
    dp = _make_dp()
    context = {"data_processor": dp, "params": {}}
    with patch.object(
        s,
        "check_dependencies",
        return_value={"status": "ok", "missing_keys": [], "missing_tables": []},
    ):
        result = await s.filter(context)
        assert result.empty


if __name__ == "__main__":
    unittest.main()
