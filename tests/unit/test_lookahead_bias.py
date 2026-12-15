# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest


pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _mock_ai_external_acknowledged_default_true():
    """与 test_ai_mixin.py 一致：默认 AI 外发已确认，用于测试 trade_date 预取对齐。"""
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


def test_ai_mixin_uses_context_trade_date_first():
    from strategies.ai_mixin import AIStrategyMixin

    mixin = AIStrategyMixin.__new__(AIStrategyMixin)
    mixin.strategy_name = "test"

    normalized = mixin._normalize_trade_date_for_cache("20240315")
    assert normalized == "20240315"


def test_normalize_trade_date_returns_none_when_context_missing():
    """缺 ``trade_date`` 归一化结果必须是 ``None``（调用方据此跳过资金流，不得回退最新交易日）。"""
    from strategies.ai_mixin import AIStrategyMixin

    mixin = AIStrategyMixin.__new__(AIStrategyMixin)
    mixin.strategy_name = "test"

    result = mixin._normalize_trade_date_for_cache(None)
    assert result is None


@patch(
    "services.ai_service.scenario_dispatch.resolve_analysis_track",
    new=AsyncMock(return_value=None),
)
@patch("strategies.ai_mixin.AIService")
@patch("strategies.ai_mixin.NewsFetcher")
@patch("strategies.ai_mixin.I18n")
async def test_capital_data_uses_context_trade_date(mock_i18n, mock_news, mock_ai):
    from strategies.ai_mixin import AIStrategyMixin

    mock_ai_inst = MagicMock()
    mock_ai_inst.is_cloud_available.return_value = True
    mock_ai.return_value = mock_ai_inst
    mock_news.get_stock_news = AsyncMock(return_value=[])

    mixin = AIStrategyMixin.__new__(AIStrategyMixin)
    mixin.strategy_name = "test"
    mixin._history_cache = {}
    mixin.should_include_learning_context = MagicMock(return_value=False)
    mixin.should_include_global_context = MagicMock(return_value=False)
    mixin._prefetch_strategy_specific = AsyncMock(side_effect=lambda _df, _ctx, prefetched: prefetched)
    mixin._mixin_analyze_single = AsyncMock(return_value={"score": 0})

    cache = MagicMock()
    cache.get_concepts = AsyncMock(return_value={})
    cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())

    dp = MagicMock()
    dp.cache = cache
    dp.is_cancelled.return_value = False
    dp.get_latest_trade_date = AsyncMock(return_value="20240430")

    context = {"trade_date": "20240315", "data_processor": dp}
    candidates_df = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"]})

    await mixin.run_ai_analysis(candidates_df, context)

    cache.quote_dao.get_moneyflow.assert_awaited_once_with(trade_date="20240315")
    cache.quote_dao.get_top_list.assert_awaited_once_with(trade_date="20240315")
    cache.quote_dao.get_northbound.assert_awaited_once_with(trade_date="20240315")
    dp.get_latest_trade_date.assert_not_awaited()


