"""BacktestDataProvider 测试

验证 BacktestDataProvider 使用 ScreenerDao 标准 SQL 获取数据，
确保回测路径与实盘路径一致。
"""

# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, Optional 成员访问（mock 返回 None）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import logging
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from data.domain_services.trade_calendar_service import CalendarCoverage
from strategies.backtest.data_provider import BacktestDataProvider

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _autouse_mock_trade_calendar(monkeypatch) -> AsyncMock:
    """D3-M2: preload_range 会调用 TradeCalendarService 计算区间"全市场交易日"全集。

    默认兜底 patch 为返回与 screening_data 覆盖一致的交易日（20240102/20240103 → 无缺口 → GOLD），
    避免走真实日历（API/offline 依赖 DB）导致既有 preload 断言不稳定。
    用例可按需通过返回值 AsyncMock 覆写（如抛异常、覆盖未知）。autouse 作用于全模块。
    """
    from data.domain_services.trade_calendar_service import TradeCalendarService

    mock = AsyncMock(return_value=CalendarCoverage(dates=[date(2024, 1, 2), date(2024, 1, 3)], complete=True))
    monkeypatch.setattr(TradeCalendarService, "get_trade_dates_with_coverage", mock)
    return mock


class TestBacktestDataProvider:
    @pytest.fixture
    def mock_cache(self) -> MagicMock:
        """Mock CacheManager，返回符合 ScreenerDao SQL 结构的数据。"""
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240102"],
                    "name": ["平安银行", "万科A"],
                    "close": [10.0, 20.0],
                    "pe_ttm": [8.5, 12.3],
                    "pb": [1.2, 2.1],
                    "total_mv": [1500000000, 2800000000],
                    "turnover_rate": [3.5, 5.2],
                    "is_tradable": [True, True],
                    "list_status": ["L", "L"],
                    "roe": [12.5, 15.3],
                    "or_yoy": [10.2, 25.8],
                    "netprofit_yoy": [8.5, 20.3],
                }
            )
        )
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240102"],
                    "name": ["平安银行", "万科A"],
                    "roe": [12.5, 15.3],
                    "or_yoy": [10.2, 25.8],
                    "netprofit_yoy": [8.5, 20.3],
                    "grossprofit_margin": [35.2, 42.1],
                    "debt_to_assets": [65.3, 78.5],
                    "is_tradable": [True, True],
                }
            )
        )
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_build_context_contains_required_fields(self, mock_cache: MagicMock) -> None:
        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        assert "trade_date" in context
        assert "is_backtest" in context
        assert context["is_backtest"] is True
        assert "screening_data" in context
        assert "_diagnostics" in context

    @pytest.mark.asyncio
    async def test_build_context_disables_ai(self, mock_cache: MagicMock) -> None:
        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2), disable_ai=True)

        assert context.get("_disable_ai") is True

    @pytest.mark.asyncio
    async def test_build_context_enables_ai(self, mock_cache: MagicMock) -> None:
        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2), disable_ai=False)

        assert "_disable_ai" not in context

    @pytest.mark.asyncio
    async def test_build_context_filters_suspended_stocks(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "trade_date": ["20240102", "20240102", "20240102"],
                    "close": [10.0, 20.0, 30.0],
                    "is_tradable": [True, False, True],
                    "turnover_rate": [3.5, 5.2, 4.8],
                }
            )
        )

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        sd = context.get("screening_data")
        assert sd is not None
        assert len(sd) == 2
        assert "000002.SZ" not in sd["ts_code"].values

    @pytest.mark.asyncio
    async def test_build_context_handles_missing_is_tradable(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240102"],
                    "close": [10.0, 20.0],
                }
            )
        )

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        sd = context.get("screening_data")
        assert sd is not None
        assert len(sd) == 2

    @pytest.mark.asyncio
    async def test_build_context_handles_empty_screening_data(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_screening_data = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        sd = context.get("screening_data")
        assert sd is not None
        assert sd.empty
        diagnostics = context.get("_diagnostics", {})
        assert diagnostics.get("base_complete") is False

    @pytest.mark.asyncio
    async def test_build_context_includes_diagnostics(self, mock_cache: MagicMock) -> None:
        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        diagnostics = context.get("_diagnostics", {})
        assert "trade_date" in diagnostics
        assert "base_complete" in diagnostics
        assert "strategy_ready" in diagnostics
        assert "table_status" in diagnostics

    @pytest.mark.asyncio
    async def test_screening_data_includes_turnover_rate(self, mock_cache: MagicMock) -> None:
        """验证 screening_data 包含 turnover_rate 字段（来自 ScreenerDao 标准 SQL）。"""
        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        screening_data = context.get("screening_data")
        assert screening_data is not None
        assert "turnover_rate" in screening_data.columns

    @pytest.mark.asyncio
    async def test_fundamental_data_includes_roe_and_yoy_fields(self, mock_cache: MagicMock) -> None:
        """验证 fundamental_screening_data 包含 roe, or_yoy, netprofit_yoy 字段。"""
        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        fundamental_data = context.get("fundamental_screening_data")
        assert fundamental_data is not None
        assert "roe" in fundamental_data.columns
        assert "or_yoy" in fundamental_data.columns
        assert "netprofit_yoy" in fundamental_data.columns

    @pytest.mark.asyncio
    async def test_screening_data_includes_list_status(self, mock_cache: MagicMock) -> None:
        """验证 screening_data 包含 list_status 字段（来自 ScreenerDao 标准 SQL）。

        注意：退市股票过滤逻辑在 ScreenerDao.get_screening_data() 的 SQL 中实现，
        BacktestDataProvider 只是调用该方法获取数据。
        """
        mock_cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240102"],
                    "close": [10.0, 20.0],
                    "list_status": ["L", "D"],
                    "is_tradable": [True, True],
                    "turnover_rate": [3.5, 5.2],
                }
            )
        )

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        screening_data = context.get("screening_data")
        assert screening_data is not None
        assert "list_status" in screening_data.columns


class TestBacktestDataProviderWithProcessor:
    """测试 data_processor 注入路径。"""

    @pytest.fixture
    def mock_processor(self) -> MagicMock:
        processor = MagicMock()
        processor.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "turnover_rate": [3.5],
                    "is_tradable": [True],
                }
            )
        )
        processor.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "roe": [12.5],
                }
            )
        )
        return processor

    @pytest.fixture
    def mock_cache_for_processor(self) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_uses_processor_when_available(
        self,
        mock_processor: MagicMock,
        mock_cache_for_processor: MagicMock,
    ) -> None:
        """当 data_processor 存在时，优先使用 processor 的数据。"""
        provider = BacktestDataProvider(mock_cache_for_processor, data_processor=mock_processor)

        context = await provider.build_context(date(2024, 1, 2))

        mock_processor.get_screening_data.assert_called_once()
        mock_processor.get_fundamental_screening_data.assert_called_once()
        mock_cache_for_processor.get_screening_data.assert_not_called()
        mock_cache_for_processor.get_fundamental_screening_data.assert_not_called()

        screening_data = context.get("screening_data")
        assert screening_data is not None
        assert "turnover_rate" in screening_data.columns


