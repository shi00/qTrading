# pyright: reportOptionalSubscript=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 Optional 下标访问。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import contextlib

import pytest
import pandas as pd
from unittest.mock import patch, MagicMock, AsyncMock

from core.i18n import I18n
from data.cache.cache_manager import CacheManager
from data.domain_services.market_data_service import MarketDataService
from utils.thread_pool import TaskType

pytestmark = pytest.mark.unit


class TestMarketDataServiceInit:
    @patch("data.domain_services.market_data_service.CacheManager")
    def test_init(self, mock_cm):
        mock_cm.return_value = MagicMock(spec=CacheManager)
        svc = MarketDataService()
        assert isinstance(svc.cache, CacheManager)
        assert isinstance(svc._listeners, set)


class TestMarketDataServiceConfig:
    def test_indices_config(self):
        assert len(MarketDataService.INDICES_CONFIG) == 3
        codes = [c for c, _ in MarketDataService.INDICES_CONFIG]
        assert "000001.SH" in codes
        assert "399001.SZ" in codes
        assert "399006.SZ" in codes

    def test_hot_concepts_limit(self):
        assert MarketDataService.HOT_CONCEPTS_LIMIT == 8


class TestMarketDataServiceListeners:
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    def test_add_listener(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        cb = MagicMock()
        svc.add_listener(cb)
        assert cb in svc._listeners

    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    def test_remove_listener(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        cb = MagicMock()
        svc.add_listener(cb)
        svc.remove_listener(cb)
        assert cb not in svc._listeners

    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    def test_remove_nonexistent_no_error(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        cb = MagicMock()
        svc.remove_listener(cb)
        assert cb not in svc._listeners


class TestMarketDataServiceStop:
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    def test_stop_resets_running(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        svc._running = True
        svc.stop()
        assert svc._running is False


class TestMarketDataServiceStopAsyncR2Propagation:
    """R2: CancelledError 传播规范验证。

    场景A：stop_async 正常调用，主动 cancel _task，task 响应 cancel 完成
            → stop_async 正常返回，不抛 CancelledError（cancelling()==0）
    场景B：stop_async 本身被外部 cancel（应用关闭/超时）
            → CancelledError 必须传播给调用者（cancelling()>0）
    """

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_stop_async_normal_cancel_does_not_raise(self, mock_tc, mock_cache, mock_api):
        """场景A：主动取消 _task 后 stop_async 应正常完成（cancelling()==0）。"""
        svc = MarketDataService()
        svc._running = True
        # _task 响应 cancel 后完成
        svc._task = asyncio.create_task(asyncio.sleep(100))
        await svc.stop_async(timeout=2.0)
        assert svc._task is None
        assert svc._running is False

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_stop_async_propagates_external_cancel(self, mock_tc, mock_cache, mock_api):
        """场景B：stop_async 被外部取消时，CancelledError 必须传播（R2）。

        模拟方式：
        1. _task 使用首次捕获 CancelledError 不传播的协程，使 task 不立即完成
        2. stop_async 主动 cancel _task 后，wait_for 阻塞（_task 不完成）
        3. 外部 cancel stop_task，wait_for 抛 CancelledError
        4. 此时 stop_async 的 cancelling() > 0，必须 raise 传播
        """
        svc = MarketDataService()
        svc._running = True

        async def _uncancellable_coro():
            # 首次 CancelledError 被捕获不传播，第二次 await 可被 cancel
            try:
                await asyncio.sleep(100)
            except asyncio.CancelledError:
                pass
            await asyncio.sleep(100)

        real_task = asyncio.create_task(_uncancellable_coro())
        svc._task = real_task

        stop_task = asyncio.create_task(svc.stop_async(timeout=10.0))
        await asyncio.sleep(0.1)  # 让 stop_async 进入 wait_for

        stop_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await stop_task

        # 清理 real_task
        real_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await real_task


class TestMarketDataServiceSafeFloat:
    """_safe_float 契约（R21）：缺失/非法 → None，不折叠为 0.0；合法数值（含真实 0/负数）原样传递。"""

    def test_none(self):
        assert MarketDataService._safe_float(None) is None

    def test_nan(self):
        assert MarketDataService._safe_float(float("nan")) is None

    def test_valid_number(self):
        assert MarketDataService._safe_float(3.14) == 3.14

    def test_string_number(self):
        assert MarketDataService._safe_float("2.5") == 2.5

    def test_invalid_string(self):
        assert MarketDataService._safe_float("abc") is None

    def test_zero(self):
        assert MarketDataService._safe_float(0) == 0.0

    def test_inf(self):
        assert MarketDataService._safe_float(float("inf")) is None

    def test_neg_inf(self):
        assert MarketDataService._safe_float(float("-inf")) is None

    def test_negative_number(self):
        assert MarketDataService._safe_float(-5.0) == -5.0


class TestMarketDataServiceGetIndicesBatch:
    def _make_svc(self):
        with (
            patch("data.domain_services.market_data_service.TushareClient"),
            patch("data.domain_services.market_data_service.CacheManager") as mock_cm_cls,
            patch("data.domain_services.market_data_service.TradeCalendarService"),
        ):
            mock_cache = MagicMock()
            mock_cm_cls.return_value = mock_cache
            svc = MarketDataService()
            svc.cache = mock_cache
            return svc

    @pytest.mark.asyncio
    async def test_cache_hit_all_indices(self):
        svc = self._make_svc()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SH", "399001.SZ", "399006.SZ"],
                "pct_chg": [1.5, -2.0, 0.0],
                "close": [3000.0, 10000.0, 2000.0],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=df)
        codes = ["000001.SH", "399001.SZ", "399006.SZ"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 3
        assert result[0]["color"] == "red"
        assert result[1]["color"] == "green"
        assert result[2]["color"] == "grey"

    @pytest.mark.asyncio
    async def test_cache_miss_falls_back_to_api(self):
        svc = self._make_svc()
        svc.cache.get_index_daily_range = AsyncMock(return_value=None)
        api_df = pd.DataFrame(
            {
                "ts_code": ["000001.SH", "399001.SZ"],
                "pct_chg": [0.5, -1.0],
                "close": [3100.0, 9500.0],
            }
        )
        svc.api = MagicMock()
        svc.api.get_index_daily = AsyncMock(return_value=api_df)
        codes = ["000001.SH", "399001.SZ", "399006.SZ"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 3
        assert result[0]["color"] == "red"
        assert result[1]["color"] == "green"
        assert result[2]["color"] == "grey"

    @pytest.mark.asyncio
    async def test_both_miss_returns_grey(self):
        svc = self._make_svc()
        svc.cache.get_index_daily_range = AsyncMock(return_value=None)
        svc.api = MagicMock()
        svc.api.get_index_daily = AsyncMock(return_value=None)
        codes = ["000001.SH"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 1
        assert result[0]["color"] == "grey"
        assert result[0]["value"] == "-"

    @pytest.mark.asyncio
    async def test_partial_data_fills_missing_with_grey(self):
        svc = self._make_svc()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SH"],
                "pct_chg": [1.0],
                "close": [3000.0],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=df)
        codes = ["000001.SH", "399001.SZ"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 2
        assert result[0]["color"] == "red"
        assert result[1]["color"] == "grey"

    @pytest.mark.asyncio
    async def test_empty_cache_df_falls_back(self):
        svc = self._make_svc()
        svc.cache.get_index_daily_range = AsyncMock(return_value=pd.DataFrame())
        api_df = pd.DataFrame(
            {
                "ts_code": ["399006.SZ"],
                "pct_chg": [3.0],
                "close": [2100.0],
            }
        )
        svc.api = MagicMock()
        svc.api.get_index_daily = AsyncMock(return_value=api_df)
        codes = ["399006.SZ"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 1
        assert result[0]["color"] == "red"

    @pytest.mark.asyncio
    async def test_nan_pct_chg_shows_dash_keeps_close(self):
        """R21: pct_chg=NaN → change='-' 独立占位，合法 close 不被牵连为伪 0。"""
        svc = self._make_svc()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SH"],
                "pct_chg": [float("nan")],
                "close": [3000.0],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=df)
        codes = ["000001.SH"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 1
        assert result[0]["value"] == "3000.00"
        assert result[0]["change"] == "-"
        assert result[0]["color"] == "grey"

    @pytest.mark.asyncio
    async def test_none_pct_chg_shows_dash_keeps_close(self):
        """R21: pct_chg=None → change='-' 独立占位，合法 close 不被牵连为伪 0。"""
        svc = self._make_svc()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SH"],
                "pct_chg": [None],
                "close": [3000.0],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=df)
        codes = ["000001.SH"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 1
        assert result[0]["value"] == "3000.00"
        assert result[0]["change"] == "-"
        assert result[0]["color"] == "grey"

    @pytest.mark.asyncio
    async def test_none_close_returns_empty_card_not_pseudo_zero(self):
        """R21: close=None → 整卡空态（value='-'），不产出伪 '0.00'。"""
        svc = self._make_svc()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SH"],
                "pct_chg": [1.5],
                "close": [None],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=df)
        codes = ["000001.SH"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 1
        assert result[0]["value"] == "-"
        assert result[0]["change"] == "-"
        assert result[0]["color"] == "grey"

    @pytest.mark.asyncio
    async def test_nan_close_returns_empty_card(self):
        """R21: close=NaN → 整卡空态（value='-'）。"""
        svc = self._make_svc()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SH"],
                "pct_chg": [-1.0],
                "close": [float("nan")],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=df)
        codes = ["000001.SH"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 1
        assert result[0]["value"] == "-"
        assert result[0]["change"] == "-"

    @pytest.mark.asyncio
    async def test_inf_close_returns_empty_card(self):
        """R21: close=Inf 非有限数值 → 整卡空态。"""
        svc = self._make_svc()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SH"],
                "pct_chg": [1.0],
                "close": [float("inf")],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=df)
        codes = ["000001.SH"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert result[0]["value"] == "-"

    @pytest.mark.asyncio
    async def test_zero_close_is_real_zero_not_missing(self):
        """R21 反向不变量: close=0 是合法真实零 → value='0.00'（非空态）。"""
        svc = self._make_svc()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SH"],
                "pct_chg": [0.0],
                "close": [0.0],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=df)
        codes = ["000001.SH"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert result[0]["value"] == "0.00"
        assert result[0]["change"] == "+0.00%"
        assert result[0]["color"] == "grey"

    @pytest.mark.asyncio
    async def test_empty_codes_returns_empty(self):
        svc = self._make_svc()
        svc.cache.get_index_daily_range = AsyncMock(return_value=None)
        result = await svc._get_indices_batch([], "20240614")
        assert result == []

    @pytest.mark.asyncio
    async def test_i18n_name_in_result(self):
        svc = self._make_svc()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SH"],
                "pct_chg": [1.0],
                "close": [3000.0],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=df)
        codes = ["000001.SH"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 1
        assert result[0]["name"] != ""
        assert result[0]["change"] == "+1.00%"

    @pytest.mark.asyncio
    async def test_unknown_code_gets_grey(self):
        svc = self._make_svc()
        svc.cache.get_index_daily_range = AsyncMock(return_value=None)
        svc.api = MagicMock()
        svc.api.get_index_daily = AsyncMock(return_value=None)
        codes = ["999999.XX"]
        result = await svc._get_indices_batch(codes, "20240614")
        assert len(result) == 1
        assert result[0]["color"] == "grey"
        assert result[0]["value"] == "-"

    @pytest.mark.asyncio
    async def test_cache_miss_api_called_with_ts_code_per_index(self):
        """缓存未命中时，API 必须按每个 ts_code 分别调用，不能只传 trade_date。"""
        svc = self._make_svc()
        svc.cache.get_index_daily_range = AsyncMock(return_value=None)
        svc.api = MagicMock()

        async def fake_get_index_daily(**kwargs):
            ts_code = kwargs.get("ts_code")
            if ts_code == "000001.SH":
                return pd.DataFrame({"ts_code": ["000001.SH"], "pct_chg": [1.0], "close": [3100.0]})
            if ts_code == "399001.SZ":
                return pd.DataFrame({"ts_code": ["399001.SZ"], "pct_chg": [-0.5], "close": [9500.0]})
            return None

        svc.api.get_index_daily = AsyncMock(side_effect=fake_get_index_daily)
        codes = ["000001.SH", "399001.SZ", "399006.SZ"]
        result = await svc._get_indices_batch(codes, "20240614")

        assert svc.api.get_index_daily.call_count == 3
        call_kwargs_list = [call.kwargs for call in svc.api.get_index_daily.call_args_list]
        for call_kwargs in call_kwargs_list:
            assert "ts_code" in call_kwargs, f"API 调用缺少 ts_code 参数: {call_kwargs}"
            assert call_kwargs["ts_code"] is not None

        assert len(result) == 3
        assert result[0]["color"] == "red"
        assert result[1]["color"] == "green"
        assert result[2]["color"] == "grey"

    @pytest.mark.asyncio
    async def test_cache_miss_partial_api_failure_fills_grey(self):
        """部分指数 API 失败时，成功的正常渲染，失败的灰色占位。"""
        svc = self._make_svc()
        svc.cache.get_index_daily_range = AsyncMock(return_value=None)
        svc.api = MagicMock()

        async def fake_get_index_daily(**kwargs):
            ts_code = kwargs.get("ts_code")
            if ts_code == "000001.SH":
                return pd.DataFrame({"ts_code": ["000001.SH"], "pct_chg": [1.0], "close": [3100.0]})
            raise Exception("API error")

        svc.api.get_index_daily = AsyncMock(side_effect=fake_get_index_daily)
        codes = ["000001.SH", "399001.SZ", "399006.SZ"]
        result = await svc._get_indices_batch(codes, "20240614")

        assert len(result) == 3
        assert result[0]["color"] == "red"
        assert result[1]["color"] == "grey"
        assert result[2]["color"] == "grey"

    @pytest.mark.asyncio
    async def test_cache_miss_single_index_passes_ts_code(self):
        """单指数缓存未命中时，API 调用必须包含 ts_code。"""
        svc = self._make_svc()
        svc.cache.get_index_daily_range = AsyncMock(return_value=pd.DataFrame())
        svc.api = MagicMock()
        svc.api.get_index_daily = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["399006.SZ"], "pct_chg": [3.0], "close": [2100.0]})
        )
        codes = ["399006.SZ"]
        result = await svc._get_indices_batch(codes, "20240614")

        svc.api.get_index_daily.assert_called_once_with(ts_code="399006.SZ", trade_date="20240614")
        assert len(result) == 1
        assert result[0]["color"] == "red"


class TestMarketDataServiceFetchMarketDataIntegration:
    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_builds_cached_data(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_tc

        index_df = pd.DataFrame(
            {
                "ts_code": ["000001.SH", "399001.SZ", "399006.SZ"],
                "pct_chg": [1.0, -0.5, 2.0],
                "close": [3000.0, 10000.0, 2000.0],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=index_df)

        hsgt_df = MagicMock()
        hsgt_df.empty = False
        hsgt_df.iloc = [MagicMock()]
        hsgt_df.iloc[0].get = lambda k: 500.0 if k == "north_money" else 0
        svc.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=hsgt_df)

        mock_news.get_hot_concepts = AsyncMock(return_value=[{"name": "AI", "change": "+3%", "color": "red"}])

        with patch("data.domain_services.market_data_service.TradeCalendarService") as mock_cal_cls:
            mock_cal = MagicMock()
            mock_cal.get_latest_trade_date = AsyncMock(return_value=None)
            mock_cal_cls.return_value = mock_cal
            svc.trade_calendar = mock_cal

            await svc._fetch_market_data()

        assert svc._cached_data is not None
        assert svc._cached_data["date"] is not None
        assert len(svc._cached_data["indices"]) == 3
        assert svc._cached_data["hsgt"] is not None
        assert len(svc._cached_data["hot_concepts"]) == 1
        # UIR-F03-002: 无回退 → 两分量日期与页头一致
        assert svc._cached_data["stale"] is False
        assert svc._cached_data["indices_date"] == svc._cached_data["date"]
        assert svc._cached_data["hsgt_date"] == svc._cached_data["date"]

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_index_exception_fills_grey(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_tc

        svc._get_indices_batch = AsyncMock(side_effect=Exception("DB error"))
        svc.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        svc.api.get_moneyflow_hsgt = AsyncMock(return_value=None)
        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        with patch("data.domain_services.market_data_service.TradeCalendarService") as mock_cal_cls:
            mock_cal = MagicMock()
            mock_cal.get_latest_trade_date = AsyncMock(return_value=None)
            mock_cal_cls.return_value = mock_cal
            svc.trade_calendar = mock_cal

            await svc._fetch_market_data()

        assert svc._cached_data is not None
        assert len(svc._cached_data["indices"]) == 3
        assert all(idx["color"] == "grey" for idx in svc._cached_data["indices"])

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_notifies_listeners(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_tc

        index_df = pd.DataFrame(
            {
                "ts_code": ["000001.SH"],
                "pct_chg": [1.0],
                "close": [3000.0],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=index_df)
        svc.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        svc.api.get_moneyflow_hsgt = AsyncMock(return_value=None)
        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        listener = MagicMock()
        svc.add_listener(listener)

        with patch("data.domain_services.market_data_service.TradeCalendarService") as mock_cal_cls:
            mock_cal = MagicMock()
            mock_cal.get_latest_trade_date = AsyncMock(return_value=None)
            mock_cal_cls.return_value = mock_cal
            svc.trade_calendar = mock_cal

            await svc._fetch_market_data()

        listener.assert_called_once()

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_hot_concepts_failure_preserves_previous(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        """When hot concepts fetch fails, previous cached hot_concepts should be preserved."""
        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_tc

        index_df = pd.DataFrame(
            {
                "ts_code": ["000001.SH"],
                "pct_chg": [1.0],
                "close": [3000.0],
            }
        )
        svc.cache.get_index_daily_range = AsyncMock(return_value=index_df)
        svc.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        svc.api.get_moneyflow_hsgt = AsyncMock(return_value=None)

        # First call: hot concepts succeeds
        previous_concepts = [{"name": "AI", "change": "+3%", "color": "red"}]
        mock_news.get_hot_concepts = AsyncMock(return_value=previous_concepts)

        with patch("data.domain_services.market_data_service.TradeCalendarService") as mock_cal_cls:
            mock_cal = MagicMock()
            mock_cal.get_latest_trade_date = AsyncMock(return_value=None)
            mock_cal_cls.return_value = mock_cal
            svc.trade_calendar = mock_cal

            await svc._fetch_market_data()

        assert svc._cached_data["hot_concepts"] == previous_concepts

        # Second call: hot concepts fails — should preserve previous
        mock_news.get_hot_concepts = AsyncMock(side_effect=TimeoutError("timeout"))

        with patch("data.domain_services.market_data_service.TradeCalendarService") as mock_cal_cls:
            mock_cal = MagicMock()
            mock_cal.get_latest_trade_date = AsyncMock(return_value=None)
            mock_cal_cls.return_value = mock_cal
            svc.trade_calendar = mock_cal

            await svc._fetch_market_data()

        assert svc._cached_data["hot_concepts"] == previous_concepts

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_independent_fallback(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        import datetime

        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_api_cls.return_value

        today = datetime.date(2026, 6, 15)
        yesterday = datetime.date(2026, 6, 14)

        # Mock trade_calendar.get_latest_trade_date to return today
        mock_cal = MagicMock()
        mock_cal.get_latest_trade_date = AsyncMock(return_value=today)
        mock_cal.get_prev_trade_date = AsyncMock(return_value=yesterday)
        svc.trade_calendar = mock_cal

        # Mock _get_indices_batch: succeed for today
        indices_today = [{"name": "SH", "value": "3000.00", "change": "+1.00%", "color": "red"}]

        async def fake_get_indices_batch(codes, date_str):
            if date_str == "20260615":
                return indices_today
            return []

        svc._get_indices_batch = AsyncMock(side_effect=fake_get_indices_batch)

        # Mock _get_hsgt: return empty for today, valid for yesterday
        hsgt_yesterday = {
            "north_money": 150.0,
            "flow": "inflow",
            "trade_date": "20260614",
        }
        hsgt_today = MarketDataService._get_empty_hsgt_data_static()

        async def fake_get_hsgt(date_str):
            if date_str == "20260615":
                return hsgt_today
            elif date_str == "20260614":
                return hsgt_yesterday
            return MarketDataService._get_empty_hsgt_data_static()

        svc._get_hsgt = AsyncMock(side_effect=fake_get_hsgt)

        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        # Run _fetch_market_data
        await svc._fetch_market_data()

        cached_data = svc.get_cached_data()
        assert cached_data is not None
        # Verify indices are today's data
        assert cached_data["indices"] == indices_today
        # Verify HSGT fell back to yesterday's data
        assert cached_data["hsgt"] == hsgt_yesterday
        # Verify "stale" is True
        assert cached_data["stale"] is True
        # UIR-F03-002: 逐分量 as_of — 指数归当日 D, 北向归回退日 D-1
        assert cached_data["indices_date"] == "20260615"
        assert cached_data["hsgt_date"] == "20260614"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_zero_north_money_not_treated_as_empty(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        """R21 反向不变量: north_money=0.0 是有效数据，不得触发前日回退。"""
        import datetime

        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_api_cls.return_value

        today = datetime.date(2026, 6, 15)
        yesterday = datetime.date(2026, 6, 14)
        mock_cal = MagicMock()
        mock_cal.get_latest_trade_date = AsyncMock(return_value=today)
        mock_cal.get_prev_trade_date = AsyncMock(return_value=yesterday)
        svc.trade_calendar = mock_cal

        indices_today = [{"name": "SH", "value": "3000.00", "change": "+1.00%", "color": "red"}]
        zero_hsgt = {"north_money": 0.0, "flow": "flat", "trade_date": "20260615"}
        requested_dates: list[str] = []

        async def fake_get_hsgt(date_str):
            requested_dates.append(date_str)
            if date_str == "20260615":
                return dict(zero_hsgt)
            return MarketDataService._get_empty_hsgt_data_static()

        svc._get_indices_batch = AsyncMock(return_value=indices_today)
        svc._get_hsgt = AsyncMock(side_effect=fake_get_hsgt)
        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        await svc._fetch_market_data()

        cached_data = svc.get_cached_data()
        assert cached_data is not None
        assert requested_dates == ["20260615"], "零值不得触发前日回退"
        assert cached_data["hsgt"] == zero_hsgt
        assert cached_data["hsgt_date"] == "20260615"
        assert cached_data["stale"] is False

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_full_fallback_updates_date(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        """全部回退时 date 应更新为 prev_str"""
        import datetime

        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_api_cls.return_value

        today = datetime.date(2026, 6, 15)
        yesterday = datetime.date(2026, 6, 13)

        mock_cal = MagicMock()
        mock_cal.get_latest_trade_date = AsyncMock(return_value=today)
        mock_cal.get_prev_trade_date = AsyncMock(return_value=yesterday)
        svc.trade_calendar = mock_cal

        indices_yesterday = [{"name": "SH", "value": "3000.00", "change": "+1.00%", "color": "red"}]
        hsgt_yesterday = {
            "north_money": 150.0,
            "flow": "inflow",
            "trade_date": "20260613",
        }

        async def fake_get_indices_batch(codes, date_str):
            if date_str == "20260613":
                return indices_yesterday
            return [{"name": "SH", "value": "-", "change": "-", "color": "grey"}]

        async def fake_get_hsgt(date_str):
            if date_str == "20260613":
                return hsgt_yesterday
            return MarketDataService._get_empty_hsgt_data_static()

        svc._get_indices_batch = AsyncMock(side_effect=fake_get_indices_batch)
        svc._get_hsgt = AsyncMock(side_effect=fake_get_hsgt)
        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        await svc._fetch_market_data()

        cached_data = svc.get_cached_data()
        assert cached_data is not None
        assert cached_data["date"] == "20260613"
        assert cached_data["stale"] is True
        assert cached_data["indices"] == indices_yesterday
        assert cached_data["hsgt"] == hsgt_yesterday
        # UIR-F03-002: 双回退成功 → 两分量日期与页头一致, 均归 prev_str
        assert cached_data["indices_date"] == "20260613"
        assert cached_data["hsgt_date"] == "20260613"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_fallback_prev_date_none(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        """prev_date 为 None 时不崩溃，date 保持当日"""
        import datetime

        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_api_cls.return_value

        today = datetime.date(2026, 6, 15)

        mock_cal = MagicMock()
        mock_cal.get_latest_trade_date = AsyncMock(return_value=today)
        mock_cal.get_prev_trade_date = MagicMock(return_value=None)
        svc.trade_calendar = mock_cal

        # 今日数据为空
        svc._get_indices_batch = AsyncMock(return_value=[{"name": "SH", "value": "-", "change": "-", "color": "grey"}])
        svc._get_hsgt = AsyncMock(return_value=MarketDataService._get_empty_hsgt_data_static())
        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        await svc._fetch_market_data()

        cached_data = svc.get_cached_data()
        assert cached_data is not None
        assert cached_data["date"] == "20260615"
        assert cached_data["stale"] is False
        # UIR-F03-002: 空分量且日历未知 → as_of 为 None, 不猜日期 (R21)
        assert cached_data["indices_date"] is None
        assert cached_data["hsgt_date"] is None

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_swapped_independent_fallback(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        """UIR-F03-002 对称场景: 指数回退 D-1 成功、北向当日成功 → 指数归 D-1、北向归 D."""
        import datetime

        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_api_cls.return_value

        today = datetime.date(2026, 6, 15)
        yesterday = datetime.date(2026, 6, 14)

        mock_cal = MagicMock()
        mock_cal.get_latest_trade_date = AsyncMock(return_value=today)
        mock_cal.get_prev_trade_date = AsyncMock(return_value=yesterday)
        svc.trade_calendar = mock_cal

        indices_today = [{"name": "SH", "value": "-", "change": "-", "color": "grey"}]
        indices_yesterday = [{"name": "SH", "value": "3000.00", "change": "+1.00%", "color": "red"}]
        hsgt_today = {"north_money": 150.0, "flow": "inflow", "trade_date": "20260615"}

        async def fake_get_indices_batch(codes, date_str):
            if date_str == "20260615":
                return indices_today
            if date_str == "20260614":
                return indices_yesterday
            return indices_today

        async def fake_get_hsgt(date_str):
            if date_str == "20260615":
                return hsgt_today
            return MarketDataService._get_empty_hsgt_data_static()

        svc._get_indices_batch = AsyncMock(side_effect=fake_get_indices_batch)
        svc._get_hsgt = AsyncMock(side_effect=fake_get_hsgt)
        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        await svc._fetch_market_data()

        cached_data = svc.get_cached_data()
        assert cached_data is not None
        assert cached_data["stale"] is True
        assert cached_data["indices"] == indices_yesterday
        assert cached_data["hsgt"] == hsgt_today
        # 页头保持当日 (北向成功, 非双回退)
        assert cached_data["date"] == "20260615"
        # UIR-F03-002: 指数归回退日 D-1, 北向归当日 D
        assert cached_data["indices_date"] == "20260614"
        assert cached_data["hsgt_date"] == "20260615"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_fallback_still_empty_no_false_date(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        """UIR-F03-002 边界: 回退仍空 → 该分量 as_of 为 None, 不声称存在前日数据 (R21)."""
        import datetime

        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_api_cls.return_value

        today = datetime.date(2026, 6, 15)
        yesterday = datetime.date(2026, 6, 14)

        mock_cal = MagicMock()
        mock_cal.get_latest_trade_date = AsyncMock(return_value=today)
        mock_cal.get_prev_trade_date = AsyncMock(return_value=yesterday)
        svc.trade_calendar = mock_cal

        indices_today = [{"name": "SH", "value": "3000.00", "change": "+1.00%", "color": "red"}]

        async def fake_get_indices_batch(codes, date_str):
            return indices_today

        async def fake_get_hsgt(date_str):
            # D 与 D-1 均无北向数据
            return MarketDataService._get_empty_hsgt_data_static()

        svc._get_indices_batch = AsyncMock(side_effect=fake_get_indices_batch)
        svc._get_hsgt = AsyncMock(side_effect=fake_get_hsgt)
        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        await svc._fetch_market_data()

        cached_data = svc.get_cached_data()
        assert cached_data is not None
        # 北向回退仍空 → 无有效回退，不置 stale（方案 b：回退成功才更新状态）
        assert cached_data["stale"] is False
        # 指数当日成功 → 归当日
        assert cached_data["indices_date"] == "20260615"
        # 北向回退仍空 → as_of 为 None, 不伪称前日数据 (R21)
        assert cached_data["hsgt_date"] is None
        # 页头保持当日 (北向缺失, 非双回退, date 不更新)
        assert cached_data["date"] == "20260615"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_full_fallback_still_empty_dates_none(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        """UIR-F03-002 边界: 双空且回退仍空 → 两分量 as_of 均 None, 页头不伪称前日 (R21)."""
        import datetime

        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_api_cls.return_value

        today = datetime.date(2026, 6, 15)
        yesterday = datetime.date(2026, 6, 13)

        mock_cal = MagicMock()
        mock_cal.get_latest_trade_date = AsyncMock(return_value=today)
        mock_cal.get_prev_trade_date = AsyncMock(return_value=yesterday)
        svc.trade_calendar = mock_cal

        async def fake_get_indices_batch(codes, date_str):
            # D 与 D-1 均无指数数据
            return [{"name": "SH", "value": "-", "change": "-", "color": "grey"}]

        async def fake_get_hsgt(date_str):
            return MarketDataService._get_empty_hsgt_data_static()

        svc._get_indices_batch = AsyncMock(side_effect=fake_get_indices_batch)
        svc._get_hsgt = AsyncMock(side_effect=fake_get_hsgt)
        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        await svc._fetch_market_data()

        cached_data = svc.get_cached_data()
        assert cached_data is not None
        # 两分量回退均无有效数据 → 无有效回退，不置 stale（方案 b）
        assert cached_data["stale"] is False
        # 双空但回退无效 → 页头保持原查询日期，不声称“数据缓存于前日”（方案 d）
        assert cached_data["date"] == "20260615"
        # UIR-F03-002: 两分量回退均无有效数据 → as_of 均为 None, 不伪称 (R21)
        assert cached_data["indices_date"] is None
        assert cached_data["hsgt_date"] is None

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_fetch_full_fallback_partial_valid_keeps_query_date(
        self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news
    ):
        """UIR-F03-002 边界: 双空但仅指数回退有效 → stale 置位, 页头保持原查询日期."""
        import datetime

        mock_cache = MagicMock()
        mock_cm_cls.return_value = mock_cache
        mock_tc = MagicMock()
        mock_tc_cls.return_value = mock_tc

        svc = MarketDataService()
        svc.cache = mock_cache
        svc.api = mock_api_cls.return_value

        today = datetime.date(2026, 6, 15)
        yesterday = datetime.date(2026, 6, 13)

        mock_cal = MagicMock()
        mock_cal.get_latest_trade_date = AsyncMock(return_value=today)
        mock_cal.get_prev_trade_date = AsyncMock(return_value=yesterday)
        svc.trade_calendar = mock_cal

        indices_yesterday = [{"name": "SH", "value": "3000.00", "change": "+1.00%", "color": "red"}]

        async def fake_get_indices_batch(codes, date_str):
            if date_str == "20260613":
                return indices_yesterday
            return [{"name": "SH", "value": "-", "change": "-", "color": "grey"}]

        async def fake_get_hsgt(date_str):
            return MarketDataService._get_empty_hsgt_data_static()

        svc._get_indices_batch = AsyncMock(side_effect=fake_get_indices_batch)
        svc._get_hsgt = AsyncMock(side_effect=fake_get_hsgt)
        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        await svc._fetch_market_data()

        cached_data = svc.get_cached_data()
        assert cached_data is not None
        # 指数回退有效 → 置 stale（方案 b）
        assert cached_data["stale"] is True
        # 北向回退无效 → 页头保持原查询日期，不更新为 prev_str（方案 d）
        assert cached_data["date"] == "20260615"
        assert cached_data["indices_date"] == "20260613"
        assert cached_data["hsgt_date"] is None


class TestMarketDataServiceGetHsgt:
    @pytest.fixture(autouse=True)
    def _restore_locale(self):
        """locale 为类级全局状态，用例结束后归位，避免跨用例污染（R7 精神）。"""
        original = I18n.current_locale()
        yield
        I18n.set_locale(original)

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_large_inflow(self, mock_tc, mock_cache_cls, mock_api):
        mock_cache = MagicMock()
        mock_cache_cls.return_value = mock_cache
        df = MagicMock()
        df.empty = False
        df.iloc = [MagicMock()]
        df.iloc[0].get = lambda k: 500.0 if k == "north_money" else 0
        mock_cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=df)
        svc = MarketDataService()
        result = await svc._get_hsgt("20240614")
        assert result["north_money"] == 500.0
        assert result["flow"] == "inflow"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_small_outflow(self, mock_tc, mock_cache_cls, mock_api):
        mock_cache = MagicMock()
        mock_cache_cls.return_value = mock_cache
        df = MagicMock()
        df.empty = False
        df.iloc = [MagicMock()]
        df.iloc[0].get = lambda k: -50.0 if k == "north_money" else 0
        mock_cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=df)
        svc = MarketDataService()
        result = await svc._get_hsgt("20240614")
        assert result["north_money"] == -50.0
        assert result["flow"] == "outflow"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_empty_returns_missing_not_zero(self, mock_tc, mock_cache_cls, mock_api):
        mock_cache = MagicMock()
        mock_cache_cls.return_value = mock_cache
        mock_cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        mock_api_inst = MagicMock()
        mock_api_inst.get_moneyflow_hsgt = AsyncMock(return_value=None)
        mock_tc.return_value = mock_api_inst
        svc = MarketDataService()
        svc.api = mock_api_inst
        result = await svc._get_hsgt("20240614")
        assert result["north_money"] is None
        assert result["flow"] is None

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_unit_mismatch_warning(self, mock_tc, mock_cache_cls, mock_api):
        """单位不匹配时应触发 warning"""
        mock_cache = MagicMock()
        mock_cache_cls.return_value = mock_cache
        df = MagicMock()
        df.empty = False
        df.iloc = [MagicMock()]
        df.iloc[0].get = lambda k: 500.0 if k == "north_money" else 0
        mock_cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=df)

        with patch(
            "data.domain_services.market_data_service.get_column_unit",
            return_value="yuan",
        ):
            svc = MarketDataService()
            with patch("data.domain_services.market_data_service.logger") as mock_logger:
                result = await svc._get_hsgt("20240614")
                mock_logger.warning.assert_any_call(
                    "[MarketDataService] north_money unit changed: expected='million_cny', got='%s'. "
                    "Display conversion may be incorrect.",
                    "yuan",
                )
                assert result["north_money"] == 500.0
                assert result["flow"] == "inflow"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_none_north_money_returns_missing(self, mock_tc, mock_cache_cls, mock_api):
        """R21: north_money=None → 原始净额与流向均为 None，不伪装为 0 / 「流入」。"""
        mock_cache = MagicMock()
        mock_cache_cls.return_value = mock_cache
        df = pd.DataFrame({"north_money": [None]})
        mock_cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=df)
        svc = MarketDataService()
        result = await svc._get_hsgt("20240614")
        assert result["north_money"] is None
        assert result["flow"] is None
        assert result["trade_date"] is None

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_nan_north_money_returns_missing(self, mock_tc, mock_cache_cls, mock_api):
        """R21: north_money=NaN → 缺失语义（None），不伪装为 0。"""
        mock_cache = MagicMock()
        mock_cache_cls.return_value = mock_cache
        df = pd.DataFrame({"north_money": [float("nan")]})
        mock_cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=df)
        svc = MarketDataService()
        result = await svc._get_hsgt("20240614")
        assert result["north_money"] is None
        assert result["flow"] is None

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_zero_north_money_is_real_zero_not_missing(self, mock_tc, mock_cache_cls, mock_api):
        """R21 反向不变量: north_money=0 是合法真实零 → 0.0 + flat（非空态）。"""
        mock_cache = MagicMock()
        mock_cache_cls.return_value = mock_cache
        df = pd.DataFrame({"north_money": [0.0]})
        mock_cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=df)
        svc = MarketDataService()
        result = await svc._get_hsgt("20240614")
        assert result["north_money"] == 0.0
        assert result["flow"] == "flat"
        assert result["trade_date"] == "20240614"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_negative_north_money_keeps_outflow(self, mock_tc, mock_cache_cls, mock_api):
        """R21 反向不变量: north_money 负数（真实流出）保留负值与 outflow 枚举。"""
        mock_cache = MagicMock()
        mock_cache_cls.return_value = mock_cache
        df = pd.DataFrame({"north_money": [-50.0]})
        mock_cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=df)
        svc = MarketDataService()
        result = await svc._get_hsgt("20240614")
        assert result["north_money"] == -50.0
        assert result["flow"] == "outflow"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_payload_is_locale_independent(self, mock_tc, mock_cache_cls, mock_api):
        """D5-09: 数据层不预翻译/预换算 —— 切换 locale 不改变返回载荷。"""
        mock_cache = MagicMock()
        mock_cache_cls.return_value = mock_cache
        mock_cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame({"north_money": [500.0]}))
        svc = MarketDataService()
        I18n.set_locale("zh_CN")
        zh_payload = await svc._get_hsgt("20240614")
        I18n.set_locale("en_US")
        en_payload = await svc._get_hsgt("20240614")

        assert (
            zh_payload
            == en_payload
            == {
                "north_money": 500.0,
                "flow": "inflow",
                "trade_date": "20240614",
            }
        )
        # 不得再输出预格式化展示字段（value/sub/color/name）
        assert set(zh_payload) == {"north_money", "flow", "trade_date"}


class TestMarketDataServiceStartStop:
    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_start_sets_running(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        with patch("data.domain_services.market_data_service.asyncio.create_task") as mock_ct:
            await svc.start()
            assert svc._running is True
            svc.stop()
            for call in mock_ct.call_args_list:
                call.args[0].close()

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_start_idempotent(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        with patch("data.domain_services.market_data_service.asyncio.create_task") as mock_ct:
            await svc.start()
            assert svc._running is True
            await svc.start()
            assert svc._running is True
            svc.stop()
            for call in mock_ct.call_args_list:
                call.args[0].close()

    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    def test_get_cached_data_none(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        assert svc.get_cached_data() is None

    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    def test_get_cached_data_with_value(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        svc._cached_data = {"date": "20240614"}
        assert svc.get_cached_data() == {"date": "20240614"}


class TestMarketDataServiceSafeFetch:
    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_safe_fetch_not_running(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        svc._running = False
        svc._fetch_market_data = AsyncMock()
        await svc._safe_fetch()
        svc._fetch_market_data.assert_not_called()

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_safe_fetch_exception_handled(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        svc._running = True
        svc._fetch_market_data = AsyncMock(side_effect=Exception("network error"))
        await svc._safe_fetch()


class TestMarketDataServicePollLoopTokenBreaker:
    """token 熔断时 _poll_loop 应延长 sleep 间隔，避免 fast-fail 每 30s 刷屏 WARNING。"""

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_token_invalid_extends_poll_interval(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        svc._running = True
        svc._safe_fetch = AsyncMock()
        # 模拟 token 熔断
        svc.api = MagicMock()
        svc.api.is_token_invalid = True

        sleep_calls = []

        async def fake_sleep(interval):
            sleep_calls.append(interval)
            # 第一次 sleep 后停止循环
            svc._running = False

        with (
            patch(
                "data.domain_services.market_data_service.ConfigHandler.get_market_data_poll_interval", return_value=30
            ),
            patch("data.domain_services.market_data_service.asyncio.sleep", side_effect=fake_sleep),
        ):
            await svc._poll_loop()

        # token 熔断时应延长到 300s
        assert sleep_calls == [300], f"预期 sleep 300s，实际 {sleep_calls}"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_token_valid_uses_config_interval(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        svc._running = True
        svc._safe_fetch = AsyncMock()
        svc.api = MagicMock()
        svc.api.is_token_invalid = False

        sleep_calls = []

        async def fake_sleep(interval):
            sleep_calls.append(interval)
            svc._running = False

        with (
            patch(
                "data.domain_services.market_data_service.ConfigHandler.get_market_data_poll_interval", return_value=45
            ),
            patch("data.domain_services.market_data_service.asyncio.sleep", side_effect=fake_sleep),
        ):
            await svc._poll_loop()

        # token 正常时使用配置值
        assert sleep_calls == [45], f"预期 sleep 45s，实际 {sleep_calls}"

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_token_invalid_uses_max_when_config_higher(self, mock_tc, mock_cache, mock_api):
        """配置间隔高于 300s 时，token 熔断不应缩短间隔（max 语义）。"""
        svc = MarketDataService()
        svc._running = True
        svc._safe_fetch = AsyncMock()
        svc.api = MagicMock()
        svc.api.is_token_invalid = True

        sleep_calls = []

        async def fake_sleep(interval):
            sleep_calls.append(interval)
            svc._running = False

        with (
            patch(
                "data.domain_services.market_data_service.ConfigHandler.get_market_data_poll_interval", return_value=600
            ),
            patch("data.domain_services.market_data_service.asyncio.sleep", side_effect=fake_sleep),
        ):
            await svc._poll_loop()

        # 配置 600s > 300s，应取 600s
        assert sleep_calls == [600], f"预期 sleep 600s（取最大值），实际 {sleep_calls}"


class TestMarketDataServiceListenerDispatch:
    """P2: listener async/sync 分流与超时保护验证。"""

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_partial_async_listener_dispatched_to_event_loop(self, mock_tc, mock_cache, mock_api):
        """functools.partial 包装的 async function 应在事件循环线程执行（不抛 ValueError）。"""
        svc = MarketDataService()
        svc._cached_data = {"date": "20260101", "indices": [], "hsgt": {}, "hot_concepts": [], "stale": False}

        called = False

        async def async_listener():
            nonlocal called
            called = True

        # 用 functools.partial 包装，模拟 ViewModel 的 partial 绑定场景
        import functools

        partial_listener = functools.partial(async_listener)
        svc._listeners.add(partial_listener)

        # 直接调用 listener 通知逻辑（绕过 _fetch_market_data 的复杂数据获取）
        await svc._notify_listeners()

        # 验证 listener 被调用（不抛 ValueError 即成功）
        assert called is True

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_sync_listener_dispatched_to_thread_pool(self, mock_tc, mock_cache, mock_api):
        """sync listener 应提交到 IO 线程池执行。"""
        svc = MarketDataService()
        svc._cached_data = {"date": "20260101", "indices": [], "hsgt": {}, "hot_concepts": [], "stale": False}

        def sync_listener():
            pass

        svc._listeners.add(sync_listener)

        with patch("data.domain_services.market_data_service.ThreadPoolManager") as mock_tp:
            mock_tp.return_value.run_async = AsyncMock(return_value=None)
            await svc._notify_listeners()
            # 验证 run_async 被调用且传入 sync_listener
            mock_tp.return_value.run_async.assert_called_once_with(TaskType.IO, sync_listener)

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_async_listener_timeout_logs_warning(self, mock_tc, mock_cache, mock_api):
        """卡死的 async listener 应在 10s 超时后 warning 并继续（不阻塞整个 fetch）。"""
        svc = MarketDataService()
        svc._cached_data = {"date": "20260101", "indices": [], "hsgt": {}, "hot_concepts": [], "stale": False}

        async def stuck_listener():
            await asyncio.sleep(100)  # 模拟卡死

        svc._listeners.add(stuck_listener)

        async def _timeout_after_close(coro, timeout):
            # 生产侧 wait_for 超时会取消并关闭 listener 协程；替身同样 close()，
            # 避免未 await 的协程产生 RuntimeWarning（测试资源泄漏）。
            coro.close()
            raise TimeoutError()

        # 用 patch 加速超时（避免测试等待 10s）
        with (
            patch("data.domain_services.market_data_service.asyncio.wait_for", new=_timeout_after_close),
            patch("data.domain_services.market_data_service.logger") as mock_logger,
        ):
            await svc._notify_listeners()
            # 验证 warning 被调用且消息含 "Listener timeout" 关键词
            call_args = mock_logger.warning.call_args
            assert call_args is not None
            assert "Listener timeout" in str(call_args.args) or "Listener timeout" in str(call_args)

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_cancelled_error_propagates_from_listener(self, mock_tc, mock_cache, mock_api):
        """R2: listener 执行期间收到 CancelledError 必须传播。"""
        svc = MarketDataService()
        svc._cached_data = {"date": "20260101", "indices": [], "hsgt": {}, "hot_concepts": [], "stale": False}

        async def cancelling_listener():
            raise asyncio.CancelledError()

        svc._listeners.add(cancelling_listener)

        with pytest.raises(asyncio.CancelledError):
            await svc._notify_listeners()


class TestMarketDataServiceLifecycleAndDegradation:
    """R2/R21：退出清理、重复初始化、轮询取消传播与分项降级。"""

    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    def test_init_second_call_is_idempotent(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        svc.ip_marker = "keep"  # type: ignore[attr-defined]
        svc.__init__()

        assert svc.ip_marker == "keep"  # type: ignore[attr-defined]
        assert svc._initialized is True

    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    def test_atexit_cleanup_cancels_pending_tasks(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        cancelled: list[str] = []

        async def _scenario() -> None:
            async def _never() -> None:
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    cancelled.append("cancelled")
                    raise

            svc._task = asyncio.create_task(_never())
            svc._background_tasks = {asyncio.create_task(_never())}
            await asyncio.sleep(0)  # 让两个任务进入 try 块，确保收到取消时能记录
            MarketDataService._atexit_cleanup()
            with contextlib.suppress(asyncio.CancelledError):
                await svc._task
            for task in svc._background_tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            assert svc._task.cancelled() is True
            assert all(task.cancelled() for task in svc._background_tasks)

        asyncio.run(_scenario())
        assert cancelled == ["cancelled", "cancelled"]

    def test_atexit_cleanup_without_instance_is_noop(self):
        MarketDataService._instance = None

        MarketDataService._atexit_cleanup()

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_poll_loop_cancellation_propagates(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        svc._running = True
        svc._safe_fetch = AsyncMock()
        svc.api = MagicMock()
        svc.api.is_token_invalid = False

        with patch(
            "data.domain_services.market_data_service.ConfigHandler.get_market_data_poll_interval", return_value=3600
        ):
            task = asyncio.create_task(svc._poll_loop())
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as exc:
                await task
            assert isinstance(exc.value, asyncio.CancelledError)
            assert task.cancelled() is True

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_safe_fetch_cancellation_propagates(self, mock_tc, mock_cache, mock_api):
        svc = MarketDataService()
        svc._running = True
        svc._fetch_market_data = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError) as exc:
            await svc._safe_fetch()
        assert isinstance(exc.value, asyncio.CancelledError)
        assert svc._fetch_market_data.await_count == 1

    @pytest.mark.asyncio
    @patch("data.domain_services.market_data_service.NewsFetcher")
    @patch("data.domain_services.market_data_service.TushareClient")
    @patch("data.domain_services.market_data_service.CacheManager")
    @patch("data.domain_services.market_data_service.TradeCalendarService")
    async def test_hsgt_failure_falls_back_with_date_prev(self, mock_tc_cls, mock_cm_cls, mock_api_cls, mock_news):
        """北向取数失败：日志记录 + 回退前日（date 直接返回时走 isinstance 分支）。"""
        import datetime

        svc = MarketDataService()
        svc.cache = MagicMock()
        svc.api = mock_api_cls.return_value

        today = datetime.date(2026, 6, 15)
        yesterday = datetime.date(2026, 6, 14)
        mock_cal = MagicMock()
        mock_cal.get_latest_trade_date = AsyncMock(return_value=today)
        # 同步返回 date（非 coroutine）→ 走 isinstance(datetime.date) 分支
        mock_cal.get_prev_trade_date = MagicMock(return_value=yesterday)
        svc.trade_calendar = mock_cal

        svc._get_indices_batch = AsyncMock(
            return_value=[{"name": "SH", "value": "3000.00", "change": "+1.00%", "color": "red"}]
        )
        svc._get_hsgt = AsyncMock(side_effect=RuntimeError("hsgt down"))
        mock_news.get_hot_concepts = AsyncMock(return_value=[])

        with patch("data.domain_services.market_data_service.logger") as mock_logger:
            await svc._fetch_market_data()

        cached = svc.get_cached_data()
        assert cached is not None
        assert cached["hsgt_date"] is None
        assert cached["stale"] is False
        messages = [str(call.args[0]) for call in mock_logger.warning.call_args_list]
        assert any("HSGT fetch failed" in message for message in messages)


class TestHsgtHasValue:
    """R21：北向净额有效性判定（非 dict / bool / NaN / Inf 均视为无数据）。"""

    def test_valid_number(self):
        from data.domain_services.market_data_service import _hsgt_has_value

        assert _hsgt_has_value({"north_money": 0.0}) is True
        assert _hsgt_has_value({"north_money": 12.5}) is True

    def test_non_dict_or_invalid(self):
        from data.domain_services.market_data_service import _hsgt_has_value

        assert _hsgt_has_value(None) is False
        assert _hsgt_has_value([1, 2]) is False
        assert _hsgt_has_value({"north_money": True}) is False
        assert _hsgt_has_value({"north_money": float("nan")}) is False
        assert _hsgt_has_value({"north_money": float("inf")}) is False
        assert _hsgt_has_value({}) is False