@patch(
    "services.ai_service.scenario_dispatch.resolve_analysis_track",
    new=AsyncMock(return_value=None),
)
@patch("strategies.ai_mixin.AIService")
@patch("strategies.ai_mixin.NewsFetcher")
@patch("strategies.ai_mixin.I18n")
async def test_capital_data_not_backfilled_with_latest_trade_date(mock_i18n, mock_news, mock_ai):
    """R24：缺 ``trade_date`` 时不得回退「最新交易日」取资金流。

    历史行为是缺 ``trade_date`` 就用 ``get_latest_trade_date()`` 回填，回测中即前视偏差
    且静默发生。现语义：不取最新交易日、四类资金流不预取、资金流段落不注入。
    """
    from strategies.ai_mixin import AIStrategyMixin

    mock_ai_inst = MagicMock()
    mock_ai_inst.is_cloud_available.return_value = True
    mock_ai.return_value = mock_ai_inst
    mock_news.get_stock_news = AsyncMock(return_value=[])

    mixin = AIStrategyMixin.__new__(AIStrategyMixin)
    mixin.strategy_name = "test"
    mixin._history_cache = {}
    mixin.should_include_learning_context = MagicMock(return_value=False)
    mixin.should_include_global_context = MagicMock(return_value=False)
    mixin._prefetch_strategy_specific = AsyncMock(side_effect=lambda _df, _ctx, prefetched: prefetched)
    mixin._mixin_analyze_single = AsyncMock(return_value={"score": 0})

    cache = MagicMock()
    cache.get_concepts = AsyncMock(return_value={})
    cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())

    dp = MagicMock()
    dp.cache = cache
    dp.is_cancelled.return_value = False
    dp.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 4, 30))

    context = {"data_processor": dp}
    candidates_df = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"]})

    await mixin.run_ai_analysis(candidates_df, context)

    dp.get_latest_trade_date.assert_not_awaited()
    cache.quote_dao.get_moneyflow.assert_not_awaited()
    cache.quote_dao.get_top_list.assert_not_awaited()
    cache.quote_dao.get_northbound.assert_not_awaited()


def test_normalize_trade_date_handles_various_types():
    from strategies.ai_mixin import AIStrategyMixin

    assert AIStrategyMixin._normalize_trade_date_for_cache("20240315") == "20240315"
    assert AIStrategyMixin._normalize_trade_date_for_cache(datetime.date(2024, 3, 15)) == "20240315"
    assert AIStrategyMixin._normalize_trade_date_for_cache(pd.Timestamp("2024-03-15")) == "20240315"
    assert AIStrategyMixin._normalize_trade_date_for_cache(None) is None
    assert AIStrategyMixin._normalize_trade_date_for_cache("") is None


@patch(
    "services.ai_service.scenario_dispatch.resolve_analysis_track",
    new=AsyncMock(return_value=None),
)
@patch("strategies.ai_mixin.AIService")
@patch("strategies.ai_mixin.NewsFetcher")
@patch("strategies.ai_mixin.I18n")
async def test_kline_history_end_date_aligned_with_context_trade_date(mock_i18n, mock_news, mock_ai):
    from strategies.ai_mixin import AIStrategyMixin

    mock_ai_inst = MagicMock()
    mock_ai_inst.is_cloud_available.return_value = True
    mock_ai.return_value = mock_ai_inst
    mock_news.get_stock_news = AsyncMock(return_value=[])

    mixin = AIStrategyMixin.__new__(AIStrategyMixin)
    mixin.strategy_name = "test"
    mixin._history_cache = {}
    mixin.should_include_learning_context = MagicMock(return_value=False)
    mixin.should_include_global_context = MagicMock(return_value=False)
    mixin._prefetch_strategy_specific = AsyncMock(side_effect=lambda _df, _ctx, prefetched: prefetched)
    mixin._mixin_analyze_single = AsyncMock(return_value={"score": 0})

    cache = MagicMock()
    cache.get_concepts = AsyncMock(return_value={})
    cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())

    dp = MagicMock()
    dp.cache = cache
    dp.is_cancelled.return_value = False
    dp.get_latest_trade_date = AsyncMock(return_value="20240430")

    context = {"trade_date": "20240315", "data_processor": dp}
    candidates_df = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"]})

    await mixin.run_ai_analysis(candidates_df, context)

    all_calls = cache.quote_dao.get_daily_quotes.call_args_list
    call_kwargs = all_calls[-1].kwargs if all_calls else {}
    assert call_kwargs.get("end_date") == datetime.date(2024, 3, 15), (
        f"S-2: K-line end_date must equal context trade_date, got {call_kwargs.get('end_date')}"
    )
    start_date = call_kwargs.get("start_date")
    if start_date is not None:
        fixed_today = datetime.date(2026, 5, 15)
        with patch("datetime.date") as mock_date:
            mock_date.today.return_value = fixed_today
            mock_date.side_effect = lambda *args, **kw: datetime.date(*args, **kw)
            now_based_start = mock_date.today() - datetime.timedelta(days=365 * 5 + 30)
        assert start_date < now_based_start, (
            f"S-2: start_date must be derived from end_date (2024-03-15), not get_now(); got {start_date}"
        )