class TestBacktestQualityProxy:
    """验证 _BacktestQualityProxy 满足质量门控契约。"""

    def test_default_tier_is_gold(self) -> None:
        from data.persistence.quality_gate import QualityTier

        from strategies.backtest.data_provider import _BacktestQualityProxy

        proxy = _BacktestQualityProxy()
        assert proxy._quality_tier == int(QualityTier.GOLD)

    def test_custom_tier(self) -> None:
        from data.persistence.quality_gate import QualityTier

        from strategies.backtest.data_provider import _BacktestQualityProxy

        proxy = _BacktestQualityProxy(tier=QualityTier.SILVER)
        assert proxy._quality_tier == int(QualityTier.SILVER)

    def test_check_tier_passes_with_gold_proxy(self) -> None:
        """GOLD proxy 应通过任何质量门控检查，不抛 QualityGateError。"""
        from data.persistence.quality_gate import QualityTier, _check_tier

        from strategies.backtest.data_provider import _BacktestQualityProxy

        proxy = _BacktestQualityProxy()
        _check_tier(proxy, QualityTier.GOLD, "test_func")

    def test_check_tier_passes_with_silver_proxy_for_silver_requirement(self) -> None:
        from data.persistence.quality_gate import QualityTier, _check_tier

        from strategies.backtest.data_provider import _BacktestQualityProxy

        proxy = _BacktestQualityProxy(tier=QualityTier.SILVER)
        _check_tier(proxy, QualityTier.SILVER, "test_func")

    def test_check_tier_raises_when_proxy_tier_too_low(self) -> None:
        """SILVER proxy 不满足 GOLD 要求时应抛 QualityGateError。"""
        from data.persistence.quality_gate import (
            QualityGateError,
            QualityTier,
            _check_tier,
        )

        from strategies.backtest.data_provider import _BacktestQualityProxy

        proxy = _BacktestQualityProxy(tier=QualityTier.SILVER)
        with pytest.raises(QualityGateError):
            _check_tier(proxy, QualityTier.GOLD, "test_func")

    def test_missing_dates_attribute(self) -> None:
        """D3-M2: _scan_missing_dates 承载区间缺口（frozenset），默认空 frozenset。"""
        from strategies.backtest.data_provider import _BacktestQualityProxy

        proxy = _BacktestQualityProxy(missing_dates=frozenset({"20240103"}))
        assert proxy._scan_missing_dates == frozenset({"20240103"})

        default_proxy = _BacktestQualityProxy()
        assert default_proxy._scan_missing_dates == frozenset()

    def test_delegate_forwarding(self) -> None:
        """D3-M2: proxy 经 __getattr__ 把未知属性委托给注入的 delegate。"""
        from strategies.backtest.data_provider import _BacktestQualityProxy

        delegate = MagicMock()
        delegate.get_screening_data = MagicMock(return_value=object())
        proxy = _BacktestQualityProxy(delegate=delegate)
        assert proxy.get_screening_data is delegate.get_screening_data
        # 任意未定义属性都应转发到 delegate（策略对 context processor 的数据访问能力保持可用）
        assert proxy.some_random_attr is delegate.some_random_attr

    def test_delegate_none_raises_attr_error(self) -> None:
        """D3-M2: 无 delegate 时访问未知属性应抛 AttributeError。"""
        from strategies.backtest.data_provider import _BacktestQualityProxy

        proxy = _BacktestQualityProxy()
        with pytest.raises(AttributeError, match="some_unknown_attr"):
            _ = proxy.some_unknown_attr

    def test_health_cache_overridden_not_forwarded(self) -> None:
        """D3-M2(对抗检视 A): proxy 显式覆写 `_health_cache`，不转发到实盘 delegate。

        `_check_tier` 在 BRONZE 降级时读取 `_health_cache` 追加 lag_days 归因；
        回测场景该归因应引用区间缺失数据而非实盘落后天数，故代理必须覆写为 None，
        阻止 `__getattr__` 把真实 processor 的 `_health_cache` 暴露出来。
        """
        from strategies.backtest.data_provider import _BacktestQualityProxy

        delegate = MagicMock()
        delegate._health_cache = {"data": {"market": {"lag_days": 5}}}
        proxy = _BacktestQualityProxy(delegate=delegate)
        assert proxy._health_cache is None
        # 其余非质量字段仍正常转发（数据访问能力保持可用）
        assert proxy.some_random_attr is delegate.some_random_attr

    def test_require_continuous_window_blocks_on_missing(self) -> None:
        """D3-M2: GOLD 等级先通过等级检查，再由连续窗口检查消费缺失日 frozenset 并拦截。"""
        from data.persistence.quality_gate import (
            QualityGateError,
            QualityTier,
            _check_tier,
        )

        from strategies.backtest.data_provider import _BacktestQualityProxy

        proxy = _BacktestQualityProxy(tier=QualityTier.GOLD, missing_dates=frozenset({"20240103"}))
        with pytest.raises(QualityGateError):
            _check_tier(proxy, QualityTier.GOLD, "f", require_continuous_window=True)

    def test_check_tier_passes_silver_on_gap_proxy(self) -> None:
        """D3-M2 残留修复: 有缺口（missing 非空）的 GOLD proxy 通过 SILVER 门控，不抛 QualityGateError。

        回归核心缺陷：区间缺口不再降级 tier 为 BRONZE，默认 SILVER 策略不被全区间拦截；
        缺口日由 build_context 空 screening_data 自然空输出，而非门控拒绝。
        """
        from data.persistence.quality_gate import QualityTier, _check_tier

        from strategies.backtest.data_provider import _BacktestQualityProxy

        proxy = _BacktestQualityProxy(tier=QualityTier.GOLD, missing_dates=frozenset({"20240103"}))
        # SILVER 要求（默认策略等级）在缺口 proxy 下应放行
        _check_tier(proxy, QualityTier.SILVER, "test_func")
        # 等级检查与连续窗口检查相互独立：GOLD 等级本身始终通过等级检查
        _check_tier(proxy, QualityTier.GOLD, "test_func")

    @pytest.mark.asyncio
    async def test_proxy_reused_across_build_context_calls(self) -> None:
        """验证 BacktestDataProvider 复用 proxy 实例。"""
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        assert provider._quality_proxy is not None

        ctx1 = await provider.build_context(date(2024, 1, 2))
        ctx2 = await provider.build_context(date(2024, 1, 3))

        assert ctx1.get("data_processor") is ctx2.get("data_processor")
        assert ctx1.get("data_processor") is provider._quality_proxy

    def test_proxy_created_when_data_processor_provided(self) -> None:
        """D3-M2: 注入 data_processor 时恒创建 quality proxy。

        代理 delegate=真实 processor、默认 GOLD 等级（preload_range 成功后再按区间缺口覆写真实等级）。
        """
        from data.persistence.quality_gate import QualityTier

        cache = MagicMock()
        processor = MagicMock()
        provider = BacktestDataProvider(cache, data_processor=processor)
        assert provider._quality_proxy is not None
        assert provider._quality_proxy._delegate is processor
        assert provider._quality_proxy._quality_tier == int(QualityTier.GOLD)

    @pytest.mark.asyncio
    async def test_preload_range_success(self) -> None:
        """验证 preload_range 成功读取数据并在 build_context 中进行内存切片。"""
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        # DS-05: screening_data 由 fundamental_screening_data 派生（同模板唯差 close 条件），mock 源统一在 fundamental。
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240103"],
                    "close": [10.0, 20.0],
                    "is_tradable": [True, True],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider._preloaded is not None
        assert "screening_data" in provider._preloaded

        # 验证 build_context 时是否直接从预加载数据中切片，而不触发 daily 查询
        cache.screener_dao.get_screening_data.assert_not_called()

        ctx = await provider.build_context(date(2024, 1, 2))
        screening_data = ctx.get("screening_data")
        assert len(screening_data) == 1
        assert screening_data.iloc[0]["ts_code"] == "000001.SZ"

    def test_clear_preloaded_releases_cache_and_is_idempotent(self) -> None:
        """D05-13: clear_preloaded 置空预载缓存，重复调用保持 None。"""
        provider = BacktestDataProvider(MagicMock())
        provider._preloaded = {"screening_data": {}}

        provider.clear_preloaded()
        assert provider._preloaded is None

        provider.clear_preloaded()
        assert provider._preloaded is None

    @pytest.mark.asyncio
    async def test_preload_range_fallback(self) -> None:
        """验证在预加载抛出异常时，能够优雅降级回单日查询逻辑。"""
        cache = MagicMock()
        # 范围查询抛出异常
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(side_effect=Exception("DB Error"))
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        # 单日查询正常
        cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                }
            )
        )
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        # 发生异常后，_preloaded 内对应项应标记为 None 或异常
        assert provider._preloaded is not None
        assert provider._preloaded["screening_data"] is None

        # 触发 build_context 时应执行 daily get_screening_data
        ctx = await provider.build_context(date(2024, 1, 2))
        cache.screener_dao.get_screening_data.assert_called_once_with("20240102")
        assert len(ctx.get("screening_data")) == 1

    @pytest.mark.asyncio
    async def test_preload_range_cancelled_error_propagation(self) -> None:
        """验证在预加载时，如果是 CancelledError 异常，应该向上抛出（不吞没异常）。"""
        import asyncio

        cache = MagicMock()
        # 模拟其中一个方法抛出 CancelledError
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(side_effect=asyncio.CancelledError())
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        with pytest.raises(asyncio.CancelledError):
            await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

    @pytest.mark.asyncio
    async def test_preload_range_wide_fallback(self) -> None:
        """验证当时间跨度超过限制（如366天）时，跳过预加载，并优雅降级为每日查询。"""
        cache = MagicMock()
        provider = BacktestDataProvider(cache)

        # 超过 366 天的范围 (2024-01-01 到 2025-02-01)
        await provider.preload_range(date(2024, 1, 1), date(2025, 2, 1))

        # 预加载应该没有初始化 (为 None)
        assert provider._preloaded is None
        # 应无范围方法调用
        cache.screener_dao.get_screening_data_range.assert_not_called()

    @pytest.mark.asyncio
    async def test_preload_range_default_limit_is_366(self) -> None:
        """验证默认 preload_max_days 为 366。"""
        cache = MagicMock()
        provider = BacktestDataProvider(cache)
        assert provider.preload_max_days == 366

    @pytest.mark.asyncio
    async def test_preload_range_custom_limit_allows_wider_range(self) -> None:
        """验证自定义 preload_max_days=730 允许超过 366 但小于 730 天的范围预加载。"""
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        # DS-05: 范围查询收敛为一条 fundamental 查询（screening 由此派生）。
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache, preload_max_days=730)

        # 500 天范围：超过默认 366 但小于自定义 730，应正常预加载
        await provider.preload_range(date(2024, 1, 1), date(2025, 5, 15))

        # 预加载应正常初始化（不为 None）
        assert provider._preloaded is not None
        # 范围查询应被调用（验证归一化后的日期参数 + 自适应护栏 max_rows）
        # count_expected_rows=100 → guard=min(max(1_500_000, 100*1.5), 5_000_000)=1_500_000（兜底常量）
        cache.screener_dao.get_fundamental_screening_data_range.assert_called_once_with(
            "20240101", "20250515", max_rows=1_500_000
        )

    @pytest.mark.asyncio
    async def test_preload_range_custom_limit_skips_when_exceeded(self) -> None:
        """验证自定义 preload_max_days=730 在范围超过 730 天时跳过预加载。"""
        cache = MagicMock()
        provider = BacktestDataProvider(cache, preload_max_days=730)

        # 超过 730 天的范围 (2024-01-01 到 2026-02-01)
        await provider.preload_range(date(2024, 1, 1), date(2026, 2, 1))

        # 预加载应被跳过 (为 None)
        assert provider._preloaded is None
        cache.screener_dao.get_screening_data_range.assert_not_called()

    @pytest.mark.asyncio
    async def test_preload_range_robust_date_handling(self) -> None:
        """验证对于 null, NaT, None 等无效日期，能够进行过滤且不报错。"""
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        import numpy as np

        # 返回含有 None/NaT 的非法数据
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "trade_date": ["20240102", None, np.nan],
                    "close": [10.0, 20.0, 30.0],
                    "is_tradable": [True, True, True],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider._preloaded is not None
        # 应该只保留 20240102 的有效数据，过滤掉其余两条空日期数据
        preloaded_df_dict = provider._preloaded["screening_data"]
        assert isinstance(preloaded_df_dict, dict)
        assert len(preloaded_df_dict) == 1
        assert "20240102" in preloaded_df_dict
        assert len(preloaded_df_dict["20240102"]) == 1

    @pytest.mark.asyncio
    async def test_preload_range_adaptive_guard_scales_with_expected_rows(self) -> None:
        """D3-M4: 行数护栏随 count_expected_rows 真实规模自适应放大，避免固定护栏过早静默降级。"""
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=3_000_000)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache, preload_max_days=730)
        await provider.preload_range(date(2024, 1, 1), date(2025, 5, 15))

        # expected=3M ×1.5=4.5M，介于兜底常量与绝对上限之间 → max_rows=4_500_000
        # DS-05: 范围查询收敛为一条 fundamental 查询（screening 由此派生），护栏随之应用其上。
        cache.screener_dao.get_fundamental_screening_data_range.assert_called_once_with(
            "20240101", "20250515", max_rows=4_500_000
        )

    @pytest.mark.asyncio
    async def test_preload_range_guard_capped_at_absolute_max(self) -> None:
        """D3-M4: 畸形区间（join 爆炸/参数错误）时护栏封顶于绝对上限，防随错误规模无限膨胀。"""
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=9_000_000)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache, preload_max_days=366)
        await provider.preload_range(date(2024, 1, 1), date(2024, 12, 31))

        # expected=9M ×1.5=13.5M → min(13.5M, 5M)=5_000_000（绝对上限封顶）
        cache.screener_dao.get_fundamental_screening_data_range.assert_called_once_with(
            "20240101", "20241231", max_rows=5_000_000
        )

    @pytest.mark.asyncio
    async def test_preload_range_guard_falls_back_constant_when_count_fails(self) -> None:
        """D3-M4: count_expected_rows 失败时护栏退化回固定兜底常量，行为与现状一致且安全。"""
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(side_effect=Exception("estimate boom"))
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240103"],
                    "close": [10.0, 20.0],
                    "is_tradable": [True, True],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache, preload_max_days=366)
        await provider.preload_range(date(2024, 1, 1), date(2024, 3, 1))

        # count 失败 → expected_rows=1 → guard=min(max(1_500_000, 1*1.5), 5M)=1_500_000
        cache.screener_dao.get_fundamental_screening_data_range.assert_called_once_with(
            "20240101", "20240301", max_rows=1_500_000
        )
        # count 失败仅属护栏计算兜底，预加载本身未被破坏，不应产生降级警告
        assert cache.screener_dao.get_fundamental_screening_data_range.await_count == 1
        assert provider.range_preload_warnings == []

    @pytest.mark.asyncio
    async def test_preload_range_too_wide_records_warning(self) -> None:
        """D3-M4: 区间超限跳过预加载时降级必须可见（写入 range_preload_warnings）。"""
        cache = MagicMock()
        provider = BacktestDataProvider(cache)

        # 超过 366 天的范围 (2024-01-01 到 2025-02-01)
        await provider.preload_range(date(2024, 1, 1), date(2025, 2, 1))

        assert provider._preloaded is None
        assert cache.screener_dao.get_screening_data_range.assert_not_called() is None
        assert any(w.startswith("preload_range_too_wide") for w in provider.range_preload_warnings)

    @pytest.mark.asyncio
    async def test_preload_range_per_key_failure_records_warning(self) -> None:
        """D3-M4: 单表范围预载失败（含护栏超限抛 ValueError）时降级可见。"""
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(side_effect=ValueError("MAX_ROWS exceeded"))
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 1), date(2024, 3, 1))

        assert provider._preloaded is not None
        assert provider._preloaded["screening_data"] is None
        assert any(w.startswith("range_preload_failed:screening_data") for w in provider.range_preload_warnings)

    @pytest.mark.asyncio
    async def test_range_preload_warnings_reset_each_call(self) -> None:
        """D3-M4: 每次预载前重置降级警告列表，避免跨多次 preload_range 调用累积旧状态。"""
        cache = MagicMock()
        provider = BacktestDataProvider(cache)

        # 第一次：区间超限 → 产生降级警告
        await provider.preload_range(date(2024, 1, 1), date(2025, 2, 1))
        assert provider.range_preload_warnings

        # 第二次：正常预载（screening_data 覆盖全交易日 → 无缺口 → 无 warnings 累积）
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240103"],
                    "close": [10.0, 20.0],
                    "is_tradable": [True, True],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        await provider.preload_range(date(2024, 1, 1), date(2024, 3, 1))
        assert provider.range_preload_warnings == []

    @pytest.mark.asyncio
    async def test_preload_missing_dates_keeps_gold_with_gap_warning(self) -> None:
        """D3-M2 残留修复: 区间缺口（screening_data 缺 20240103）→ proxy 保持 GOLD、缺失日仍记录并告警。

        autouse fixture 使 TradeCalendarService.get_trade_dates 返回 {20240102, 20240103}（expected），
        screening_data 仅覆盖 {20240102} → missing={20240103}。

        关键语义: 区间缺口**不降级 tier**（聚合粒度与 _check_tier 逐日消费错配会把整个区间
        的每一天都拦截，默认 SILVER 策略整段回测零信号）；缺口日由 build_context 返回空
        screening_data 自然空输出，可见性由 range_quality_gaps 警告承载。
        """
        from data.persistence.quality_gate import QualityTier

        cache = MagicMock()
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240102"],
                    "close": [10.0, 20.0],
                    "is_tradable": [True, True],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider._quality_proxy._quality_tier == int(QualityTier.GOLD)
        assert provider._quality_proxy._scan_missing_dates == frozenset({"20240103"})
        # D3-M2: 区间缺口必须写入 range_preload_warnings，经 engine 并入 BacktestResult.data_warnings，
        # 触发 backtest_view_model 的 unreliable 判定，让缺口在 UI 首屏可见。
        assert any(
            w.startswith("[range_quality_gaps]") and "20240103" in w and "1 of 2" in w
            for w in provider.range_preload_warnings
        )

    @pytest.mark.asyncio
    async def test_preload_no_missing_keeps_gold(self) -> None:
        """D3-M2: 区间无缺口（screening_data 覆盖全交易日）→ 保持 GOLD 且 missing 为空。"""
        from data.persistence.quality_gate import QualityTier

        cache = MagicMock()
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240103"],
                    "close": [10.0, 20.0],
                    "is_tradable": [True, True],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider._quality_proxy._quality_tier == int(QualityTier.GOLD)
        assert provider._quality_proxy._scan_missing_dates == frozenset()
        # D3-M2: 无缺口 → 不产生 range_quality_gaps 警告
        assert not any(w.startswith("[range_quality_gaps]") for w in provider.range_preload_warnings)

    @pytest.mark.asyncio
    async def test_preload_calendar_failure_keeps_gold(self, _autouse_mock_trade_calendar) -> None:
        """D3-M2 + UIR-F11-005: 日历查询失败 → 保持默认 GOLD、missing 空，数据仍预载成功。

        UIR-F11-005 / R21：日历不可用即无法核对区间覆盖（质量未知），必须写入
        ``[range_quality_coverage_unverified]`` 告警而非仅记日志，否则 VM 会把未知
        渲染为「无问题」。
        """
        from data.persistence.quality_gate import QualityTier

        _autouse_mock_trade_calendar.side_effect = RuntimeError("calendar boom")

        cache = MagicMock()
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        # 不抛异常，数据本身 preload 成功
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider._quality_proxy._quality_tier == int(QualityTier.GOLD)
        assert provider._quality_proxy._scan_missing_dates == frozenset()
        assert isinstance(provider._preloaded, dict)
        assert "20240102" in provider._preloaded["screening_data"]
        # UIR-F11-005: 日历失败 → 覆盖未核实必须显式可见（质量未知）
        unverified = [w for w in provider.range_preload_warnings if w.startswith("[range_quality_coverage_unverified]")]
        assert len(unverified) == 1
        assert "20240102-20240103" in unverified[0]
        assert "区间缺口状态未知" in unverified[0]

    @pytest.mark.asyncio
    async def test_preload_empty_screening_data_reports_all_missing(self) -> None:
        """D3-M2 残留修复: screening_data 查询成功但零行（空 dict）→ 全区间缺口，proxy 保持 GOLD 并告警。

        空 dict 等价于整段区间无筛选数据，回测必然无信号；必须可见而非静默。缺口经
        range_quality_gaps 警告可见（而非降级 BRONZE 拦截——那会把"区间无数据"放大为
        "每一天数据不足"，对默认 SILVER 策略等价于全区间失败噪音）。
        """
        from data.persistence.quality_gate import QualityTier

        cache = MagicMock()
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider._quality_proxy._quality_tier == int(QualityTier.GOLD)
        assert provider._quality_proxy._scan_missing_dates == frozenset({"20240102", "20240103"})
        assert any(
            w.startswith("[range_quality_gaps]") and "2 of 2" in w and "20240102" in w and "20240103" in w
            for w in provider.range_preload_warnings
        )

    @pytest.mark.asyncio
    async def test_preload_range_wide_still_evaluates_range_gaps(self, _autouse_mock_trade_calendar) -> None:
        """BT-03 MAJOR-02: 超过 preload_max_days 跳过预载时，仍执行区间缺口评估。

        修复前宽区间 (>366 天) 在 preload_range 早退，完全跳过 screening_data 覆盖评估，
        区间缺口对宽区间回测静默不可见；修复后无论是否预载都执行一次轻量覆盖查询求差。
        """
        from data.persistence.quality_gate import QualityTier

        # 日历给出 5 个交易日；daily_quotes 轻量覆盖查询仅覆盖其中 3 个 → 缺 2 个
        _autouse_mock_trade_calendar.return_value = CalendarCoverage(
            dates=[
                date(2024, 1, 2),
                date(2024, 1, 3),
                date(2024, 1, 4),
                date(2024, 1, 5),
                date(2024, 1, 8),
            ],
            complete=True,
        )
        cache = MagicMock()
        cache.quote_dao.get_quote_trade_dates = AsyncMock(
            return_value={date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)}
        )

        provider = BacktestDataProvider(cache)  # preload_max_days=366
        # 400 天区间 → 触发宽区间早退分支
        await provider.preload_range(date(2024, 1, 1), date(2025, 2, 4))

        assert provider._preloaded is None
        assert any(w.startswith("preload_range_too_wide") for w in provider.range_preload_warnings)
        assert any(
            w.startswith("[range_quality_gaps]") and "2 of 5" in w and "20240105" in w and "20240108" in w
            for w in provider.range_preload_warnings
        )
        assert provider._quality_proxy._quality_tier == int(QualityTier.GOLD)
        assert provider._quality_proxy._scan_missing_dates == frozenset({"20240105", "20240108"})
        # 轻量覆盖查询与预载解耦，确实被调用（宽区间亦评估缺口）
        cache.quote_dao.get_quote_trade_dates.assert_awaited_once_with(date(2024, 1, 1), date(2025, 2, 4))
        # UIR-F11-005: 覆盖核实成功且有真实缺口 → 只报缺口，不得叠加「未核实」
        assert not any(w.startswith("[range_quality_coverage_unverified]") for w in provider.range_preload_warnings)

    @pytest.mark.asyncio
    async def test_internal_calendar_gap_against_quotes_is_reported(self, _autouse_mock_trade_calendar) -> None:
        """D10-002: 交易日历补齐内部缺日 B 后，quotes 仅 A/C → 缺口 1/3 必须可见。

        修复前日历只返回 DB 命中的 {A,C}，与 quotes 同集 → 误判「无缺口」。
        """
        from data.persistence.quality_gate import QualityTier

        _autouse_mock_trade_calendar.return_value = CalendarCoverage(
            dates=[date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)],
            complete=True,
        )
        cache = MagicMock()
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                }
            )
        )
        cache.quote_dao.get_quote_trade_dates = AsyncMock(return_value=[date(2024, 1, 2), date(2024, 1, 4)])

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 4))

        assert any(
            w.startswith("[range_quality_gaps]") and "1 of 3" in w and "20240103" in w
            for w in provider.range_preload_warnings
        )
        assert provider._quality_proxy._scan_missing_dates == frozenset({"20240103"})
        assert provider._quality_proxy._quality_tier == int(QualityTier.GOLD)
        assert not any(w.startswith("[range_quality_coverage_unverified]") for w in provider.range_preload_warnings)

    @pytest.mark.asyncio
    async def test_incomplete_calendar_coverage_marks_unverified(self, _autouse_mock_trade_calendar) -> None:
        """D10-002/R21: 日历内部/尾端缺日无法判定 → 显式「覆盖未核实」，绝不无告警。

        残缺的期望交易日全集与 quotes 同集时不得当作「无缺口」。
        """
        from data.persistence.quality_gate import QualityTier

        _autouse_mock_trade_calendar.return_value = CalendarCoverage(
            dates=[date(2024, 1, 2)],
            complete=False,
            unresolved_days=(date(2024, 1, 3),),
        )
        cache = MagicMock()
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_quote_trade_dates = AsyncMock(return_value=[date(2024, 1, 2)])

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        unverified = [w for w in provider.range_preload_warnings if w.startswith("[range_quality_coverage_unverified]")]
        assert len(unverified) == 1
        assert "1 个自然日无法判定" in unverified[0]
        assert "区间缺口状态未知" in unverified[0]
        assert not any(w.startswith("[range_quality_gaps]") for w in provider.range_preload_warnings)
        assert provider._quality_proxy._quality_tier == int(QualityTier.GOLD)

    @pytest.mark.asyncio
    async def test_wide_range_coverage_query_failure_keeps_default_gold(self) -> None:
        """BT-03 MAJOR-02 + UIR-F11-005/R21: 宽区间轻量覆盖查询失败 → 保持默认 GOLD，
        且必须写入「区间覆盖未核实」信号（未知不得伪装成无缺口，也不得只记日志）。

        Given 宽区间 + 有效交易日 + 逐日行情可正常读取，仅轻量覆盖查询失败；
        Then 结果的 warnings 中带 quality-unknown 类型与原因，供 engine/quality_json/UI 横幅保留。
        """
        cache = MagicMock()
        cache.quote_dao.get_quote_trade_dates = AsyncMock(side_effect=Exception("db down"))

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 1), date(2025, 2, 4))

        assert provider._preloaded is None
        # 查询失败 → 未知，不产生虚假缺口告警，也不因未知而崩溃
        assert not any(w.startswith("[range_quality_gaps]") for w in provider.range_preload_warnings)
        assert provider._quality_proxy._scan_missing_dates == frozenset()
        # UIR-F11-005: 质量未知必须显式可见（类型前缀 + 区间 + 原因）
        unverified = [w for w in provider.range_preload_warnings if w.startswith("[range_quality_coverage_unverified]")]
        assert len(unverified) == 1
        assert "20240101-20250204" in unverified[0]
        assert "区间覆盖查询失败" in unverified[0]
        assert "未核实" in unverified[0]

    @pytest.mark.asyncio
    async def test_wide_range_coverage_failure_sanitizes_secret(self) -> None:
        """UIR-F11-005 / R9: 覆盖查询异常含明文密码 → 质量未知告警文本必须已脱敏。"""
        secret_password = "supersecretpass123456"
        cache = MagicMock()
        cache.quote_dao.get_quote_trade_dates = AsyncMock(
            side_effect=Exception(f"postgresql://dbuser:{secret_password}@host:5432/mydb")
        )

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 1), date(2025, 2, 4))

        unverified = [w for w in provider.range_preload_warnings if w.startswith("[range_quality_coverage_unverified]")]
        assert len(unverified) == 1
        assert secret_password not in unverified[0]

    @pytest.mark.asyncio
    async def test_wide_range_coverage_cancelled_propagates_without_unverified(self) -> None:
        """UIR-F11-005 / R2: 覆盖查询被取消 → CancelledError 传播，且不产出「质量未知」
        信号（取消 ≠ 未知；取消路径由上层终止，不得伪装为质量结论）。"""
        cache = MagicMock()
        cache.quote_dao.get_quote_trade_dates = AsyncMock(side_effect=asyncio.CancelledError())

        provider = BacktestDataProvider(cache)
        with pytest.raises(asyncio.CancelledError):
            await provider.preload_range(date(2024, 1, 1), date(2025, 2, 4))

        assert not any(w.startswith("[range_quality_coverage_unverified]") for w in provider.range_preload_warnings)

    @pytest.mark.asyncio
    async def test_gap_day_build_context_empty_screening_full_on_other_days(self) -> None:
        """D3-M2 残留修复: 缺口日 build_context 返回空 screening_data，非缺口日正常非空。

        支撑"缺口不降级 tier"语义：缺口只在当日以空输出体现（策略无信号），
        不污染整段区间其它交易日的信号生成。
        """
        cache = MagicMock()
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240102"],
                    "close": [10.0, 20.0],
                    "is_tradable": [True, True],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        # 缺口日（20240103）：preloaded screening_data 无该日 → build_context 返回空 DataFrame
        gap_ctx = await provider.build_context(date(2024, 1, 3))
        gap_screen = gap_ctx.get("screening_data")
        assert gap_screen is not None
        assert gap_screen.empty

        # 非缺口日（20240102）：screening_data 完好，策略可正常出信号
        full_ctx = await provider.build_context(date(2024, 1, 2))
        full_screen = full_ctx.get("screening_data")
        assert full_screen is not None
        assert not full_screen.empty
        assert len(full_screen) == 2


