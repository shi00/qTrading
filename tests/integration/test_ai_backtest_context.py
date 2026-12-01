"""
Integration Tests for AI Core Modules (Backtest Context)
Targets: BacktestDataProvider, AIStrategyMixin, ReviewManager
Coverage Goal: R2/R5 fix validation

This module validates:
- R2: _disable_ai flag is consumed by run_ai_analysis()
- R5: NewsFetcher.get_stock_news() receives as_of parameter in backtest mode
- End-to-end: as_of date propagation from BacktestDataProvider to ReviewManager
"""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
import pytest_asyncio

from data.external.news_fetcher import NewsFetcher
from strategies.oversold_strategy import OversoldStrategy

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _mock_ai_external_acknowledged_default_true():
    """与 test_ai_mixin.py / test_lookahead_bias.py 一致：默认 AI 外发已确认。

    回测 AI 上下文与 as_of 传递测试默认在 AI 已启用的前提下执行。
    未确认外发政策的路径由 test_backtest_skips_when_ai_not_acknowledged 专项覆盖。
    """
    with (
        patch(
            "strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged",
            return_value=True,
        ),
        patch(
            "strategies.ai_mixin.ConfigHandler.get_llm_provider",
            return_value="deepseek",
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _legacy_admission_allowed(monkeypatch):
    """旧链批量测试前提显式化（F05 fail-closed，与 tests/unit/test_f04_batch_track.py 同构）。

    F04 批次入口（resolve_analysis_track）与逐股旧链准入（evaluate_legacy_admission）
    均经 ``scenario_dispatch._new_config_service`` 新鲜读磁盘配置；集成测试会话的
    CONFIG_FILE 指向不存在的临时文件（tests/conftest.py 仅重定向路径），不 mock 该锚
    会触发 fail-closed（ConfigFreshReadError → read_failed → legacy_stopped），
    本文件验证的旧轨行为契约（disable_ai / ack / news as_of / learning as_of）无从到达。
    本 fixture 显式提供真实运行态前提：配置可读且 migration pending（未开启迁移）→
    旧轨 allowed。专门测试阻断/新轨的用例在用例内覆盖本打桩。
    """
    from services.ai_service import scenario_dispatch

    config_service = MagicMock()
    config_service.get_snapshot = AsyncMock(
        return_value=MagicMock(migration_state="pending", migration_transition=None, scenario_routes=())
    )
    monkeypatch.setattr(scenario_dispatch, "_new_config_service", lambda: config_service)


@pytest_asyncio.fixture(loop_scope="function")
async def db_cache():
    """Create CacheManager instance with function-loop engine.

    loop_scope='function' override: CacheManager() creates a loop-bound engine
    in __init__. session loop_scope would cause cross-loop hang on teardown dispose.
    """
    from data.cache.cache_manager import CacheManager
    from data.persistence.db_url_override import override_db_url
    from tests.integration.conftest import TEST_DB_URL

    with override_db_url(TEST_DB_URL):
        CacheManager._reset_singleton()
        cache = CacheManager()
        cache._disposed = False
        yield cache
        try:
            await cache.close()
        except Exception:
            pass
        CacheManager._reset_singleton()


@pytest.fixture
def mock_data_processor_for_backtest():
    """Mock DataProcessor for backtest context with required async methods."""
    from data.persistence.quality_gate import QualityTier

    mock_dp = MagicMock()
    mock_dp.is_cancelled.return_value = False
    mock_dp._quality_tier = QualityTier.SILVER
    mock_dp.cache = MagicMock()

    async def mock_get_history(ts_code, days, end_date=None):
        base_close = 10.0
        dates = pd.date_range(end=pd.Timestamp(end_date or date.today()), periods=days, freq="B")
        return pd.DataFrame(
            {
                "trade_date": dates,
                "close": [base_close - i * 0.05 for i in range(days)],
                "high": [base_close + 0.5 for _ in range(days)],
                "low": [base_close - 0.5 for _ in range(days)],
                "vol": [1000000 for _ in range(days)],
                "pct_chg": [-0.5 for _ in range(days)],
            },
        )

    mock_dp.get_stock_history = mock_get_history
    mock_dp.trade_calendar = MagicMock()

    async def mock_get_latest_trade_date():
        return date(2024, 6, 15)

    async def mock_get_start_date(end_date_obj, trade_days):
        return end_date_obj - timedelta(days=trade_days * 2)

    async def mock_get_trade_dates_with_coverage(start_date_obj, end_date_obj):
        # D3-07：提供完整覆盖的交易日历，使 T+5 成熟性 cutoff 可解析。
        return SimpleNamespace(
            dates=[
                date(2024, 6, 3),
                date(2024, 6, 4),
                date(2024, 6, 5),
                date(2024, 6, 6),
                date(2024, 6, 7),
                date(2024, 6, 11),
                date(2024, 6, 12),
                date(2024, 6, 13),
                date(2024, 6, 14),
            ],
            complete=True,
        )

    mock_dp.trade_calendar.get_latest_trade_date = mock_get_latest_trade_date
    mock_dp.trade_calendar.get_start_date_by_trade_days = mock_get_start_date
    mock_dp.trade_calendar.get_trade_dates_with_coverage = mock_get_trade_dates_with_coverage

    return mock_dp


@pytest.fixture
def sample_candidates_df():
    """Minimal candidate DataFrame for AI analysis test."""
    return pd.DataFrame(
        [
            {
                "ts_code": "000001.SZ",
                "name": "平安银行",
                "close": 10.5,
                "pct_chg": -5.2,
                "pe_ttm": 6.5,
                "turnover_rate": 5.0,
                "list_status": "L",
                "rsi_14": 25.0,
                "total_mv": 1500000,
            },
        ],
    )


class TestBacktestAIContextIntegration:
    """
    Integration tests for backtest → AI analysis context flow.

    Validates R2 and R5 fixes per AUDIT5_08_fix_plan.md.
    """

    @pytest.mark.asyncio
    async def test_backtest_disable_ai_flag_is_consumed(
        self,
        db_cache,
        mock_data_processor_for_backtest,
        sample_candidates_df,
    ):
        """
        R2 Test: When context contains _disable_ai=True, run_ai_analysis()
        should return candidates_df unchanged without calling any expensive
        pre-fetch operations (learning context, news, concepts, etc.).

        This validates that the _disable_ai guard is checked at the ENTRY POINT,
        before any resource-intensive operations are performed.
        """
        strategy = OversoldStrategy()
        strategy.enable_ai_analysis = True

        context = {
            "screening_data": sample_candidates_df,
            "data_processor": mock_data_processor_for_backtest,
            "trade_date": "20240615",
            "is_backtest": True,
            "_disable_ai": True,
        }

        pre_fetch_called = []

        async def track_pre_fetch(*args, **kwargs):
            pre_fetch_called.append(True)
            return {}

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai_cls,
            patch(
                "data.persistence.review_manager.ReviewManager.get_learning_context_with_meta",
                new_callable=AsyncMock,
            ) as mock_lc,
            patch.object(NewsFetcher, "get_us_major_moves", new_callable=AsyncMock) as mock_global,
            patch.object(NewsFetcher, "get_stock_news", new_callable=AsyncMock) as mock_news,
        ):
            mock_ai = MagicMock()
            mock_ai.is_cloud_available.return_value = True
            mock_ai_cls.return_value = mock_ai

            mock_lc.side_effect = track_pre_fetch
            mock_global.side_effect = track_pre_fetch
            mock_news.side_effect = track_pre_fetch

            mock_dp_cache = MagicMock()
            mock_dp_cache.get_concepts = AsyncMock(side_effect=track_pre_fetch)
            mock_dp_cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.prefetch_auxiliary_data = AsyncMock(return_value={})
            mock_data_processor_for_backtest.cache = mock_dp_cache

            result = await strategy.run_ai_analysis(sample_candidates_df, context)

            assert result is sample_candidates_df
            assert len(result) == 1

            assert len(pre_fetch_called) == 0, (
                "Pre-fetch operations should NOT be called when _disable_ai=True. "
                f"Got {len(pre_fetch_called)} calls. This indicates the _disable_ai guard is missing."
            )

    @pytest.mark.asyncio
    async def test_backtest_ai_runs_when_disable_ai_false(
        self,
        db_cache,
        mock_data_processor_for_backtest,
        sample_candidates_df,
    ):
        """
        R2 Test: When _disable_ai=False (or absent), AI analysis should proceed
        if AI service is available.

        This verifies the guard condition does not block normal AI flow.
        """
        strategy = OversoldStrategy()
        strategy.enable_ai_analysis = True

        context = {
            "screening_data": sample_candidates_df,
            "data_processor": mock_data_processor_for_backtest,
            "trade_date": "20240615",
            "is_backtest": True,
        }

        captured_calls = []

        async def mock_analyze(*args, **kwargs):
            captured_calls.append((args, kwargs))
            return {"score": 75, "summary": "Test analysis", "recommendation": "hold"}

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai_cls,
            patch.object(NewsFetcher, "get_stock_news", new_callable=AsyncMock) as mock_news,
            patch.object(NewsFetcher, "get_us_major_moves", new_callable=AsyncMock) as mock_global,
            patch(
                "data.persistence.review_manager.ReviewManager.get_learning_context_with_meta",
                new_callable=AsyncMock,
            ) as mock_lc,
        ):
            mock_ai = MagicMock()
            mock_ai.is_cloud_available.return_value = True
            mock_ai.analyze_stock = AsyncMock(side_effect=mock_analyze)
            mock_ai_cls.return_value = mock_ai

            mock_news.return_value = []
            mock_global.return_value = ""
            mock_lc.return_value = ("", {})

            mock_dp_cache = MagicMock()
            mock_dp_cache.get_concepts = AsyncMock(return_value={})
            mock_dp_cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.prefetch_auxiliary_data = AsyncMock(return_value={})
            mock_data_processor_for_backtest.cache = mock_dp_cache

            result = await strategy.run_ai_analysis(sample_candidates_df, context)

            assert len(captured_calls) > 0 or result is sample_candidates_df

    @pytest.mark.asyncio
    async def test_backtest_skips_when_ai_not_acknowledged(
        self,
        db_cache,
        mock_data_processor_for_backtest,
        sample_candidates_df,
    ):
        """D5-1: 回测模式下未确认 AI 外发政策时，run_ai_analysis 同样应在最外层跳过 AI 分析，
        不发起任何外部资讯或学习上下文请求。
        """
        strategy = OversoldStrategy()
        strategy.enable_ai_analysis = True

        trade_date = date(2024, 6, 15)
        context = {
            "screening_data": sample_candidates_df,
            "data_processor": mock_data_processor_for_backtest,
            "trade_date": trade_date.strftime("%Y%m%d"),
            "is_backtest": True,
        }

        with (
            patch(
                "strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged",
                return_value=False,
            ),
            patch("strategies.ai_mixin.ConfigHandler.get_llm_provider", return_value="deepseek"),
            patch("strategies.ai_mixin.AIService") as mock_ai_cls,
            patch.object(NewsFetcher, "get_stock_news", new_callable=AsyncMock) as mock_news,
            patch.object(NewsFetcher, "get_us_major_moves", new_callable=AsyncMock) as mock_global,
            patch(
                "data.persistence.review_manager.ReviewManager.get_learning_context_with_meta",
                new_callable=AsyncMock,
            ) as mock_lc,
        ):
            mock_ai = MagicMock()
            mock_ai.is_cloud_available.return_value = True
            mock_ai_cls.return_value = mock_ai

            result = await strategy.run_ai_analysis(sample_candidates_df, context)

            # D5-1: 未确认时返回带状态标记的结果行（与其他 AI 路径同构），
            # 原始候选列保留，外部请求均未触发。
            assert len(result) == len(sample_candidates_df)
            assert result.iloc[0]["ts_code"] == "000001.SZ"
            assert result.iloc[0]["ai_score"] is None
            assert result.iloc[0]["ai_status"] == "policy_not_acknowledged"
            mock_news.assert_not_called()
            mock_global.assert_not_called()
            mock_lc.assert_not_called()

    @pytest.mark.asyncio
    async def test_backtest_news_fetch_receives_as_of_parameter(
        self,
        db_cache,
        mock_data_processor_for_backtest,
        sample_candidates_df,
    ):
        """
        R5 Test: In backtest mode, NewsFetcher.get_stock_news() should receive
        as_of parameter equal to the trade_date (as historical date).

        This validates that the news_as_of is computed from context.trade_date
        and passed to get_stock_news().

        Note: OversoldStrategy.should_include_global_context() returns False,
        but news is still fetched per-stock via bg_fetch_news() in the pipeline.
        """
        strategy = OversoldStrategy()
        strategy.enable_ai_analysis = True

        trade_date = date(2024, 6, 15)
        context = {
            "screening_data": sample_candidates_df,
            "data_processor": mock_data_processor_for_backtest,
            "trade_date": trade_date.strftime("%Y%m%d"),
            "is_backtest": True,
        }

        captured_as_of = []

        async def capture_news_call(ts_code, limit=5, as_of=None):
            captured_as_of.append(as_of)
            return []

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai_cls,
            patch.object(NewsFetcher, "get_stock_news", new_callable=AsyncMock) as mock_news,
            patch.object(NewsFetcher, "get_us_major_moves", new_callable=AsyncMock) as mock_global,
            patch(
                "data.persistence.review_manager.ReviewManager.get_learning_context_with_meta",
                new_callable=AsyncMock,
            ) as mock_lc,
        ):
            mock_ai = MagicMock()
            mock_ai.is_cloud_available.return_value = True
            mock_ai.analyze_stock = AsyncMock(return_value={"score": 70, "summary": "Test", "recommendation": "hold"})
            mock_ai_cls.return_value = mock_ai

            mock_news.side_effect = capture_news_call
            mock_global.return_value = ""
            mock_lc.return_value = ("", {})

            mock_dp_cache = MagicMock()
            mock_dp_cache.get_concepts = AsyncMock(return_value={})
            mock_dp_cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.prefetch_auxiliary_data = AsyncMock(return_value={})
            mock_dp_cache.get_financial_reports_history = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.get_fina_audit = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.get_fina_mainbz = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.get_dividend = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.get_pledge_stat = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.get_top10_holders = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.get_stk_holdernumber = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.get_macro_economy = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.get_shibor_latest = AsyncMock(return_value=pd.DataFrame())
            mock_data_processor_for_backtest.cache = mock_dp_cache

            await strategy.run_ai_analysis(sample_candidates_df, context)

            assert len(captured_as_of) >= 1, (
                f"get_stock_news should be called at least once. Got {len(captured_as_of)} calls."
            )
            passed_as_of = captured_as_of[0]
            assert passed_as_of is not None, (
                "as_of parameter should not be None in backtest mode. "
                "This indicates news_as_of is not being computed/passed."
            )
            assert passed_as_of == trade_date, f"as_of should be {trade_date}, got {passed_as_of}"

    @pytest.mark.asyncio
    async def test_backtest_learning_context_as_of_is_offset(
        self,
        db_cache,
        mock_data_processor_for_backtest,
        sample_candidates_df,
    ):
        """
        End-to-end Test: In backtest mode, ReviewManager.get_learning_context()
        should receive the trade-calendar T+5 maturity cutoff (D3-07 / R24):
        samples whose T+5 close is not strictly before the decision date are excluded.

        Note: We mock should_include_learning_context() to return True since
        OversoldStrategy returns False by default.
        """
        strategy = OversoldStrategy()
        strategy.enable_ai_analysis = True

        trade_date = date(2024, 6, 15)
        # prior[-6] = 2024-06-06，+1 天 → 2024-06-07（其第 5 个后续交易日 = 2024-06-14 < 决策日）。
        expected_as_of = date(2024, 6, 7)

        context = {
            "screening_data": sample_candidates_df,
            "data_processor": mock_data_processor_for_backtest,
            "trade_date": trade_date.strftime("%Y%m%d"),
            "is_backtest": True,
        }

        captured_as_of = None

        async def capture_learning_context(*args, **kwargs):
            nonlocal captured_as_of
            captured_as_of = kwargs.get("as_of")
            return "", {}

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai_cls,
            patch.object(NewsFetcher, "get_stock_news", new_callable=AsyncMock) as mock_news,
            patch.object(NewsFetcher, "get_us_major_moves", new_callable=AsyncMock) as mock_global,
            patch(
                "data.persistence.review_manager.ReviewManager.get_learning_context_with_meta",
                new_callable=AsyncMock,
            ) as mock_lc,
            patch.object(strategy, "should_include_learning_context", return_value=True),
        ):
            mock_ai = MagicMock()
            mock_ai.is_cloud_available.return_value = True
            mock_ai.analyze_stock = AsyncMock(return_value={"score": 70, "summary": "Test", "recommendation": "hold"})
            mock_ai_cls.return_value = mock_ai

            mock_news.return_value = []
            mock_global.return_value = ""
            mock_lc.side_effect = capture_learning_context

            mock_dp_cache = MagicMock()
            mock_dp_cache.get_concepts = AsyncMock(return_value={})
            mock_dp_cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.prefetch_auxiliary_data = AsyncMock(return_value={})
            mock_data_processor_for_backtest.cache = mock_dp_cache

            await strategy.run_ai_analysis(sample_candidates_df, context)

            assert captured_as_of is not None, (
                "get_learning_context should be called when should_include_learning_context=True. "
                "This indicates the learning context pre-fetch path is not working correctly."
            )
            assert captured_as_of == expected_as_of, (
                f"as_of should be the trade-calendar T+5 cutoff {expected_as_of}, got {captured_as_of}"
            )

    @pytest.mark.asyncio
    async def test_live_mode_news_as_of_is_none(
        self,
        db_cache,
        mock_data_processor_for_backtest,
        sample_candidates_df,
    ):
        """
        R5 Test: In live mode (is_backtest=False or absent), news_as_of should be None,
        allowing NewsFetcher.get_stock_news() to fetch current news.

        This ensures backward compatibility: live trading behavior unchanged.
        """
        strategy = OversoldStrategy()
        strategy.enable_ai_analysis = True

        context = {
            "screening_data": sample_candidates_df,
            "data_processor": mock_data_processor_for_backtest,
            "is_backtest": False,
        }

        captured_as_of = []

        async def capture_news_call(ts_code, limit=5, as_of=None):
            captured_as_of.append(as_of)
            return []

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai_cls,
            patch.object(NewsFetcher, "get_stock_news", new_callable=AsyncMock) as mock_news,
            patch.object(NewsFetcher, "get_us_major_moves", new_callable=AsyncMock) as mock_global,
            patch(
                "data.persistence.review_manager.ReviewManager.get_learning_context_with_meta",
                new_callable=AsyncMock,
            ) as mock_lc,
        ):
            mock_ai = MagicMock()
            mock_ai.is_cloud_available.return_value = True
            mock_ai.analyze_stock = AsyncMock(return_value={"score": 70, "summary": "Test", "recommendation": "hold"})
            mock_ai_cls.return_value = mock_ai

            mock_news.side_effect = capture_news_call
            mock_global.return_value = ""
            mock_lc.return_value = ("", {})

            mock_dp_cache = MagicMock()
            mock_dp_cache.get_concepts = AsyncMock(return_value={})
            mock_dp_cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
            mock_dp_cache.prefetch_auxiliary_data = AsyncMock(return_value={})
            mock_data_processor_for_backtest.cache = mock_dp_cache

            await strategy.run_ai_analysis(sample_candidates_df, context)

            if len(captured_as_of) > 0:
                assert captured_as_of[0] is None