@patch(
    "services.ai_service.scenario_dispatch.resolve_analysis_track",
    new=AsyncMock(return_value=None),
)
@patch("strategies.ai_mixin.AIService")
@patch("strategies.ai_mixin.NewsFetcher")
@patch("strategies.ai_mixin.I18n")
async def test_kline_history_cache_key_includes_trade_date(mock_i18n, mock_news, mock_ai):
    from strategies.ai_mixin import AIStrategyMixin

    mock_ai_inst = MagicMock()
    mock_ai_inst.is_cloud_available.return_value = True
    mock_ai.return_value = mock_ai_inst
    mock_news.get_stock_news = AsyncMock(return_value=[])

    mixin = AIStrategyMixin.__new__(AIStrategyMixin)
    mixin.strategy_name = "test"
    mixin._history_cache = {}
    mixin.should_include_learning_context = MagicMock(return_value=False)
    mixin.should_include_global_context = MagicMock(return_value=False)
    mixin._prefetch_strategy_specific = AsyncMock(side_effect=lambda _df, _ctx, prefetched: prefetched)
    mixin._mixin_analyze_single = AsyncMock(return_value={"score": 0})

    cache = MagicMock()
    cache.get_concepts = AsyncMock(return_value={})
    cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())

    dp = MagicMock()
    dp.cache = cache
    dp.is_cancelled.return_value = False
    dp.get_latest_trade_date = AsyncMock(return_value="20240430")

    context = {"trade_date": "20240315", "data_processor": dp}
    candidates_df = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"]})

    await mixin.run_ai_analysis(candidates_df, context)

    assert len(mixin._history_cache) == 1
    cache_key = list(mixin._history_cache.keys())[0]
    assert "20240315" in str(cache_key), f"S-2: cache_key must include trade_date, got {cache_key}"


@patch(
    "services.ai_service.scenario_dispatch.resolve_analysis_track",
    new=AsyncMock(return_value=None),
)
@patch("strategies.ai_mixin.AIService")
@patch("strategies.ai_mixin.NewsFetcher")
@patch("strategies.ai_mixin.I18n")
async def test_kline_history_cache_key_changes_with_trade_date(mock_i18n, mock_news, mock_ai):
    """M-1: 不同 trade_date 不应命中同一个历史缓存键。"""
    from strategies.ai_mixin import AIStrategyMixin

    mock_ai_inst = MagicMock()
    mock_ai_inst.is_cloud_available.return_value = True
    mock_ai.return_value = mock_ai_inst
    mock_news.get_stock_news = AsyncMock(return_value=[])

    mixin = AIStrategyMixin.__new__(AIStrategyMixin)
    mixin.strategy_name = "test"
    mixin._history_cache = {}
    mixin.should_include_learning_context = MagicMock(return_value=False)
    mixin.should_include_global_context = MagicMock(return_value=False)
    mixin._prefetch_strategy_specific = AsyncMock(side_effect=lambda _df, _ctx, prefetched: prefetched)
    mixin._mixin_analyze_single = AsyncMock(return_value={"score": 0})

    cache = MagicMock()
    cache.get_concepts = AsyncMock(return_value={})
    cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
    cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())

    dp = MagicMock()
    dp.cache = cache
    dp.is_cancelled.return_value = False
    dp.get_latest_trade_date = AsyncMock(return_value="20240430")

    candidates_df = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"]})
    await mixin.run_ai_analysis(candidates_df, {"trade_date": "20240315", "data_processor": dp})
    await mixin.run_ai_analysis(candidates_df, {"trade_date": "20240316", "data_processor": dp})

    assert cache.quote_dao.get_daily_quotes.await_count == 2, (
        f"M-1: different trade_date should trigger separate history fetches, got {cache.quote_dao.get_daily_quotes.await_count}"
    )