class TestBacktestDataProviderAuxiliaryTables:
    @pytest.fixture
    def mock_cache(self) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240102"],
                    "close": [10.0, 20.0],
                    "is_tradable": [True, True],
                    "turnover_rate": [3.5, 5.2],
                }
            )
        )
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "is_tradable": [True],
                    "roe": [12.5],
                }
            )
        )
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame({"data": [1]}))
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame({"data": [2]}))
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame({"data": [3]}))
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame({"data": [4]}))
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame({"data": [5]}))
        return cache

    @pytest.mark.asyncio
    async def test_auxiliary_tables_loaded_successfully(self, mock_cache: MagicMock) -> None:
        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        assert "northbound_data" in context
        assert "northbound_flow_data" in context
        assert "moneyflow_data" in context
        assert "top_list" in context
        assert "block_trade" in context

    @pytest.mark.asyncio
    async def test_auxiliary_table_failure_sets_ready_false(self, mock_cache: MagicMock) -> None:
        mock_cache.quote_dao.get_northbound = AsyncMock(side_effect=Exception("network error"))

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        diagnostics = context.get("_diagnostics", {})
        assert diagnostics.get("strategy_ready") is False
        assert "northbound_data" in diagnostics.get("table_status", {})
        assert diagnostics["table_status"]["northbound_data"].get("ready") is False

    @pytest.mark.asyncio
    async def test_auxiliary_table_returns_none(self, mock_cache: MagicMock) -> None:
        mock_cache.quote_dao.get_northbound = AsyncMock(return_value=None)

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        diagnostics = context.get("_diagnostics", {})
        assert "northbound_data" in diagnostics.get("table_status", {})
        assert diagnostics["table_status"]["northbound_data"].get("ready") is False

    @pytest.mark.asyncio
    async def test_auxiliary_table_empty_dataframe(self, mock_cache: MagicMock) -> None:
        mock_cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        diagnostics = context.get("_diagnostics", {})
        assert "northbound_data" in diagnostics.get("table_status", {})
        assert diagnostics["table_status"]["northbound_data"].get("ready") is True
        assert diagnostics["table_status"]["northbound_data"].get("rows") == 0