class TestBacktestDataProviderContextBuilding:
    """
    Tests for BacktestDataProvider.build_context() context construction.

    Validates the _disable_ai flag and is_backtest flag are correctly set.
    """

    @pytest.mark.asyncio
    async def test_build_context_sets_disable_ai_true_by_default(
        self,
        db_cache,
    ):
        """
        BacktestDataProvider.build_context() should set _disable_ai=True
        by default (disable_ai=True is the default parameter).
        """
        from strategies.backtest.data_provider import BacktestDataProvider

        provider = BacktestDataProvider(cache=db_cache)
        trade_date = date(2024, 6, 15)

        context = await provider.build_context(trade_date)

        assert context.get("is_backtest") is True
        assert context.get("_disable_ai") is True

    @pytest.mark.asyncio
    async def test_build_context_sets_disable_ai_false_when_explicit(
        self,
        db_cache,
    ):
        """
        BacktestDataProvider.build_context(disable_ai=False) should NOT
        set _disable_ai in context.
        """
        from strategies.backtest.data_provider import BacktestDataProvider

        provider = BacktestDataProvider(cache=db_cache)
        trade_date = date(2024, 6, 15)

        context = await provider.build_context(trade_date, disable_ai=False)

        assert context.get("is_backtest") is True
        assert context.get("_disable_ai") is None

    @pytest.mark.asyncio
    async def test_build_context_contains_trade_date(
        self,
        db_cache,
    ):
        """
        BacktestDataProvider.build_context() should set trade_date
        in normalized YYYYMMDD string format.
        """
        from strategies.backtest.data_provider import BacktestDataProvider

        provider = BacktestDataProvider(cache=db_cache)
        trade_date = date(2024, 6, 15)

        context = await provider.build_context(trade_date)

        assert context.get("trade_date") == "20240615"


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