class TestBacktestDataProviderFundamentalData:
    @pytest.fixture
    def mock_cache(self) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                    "turnover_rate": [3.5],
                }
            )
        )
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "is_tradable": [True],
                    "roe": [12.5],
                }
            )
        )
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_fundamental_data_with_is_tradable(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240102"],
                    "is_tradable": [True, False],
                    "roe": [12.5, 15.3],
                }
            )
        )

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        fundamental_data = context.get("fundamental_screening_data")
        assert fundamental_data is not None
        assert len(fundamental_data) == 1
        assert fundamental_data["ts_code"].iloc[0] == "000001.SZ"

    @pytest.mark.asyncio
    async def test_fundamental_data_none(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=None)

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        assert "fundamental_screening_data" not in context
        diagnostics = context.get("_diagnostics", {})
        assert diagnostics.get("table_status", {}).get("fundamental_screening_data", {}).get("ready") is False

    @pytest.mark.asyncio
    async def test_fundamental_data_empty(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        assert "fundamental_screening_data" not in context


class TestBacktestDataProviderScreeningData:
    @pytest.fixture
    def mock_cache(self) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_screening_data_get_failure(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_screening_data = AsyncMock(side_effect=Exception("db error"))

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        assert context.get("screening_data") is None
        diagnostics = context.get("_diagnostics", {})
        assert diagnostics.get("base_complete") is False

    @pytest.mark.asyncio
    async def test_screening_data_returns_none(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_screening_data = AsyncMock(return_value=None)

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        assert context.get("screening_data") is None


class TestBacktestDataProviderNormalizeTradeDate:
    def test_date_input(self):
        result = BacktestDataProvider._normalize_trade_date(date(2024, 1, 2))
        assert result == "20240102"

    def test_string_input(self):
        result = BacktestDataProvider._normalize_trade_date("20240102")
        assert result == "20240102"

    def test_other_input(self):
        result = BacktestDataProvider._normalize_trade_date(20240102)
        assert result == "20240102"


class TestBacktestDataProviderDiagnostics:
    @pytest.fixture
    def mock_cache(self) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                    "turnover_rate": [3.5],
                }
            )
        )
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_diagnostics_contains_all_tables(self, mock_cache: MagicMock) -> None:
        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        diagnostics = context.get("_diagnostics", {})
        assert "quality_tier" in diagnostics
        assert "trade_date" in diagnostics
        assert "base_complete" in diagnostics
        assert "strategy_ready" in diagnostics
        assert "table_status" in diagnostics

        table_status = diagnostics.get("table_status", {})
        expected_tables = [
            "screening_data",
            "fundamental_screening_data",
            "northbound_data",
            "northbound_flow_data",
            "moneyflow_data",
            "top_list",
            "block_trade",
        ]
        for table in expected_tables:
            assert table in table_status

    @pytest.mark.asyncio
    async def test_suspended_filtered_count_in_diagnostics(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "trade_date": ["20240102", "20240102", "20240102"],
                    "close": [10.0, 20.0, 30.0],
                    "is_tradable": [True, False, True],
                    "turnover_rate": [3.5, 5.2, 4.8],
                }
            )
        )

        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        diagnostics = context.get("_diagnostics", {})
        assert diagnostics.get("suspended_filtered") == 1


class TestBacktestDataProviderBuildContext:
    @pytest.fixture
    def mock_cache(self) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                    "turnover_rate": [3.5],
                }
            )
        )
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_build_context_sets_trade_date(self, mock_cache: MagicMock) -> None:
        provider = BacktestDataProvider(mock_cache)

        context = await provider.build_context(date(2024, 1, 2))

        assert context.get("trade_date") == "20240102"


class TestBacktestDataProviderGetScreeningData:
    @pytest.fixture
    def mock_cache(self) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_get_screening_data_exception(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_screening_data = AsyncMock(side_effect=Exception("connection refused"))

        provider = BacktestDataProvider(mock_cache)

        result = await provider._get_screening_data("20240102")

        assert result is None


class TestBacktestDataProviderGetFundamentalScreeningData:
    @pytest.fixture
    def mock_cache(self) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                    "turnover_rate": [3.5],
                }
            )
        )
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_get_fundamental_screening_data_exception(self, mock_cache: MagicMock) -> None:
        mock_cache.screener_dao.get_fundamental_screening_data = AsyncMock(side_effect=Exception("db timeout"))

        provider = BacktestDataProvider(mock_cache)

        result = await provider._get_fundamental_screening_data("20240102")

        assert result is None


class TestGetStockMeta:
    """BT-002: get_stock_meta 加载 delist_date 字段测试"""

    @pytest.mark.asyncio
    async def test_get_stock_meta_returns_delist_date(self) -> None:
        """get_stock_meta 返回 {ts_code: {"delist_date": date | None}} 结构"""
        cache = MagicMock()
        cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "delist_date": [pd.Timestamp("2024-01-15"), None, pd.NaT],
                }
            )
        )
        provider = BacktestDataProvider(cache)

        meta = await provider.get_stock_meta()

        assert "000001.SZ" in meta
        assert meta["000001.SZ"]["delist_date"] == date(2024, 1, 15)
        assert meta["000002.SZ"]["delist_date"] is None
        assert meta["000003.SZ"]["delist_date"] is None

    @pytest.mark.asyncio
    async def test_get_stock_meta_empty_df(self) -> None:
        """stock_basic 为空时返回空 dict"""
        cache = MagicMock()
        cache.stock_dao.get_stock_basic = AsyncMock(return_value=pd.DataFrame())
        provider = BacktestDataProvider(cache)

        meta = await provider.get_stock_meta()
        assert meta == {}

    @pytest.mark.asyncio
    async def test_get_stock_meta_load_failure(self) -> None:
        """加载失败时返回空 dict 并不抛异常"""
        cache = MagicMock()
        cache.stock_dao.get_stock_basic = AsyncMock(side_effect=RuntimeError("db error"))
        provider = BacktestDataProvider(cache)

        meta = await provider.get_stock_meta()
        assert meta == {}

    @pytest.mark.asyncio
    async def test_get_stock_meta_timestamp_converted_to_date(self) -> None:
        """Timestamp 类型的 delist_date 被转换为 datetime.date"""
        cache = MagicMock()
        cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000004.SZ"],
                    "delist_date": [pd.Timestamp("2024-06-30")],
                }
            )
        )
        provider = BacktestDataProvider(cache)

        meta = await provider.get_stock_meta()

        delist_date = meta["000004.SZ"]["delist_date"]
        assert isinstance(delist_date, date)
        assert not hasattr(delist_date, "date")  # 不是 Timestamp
        assert delist_date == date(2024, 6, 30)


class TestR9SanitizationGuard:
    """R9 红线守护测试：验证 build_context 中 diagnostics error 字段经 DataSanitizer 脱敏。

    覆盖 1 处修复点：
    - BacktestDataProvider.build_context: diagnostics["table_status"][key]["error"]
    """

    # 含 DB 凭证的敏感 payload（password 23 字符，>= 16 字符阈值）
    _SECRET_URL = "postgresql://dbuser:supersecretpass123456@host:5432/mydb"
    _SECRET_PASSWORD = "supersecretpass123456"

    @pytest.fixture
    def mock_cache(self) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                    "turnover_rate": [3.5],
                }
            )
        )
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_diagnostics_error_sanitizes_secrets(self, mock_cache: MagicMock) -> None:
        """辅助表 fetch 异常时 diagnostics['table_status'][key]['error'] 不含明文密码"""
        mock_cache.quote_dao.get_northbound = AsyncMock(side_effect=Exception(self._SECRET_URL))

        provider = BacktestDataProvider(mock_cache)
        context = await provider.build_context(date(2024, 1, 2))

        diagnostics = context.get("_diagnostics", {})
        table_status = diagnostics.get("table_status", {})
        assert "northbound_data" in table_status
        assert table_status["northbound_data"].get("ready") is False

        error_msg = table_status["northbound_data"].get("error", "")
        assert self._SECRET_PASSWORD not in error_msg
        assert "***" in error_msg

    @pytest.mark.asyncio
    async def test_range_preload_failure_sanitizes_log_and_warning(self, caplog) -> None:
        """逐表范围预载异常携带凭证时，日志与降级警告复用同一脱敏文本（R9）。"""
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                }
            )
        )
        cache.quote_dao.get_northbound_range = AsyncMock(side_effect=Exception(self._SECRET_URL))
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        with caplog.at_level(logging.WARNING, logger="strategies.backtest.data_provider"):
            await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider._preloaded is not None
        assert provider._preloaded["northbound_data"] is None
        range_warnings = [
            w for w in provider.range_preload_warnings if w.startswith("range_preload_failed:northbound_data")
        ]
        assert len(range_warnings) == 1
        # 日志消息（普通 message 不经 _SanitizingFormatter 清洗）与降级警告均不得含明文凭证
        assert "Range preload failed for northbound_data" in caplog.text
        assert self._SECRET_PASSWORD not in caplog.text
        assert self._SECRET_PASSWORD not in "".join(range_warnings)
        assert "***" in caplog.text
        assert "***" in range_warnings[0]

    @pytest.mark.asyncio
    async def test_range_preload_cancelled_error_propagates_without_warning(self) -> None:
        """逐表 CancelledError 直接向上抛出，且不写降级警告（R2；取消 ≠ 失败）。"""
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound_range = AsyncMock(side_effect=asyncio.CancelledError())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        with pytest.raises(asyncio.CancelledError):
            await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider.range_preload_warnings == []


class TestBacktestDelistingAsOfApproximation:
    """R24 当期近似：BacktestDataProvider.delisting_flag_seen 的检测与重置语义。

    覆盖 ``_build_historical_screening_context`` 的逐日退市标记检测（区间预载与
    逐日降级两条路径的公共入口）与 ``preload_range`` 的重置语义。flag 为 True 时由
    engine 在回测结果中标注「退市排除口径为当期近似（name-history 缺覆盖时可能前视）」
    （R24「显式声明并在结果中标注」），仅在近似实际生效时置位，避免无差别噪音。
    """

    # 辅助表 (cache 属性名, 方法名)，daily 与 range 两种后缀共用
    _AUX = (
        ("quote_dao", "get_northbound"),
        ("market_dao", "get_moneyflow_hsgt"),
        ("quote_dao", "get_moneyflow"),
        ("quote_dao", "get_top_list"),
        ("quote_dao", "get_block_trade"),
    )

    def _make_daily_cache(self, screening_data: pd.DataFrame) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(return_value=screening_data)
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        for dao_name, method in self._AUX:
            setattr(getattr(cache, dao_name), method, AsyncMock(return_value=pd.DataFrame()))
        return cache

    def _make_range_cache(self, range_df: pd.DataFrame) -> MagicMock:
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(return_value=range_df)
        for dao_name, method in self._AUX:
            setattr(getattr(cache, dao_name), f"{method}_range", AsyncMock(return_value=pd.DataFrame()))
        return cache

    @pytest.mark.asyncio
    async def test_flag_set_when_flagged_stock_in_screening_data(self) -> None:
        """票池内存在 is_delisting=True 标的时置位（daily 路径）。"""
        cache = self._make_daily_cache(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240102"],
                    "close": [10.0, 20.0],
                    "is_tradable": [True, True],
                    "is_delisting": [False, True],
                }
            )
        )
        provider = BacktestDataProvider(cache)
        assert provider.delisting_flag_seen is False

        await provider.build_context(date(2024, 1, 2))

        assert provider.delisting_flag_seen is True

    @pytest.mark.asyncio
    async def test_flag_false_when_no_flagged_stock(self) -> None:
        """全部为非退市整理（is_delisting 全 False）时不置位。"""
        cache = self._make_daily_cache(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                    "is_delisting": [False],
                }
            )
        )
        provider = BacktestDataProvider(cache)

        await provider.build_context(date(2024, 1, 2))

        assert provider.delisting_flag_seen is False

    @pytest.mark.asyncio
    async def test_flag_false_when_is_delisting_missing(self) -> None:
        """票池无 is_delisting 列（未启用退市排除口径）时不置位。"""
        cache = self._make_daily_cache(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                }
            )
        )
        provider = BacktestDataProvider(cache)

        await provider.build_context(date(2024, 1, 2))

        assert provider.delisting_flag_seen is False

    @pytest.mark.asyncio
    async def test_flag_handles_na_values(self) -> None:
        """is_delisting 含 NA（未知）时按 False 处理，不误置位（R21 缺失不伪装）。"""
        cache = self._make_daily_cache(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                    "is_delisting": [None],
                }
            )
        )
        provider = BacktestDataProvider(cache)

        await provider.build_context(date(2024, 1, 2))

        assert provider.delisting_flag_seen is False

    @pytest.mark.asyncio
    async def test_flag_set_for_suspended_flagged_stock(self) -> None:
        """在 is_tradable 过滤前检测：停牌但被标记退市的标的仍应置位（口径已生效）。"""
        cache = self._make_daily_cache(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [False],
                    "is_delisting": [True],
                }
            )
        )
        provider = BacktestDataProvider(cache)

        await provider.build_context(date(2024, 1, 2))

        assert provider.delisting_flag_seen is True

    @pytest.mark.asyncio
    async def test_preload_range_resets_flag(self) -> None:
        """preload_range 起始重置 flag，避免跨多次回测残留旧状态。"""
        cache = self._make_range_cache(pd.DataFrame())
        provider = BacktestDataProvider(cache)
        provider._saw_delisting_flagged = True

        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider.delisting_flag_seen is False

    @pytest.mark.asyncio
    async def test_preload_then_build_context_detects_flagged_stock(self) -> None:
        """区间预载路径：预载时初始为 False，逐日 build_context 切片出退市标记标的时置位。"""
        cache = self._make_range_cache(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240102", "20240102"],
                    "close": [10.0, 20.0],
                    "is_tradable": [True, True],
                    "is_delisting": [False, True],
                }
            )
        )
        provider = BacktestDataProvider(cache)

        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))
        assert provider.delisting_flag_seen is False

        await provider.build_context(date(2024, 1, 2))

        assert provider.delisting_flag_seen is True


class TestBacktestStAsOfUnknown:
    """D12-002 / R21+R24：历史 ST 状态未知（名称回退当前快照）的检测与重置语义。

    覆盖「当前/历史 ST 两向 × name-history 覆盖齐/缺」四组；单日（逐日降级）与区间预载
    （build_context 切片）两条路径必须一致：前者经 ``get_screening_data``，后者经
    ``get_fundamental_screening_data_range`` 预载，检测点同为 ``_build_historical_screening_context``。
    仅在覆盖缺失（st_name_source='current_snapshot'）时置位——此时 SQL 已把 is_st 置为 NULL
    （未知，不回退当前名称布尔值），由 engine 产出 ``st_asof_approximation`` 声明当期近似。
    """

    _AUX = (
        ("quote_dao", "get_northbound"),
        ("market_dao", "get_moneyflow_hsgt"),
        ("quote_dao", "get_moneyflow"),
        ("quote_dao", "get_top_list"),
        ("quote_dao", "get_block_trade"),
    )

    def _make_daily_cache(self, screening_data: pd.DataFrame) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(return_value=screening_data)
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        for dao_name, method in self._AUX:
            setattr(getattr(cache, dao_name), method, AsyncMock(return_value=pd.DataFrame()))
        return cache

    def _make_range_cache(self, range_df: pd.DataFrame) -> MagicMock:
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(return_value=range_df)
        for dao_name, method in self._AUX:
            setattr(getattr(cache, dao_name), f"{method}_range", AsyncMock(return_value=pd.DataFrame()))
        return cache

    @staticmethod
    def _screening_df(*, is_st: bool | None, st_name_source: str, is_st_current_snapshot: bool | None) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": ["20240102"],
                "close": [10.0],
                "is_tradable": [True],
                "is_st": [is_st],
                "st_name_source": [st_name_source],
                "is_st_current_snapshot": [is_st_current_snapshot],
            }
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("is_st", "st_name_source", "is_st_current_snapshot", "expected"),
        [
            # 覆盖齐 + 历史 ST（is_st=True）：as-of 已知，不属近似。
            (True, "history", True, False),
            # 覆盖齐 + 历史非 ST（is_st=False）：as-of 已知，不属近似。
            (False, "history", False, False),
            # 覆盖缺 + 当前名称 ST（is_st 未知）：历史候选不得按当前名称排除，须声明近似。
            (None, "current_snapshot", True, True),
            # 覆盖缺 + 当前名称非 ST（is_st 未知）：同样不得当作非 ST，须声明近似。
            (None, "current_snapshot", False, True),
        ],
    )
    async def test_daily_path_flag(
        self,
        is_st: bool | None,
        st_name_source: str,
        is_st_current_snapshot: bool | None,
        expected: bool,
    ) -> None:
        """四组：当前/历史 ST 两向 × 覆盖齐/缺（单日逐日降级路径）。"""
        cache = self._make_daily_cache(
            self._screening_df(
                is_st=is_st,
                st_name_source=st_name_source,
                is_st_current_snapshot=is_st_current_snapshot,
            )
        )
        provider = BacktestDataProvider(cache)
        assert provider.st_name_fallback_seen is False

        await provider.build_context(date(2024, 1, 2))

        assert provider.st_name_fallback_seen is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("is_st", "st_name_source", "is_st_current_snapshot", "expected"),
        [
            (True, "history", True, False),
            (False, "history", False, False),
            (None, "current_snapshot", True, True),
            (None, "current_snapshot", False, True),
        ],
    )
    async def test_range_preload_path_matches_daily(
        self,
        is_st: bool | None,
        st_name_source: str,
        is_st_current_snapshot: bool | None,
        expected: bool,
    ) -> None:
        """单日/预载一致：区间预载 + build_context 切片与逐日路径结果相同。"""
        cache = self._make_range_cache(
            self._screening_df(
                is_st=is_st,
                st_name_source=st_name_source,
                is_st_current_snapshot=is_st_current_snapshot,
            )
        )
        provider = BacktestDataProvider(cache)

        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 2))
        await provider.build_context(date(2024, 1, 2))

        assert provider.st_name_fallback_seen is expected

    @pytest.mark.asyncio
    async def test_flag_false_when_column_missing(self) -> None:
        """旧数据源无 st_name_source 列时不置位（保持向后兼容，不制造噪音）。"""
        cache = self._make_daily_cache(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240102"],
                    "close": [10.0],
                    "is_tradable": [True],
                    "is_st": [False],
                }
            )
        )
        provider = BacktestDataProvider(cache)

        await provider.build_context(date(2024, 1, 2))

        assert provider.st_name_fallback_seen is False

    @pytest.mark.asyncio
    async def test_preload_range_resets_flag(self) -> None:
        """preload_range 起始重置 flag，避免跨多次回测残留旧状态。"""
        cache = self._make_range_cache(pd.DataFrame())
        provider = BacktestDataProvider(cache)
        provider._saw_st_name_fallback = True

        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider.st_name_fallback_seen is False


class TestDefaultHistoryContext:
    """UIR-F11-001: 未注入 data_processor 时默认装配最小历史数据上下文（cache + 日历）。"""

    def test_default_provider_builds_cache_and_calendar_context(self) -> None:
        cache = MagicMock()
        provider = BacktestDataProvider(cache)
        ctx = provider.history_context
        assert ctx.cache is cache
        assert ctx.trade_calendar is not None
        assert ctx.trade_calendar._api is None
        assert provider._quality_proxy.cache is cache
        assert provider._quality_proxy.trade_calendar is ctx.trade_calendar

    def test_explicit_processor_is_kept_as_history_context(self) -> None:
        cache, processor = MagicMock(), MagicMock()
        provider = BacktestDataProvider(cache, data_processor=processor)
        assert provider.history_context is processor
        assert provider._quality_proxy._delegate is processor

    def test_explicit_trade_calendar_is_injected(self) -> None:
        cache, calendar = MagicMock(), MagicMock()
        provider = BacktestDataProvider(cache, trade_calendar=calendar)
        assert provider.history_context.cache is cache
        assert provider.history_context.trade_calendar is calendar

    def test_validate_history_capabilities_passes_for_default_path(self) -> None:
        BacktestDataProvider(MagicMock()).validate_history_capabilities()

    def test_validate_history_capabilities_rejects_incomplete_processor(self) -> None:
        class _IncompleteProcessor:
            cache = MagicMock()

        provider = BacktestDataProvider(MagicMock(), data_processor=_IncompleteProcessor())
        with pytest.raises(ValueError, match="trade_calendar"):
            provider.validate_history_capabilities()

    @pytest.mark.asyncio
    async def test_build_context_exposes_history_capabilities(self) -> None:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        context = await provider.build_context(date(2024, 6, 14))

        dp = context.get("data_processor")
        assert dp.cache is cache
        assert dp.trade_calendar is provider.history_context.trade_calendar


class TestTableFailureIdentity:
    """D12-001：逐表保留失败身份，区分「DB 失败」与「合法稀疏空日」。"""

    def _make_cache(self) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "is_tradable": [True], "close": [10.0]})
        )
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "is_tradable": [True], "roe": [12.0]})
        )
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_required_screening_query_failure_marks_failure(self) -> None:
        cache = self._make_cache()
        cache.screener_dao.get_screening_data = AsyncMock(side_effect=RuntimeError("DB read failed"))

        provider = BacktestDataProvider(cache)
        context = await provider.build_context(date(2024, 1, 2))

        diagnostics = context.get("_diagnostics", {})
        assert "screening_data" in diagnostics["required_failures"]
        assert "DB read failed" in diagnostics["required_failures"]["screening_data"]
        assert diagnostics["table_status"]["screening_data"]["ready"] is False

    @pytest.mark.asyncio
    async def test_required_screening_legit_empty_is_not_failure(self) -> None:
        cache = self._make_cache()
        cache.screener_dao.get_screening_data = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        context = await provider.build_context(date(2024, 1, 2))

        diagnostics = context.get("_diagnostics", {})
        assert diagnostics["required_failures"] == {}
        assert diagnostics["table_status"]["screening_data"] == {"ready": False, "rows": 0}

    @pytest.mark.asyncio
    async def test_aux_legit_empty_is_not_failure(self) -> None:
        """龙虎榜等低频表合法空日：ready=True/rows=0，不产生降级告警。"""
        cache = self._make_cache()
        provider = BacktestDataProvider(cache)

        context = await provider.build_context(date(2024, 1, 2))

        status = context.get("_diagnostics", {})["table_status"]["top_list"]
        assert status["ready"] is True
        assert status["rows"] == 0
        assert "failed" not in status
        assert provider.range_preload_warnings == []

    @pytest.mark.asyncio
    async def test_aux_daily_failure_marks_failed_and_warns_once(self) -> None:
        cache = self._make_cache()
        cache.quote_dao.get_top_list = AsyncMock(side_effect=RuntimeError("read timeout"))

        provider = BacktestDataProvider(cache)
        context = await provider.build_context(date(2024, 1, 2))
        await provider.build_context(date(2024, 1, 3))

        status = context.get("_diagnostics", {})["table_status"]["top_list"]
        assert status["failed"] is True
        assert "read timeout" in status["error"]
        warnings = [w for w in provider.range_preload_warnings if "top_list" in w]
        assert len(warnings) == 1
        assert "read timeout" in warnings[0]

    @pytest.mark.asyncio
    async def test_preloaded_failure_falls_back_and_marks_required_failure(self) -> None:
        """预载失败（_preloaded[key]=None）→ 逐日重试仍失败时保留失败身份。"""
        cache = self._make_cache()
        cache.screener_dao.get_screening_data = AsyncMock(side_effect=RuntimeError("daily retry failed"))

        provider = BacktestDataProvider(cache)
        provider._preloaded = {
            "screening_data": None,
            "fundamental_screening_data": None,
            "northbound_data": None,
            "northbound_flow_data": None,
            "moneyflow_data": None,
            "top_list": None,
            "block_trade": None,
        }

        context = await provider.build_context(date(2024, 1, 2))

        failures = context.get("_diagnostics", {})["required_failures"]
        assert "screening_data" in failures
        assert "daily retry failed" in failures["screening_data"]


class TestAuxTableFetchFailureCategory:
    """005-D05-05 / R21：辅助表逐日兜底查询也失败 → data_quality（不得逃逸 unreliable）。

    场景：区间预载失败（``_preloaded[key] = None``）后逐日兜底查询同样失败，该辅助表
    整段不可用。旧实现复用 ``range_preload_failed`` 前缀，被
    ``_range_preload_warning_meta`` / ``WarningCategory`` 归为 performance_path，
    ``_assess_credibility`` 仍判 ok（R21 BT-03：已知不可信被伪装成「无问题」）。
    预载阶段失败属慢路径，语义保持不变。
    """

    @staticmethod
    def _make_cache() -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "is_tradable": [True], "close": [10.0]})
        )
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "is_tradable": [True], "roe": [12.0]})
        )
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_daily_aux_failure_uses_data_quality_prefix(self) -> None:
        from strategies.backtest.config import WarningCategory

        cache = self._make_cache()
        cache.quote_dao.get_top_list = AsyncMock(side_effect=RuntimeError("read timeout"))

        provider = BacktestDataProvider(cache)
        await provider.build_context(date(2024, 1, 2))

        warnings = [w for w in provider.range_preload_warnings if "top_list" in w]
        assert len(warnings) == 1
        assert warnings[0].startswith("[aux_table_fetch_failed] top_list:")
        assert "read timeout" in warnings[0]
        assert WarningCategory.category_of(warnings[0]) == WarningCategory.DATA_QUALITY

    @pytest.mark.asyncio
    async def test_none_payload_aux_failure_also_data_quality(self) -> None:
        """查询返回 None（非抛错）同样是「表不可用」，不得归为慢路径提示。"""
        from strategies.backtest.config import WarningCategory

        cache = self._make_cache()
        cache.quote_dao.get_northbound = AsyncMock(return_value=None)

        provider = BacktestDataProvider(cache)
        await provider.build_context(date(2024, 1, 2))

        warnings = [w for w in provider.range_preload_warnings if "northbound_data" in w]
        assert len(warnings) == 1
        assert warnings[0].startswith("[aux_table_fetch_failed] northbound_data:")
        assert WarningCategory.category_of(warnings[0]) == WarningCategory.DATA_QUALITY

    @pytest.mark.asyncio
    async def test_multi_table_failure_dedupes_per_table(self) -> None:
        """多表失败：每表各一条告警；同一表跨交易日重复失败仍只记一条（去重不变）。"""
        cache = self._make_cache()
        cache.quote_dao.get_top_list = AsyncMock(side_effect=RuntimeError("read timeout"))
        cache.quote_dao.get_block_trade = AsyncMock(side_effect=RuntimeError("conn reset"))

        provider = BacktestDataProvider(cache)
        await provider.build_context(date(2024, 1, 2))
        await provider.build_context(date(2024, 1, 3))

        aux = [w for w in provider.range_preload_warnings if w.startswith("[aux_table_fetch_failed]")]
        assert len(aux) == 2
        assert {w.split("] ", 1)[1].split(":", 1)[0] for w in aux} == {"top_list", "block_trade"}

    @pytest.mark.asyncio
    async def test_preload_stage_failure_keeps_slow_path_prefix(self) -> None:
        """预载阶段失败（逐日仍可能成功）语义不变：仍 range_preload_failed / performance_path。"""
        from strategies.backtest.config import WarningCategory

        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound_range = AsyncMock(side_effect=RuntimeError("range fetch failed"))
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())

        provider = BacktestDataProvider(cache)
        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        slow = [w for w in provider.range_preload_warnings if w.startswith("range_preload_failed:northbound_data")]
        assert len(slow) == 1
        assert WarningCategory.category_of(slow[0]) == WarningCategory.PERFORMANCE_PATH


class TestIsTradableNullSafety:
    """005-D05-12：``is_tradable`` 空值/浮点/object 混型不得使过滤崩溃，也不得静默丢票。

    语义：``is_tradable`` 由 screener_dao 以 ``CASE WHEN suspend_d 命中 THEN FALSE
    ELSE TRUE`` 产出，缺失值只可能来自非标准构造路径（导入/替身/缺列）。该口径下
    「无值」= 未命中停牌表 = 可交易，与 ``_enrich_suspend_status`` 的
    ``fill_null(True)`` 同源，故按 True 处理（保留在票池），并计数告警而非静默。
    """

    @staticmethod
    def _cache(screening_rows: dict, fundamental_rows: dict) -> MagicMock:
        cache = MagicMock()
        cache.screener_dao.get_screening_data = AsyncMock(return_value=pd.DataFrame(screening_rows))
        cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame(fundamental_rows))
        cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
        return cache

    @pytest.mark.asyncio
    async def test_object_none_is_tradable_kept_and_false_filtered(self) -> None:
        cache = self._cache(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "trade_date": ["20240102"] * 3,
                "close": [10.0, 20.0, 30.0],
                "is_tradable": [True, None, False],
            },
            {"ts_code": ["000001.SZ"], "trade_date": ["20240102"], "roe": [12.0]},
        )
        provider = BacktestDataProvider(cache)

        context = await provider.build_context(date(2024, 1, 2))

        sd = context.get("screening_data")
        assert sd is not None
        assert set(sd["ts_code"]) == {"000001.SZ", "000002.SZ"}
        diagnostics = context.get("_diagnostics") or {}
        assert diagnostics["suspended_filtered"] == 1
        # D2：缺失行数可读，供 engine 组装结果级告警（不得仅停留在 logger）。
        assert provider.unknown_tradable_rows == 1

    @pytest.mark.asyncio
    async def test_float_nan_is_tradable_kept(self) -> None:
        """float dtype（含 NaN）不得因 ``~NaN`` 抛 TypeError。"""
        cache = self._cache(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": ["20240102"] * 2,
                "close": [10.0, 20.0],
                "is_tradable": [1.0, float("nan")],
            },
            {"ts_code": ["000001.SZ"], "trade_date": ["20240102"], "roe": [12.0]},
        )
        provider = BacktestDataProvider(cache)

        context = await provider.build_context(date(2024, 1, 2))

        sd = context.get("screening_data")
        assert sd is not None
        assert len(sd) == 2
        assert set(sd["ts_code"]) == {"000001.SZ", "000002.SZ"}
        assert provider.unknown_tradable_rows == 1

    @pytest.mark.asyncio
    async def test_fundamental_null_is_tradable_kept(self) -> None:
        cache = self._cache(
            {"ts_code": ["000001.SZ"], "trade_date": ["20240102"], "close": [10.0], "is_tradable": [True]},
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": ["20240102"] * 2,
                "is_tradable": [True, None],
                "roe": [12.5, 15.3],
            },
        )
        provider = BacktestDataProvider(cache)

        context = await provider.build_context(date(2024, 1, 2))

        fundamental = context.get("fundamental_screening_data")
        assert fundamental is not None
        assert len(fundamental) == 2
        assert set(fundamental["ts_code"]) == {"000001.SZ", "000002.SZ"}
        assert provider.unknown_tradable_rows == 1

    @pytest.mark.asyncio
    async def test_unknown_tradable_rows_reset_per_preload_range(self) -> None:
        """D2 残余风险③：缺失行计数按回测区间重置，不跨多次运行累积。"""
        cache = MagicMock()
        cache.stock_dao.count_expected_rows = AsyncMock(return_value=100)
        cache.screener_dao.get_fundamental_screening_data_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_northbound_range = AsyncMock(return_value=pd.DataFrame())
        cache.market_dao.get_moneyflow_hsgt_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_moneyflow_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_top_list_range = AsyncMock(return_value=pd.DataFrame())
        cache.quote_dao.get_block_trade_range = AsyncMock(return_value=pd.DataFrame())
        provider = BacktestDataProvider(cache)
        provider._unknown_tradable_rows = 7

        await provider.preload_range(date(2024, 1, 2), date(2024, 1, 3))

        assert provider.unknown_tradable_rows == 0


class TestRangeQualityUsesInjectedCalendar:
    """005-D05-12：evaluate_range_quality 复用注入的 trade_calendar，不再自建日历服务。"""

    @pytest.mark.asyncio
    async def test_injected_calendar_is_used_for_coverage(self) -> None:
        cache = MagicMock()
        cache.quote_dao.get_quote_trade_dates = AsyncMock(return_value=[date(2024, 1, 2)])
        calendar = MagicMock()
        calendar.get_trade_dates_with_coverage = AsyncMock(
            return_value=CalendarCoverage(dates=[date(2024, 1, 2), date(2024, 1, 3)], complete=True)
        )
        provider = BacktestDataProvider(cache, trade_calendar=calendar)

        await provider.evaluate_range_quality(date(2024, 1, 2), date(2024, 1, 3))

        # 注入日历被实际调用（自建 TradeCalendarService 的路径不会命中该 mock）。
        calendar.get_trade_dates_with_coverage.assert_awaited_once()
        gaps = [w for w in provider.range_preload_warnings if w.startswith("[range_quality_gaps]")]
        assert gaps and "20240103" in gaps[0]
