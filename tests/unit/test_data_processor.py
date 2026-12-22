# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import datetime
import logging
import threading

import pytest
from unittest.mock import patch, MagicMock, AsyncMock
import pandas as pd

from core.i18n import Message
from data.data_processor import DataProcessor
from data.sync.base import SyncResult, SyncStatus

pytestmark = pytest.mark.unit


def _make_dp():
    DataProcessor._reset_singleton()
    with (
        patch("data.data_processor.CacheManager"),
        patch("data.data_processor.TushareClient"),
        patch("data.data_processor.TradeCalendarService"),
        patch("data.data_processor.ConfigHandler") as mock_ch,
    ):
        mock_ch.get_token.return_value = "test_token"
        dp = DataProcessor()
        # LOG-1.1: initialize_system 起始新增 await cache.init_db()，测试默认 mock 为 awaitable
        dp.cache.init_db = AsyncMock()
        # review09-24 MAJOR-06: sync_concepts 写入前拼接 TS_ 前缀，MagicMock 属性需显式赋 str
        dp.cache.stock_dao.TS_CONCEPT_PREFIX = "TS_"
        # UIR-F14-002: initialize_system 在 Step 1 尾部显式触发基础维度同步
        # （申万行业分类/成员、名称变更历史）。默认打桩为成功空结果，避免真实策略在
        # MagicMock 缓存上走网络/DAO 分支；需断言真实写入的用例再替换为真实策略。
        dp.strategies["sw_industry"].run = AsyncMock(return_value=SyncResult())
        dp.strategies["name_change"].run = AsyncMock(return_value=SyncResult())
    return dp


class TestDataProcessorRefreshToken:
    def test_refresh_with_new_token(self):
        dp = _make_dp()
        with patch("data.data_processor.TushareClient"):
            dp.refresh_token("new_token")
            assert dp._current_token == "new_token"

    def test_refresh_auto_detect(self):
        dp = _make_dp()
        with (
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.TushareClient"),
        ):
            mock_ch.get_token.return_value = "auto_token"
            dp.refresh_token()
            assert dp._current_token == "auto_token"


class TestDataProcessorCancel:
    @pytest.mark.asyncio
    async def test_get_cancel_event(self):
        dp = _make_dp()
        evt = dp._get_cancel_event()
        assert evt is not None

    @pytest.mark.asyncio
    async def test_is_cancelled(self):
        dp = _make_dp()
        dp.clear_cancel()
        assert not dp.is_cancelled()
        dp._get_cancel_event().set()
        assert dp.is_cancelled()

    @pytest.mark.asyncio
    async def test_clear_cancel(self):
        dp = _make_dp()
        dp._get_cancel_event().set()
        dp.clear_cancel()
        assert not dp.is_cancelled()

    @pytest.mark.asyncio
    async def test_request_cancel(self):
        dp = _make_dp()
        for s in dp.strategies.values():
            s.cancel = MagicMock()
        await dp.request_cancel()
        assert dp.is_cancelled()

    @pytest.mark.asyncio
    async def test_stop(self):
        dp = _make_dp()
        for s in dp.strategies.values():
            s.cancel = MagicMock()
        await dp.stop()
        assert dp.is_cancelled()

    @pytest.mark.asyncio
    async def test_stop_calls_strategy_cancel(self):
        dp = _make_dp()
        # Track cancel calls
        cancel_calls = {}
        for name, s in dp.strategies.items():
            s.cancel = MagicMock()
            cancel_calls[name] = s.cancel

        await dp.stop()

        # Verify all strategies were cancelled
        for _name, mock_cancel in cancel_calls.items():
            mock_cancel.assert_called_once()


class TestDataProcessorClose:
    @pytest.mark.asyncio
    async def test_close_with_cache(self):
        dp = _make_dp()
        dp.cache = MagicMock()
        dp.cache.close = AsyncMock()
        for s in dp.strategies.values():
            s.cancel = MagicMock()
        await dp.close()
        dp.cache.close.assert_called_once()


class TestDataProcessorSyncHistorical:
    @pytest.mark.asyncio
    async def test_sync_historical_data(self):
        dp = _make_dp()
        mock_result = MagicMock()
        mock_result.status = "completed"
        dp.strategies["historical"].run = AsyncMock(return_value=mock_result)
        result = await dp.sync_historical_data(days=100)
        assert result.status == "completed"


class TestDataProcessorSyncFinancial:
    @pytest.mark.asyncio
    async def test_sync_financial_reports(self):
        dp = _make_dp()
        mock_result = MagicMock()
        mock_result.added = 50
        dp.strategies["financial"].run = AsyncMock(return_value=mock_result)
        result = await dp.sync_financial_reports()
        assert result == 50

    @pytest.mark.asyncio
    async def test_sync_comprehensive_fundamentals(self):
        dp = _make_dp()
        mock_result = MagicMock()
        mock_result.status = "completed"
        dp.strategies["financial"].run = AsyncMock(return_value=mock_result)
        result = await dp.sync_comprehensive_fundamentals()
        assert result.status == "completed"


class TestDataProcessorSyncDailyMarket:
    @pytest.mark.asyncio
    async def test_sync_daily_market_snapshot_with_date(self):
        dp = _make_dp()
        dp.strategies["historical"].sync_daily_market_snapshot = AsyncMock()
        dp.get_screening_data = AsyncMock(return_value=pd.DataFrame())
        await dp.sync_daily_market_snapshot(trade_date="20240614")
        dp.strategies["historical"].sync_daily_market_snapshot.assert_called_once()

    @pytest.mark.asyncio
    async def test_sync_daily_market_snapshot_no_date(self):
        dp = _make_dp()
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value="20240614")
        dp.strategies["historical"].sync_daily_market_snapshot = AsyncMock()
        dp.get_screening_data = AsyncMock(return_value=pd.DataFrame())
        await dp.sync_daily_market_snapshot()
        dp.strategies["historical"].sync_daily_market_snapshot.assert_called_once_with(
            "20240614", force=False, sync_result=None
        )


class TestDataProcessorShouldSyncFinancials:
    @pytest.mark.asyncio
    async def test_force(self):
        dp = _make_dp()
        result, reason = await dp.should_sync_financials(force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_never_synced(self):
        dp = _make_dp()
        dp.cache.sync_dao.get_sync_status = AsyncMock(return_value=None)
        result, reason = await dp.should_sync_financials()
        assert result is True

    @pytest.mark.asyncio
    async def test_no_last_sync_date(self):
        dp = _make_dp()
        dp.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": None})
        result, reason = await dp.should_sync_financials()
        assert result is True

    @pytest.mark.asyncio
    async def test_recent_sync(self):
        dp = _make_dp()
        recent = datetime.datetime(2024, 6, 15, 10, 30, 0) - datetime.timedelta(days=5)
        dp.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": recent.strftime("%Y-%m-%d")})
        with patch(
            "data.data_processor.get_now",
            return_value=datetime.datetime(2024, 6, 15, 10, 30, 0),
        ):
            result, reason = await dp.should_sync_financials()
            assert result is False

    @pytest.mark.asyncio
    async def test_recent_sync_with_aware_now(self):
        """生产路径 get_now() 为 CST aware：不得因 aware - naive 抛 TypeError 而误判需同步。"""
        dp = _make_dp()
        recent = datetime.datetime(2024, 6, 15, 10, 30, 0) - datetime.timedelta(days=5)
        dp.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": recent.strftime("%Y-%m-%d")})
        with patch(
            "data.data_processor.get_now",
            return_value=datetime.datetime(2024, 6, 15, 10, 30, 0, tzinfo=datetime.UTC),
        ):
            result, _reason = await dp.should_sync_financials()
        assert result is False

    @pytest.mark.asyncio
    async def test_recent_sync_with_date_object(self):
        """sync_status.last_sync_date 为 DATE 列，生产返回 datetime.date，不得 TypeError 误判需同步。"""
        dp = _make_dp()
        dp.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.date(2024, 6, 10)})
        with patch(
            "data.data_processor.get_now",
            return_value=datetime.datetime(2024, 6, 15, 10, 30, 0, tzinfo=datetime.UTC),
        ):
            result, _reason = await dp.should_sync_financials()
        assert result is False

    @pytest.mark.asyncio
    async def test_recent_sync_with_timestamp(self):
        """DataFrame 透传可能给出 pandas.Timestamp，须归一后正常计算天数差。"""
        dp = _make_dp()
        dp.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": pd.Timestamp("2024-06-10")})
        with patch(
            "data.data_processor.get_now",
            return_value=datetime.datetime(2024, 6, 15, 10, 30, 0, tzinfo=datetime.UTC),
        ):
            result, _reason = await dp.should_sync_financials()
        assert result is False

    @pytest.mark.asyncio
    async def test_nat_last_sync_means_never_synced(self):
        """NULL last_sync_date 经 DataFrame 透传为 NaT（真值），必须判为从未同步。"""
        dp = _make_dp()
        dp.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": pd.NaT})
        result, _reason = await dp.should_sync_financials()
        assert result is True

    @pytest.mark.asyncio
    async def test_old_sync(self):
        dp = _make_dp()
        old = datetime.datetime(2024, 6, 15, 10, 30, 0) - datetime.timedelta(days=35)
        dp.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": old.strftime("%Y-%m-%d")})
        with patch(
            "data.data_processor.get_now",
            return_value=datetime.datetime(2024, 6, 15, 10, 30, 0),
        ):
            result, reason = await dp.should_sync_financials()
            assert result is True

    @pytest.mark.asyncio
    async def test_exception_returns_true(self):
        dp = _make_dp()
        dp.cache.sync_dao.get_sync_status = AsyncMock(side_effect=Exception("db error"))
        result, reason = await dp.should_sync_financials()
        assert result is True


class TestDataProcessorSyncStockBasic:
    @pytest.mark.asyncio
    async def test_cancelled(self):
        dp = _make_dp()
        dp._get_cancel_event().set()
        result = await dp.sync_stock_basic()
        assert result == 0

    @pytest.mark.asyncio
    async def test_already_syncing(self):
        dp = _make_dp()
        dp._is_syncing_basic = True
        result = await dp.sync_stock_basic()
        assert result == 0

    @pytest.mark.asyncio
    async def test_empty_api_result(self):
        dp = _make_dp()
        dp.api.get_stock_basic_all = AsyncMock(return_value=None)
        dp.clear_cancel()
        result = await dp.sync_stock_basic()
        assert result == 0

    @pytest.mark.asyncio
    async def test_successful_sync(self):
        dp = _make_dp()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "list_status": ["L", "D"],
            }
        )
        dp.api.get_stock_basic_all = AsyncMock(return_value=df)
        dp.cache.stock_dao.save_stock_basic = AsyncMock(return_value=2)
        dp.cache.sync_dao.update_sync_status = AsyncMock()
        dp.clear_cancel()
        with patch(
            "data.data_processor.get_now",
            return_value=datetime.datetime(2024, 6, 15, 10, 30, 0),
        ):
            result = await dp.sync_stock_basic()
            assert result == 2

    @pytest.mark.asyncio
    async def test_no_stocks_saved(self):
        dp = _make_dp()
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "list_status": ["L"]})
        dp.api.get_stock_basic_all = AsyncMock(return_value=df)
        dp.cache.stock_dao.save_stock_basic = AsyncMock(return_value=0)
        dp.clear_cancel()
        with patch(
            "data.data_processor.get_now",
            return_value=datetime.datetime(2024, 6, 15, 10, 30, 0),
        ):
            result = await dp.sync_stock_basic()
            assert result == 0

    @pytest.mark.asyncio
    async def test_exception(self):
        dp = _make_dp()
        dp.api.get_stock_basic_all = AsyncMock(side_effect=Exception("api error"))
        dp.clear_cancel()
        result = await dp.sync_stock_basic()
        assert result == 0


class TestDataProcessorErrorClassification:
    """FIND-R2-001: D2 修复 — sync_stock_basic/sync_concepts 错误三分类测试。"""

    @pytest.mark.asyncio
    async def test_sync_stock_basic_system_error_raises(self):
        """D2: system 级异常（如 MemoryError）raise 传播。"""
        dp = _make_dp()
        dp.clear_cancel()
        dp.api.get_stock_basic_all = AsyncMock(side_effect=MemoryError("oom"))
        with patch("data.data_processor.classify_severity", return_value="system"):
            with pytest.raises(MemoryError, match="oom"):
                await dp.sync_stock_basic()

    @pytest.mark.asyncio
    async def test_sync_stock_basic_recoverable_error_returns_zero(self):
        """D2: recoverable 级异常（如网络错误）降级返回 0。"""
        dp = _make_dp()
        dp.clear_cancel()
        dp.api.get_stock_basic_all = AsyncMock(side_effect=OSError("network timeout"))
        with patch("data.data_processor.classify_severity", return_value="recoverable"):
            result = await dp.sync_stock_basic()
        assert result == 0

    @pytest.mark.asyncio
    async def test_sync_concepts_operational_error_returns_zero(self):
        """D2: operational 级异常（如数据格式错误）降级返回 0。"""
        dp = _make_dp()
        dp.clear_cancel()
        dp.api.get_concept_list = AsyncMock(side_effect=ValueError("bad format"))
        with patch("data.data_processor.classify_severity", return_value="operational"):
            result = await dp.sync_concepts()
        assert result == 0

    @pytest.mark.asyncio
    async def test_sync_concepts_system_error_raises(self):
        """D2: system 级异常（如 MemoryError）raise 传播（覆盖 L720/L726）。"""
        dp = _make_dp()
        dp.clear_cancel()
        dp.api.get_concept_list = AsyncMock(side_effect=MemoryError("oom"))
        with patch("data.data_processor.classify_severity", return_value="system"):
            with pytest.raises(MemoryError, match="oom"):
                await dp.sync_concepts()


class TestDataProcessorSyncConcepts:
    @pytest.mark.asyncio
    async def test_cancelled(self):
        dp = _make_dp()
        dp._get_cancel_event().set()
        result = await dp.sync_concepts()
        assert result == 0

    @pytest.mark.asyncio
    async def test_empty_concept_list(self):
        dp = _make_dp()
        dp.api.get_concept_list = AsyncMock(return_value=None)
        dp.clear_cancel()
        result = await dp.sync_concepts()
        assert result == 0

    @pytest.mark.asyncio
    async def test_successful_sync(self):
        dp = _make_dp()
        df_c = pd.DataFrame({"code": ["TS1"]})
        dp.api.get_concept_list = AsyncMock(return_value=df_c)
        detail_df = pd.DataFrame(
            {
                "id": ["TS1"],
                "concept_name": ["Concept1"],
                "ts_code": ["000001.SZ"],
                "name": ["Stock1"],
            }
        )
        dp.api.get_concept_detail_by_id = AsyncMock(return_value=detail_df)
        dp.cache.stock_dao.overwrite_concepts = AsyncMock(return_value=1)
        dp.clear_cancel()
        # P3-SyncConcepts-Dual-RateLimit: fetch_one 不再使用 wait_for，
        # 改用纯 is_cancelled() check（O(1) flag 读取，无等待语义）。
        # 正常路径：API 调用 → is_cancelled() False → return result。
        result = await dp.sync_concepts()
        assert result == 1

    @pytest.mark.asyncio
    async def test_successful_sync_applies_ts_prefix(self):
        """review09-24 MAJOR-06: Tushare 概念行写入前拼接 TS_ 前缀，与他源隔离"""
        dp = _make_dp()
        dp.api.get_concept_list = AsyncMock(return_value=pd.DataFrame({"code": ["TS1"]}))
        detail_df = pd.DataFrame(
            {
                "id": ["TS1"],
                "concept_name": ["Concept1"],
                "ts_code": ["000001.SZ"],
                "name": ["Stock1"],
            }
        )
        dp.api.get_concept_detail_by_id = AsyncMock(return_value=detail_df)
        dp.cache.stock_dao.overwrite_concepts = AsyncMock(return_value=1)
        dp.clear_cancel()
        await dp.sync_concepts()
        saved_df = dp.cache.stock_dao.overwrite_concepts.call_args.args[0]
        assert saved_df["concept_id"].tolist() == ["TS_TS1"]

    @pytest.mark.asyncio
    async def test_partial_fetch_failure_uses_non_destructive_save(self):
        """review09-24 MAJOR-06 / R21: 任一子任务失败时不得破坏性覆盖（否则清空未取到概念）"""
        dp = _make_dp()
        dp.api.get_concept_list = AsyncMock(return_value=pd.DataFrame({"code": ["TS1", "TS2"]}))
        detail_df = pd.DataFrame(
            {
                "id": ["TS1"],
                "concept_name": ["Concept1"],
                "ts_code": ["000001.SZ"],
                "name": ["Stock1"],
            }
        )

        async def _detail(c):
            if c == "TS2":
                raise RuntimeError("concept detail fetch boom")
            return detail_df

        dp.api.get_concept_detail_by_id = AsyncMock(side_effect=_detail)
        dp.cache.stock_dao.overwrite_concepts = AsyncMock(return_value=99)
        dp.cache.stock_dao.save_concepts = AsyncMock(return_value=3)
        dp.clear_cancel()
        result = await dp.sync_concepts()
        assert result == 3
        saved_df = dp.cache.stock_dao.save_concepts.call_args.args[0]
        assert saved_df["concept_id"].tolist() == ["TS_TS1"]
        dp.cache.stock_dao.overwrite_concepts.assert_not_called()

    @pytest.mark.asyncio
    async def test_subtask_failure_log_is_sanitized(self, caplog):
        """R9：子任务异常消息入日志前必须脱敏，不得输出明文 token。"""
        dp = _make_dp()
        dp.api.get_concept_list = AsyncMock(return_value=pd.DataFrame({"code": ["TS1"]}))

        async def _detail(_c):
            raise RuntimeError("concept auth failed token=abcdef123456789")

        dp.api.get_concept_detail_by_id = AsyncMock(side_effect=_detail)
        dp.clear_cancel()
        with caplog.at_level(logging.WARNING):
            result = await dp.sync_concepts()
        assert result == 0
        assert "abcdef123456789" not in caplog.text

    @pytest.mark.asyncio
    async def test_empty_concept_response_treated_as_uncertain(self):
        """review09-24 MAJOR-06 / R21: 空响应视为取数不确定，走非破坏性 save 而非覆盖"""
        dp = _make_dp()
        dp.api.get_concept_list = AsyncMock(return_value=pd.DataFrame({"code": ["TS1", "TS2"]}))
        detail_df = pd.DataFrame(
            {
                "id": ["TS1"],
                "concept_name": ["Concept1"],
                "ts_code": ["000001.SZ"],
                "name": ["Stock1"],
            }
        )

        async def _detail(c):
            if c == "TS2":
                return pd.DataFrame()
            return detail_df

        dp.api.get_concept_detail_by_id = AsyncMock(side_effect=_detail)
        dp.cache.stock_dao.overwrite_concepts = AsyncMock(return_value=99)
        dp.cache.stock_dao.save_concepts = AsyncMock(return_value=2)
        dp.clear_cancel()
        result = await dp.sync_concepts()
        assert result == 2
        saved_df = dp.cache.stock_dao.save_concepts.call_args.args[0]
        assert saved_df["concept_id"].tolist() == ["TS_TS1"]
        dp.cache.stock_dao.overwrite_concepts.assert_not_called()

    @pytest.mark.asyncio
    async def test_drops_rows_missing_key_columns(self):
        """review09-24 MAJOR-06 / R21: ts_code/concept_id 缺失的行不得生成 TS_nan 伪 id"""
        dp = _make_dp()
        dp.api.get_concept_list = AsyncMock(return_value=pd.DataFrame({"code": ["TS1"]}))
        detail_df = pd.DataFrame(
            {
                "id": ["TS1", None],
                "concept_name": ["Concept1", "Concept2"],
                "ts_code": ["000001.SZ", "000002.SZ"],
                "name": ["Stock1", "Stock2"],
            }
        )
        dp.api.get_concept_detail_by_id = AsyncMock(return_value=detail_df)
        dp.cache.stock_dao.overwrite_concepts = AsyncMock(return_value=1)
        dp.clear_cancel()
        await dp.sync_concepts()
        saved_df = dp.cache.stock_dao.overwrite_concepts.call_args.args[0]
        assert saved_df["concept_id"].tolist() == ["TS_TS1"]
        assert not saved_df["concept_id"].astype(str).str.contains("nan").any()

    @pytest.mark.asyncio
    async def test_sync_concepts_cancel_event_set_before_fetch_one(self):
        """P3-SyncConcepts-Dual-RateLimit DoD ②: cancel_event.set() 后 fetch_one
        在 API 调用前 is_cancelled() True → return None（fail fast，不消耗 semaphore）。"""
        dp = _make_dp()
        df_c = pd.DataFrame({"code": ["TS1"]})
        dp.api.get_concept_list = AsyncMock(return_value=df_c)
        dp.api.get_concept_detail_by_id = AsyncMock()
        dp.cache.stock_dao.overwrite_concepts = AsyncMock(return_value=0)
        # 在 fetch_one 进入前 set cancel_event
        dp._get_cancel_event().set()
        result = await dp.sync_concepts()
        # sync_concepts 在 fetch_one 返回 None 后，results 为 [None]，all_dfs 为空，
        # overwrite_concepts 被调用返回 0
        assert result == 0
        # API 不应被调用（fail fast 在 semaphore 前）
        dp.api.get_concept_detail_by_id.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_concepts_cancel_event_set_after_api_call(self):
        """P3-SyncConcepts-Dual-RateLimit DoD ②: cancel_event.set() 在 API 调用后
        发生 → fetch_one 的 post-API is_cancelled() True → raise CancelledError。
        gather_return_exceptions_propagating_cancel 传播 → sync_concepts except 重新 raise。
        R2 红线契约：CancelledError 必须传播，不得吞没。"""
        dp = _make_dp()
        df_c = pd.DataFrame({"code": ["TS1"]})
        dp.api.get_concept_list = AsyncMock(return_value=df_c)
        detail_df = pd.DataFrame(
            {
                "id": ["TS1"],
                "concept_name": ["Concept1"],
                "ts_code": ["000001.SZ"],
                "name": ["Stock1"],
            }
        )

        # API 调用后立即 set cancel_event，模拟取消信号在 API 完成后到达
        async def _api_then_set_cancel(c):
            dp._get_cancel_event().set()
            return detail_df

        dp.api.get_concept_detail_by_id = AsyncMock(side_effect=_api_then_set_cancel)
        dp.cache.stock_dao.overwrite_concepts = AsyncMock(return_value=1)
        dp.clear_cancel()
        # R2 红线契约：CancelledError 必须传播。强化断言：cancel 后 cache.stock_dao.overwrite_concepts
        # 不应被调用（cancel 优先于保存），证明 CancelledError 在 gather 传播后立即 raise，
        # 未进入保存分支。
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 红线契约仅验证 CancelledError 类型传播即可，无有意义 message 可 match；后续 overwrite_concepts.assert_not_called 已强断言
            await dp.sync_concepts()
        dp.cache.stock_dao.overwrite_concepts.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_concepts_cancel_within_2s_during_blocked_api_call(self):
        """P3-SyncConcepts-Cancel-Response-2s DoD: get_concept_detail_by_id 阻塞
        （模拟 TokenBucket 限速 sleep / 网络等待）时，cancel_event.set() 后
        sync_concepts 应在约 2s 内 raise CancelledError。

        修复前 fetch_one 全靠 API await 前后的 is_cancelled() 轮询，阻塞期内
        无法中断，取消响应可能超 2s；_await_cancel_aware 以 0.25s 轮询打断阻塞
        await，保证 ≤2s 取消响应（project_memory 硬约束）。"""
        dp = _make_dp()
        df_c = pd.DataFrame({"code": ["TS1"]})
        dp.api.get_concept_list = AsyncMock(return_value=df_c)

        # 用信号同步取代固定 sleep，消除「task 尚未进入阻塞 await 即触发取消」
        # 的时序竞态（该竞态会让 fetch_one 预检短路 return，测试误报失败）
        _entered_block = asyncio.Event()

        # 阻塞的 API：永不返回，直到其所在 task 被取消
        async def _blocking_detail(c):
            _entered_block.set()
            await asyncio.Event().wait()

        dp.api.get_concept_detail_by_id = AsyncMock(side_effect=_blocking_detail)
        dp.cache.stock_dao.overwrite_concepts = AsyncMock()
        dp.clear_cancel()

        task = asyncio.create_task(dp.sync_concepts())
        await _entered_block.wait()  # 确保已进入阻塞的 API await
        await dp.request_cancel()  # 触发 cancel_event
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion weak_raises_only  # [reason: body 内无法插入 assert（期望异常会提前终止 body）；已在 with 后补强断言验证取消后未落库]
            await asyncio.wait_for(task, timeout=2.0)
        # 强断言：取消后 sync_concepts 未走到落库（overwrite_concepts 未被调用）
        dp.cache.stock_dao.overwrite_concepts.assert_not_called()
        assert dp.is_cancelled()

    @pytest.mark.asyncio
    async def test_sync_concepts_no_concept_delay_literal(self):
        """P3-SyncConcepts-Dual-RateLimit DoD ①: CONCEPT_DELAY = 3.0 字面值赋值
        从 data_processor.py 移除（grep 验证）。注释中提及 CONCEPT_DELAY 是允许的
        （解释修复历史），但赋值语句 `CONCEPT_DELAY = ...` 必须不存在。"""
        import inspect

        from data.data_processor import DataProcessor

        source = inspect.getsource(DataProcessor.sync_concepts)
        # 移除注释行后再检查（# 开头的行）
        code_lines = [line for line in source.splitlines() if not line.strip().startswith("#")]
        code_only = "\n".join(code_lines)
        assert "CONCEPT_DELAY =" not in code_only, (
            "CONCEPT_DELAY = ... 赋值语句应从 sync_concepts 移除（P3-SyncConcepts-Dual-RateLimit DoD ①）"
        )
        # 验证 3.0 字面值不在代码行中
        assert "3.0" not in code_only, "sync_concepts 代码行不应残留 3.0 字面值（CONCEPT_DELAY=3.0 移除后）"

    @pytest.mark.asyncio
    async def test_sync_concepts_concurrency_is_five(self):
        """P3-SyncConcepts-Dual-RateLimit DoD ④: CONCEPT_CONCURRENCY 上调到 5
        （与 TokenBucket capacity=max(5, ...) 对齐，让 TokenBucket 成为唯一限速源）。"""
        import inspect

        from data.data_processor import DataProcessor

        source = inspect.getsource(DataProcessor.sync_concepts)
        assert "CONCEPT_CONCURRENCY = 5" in source, "CONCEPT_CONCURRENCY 应为 5（与 TokenBucket capacity 对齐）"
        assert "CONCEPT_CONCURRENCY = 2" not in source, "CONCEPT_CONCURRENCY = 2 应被替换为 5"

    @pytest.mark.asyncio
    async def test_sync_concepts_no_wait_for_in_fetch_one(self):
        """P3-SyncConcepts-Dual-RateLimit DoD ③: fetch_one 正常路径无额外 sleep/wait_for。
        对抗性 review 发现：wait_for(timeout=2.0) 在 event 未 set 时会强制等待 2s，
        等于 per-request 2s 限速，与"TokenBucket 唯一限速真相源"冲突。
        验证 fetch_one 内不再调用 asyncio.wait_for（grep 源码）。"""
        import inspect

        from data.data_processor import DataProcessor

        source = inspect.getsource(DataProcessor.sync_concepts)
        # 移除注释行后再检查（# 开头的行）
        code_lines = [line for line in source.splitlines() if not line.strip().startswith("#")]
        code_only = "\n".join(code_lines)
        assert "wait_for" not in code_only, (
            "fetch_one 不应使用 asyncio.wait_for（对抗性 review：event 未 set 时强制等待 N 秒，"
            "等于 per-request 限速，与 TokenBucket 唯一限速真相源冲突）"
        )

    @pytest.mark.asyncio
    async def test_sync_concepts_fetch_one_no_extra_sleep_on_normal_path(self):
        """P3-SyncConcepts-Dual-RateLimit DoD ③ 行为验证: fetch_one 正常路径
        （cancel_event 未 set）不应有额外 sleep/wait_for 延迟。
        通过测量 fetch_one 执行时间验证：< 100ms（无 2s/3s 限速延迟）。"""
        import time

        dp = _make_dp()
        dp.clear_cancel()
        detail_df = pd.DataFrame(
            {
                "id": ["TS1"],
                "concept_name": ["Concept1"],
                "ts_code": ["000001.SZ"],
                "name": ["Stock1"],
            }
        )
        dp.api.get_concept_detail_by_id = AsyncMock(return_value=detail_df)

        # 直接调用 sync_concepts 内部的 fetch_one 逻辑（通过反射获取闭包不可行，
        # 改用整体 sync_concepts 调用并测量耗时，单个 concept 应在 100ms 内完成）
        df_c = pd.DataFrame({"code": ["TS1"]})
        dp.api.get_concept_list = AsyncMock(return_value=df_c)
        dp.cache.stock_dao.overwrite_concepts = AsyncMock(return_value=1)

        start = time.monotonic()
        result = await dp.sync_concepts()
        elapsed = time.monotonic() - start

        # 单个 concept + 无限速 sleep，应在 100ms 内完成（容错 500ms 适应 CI 慢环境）
        assert result == 1
        assert elapsed < 0.5, (
            f"sync_concepts 单 concept 耗时 {elapsed:.3f}s > 0.5s，"
            "可能残留限速 sleep/wait_for（DoD ③：正常路径无额外 sleep）"
        )

    @pytest.mark.asyncio
    async def test_sync_concepts_token_bucket_is_rate_source(self):
        """P3-SyncConcepts-Dual-RateLimit DoD ④ 行为验证: TokenBucket 是唯一限速源。
        验证 fetch_one 不含任何 sleep/timeout 限速语义，仅依赖 _handle_api_call 的 TokenBucket。
        通过源码检查：fetch_one 内无 asyncio.sleep / asyncio.wait_for / time.sleep 调用。"""
        import inspect

        from data.data_processor import DataProcessor

        source = inspect.getsource(DataProcessor.sync_concepts)
        # 提取 fetch_one 函数体
        fetch_one_start = source.find("async def fetch_one")
        assert fetch_one_start != -1, "fetch_one 函数应存在于 sync_concepts"
        # fetch_one 函数体到下一个 async def 或到 sync_concepts 结束
        next_def = source.find("\n            async def ", fetch_one_start + 1)
        if next_def == -1:
            next_def = source.find("\n            tasks = ", fetch_one_start)
        fetch_one_body = source[fetch_one_start : next_def if next_def != -1 else len(source)]
        # 移除注释行
        code_lines = [line for line in fetch_one_body.splitlines() if not line.strip().startswith("#")]
        code_only = "\n".join(code_lines)
        # fetch_one 内不应有限速语义（sleep/wait_for）
        assert "asyncio.sleep" not in code_only, "fetch_one 不应含 asyncio.sleep（限速应由 TokenBucket 负责）"
        assert "time.sleep" not in code_only, "fetch_one 不应含 time.sleep（限速应由 TokenBucket 负责）"
        assert "wait_for" not in code_only, "fetch_one 不应含 asyncio.wait_for（限速应由 TokenBucket 负责）"

    @pytest.mark.asyncio
    async def test_exception(self):
        dp = _make_dp()
        dp.api.get_concept_list = AsyncMock(side_effect=Exception("api error"))
        dp.clear_cancel()
        result = await dp.sync_concepts()
        assert result == 0

    @pytest.mark.asyncio
    async def test_sync_concepts_engine_disposed_in_gather_results_propagates(self):
        """R5: gather_return_exceptions_propagating_cancel 返回的 EngineDisposedError
        必须显式 raise 传播，不得作为普通 subtask 失败被静默吞没。

        场景：fetch_one 内部 API 调用抛 EngineDisposedError，gather 以 return_exceptions
        模式收集后，sync_concepts 必须优先识别并 raise，由外层 except 捕获后通过
        classify_severity='system' 路径再次 raise（系统级异常不降级）。
        """
        from data.persistence.daos.base_dao import EngineDisposedError

        dp = _make_dp()
        df_c = pd.DataFrame({"code": ["TS1", "TS2"]})
        dp.api.get_concept_list = AsyncMock(return_value=df_c)
        # 模拟其中一个 fetch_one 任务抛出 EngineDisposedError
        detail_df = pd.DataFrame(
            {
                "id": ["TS2"],
                "concept_name": ["Concept2"],
                "ts_code": ["000002.SZ"],
                "name": ["Stock2"],
            }
        )

        async def _api_with_engine_disposed(c):
            if c == "TS1":
                raise EngineDisposedError("engine closed during concept detail fetch")
            return detail_df

        dp.api.get_concept_detail_by_id = AsyncMock(side_effect=_api_with_engine_disposed)
        dp.cache.stock_dao.overwrite_concepts = AsyncMock(return_value=1)
        dp.clear_cancel()

        with pytest.raises(EngineDisposedError):  # noqa: weak-assertion R5 红线契约仅验证 EngineDisposedError 类型传播即可，无有意义 message 可 match；后续 overwrite_concepts.assert_not_called 已强断言
            await dp.sync_concepts()
        # 验证：EngineDisposedError 在保存前抛出，未触发 overwrite_concepts
        dp.cache.stock_dao.overwrite_concepts.assert_not_called()


class TestDataProcessorRunConceptSync:
    """run_concept_sync 双策略编排：取消传播、成功聚合、异常隔离。"""

    @staticmethod
    def _ok_result() -> SyncResult:
        return SyncResult(status="success")

    @pytest.mark.asyncio
    async def test_success_aggregates_both_strategies(self):
        dp = _make_dp()
        cancel_event = threading.Event()
        with (
            patch("data.sync.concept_sync.AKShareConceptSyncStrategy") as mock_ak,
            patch("data.sync.concept_sync.LimitListSyncStrategy") as mock_limit,
        ):
            mock_ak.return_value.run = AsyncMock(return_value=self._ok_result())
            mock_limit.return_value.run = AsyncMock(return_value=self._ok_result())
            result = await dp.run_concept_sync(task_id="t1", cancel_event=cancel_event)
        assert result.to_summary() == "akshare=success | limit_list=success"
        assert result.is_complete is True
        # 取消信号须传播到 SyncContext 供长任务轮询
        assert dp.context.cancel_event is cancel_event
        mock_ak.assert_called_once_with(dp.context)
        mock_limit.assert_called_once_with(dp.context)

    @pytest.mark.asyncio
    async def test_cancelled_event_skips_both_strategies(self):
        dp = _make_dp()
        cancel_event = threading.Event()
        cancel_event.set()
        with (
            patch("data.sync.concept_sync.AKShareConceptSyncStrategy") as mock_ak,
            patch("data.sync.concept_sync.LimitListSyncStrategy") as mock_limit,
        ):
            result = await dp.run_concept_sync(task_id="t1", cancel_event=cancel_event)
        assert result.status == "cancelled"
        assert result.to_summary() == "akshare=cancelled | limit_list=cancelled"
        mock_ak.assert_not_called()
        mock_limit.assert_not_called()

    @pytest.mark.asyncio
    async def test_strategy_failure_isolated_per_step(self):
        dp = _make_dp()
        dp.clear_cancel()
        with (
            patch("data.sync.concept_sync.AKShareConceptSyncStrategy") as mock_ak,
            patch("data.sync.concept_sync.LimitListSyncStrategy") as mock_limit,
            patch("data.data_processor._CONCEPT_SOURCE_RETRY_DELAY_SECONDS", 0.0),
        ):
            mock_ak.return_value.run = AsyncMock(side_effect=RuntimeError("akshare boom"))
            mock_limit.return_value.run = AsyncMock(return_value=self._ok_result())
            result = await dp.run_concept_sync(task_id="t1", cancel_event=None)
        # 单步失败不阻断另一步（R2：CancelledError 不在此分支，RuntimeError 才隔离）
        assert result.status == "failed"
        assert result.to_summary() == "akshare=failed | limit_list=success"
        assert result.is_complete is False

    @pytest.mark.asyncio
    async def test_limitlist_failure_isolated_per_step(self):
        dp = _make_dp()
        dp.clear_cancel()
        with (
            patch("data.sync.concept_sync.AKShareConceptSyncStrategy") as mock_ak,
            patch("data.sync.concept_sync.LimitListSyncStrategy") as mock_limit,
            patch("data.data_processor._CONCEPT_SOURCE_RETRY_DELAY_SECONDS", 0.0),
        ):
            mock_ak.return_value.run = AsyncMock(return_value=self._ok_result())
            mock_limit.return_value.run = AsyncMock(side_effect=RuntimeError("limit boom"))
            result = await dp.run_concept_sync(task_id="t1", cancel_event=None)
        assert result.status == "failed"
        assert result.to_summary() == "akshare=success | limit_list=failed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("step", ["ak", "limit"])
    async def test_cancelled_error_propagates_not_swallowed(self, step):
        """R2：策略内 asyncio.CancelledError 必须原样传播，不得被异常隔离分支吞没"""
        dp = _make_dp()
        dp.clear_cancel()
        cancelled_err = asyncio.CancelledError()
        with (
            patch("data.sync.concept_sync.AKShareConceptSyncStrategy") as mock_ak,
            patch("data.sync.concept_sync.LimitListSyncStrategy") as mock_limit,
        ):
            if step == "ak":
                mock_ak.return_value.run = AsyncMock(side_effect=cancelled_err)
                mock_limit.return_value.run = AsyncMock(return_value=self._ok_result())
            else:
                mock_ak.return_value.run = AsyncMock(return_value=self._ok_result())
                mock_limit.return_value.run = AsyncMock(side_effect=cancelled_err)
            with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 契约仅验证 CancelledError 类型原样传播不被吞没，该异常无有意义属性可进一步 match
                await dp.run_concept_sync(task_id="t1", cancel_event=None)

    @pytest.mark.asyncio
    async def test_internal_cancel_event_skips_strategies(self):
        dp = _make_dp()
        dp._get_cancel_event().set()
        with (
            patch("data.sync.concept_sync.AKShareConceptSyncStrategy") as mock_ak,
            patch("data.sync.concept_sync.LimitListSyncStrategy") as mock_limit,
        ):
            result = await dp.run_concept_sync(task_id="t1", cancel_event=None)
        assert result.status == "cancelled"
        assert result.to_summary() == "akshare=cancelled | limit_list=cancelled"
        mock_ak.assert_not_called()
        mock_limit.assert_not_called()


class TestDataProcessorInitData:
    @pytest.mark.asyncio
    async def test_init_data(self):
        dp = _make_dp()
        dp.cache.init_db = AsyncMock()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        await dp.init_data()
        dp.cache.init_db.assert_called_once()


class TestDataProcessorNormalizeContextTradeDate:
    def test_none(self):
        assert DataProcessor._normalize_context_trade_date(None) is None

    def test_nan(self):
        assert DataProcessor._normalize_context_trade_date(float("nan")) is None

    def test_string(self):
        assert DataProcessor._normalize_context_trade_date("20240614") == "20240614"

    def test_datetime(self):
        dt = datetime.datetime(2024, 6, 14)
        assert DataProcessor._normalize_context_trade_date(dt) == "20240614"

    def test_date(self):
        d = datetime.date(2024, 6, 14)
        assert DataProcessor._normalize_context_trade_date(d) == "20240614"


class TestDataProcessorResolveScreeningTradeDate:
    def test_explicit_only(self):
        result = DataProcessor._resolve_screening_trade_date("20240614", None)
        assert result == "20240614"

    def test_from_data(self):
        df = pd.DataFrame({"trade_date": ["20240614"]})
        result = DataProcessor._resolve_screening_trade_date(None, df)
        assert result == "20240614"

    def test_both_match(self):
        df = pd.DataFrame({"trade_date": ["20240614"]})
        result = DataProcessor._resolve_screening_trade_date("20240614", df)
        assert result == "20240614"

    def test_mismatch(self):
        df = pd.DataFrame({"trade_date": ["20240615"]})
        with pytest.raises(RuntimeError, match="mismatch"):
            DataProcessor._resolve_screening_trade_date("20240614", df)

    def test_multiple_dates(self):
        df = pd.DataFrame({"trade_date": ["20240614", "20240615"]})
        with pytest.raises(RuntimeError, match="multiple"):
            DataProcessor._resolve_screening_trade_date(None, df)

    def test_no_date_available(self):
        with pytest.raises(RuntimeError, match="No analysis"):
            DataProcessor._resolve_screening_trade_date(None, None)


class TestDataProcessorPrepareMarketData:
    @pytest.mark.asyncio
    async def test_latest_not_today(self):
        dp = _make_dp()
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 13))
        with patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)):
            result = await dp.prepare_market_data()
            assert result == datetime.date(2024, 6, 13)

    @pytest.mark.asyncio
    async def test_latest_is_today_cached(self):
        dp = _make_dp()
        today = datetime.date(2024, 6, 14)
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=today)
        dp.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=today)
        with patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)):
            result = await dp.prepare_market_data()
            assert result == today

    @pytest.mark.asyncio
    async def test_calendar_unavailable_falls_back_to_today(self):
        """D7-3/MINOR-01: latest is None 时仅返回 today，不再内联触发同步。

        内联同步会绕过 daily_sync 去重键，与运行中的日更并发同步同一天。
        """
        dp = _make_dp()
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=None)
        dp.sync_daily_market_snapshot = AsyncMock()
        today = datetime.date(2024, 6, 14)
        with patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)):
            result = await dp.prepare_market_data()
        assert result == today
        dp.sync_daily_market_snapshot.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_today_not_synced_does_not_inline_sync(self):
        """D7-3/MINOR-01: 今天是最新交易日但本地行情尚未同步到今天时，只告警不同步。

        同步完整性由调度器水位线统一判定（夜间预测在未就绪时跳过），
        prepare_market_data 不得绕过 daily_sync 去重键并发同步同一天。
        """
        dp = _make_dp()
        today = datetime.date(2024, 6, 14)
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=today)
        dp.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 13))
        dp.sync_daily_market_snapshot = AsyncMock()
        with (
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
            patch("data.data_processor.logger.warning") as mock_warn,
        ):
            result = await dp.prepare_market_data()
        assert result == today
        dp.sync_daily_market_snapshot.assert_not_awaited()
        assert mock_warn.call_count == 1
        assert "inline sync removed" in mock_warn.call_args.args[0]


class TestDataProcessorGetStockHistory:
    @pytest.mark.asyncio
    async def test_with_end_date_string(self):
        dp = _make_dp()
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        dp.trade_calendar.get_trade_dates = AsyncMock(
            return_value=[datetime.date(2024, 1, 2), datetime.date(2024, 6, 14)]
        )
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        await dp.get_stock_history("000001.SZ", days=365, end_date="20240614")
        daily_call = dp.cache.quote_dao.get_daily_quotes.call_args
        assert daily_call.kwargs["ts_code"] == "000001.SZ"

    @pytest.mark.asyncio
    async def test_with_end_date_date(self):
        dp = _make_dp()
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        dp.trade_calendar.get_trade_dates = AsyncMock(
            return_value=[datetime.date(2024, 1, 2), datetime.date(2024, 6, 14)]
        )
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        await dp.get_stock_history("000001.SZ", end_date=datetime.date(2024, 6, 14))
        daily_call = dp.cache.quote_dao.get_daily_quotes.call_args
        assert daily_call.kwargs["ts_code"] == "000001.SZ"

    @pytest.mark.asyncio
    async def test_no_end_date(self):
        dp = _make_dp()
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        dp.trade_calendar.get_trade_dates = AsyncMock(
            return_value=[datetime.date(2024, 1, 2), datetime.date(2024, 6, 14)]
        )
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        with patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)):
            await dp.get_stock_history("000001.SZ")
            daily_call = dp.cache.quote_dao.get_daily_quotes.call_args
            assert daily_call.kwargs["ts_code"] == "000001.SZ"

    @pytest.mark.asyncio
    async def test_end_date_exception_fallback(self):
        dp = _make_dp()
        dp.trade_calendar.get_latest_trade_date = AsyncMock(side_effect=Exception("error"))
        dp.trade_calendar.get_trade_dates = AsyncMock(
            return_value=[datetime.date(2024, 1, 2), datetime.date(2024, 6, 14)]
        )
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        with patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)):
            await dp.get_stock_history("000001.SZ")
            daily_call = dp.cache.quote_dao.get_daily_quotes.call_args
            assert daily_call.kwargs["ts_code"] == "000001.SZ"

    @pytest.mark.asyncio
    async def test_latest_trade_date_none_falls_back_to_today(self):
        """覆盖 L984-989: latest_closed_trade_date is None 时 end = get_now().date()"""
        dp = _make_dp()
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=None)
        dp.trade_calendar.get_trade_dates = AsyncMock(
            return_value=[datetime.date(2024, 1, 2), datetime.date(2024, 6, 14)]
        )
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        with patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)):
            await dp.get_stock_history("000001.SZ")
        dp.cache.quote_dao.get_daily_quotes.assert_called_once_with(
            ts_code="000001.SZ",
            start_date=datetime.date(2024, 1, 2),
            end_date=datetime.date(2024, 6, 14),
        )


class TestDataProcessorRunDailyUpdate:
    @pytest.mark.asyncio
    async def test_run_daily_update(self):
        dp = _make_dp()
        dp.init_data = AsyncMock()
        dp.sync_daily_market_snapshot = AsyncMock(return_value=pd.DataFrame())
        dp.sync_comprehensive_fundamentals = AsyncMock(return_value=SyncResult())
        with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
            mock_instance = MagicMock()
            mock_instance.run_review = AsyncMock()
            mock_rm.return_value = mock_instance
            result = await dp.run_daily_update()
            dp.init_data.assert_called_once()
            # D1-2: run_daily_update 返回承载完整性的 SyncResult（且 is_complete 属性可用）
            # D1-4: 单日快照 = days_processed=1；rows_written 由 sync_daily_market_snapshot 透传策略填充
            assert isinstance(result, SyncResult)
            assert result.days_processed == 1
            assert result.is_complete is True

    @pytest.mark.asyncio
    async def test_run_daily_update_financial_cancelled_stops_review(self):
        """R02: 行情成功 + 财务取消 → 聚合 cancelled，停止后续复盘，且不推进完成水位。"""
        dp = _make_dp()
        dp.init_data = AsyncMock()
        dp.sync_daily_market_snapshot = AsyncMock(return_value=pd.DataFrame())
        dp.sync_comprehensive_fundamentals = AsyncMock(return_value=SyncResult(status=SyncStatus.CANCELLED.value))
        callback = MagicMock()
        with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
            result = await dp.run_daily_update(progress_callback=callback)
        # 取消后复盘阶段不得启动（ReviewManager 未构造）
        mock_rm.assert_not_called()
        assert result.status == SyncStatus.CANCELLED.value
        assert result.is_complete is False
        dp.sync_comprehensive_fundamentals.assert_awaited_once_with()
        # 进度仅到财务阶段（0.2/0.5），复盘阶段 0.8 未上报
        assert [c.args[0] for c in callback.call_args_list] == [0.2, 0.5]

    @pytest.mark.asyncio
    async def test_run_daily_update_financial_failed_propagates(self):
        """R02: 行情成功 + 财务失败 → 聚合 failed；无关键表也 is_complete=False，复盘仍执行。"""
        dp = _make_dp()
        dp.init_data = AsyncMock()
        dp.sync_daily_market_snapshot = AsyncMock(return_value=pd.DataFrame())
        dp.sync_comprehensive_fundamentals = AsyncMock(
            return_value=SyncResult(status=SyncStatus.FAILED.value, errors=["financial down"])
        )
        with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
            mock_instance = MagicMock()
            mock_instance.run_review = AsyncMock()
            mock_rm.return_value = mock_instance
            result = await dp.run_daily_update()
        mock_instance.run_review.assert_awaited_once()
        assert result.status == SyncStatus.FAILED.value
        assert result.is_complete is False
        assert result.errors == ["financial down"]
        assert result.failed_critical_tables == []

    @pytest.mark.asyncio
    async def test_run_daily_update_financial_partial_propagates(self):
        """R02: 财务 partial 传播到聚合终态；不合并财务计数（rows_written 保持行情语义）。"""
        dp = _make_dp()
        dp.init_data = AsyncMock()
        dp.sync_daily_market_snapshot = AsyncMock(return_value=pd.DataFrame())
        dp.sync_comprehensive_fundamentals = AsyncMock(
            return_value=SyncResult(status=SyncStatus.PARTIAL.value, added=9, rows_written=9)
        )
        with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
            mock_instance = MagicMock()
            mock_instance.run_review = AsyncMock()
            mock_rm.return_value = mock_instance
            result = await dp.run_daily_update()
        assert result.status == SyncStatus.PARTIAL.value
        assert result.is_complete is True
        assert result.rows_written == 0
        assert result.added == 0

    @pytest.mark.asyncio
    async def test_run_daily_update_market_cancelled_skips_financial_and_review(self):
        """R02: 行情阶段取消 → 不执行财务与复盘，聚合 cancelled 且 is_complete=False。"""
        dp = _make_dp()
        dp.init_data = AsyncMock()

        async def _market(sync_result=None):
            sync_result.status = SyncStatus.CANCELLED.value

        dp.sync_daily_market_snapshot = AsyncMock(side_effect=_market)
        dp.sync_comprehensive_fundamentals = AsyncMock()
        with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
            result = await dp.run_daily_update()
        dp.sync_comprehensive_fundamentals.assert_not_awaited()
        mock_rm.assert_not_called()
        assert result.status == SyncStatus.CANCELLED.value
        assert result.is_complete is False

    @pytest.mark.asyncio
    async def test_run_daily_update_market_partial_not_downgraded_by_financial_success(self):
        """R02: 终态单调升级——行情 partial 不被后续财务 success 降级为 success。"""
        dp = _make_dp()
        dp.init_data = AsyncMock()

        async def _market(sync_result=None):
            sync_result.status = SyncStatus.PARTIAL.value

        dp.sync_daily_market_snapshot = AsyncMock(side_effect=_market)
        dp.sync_comprehensive_fundamentals = AsyncMock(return_value=SyncResult())
        with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
            mock_instance = MagicMock()
            mock_instance.run_review = AsyncMock()
            mock_rm.return_value = mock_instance
            result = await dp.run_daily_update()
        assert result.status == SyncStatus.PARTIAL.value
        assert result.is_complete is True

    @pytest.mark.asyncio
    async def test_run_daily_update_passes_untradable_count(self):
        """MAJOR-02: run_review 后从 ReviewManager 读回 _untradable_count 透传到 SyncResult。"""
        dp = _make_dp()
        dp.init_data = AsyncMock()
        dp.sync_daily_market_snapshot = AsyncMock(return_value=pd.DataFrame())
        dp.sync_comprehensive_fundamentals = AsyncMock(return_value=SyncResult())
        with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
            mock_instance = MagicMock()
            mock_instance.run_review = AsyncMock()
            mock_instance._untradable_count = 7
            mock_rm.return_value = mock_instance
            result = await dp.run_daily_update()
            assert result.review_untradable_count == 7

    @pytest.mark.asyncio
    async def test_run_daily_update_untradable_count_non_int_guarded(self):
        """MAJOR-02: 替身返回非 int（MagicMock）时按 0 处理，避免污染观测字段。"""
        dp = _make_dp()
        dp.init_data = AsyncMock()
        dp.sync_daily_market_snapshot = AsyncMock(return_value=pd.DataFrame())
        dp.sync_comprehensive_fundamentals = AsyncMock(return_value=SyncResult())
        with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
            mock_instance = MagicMock()
            mock_instance.run_review = AsyncMock()
            mock_instance._untradable_count = MagicMock()
            mock_rm.return_value = mock_instance
            result = await dp.run_daily_update()
            assert result.review_untradable_count == 0

    @pytest.mark.asyncio
    async def test_run_daily_update_passthrough_sync_result(self):
        """D1-2: sync_daily_market_snapshot(sync_result=sr) 将 sr 透传给策略；不传则仍返回 DataFrame。"""
        dp = _make_dp()
        dp.trade_calendar = MagicMock()
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        dp.get_screening_data = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        hist = MagicMock()
        hist.sync_daily_market_snapshot = AsyncMock()
        dp.strategies = {"historical": hist}

        # 传入 sync_result → 透传给策略
        from data.sync.base import SyncResult

        sr = SyncResult()
        out_df = await dp.sync_daily_market_snapshot(sync_result=sr)
        hist.sync_daily_market_snapshot.assert_awaited_once_with(
            datetime.date(2024, 6, 14), force=False, sync_result=sr
        )
        # 公开返回契约仍为 screening DataFrame
        assert isinstance(out_df, pd.DataFrame)
        # 不传 sync_result → 策略收到 None，仍返回 DataFrame
        hist.sync_daily_market_snapshot.reset_mock()
        out_df2 = await dp.sync_daily_market_snapshot()
        hist.sync_daily_market_snapshot.assert_awaited_once_with(
            datetime.date(2024, 6, 14), force=False, sync_result=None
        )
        assert isinstance(out_df2, pd.DataFrame)

    @pytest.mark.asyncio
    async def test_calendar_unavailable_marks_critical_incomplete(self):
        """D1-2: 日历不可用时快照根本未执行，应标记 critical 失败以免调度器误写幂等键。"""
        dp = _make_dp()
        dp.trade_calendar = MagicMock()
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=None)
        dp.get_screening_data = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        hist = MagicMock()
        hist.sync_daily_market_snapshot = AsyncMock()
        dp.strategies = {"historical": hist}

        from data.sync.base import SyncResult

        sr = SyncResult()
        out_df = await dp.sync_daily_market_snapshot(sync_result=sr)
        # 快照未执行，策略不应被调用
        hist.sync_daily_market_snapshot.assert_not_awaited()
        assert sr.failed_critical_tables == ["daily_quotes", "daily_indicators"]
        assert sr.is_complete is False
        # 公开返回契约仍为 screening DataFrame
        assert isinstance(out_df, pd.DataFrame)

    @pytest.mark.asyncio
    async def test_with_callback(self):
        dp = _make_dp()
        dp.init_data = AsyncMock()
        dp.sync_daily_market_snapshot = AsyncMock(return_value=pd.DataFrame())
        dp.sync_comprehensive_fundamentals = AsyncMock(return_value=SyncResult())
        callback = MagicMock()
        with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
            mock_instance = MagicMock()
            mock_instance.run_review = AsyncMock()
            mock_rm.return_value = mock_instance
            await dp.run_daily_update(progress_callback=callback)
            assert callback.call_count >= 4


class TestDataProcessorPrepareScreeningContext:
    @pytest.mark.asyncio
    async def test_basic_context(self):
        dp = _make_dp()
        dp._quality_tier = 3
        dp.cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240614"],
                    "is_tradable": [True],
                }
            )
        )
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "is_tradable": [True]})
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context(trade_date="20240614")
        assert "screening_data" in result
        assert "_diagnostics" in result
        assert result["is_historical_as_of"] is True

    @pytest.mark.asyncio
    async def test_with_suspended_stocks(self):
        dp = _make_dp()
        dp._quality_tier = 3
        # DS-05: screening_data 由 fundamental_screening_data 派生，mock 源统一在 fundamental。
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240614", "20240614"],
                    "is_tradable": [True, False],
                }
            )
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context(trade_date="20240614")
        assert len(result["screening_data"]) == 1

    @pytest.mark.asyncio
    async def test_no_quality_tier(self):
        dp = _make_dp()
        dp._quality_tier = None
        dp._assign_basic_tier = AsyncMock()
        dp.cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240614"],
                    "is_tradable": [True],
                }
            )
        )
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        await dp.prepare_screening_context(trade_date="20240614")
        dp._assign_basic_tier.assert_called_once()

    @pytest.mark.asyncio
    async def test_exclude_st_true_filters_st_rows(self):
        """DS-02: exclude_st=True 时按 is_st 列剔除风险警示股，并记录 st_excluded 诊断。"""
        dp = _make_dp()
        dp._quality_tier = 3
        # DS-05: screening_data 由 fundamental_screening_data 派生，mock 源统一在 fundamental。
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "trade_date": ["20240614", "20240614", "20240614"],
                    "is_tradable": [True, True, True],
                    "is_st": [False, True, False],
                }
            )
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context(trade_date="20240614", exclude_st=True)
        assert len(result["screening_data"]) == 2
        assert result["_diagnostics"].get("st_excluded") == 1

    @pytest.mark.asyncio
    async def test_exclude_st_fills_unknown_from_current_snapshot(self):
        """D12-002/D3-03: 实盘（不传 trade_date）is_st 未知时用当前快照名称补齐，实盘口径不变。"""
        dp = _make_dp()
        dp._quality_tier = 3
        # 实盘入口不传 trade_date：交易日历给出最新收盘日，即当前快照 as-of。
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        # DS-05: screening_data 由 fundamental_screening_data 派生，mock 源统一在 fundamental。
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240614", "20240614"],
                    "is_tradable": [True, True],
                    "is_st": [None, None],
                    "st_name_source": ["current_snapshot", "current_snapshot"],
                    "is_st_current_snapshot": [True, False],
                }
            )
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context(exclude_st=True)
        assert list(result["screening_data"]["ts_code"]) == ["000002.SZ"]
        assert result["_diagnostics"].get("st_excluded") == 1
        assert result["_diagnostics"].get("st_snapshot_backfilled") == 2
        assert result["_diagnostics"].get("is_snapshot_as_of") is True
        assert result["is_historical_as_of"] is False

    @pytest.mark.asyncio
    async def test_fundamental_data_is_st_backfilled_on_live_snapshot(self):
        """D3-03: 实盘快照日 fundamental_screening_data 的 is_st 也须补齐（基本面策略消费面）。"""
        dp = _make_dp()
        dp._quality_tier = 3
        dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "trade_date": ["20240614", "20240614", "20240614"],
                    "is_tradable": [True, True, True],
                    "close": [10.0, 11.0, 12.0],
                    "is_st": [None, None, False],
                    "is_st_current_snapshot": [True, False, False],
                }
            )
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context()
        fundamental = result["fundamental_screening_data"]
        assert fundamental["is_st"].tolist() == [True, False, False]
        assert str(fundamental["is_st"].dtype) == "boolean"
        assert list(result["screening_data"]["ts_code"]) == ["000002.SZ", "000003.SZ"]
        assert result["_diagnostics"].get("st_snapshot_backfilled") == 2
        assert result["_diagnostics"].get("st_unknown_rows") == 0

    @pytest.mark.asyncio
    async def test_historical_trade_date_keeps_unknown_st_without_snapshot(self, caplog):
        """D3-03/R24: 显式历史 as-of 不得用当前快照冒充，未知 ST 保留 NULL 并告警。"""
        dp = _make_dp()
        dp._quality_tier = 3
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240614", "20240614"],
                    "is_tradable": [True, True],
                    "close": [10.0, 11.0],
                    "is_st": [None, False],
                    "is_st_current_snapshot": [True, False],
                }
            )
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        with caplog.at_level(logging.WARNING, logger="data.data_processor"):
            result = await dp.prepare_screening_context(trade_date="20240614")
        # 历史日：未知行不按当前快照补成 True，也不剔除；已知 False 行保留。
        assert list(result["screening_data"]["ts_code"]) == ["000001.SZ", "000002.SZ"]
        assert pd.isna(result["fundamental_screening_data"]["is_st"].iloc[0])
        assert result["_diagnostics"].get("st_unknown_rows") == 1
        assert result["_diagnostics"].get("is_snapshot_as_of") is False
        assert "st_snapshot_backfilled" not in result["_diagnostics"]
        assert "current snapshot is NOT used to backfill" in caplog.text

    @pytest.mark.asyncio
    async def test_exclude_st_false_keeps_st_rows(self):
        """DS-02: exclude_st=False 时保留 ST 行（用户关闭排除）。"""
        dp = _make_dp()
        dp._quality_tier = 3
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": ["20240614", "20240614"],
                "is_tradable": [True, True],
                "is_st": [False, True],
            }
        )
        # DS-05: screening_data 由 fundamental_screening_data 派生，mock 源统一在 fundamental。
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=df)
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context(trade_date="20240614", exclude_st=False)
        assert len(result["screening_data"]) == 2

    @pytest.mark.asyncio
    async def test_exclude_st_default_true_without_is_st_column(self):
        """DS-02: 无 is_st 列时 ST 排除静默跳过（保底不剔除），不崩溃。"""
        dp = _make_dp()
        dp._quality_tier = 3
        # DS-05: screening_data 由 fundamental_screening_data 派生，mock 源统一在 fundamental。
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"], "is_tradable": [True]})
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context(trade_date="20240614")
        assert len(result["screening_data"]) == 1

    @pytest.mark.asyncio
    async def test_delisting_rows_filtered_with_diagnostic(self):
        """review09-24-dim01-major01: is_delisting 为 True 的退市整理期股票须被排除并记录诊断。"""
        dp = _make_dp()
        dp._quality_tier = 3
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "trade_date": ["20240614", "20240614", "20240614"],
                    "is_tradable": [True, True, True],
                    "is_st": [False, False, False],
                    "is_delisting": [False, True, True],
                }
            )
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context(trade_date="20240614")
        assert list(result["screening_data"]["ts_code"]) == ["000001.SZ"]
        assert result["_diagnostics"].get("delisting_excluded") == 2

    @pytest.mark.asyncio
    async def test_delisting_filter_combined_with_st(self):
        """退市整理期过滤独立于 ST 过滤：两列各自剔除，诊断分别计数。"""
        dp = _make_dp()
        dp._quality_tier = 3
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "trade_date": ["20240614", "20240614", "20240614"],
                    "is_tradable": [True, True, True],
                    "is_st": [True, False, False],
                    "is_delisting": [False, True, False],
                }
            )
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context(trade_date="20240614")
        assert list(result["screening_data"]["ts_code"]) == ["000003.SZ"]
        assert result["_diagnostics"].get("st_excluded") == 1
        assert result["_diagnostics"].get("delisting_excluded") == 1

    @pytest.mark.asyncio
    async def test_delisting_excluded_even_when_exclude_st_disabled(self):
        """退市排除无条件生效：exclude_st=False 时 ST 行保留，但退市股仍被剔除。"""
        dp = _make_dp()
        dp._quality_tier = 3
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "trade_date": ["20240614", "20240614", "20240614"],
                    "is_tradable": [True, True, True],
                    "is_st": [True, False, False],
                    "is_delisting": [False, True, False],
                }
            )
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context(trade_date="20240614", exclude_st=False)
        # ST 行（000001.SZ）保留，退市行（000002.SZ）被无条件剔除
        assert list(result["screening_data"]["ts_code"]) == ["000001.SZ", "000003.SZ"]
        assert "st_excluded" not in result["_diagnostics"]
        assert result["_diagnostics"].get("delisting_excluded") == 1

    @pytest.mark.asyncio
    async def test_delisting_column_missing_logs_warning(self, caplog):
        """列缺失路径：不抛错、不排除，并产生告警日志（保底回退不剔除）。"""
        import logging

        dp = _make_dp()
        dp._quality_tier = 3
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240614"],
                    "is_tradable": [True],
                }
            )
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        with caplog.at_level(logging.WARNING, logger="data.data_processor"):
            result = await dp.prepare_screening_context(trade_date="20240614")
        assert len(result["screening_data"]) == 1
        assert "delisting_excluded" not in result["_diagnostics"]
        assert "is_delisting column missing" in caplog.text

    @pytest.mark.asyncio
    async def test_fundamental_data_not_filtered_by_delisting(self):
        """fundamental_screening_data 不受退市过滤影响（与 ST 处理保持一致）。"""
        dp = _make_dp()
        dp._quality_tier = 3
        dp.cache.screener_dao.get_fundamental_screening_data = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "trade_date": ["20240614", "20240614"],
                    "is_tradable": [True, True],
                    "is_st": [False, False],
                    "is_delisting": [False, True],
                }
            )
        )
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=None)
        dp.cache.market_dao.get_moneyflow_hsgt = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=None)
        dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=None)
        result = await dp.prepare_screening_context(trade_date="20240614")
        assert len(result["screening_data"]) == 1
        assert len(result["fundamental_screening_data"]) == 2

    @pytest.mark.asyncio
    async def test_get_strategy_data_passes_exclude_st(self):
        """DS-02: get_strategy_data 透传 exclude_st 关键字到 prepare_screening_context。"""
        dp = _make_dp()
        dp.prepare_screening_context = AsyncMock(return_value={})
        await dp.get_strategy_data(trade_date="20240614", exclude_st=False)
        dp.prepare_screening_context.assert_awaited_once_with(trade_date="20240614", exclude_st=False)
        await dp.get_strategy_data(trade_date="20240614")
        dp.prepare_screening_context.assert_awaited_with(trade_date="20240614", exclude_st=True)

    @pytest.mark.asyncio
    async def test_get_screening_data_signature_unchanged(self):
        """DS-02: get_screening_data 透传方法不加参、不过滤 is_st（回测需完整含 ST 数据）。"""
        dp = _make_dp()
        dp.cache.screener_dao.get_screening_data = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "is_st": [True]})
        )
        result = await dp.get_screening_data("20240614")
        dp.cache.screener_dao.get_screening_data.assert_called_once_with("20240614")
        assert len(result) == 1  # 含 ST 行，未被过滤


class TestDataProcessorInitializeSystem:
    @pytest.mark.asyncio
    async def test_quick_mode(self):
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch(
                "data.data_processor.get_now",
                return_value=datetime.datetime(2024, 6, 14),
            ),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(quick=True)
            assert result is not None

    @pytest.mark.asyncio
    async def test_macro_failed_blocks_init_completion(self):
        """D03-12：macro 失败必须进入 degraded_steps，不得上报初始化完成（R21）。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(
            return_value=SyncResult(status=SyncStatus.FAILED.value, errors=["Macro Monthly: boom"])
        )
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            assert await dp.initialize_system(quick=True) is None

    @pytest.mark.asyncio
    async def test_macro_partial_with_errors_blocks_init_completion(self):
        """D03-12：macro 非权限 partial（errors 非空）同样计入降级，不报完成。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(
            return_value=SyncResult(status=SyncStatus.PARTIAL.value, errors=["Shibor LPR: timeout"])
        )
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            assert await dp.initialize_system(quick=True) is None

    @pytest.mark.asyncio
    async def test_macro_permission_only_partial_does_not_block_init(self):
        """D03-12：macro 权限不可用是可见降级（warnings-only partial），不阻断初始化。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(
            return_value=SyncResult(
                status=SyncStatus.PARTIAL.value,
                warnings=["Macro Monthly: skipped (Tushare permission denied)"],
            )
        )
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            assert await dp.initialize_system(quick=True) == {"tier": 3}

    @pytest.mark.asyncio
    async def test_macro_partial_without_detail_blocks_init_completion(self):
        """D03-12：macro partial 但既无 errors 也无 warnings（明细缺失）同样计入降级。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=SyncResult(status=SyncStatus.PARTIAL.value))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            assert await dp.initialize_system(quick=True) is None

    @pytest.mark.asyncio
    async def test_reports_progress_messages(self):
        """D7: initialize_system 成功路径经 progress_callback 上报 Message(key)（直透/缺省生成/完成）。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        progress: list = []
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch(
                "data.data_processor.get_now",
                return_value=datetime.datetime(2024, 6, 14),
            ),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(
                quick=True,
                progress_callback=lambda c, t, m: progress.append((c, t, m)),
            )
            assert result is not None

        # report_step 缺省生成 Message（无 sub_msg）与直透 Message（同步子进度）均生效
        assert any(m.key == "init_step_1" for c, t, m in progress)
        assert any(m.key == "init_sync_concepts" for c, t, m in progress)
        # 完成上报 init_step_complete（非 init_step_N）
        assert any(m.key == "init_step_complete" for c, t, m in progress)
        # D7: 全部消息均为 Message 而非已翻译字符串
        assert all(isinstance(m, Message) for c, t, m in progress)
        # 加权进度单调上升到 100
        values = [c for c, t, m in progress]
        assert values == sorted(values)
        assert values[-1] == 100

    @pytest.mark.asyncio
    async def test_stock_basic_returns_zero(self):
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=0)
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            result = await dp.initialize_system()
            assert result is None

    @pytest.mark.asyncio
    async def test_calendar_fails(self):
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=False)
        dp.strategies["historical"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch(
                "data.data_processor.get_now",
                return_value=datetime.datetime(2024, 6, 14),
            ),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system()
            assert result is None
            # RS-F02: Step 2 日历未持久化时必须在进入 Step 3 历史同步前中止
            dp.strategies["historical"].run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_full_mode(self):
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["historical"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["financial"].run = AsyncMock(return_value=MagicMock(status="completed", added=10))
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch(
                "data.data_processor.get_now",
                return_value=datetime.datetime(2024, 6, 14),
            ),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system()
            assert result is not None

    @pytest.mark.asyncio
    async def test_historical_failed(self):
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["historical"].run = AsyncMock(return_value=MagicMock(status="failed", errors=["err"]))
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch(
                "data.data_processor.get_now",
                return_value=datetime.datetime(2024, 6, 14),
            ),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system()
            assert result is None

    @pytest.mark.asyncio
    async def test_financial_failed(self):
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["historical"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["financial"].run = AsyncMock(return_value=MagicMock(status="failed", errors=["err"]))
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch(
                "data.data_processor.get_now",
                return_value=datetime.datetime(2024, 6, 14),
            ),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system()
            assert result is None

    @pytest.mark.asyncio
    async def test_historical_cancelled_not_reported_complete(self):
        """UIR-F14-006: 历史同步被判定 cancelled 时不得继续上报 init_step_complete。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["historical"].run = AsyncMock(return_value=MagicMock(status="cancelled", errors=[]))
        dp.strategies["financial"].run = AsyncMock(return_value=MagicMock(status="completed", added=10))
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        progress: list = []
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(
                progress_callback=lambda c, t, m: progress.append((c, t, m)),
            )

        assert result is None
        assert not any(m.key == "init_step_complete" for c, t, m in progress)
        dp.strategies["financial"].run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_partial_sync_not_reported_complete(self):
        """UIR-F14-006: partial 表示部分关键表未就绪，最终不得伪装为完整完成（R21），
        但仍继续后续步骤以尽量补齐数据。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["historical"].run = AsyncMock(
            return_value=MagicMock(status="partial", errors=[], warnings=["20240614: gap"]),
        )
        dp.strategies["financial"].run = AsyncMock(return_value=MagicMock(status="completed", added=10))
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        progress: list = []
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(
                progress_callback=lambda c, t, m: progress.append((c, t, m)),
            )

        assert result is None
        assert not any(m.key == "init_step_complete" for c, t, m in progress)
        # 后续步骤仍执行（尽量补齐），仅终态不报完成
        dp.strategies["financial"].run.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cancelled_after_step1(self):
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.clear_cancel()
        dp._get_cancel_event().set()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            result = await dp.initialize_system()
            assert result is None

    @pytest.mark.asyncio
    async def test_unexpected_exception_reraised(self):
        """覆盖 L963-971: except Exception as e: ... raise（异常向上传播）"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["historical"].run = AsyncMock(side_effect=RuntimeError("unexpected"))
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            with pytest.raises(RuntimeError, match="unexpected"):
                await dp.initialize_system()

    @pytest.mark.asyncio
    async def test_init_db_called_before_sync_stock_basic(self):
        """P1 时序修复：initialize_system 须在 sync_stock_basic 之前 await cache.init_db()。"""
        dp = _make_dp()
        call_order = []

        def _idb():
            call_order.append("init_db")

        def _ssb():
            call_order.append("sync_stock_basic")
            return 5

        dp.cache.init_db = AsyncMock(side_effect=_idb)
        dp.sync_stock_basic = AsyncMock(side_effect=_ssb)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(quick=True)
            assert result is not None
        assert call_order.index("init_db") < call_order.index("sync_stock_basic")

    @pytest.mark.asyncio
    async def test_base_dimensions_synced_after_stock_basic_with_fixed_samples(self):
        """UIR-F14-002：Given 空库且接口合法，When 完整初始化，
        Then stock_basic 之后两策略各执行一次，三表按固定样本 UPSERT。"""
        from data.sync.name_change import NameChangeSyncStrategy
        from data.sync.sw_industry import SwIndustrySyncStrategy

        dp = _make_dp()
        call_order: list[str] = []

        async def _stock_basic():
            call_order.append("stock_basic")
            return 5

        dp.sync_stock_basic = AsyncMock(side_effect=_stock_basic)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["historical"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["financial"].run = AsyncMock(return_value=MagicMock(status="completed", added=10))
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})

        classify_df = pd.DataFrame(
            {
                "index_code": ["801010.SI", "801020.SI", "850531.SI"],
                "index_name": ["农林牧渔", "基础化工", "养殖业"],
                "sw_level": ["L1", "L2", "L3"],
            }
        )
        member_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "600519.SH"],
                "l3_code": ["850531.SI", "850531.SI"],
                "l1_code": ["110000", "110000"],
                "l2_code": ["110100", "110100"],
                "l2_name": ["种植业", "种植业"],
                "in_date": ["2020-01-01", "2021-06-30"],
                "name": ["平安银行", "贵州茅台"],
            }
        )
        name_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "600519.SH"],
                "name": ["平安银行", "贵州茅台"],
                "start_date": ["2010-01-01", "2001-08-27"],
                "end_date": [None, None],
                "ann_date": ["2010-06-29", "2001-08-27"],
                "change_reason": ["", ""],
            }
        )

        async def _classify(level, src=None):
            # 3 个 level 依次调用，仅首个记录执行顺序；按 level 返回对应分类行
            if not call_order or call_order[-1] != "sw_industry":
                call_order.append("sw_industry")
            return classify_df[classify_df["sw_level"] == level]

        async def _namechange():
            call_order.append("name_change")
            return name_df

        dp.context.api.get_index_classify = AsyncMock(side_effect=_classify)
        dp.context.api.get_index_member_all = AsyncMock(return_value=member_df)
        dp.context.api.get_namechange = AsyncMock(side_effect=_namechange)
        dp.cache.sw_industry_classify_dao.save_sw_industry_classify = AsyncMock(return_value=3)
        dp.cache.sw_industry_member_dao.save_sw_industry_member = AsyncMock(return_value=2)
        dp.cache.stock_name_history_dao.save_stock_name_history = AsyncMock(return_value=2)
        dp.cache.sync_dao.update_sync_status = AsyncMock(return_value=None)

        dp.strategies["sw_industry"] = SwIndustrySyncStrategy(dp.context)
        dp.strategies["name_change"] = NameChangeSyncStrategy(dp.context)
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system()

        assert result == {"tier": 3}
        assert call_order == ["stock_basic", "sw_industry", "name_change"]
        # 两策略各执行一次（行业：3 个 level + 1 个 L3 成分；名称变更：1 次全量拉取）
        assert dp.context.api.get_index_classify.await_count == 3
        assert dp.context.api.get_namechange.await_count == 1

        classify_saved = dp.cache.sw_industry_classify_dao.save_sw_industry_classify.await_args.args[0]
        assert sorted(classify_saved["index_code"].tolist()) == ["801010.SI", "801020.SI", "850531.SI"]
        assert sorted(classify_saved["sw_level"].tolist()) == ["L1", "L2", "L3"]

        member_saved = dp.cache.sw_industry_member_dao.save_sw_industry_member.await_args.args[0]
        assert member_saved["ts_code"].tolist() == ["000001.SZ", "600519.SH"]
        assert member_saved["in_date"].tolist() == ["2020-01-01", "2021-06-30"]

        name_saved = dp.cache.stock_name_history_dao.save_stock_name_history.await_args.args[0]
        assert name_saved["ts_code"].tolist() == ["000001.SZ", "600519.SH"]
        assert name_saved["start_date"].tolist() == ["2010-01-01", "2001-08-27"]

    @pytest.mark.asyncio
    async def test_quick_mode_also_syncs_base_dimensions(self):
        """UIR-F14-002：quick 模式显式执行基础维度同步（断言各一次）。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(quick=True)

        assert result == {"tier": 3}
        dp.strategies["sw_industry"].run.assert_awaited_once()
        dp.strategies["name_change"].run.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_base_dimension_permission_denied_degrades_visibly(self):
        """UIR-F14-002：权限不足 → sync_status 记 skipped_permission、终态不报完成（R21），
        但继续后续步骤。"""
        from data.external.tushare_client import TushareAPIPermissionError
        from data.sync.name_change import NameChangeSyncStrategy
        from data.sync.sw_industry import SwIndustrySyncStrategy

        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.context.api.get_index_classify = AsyncMock(
            side_effect=TushareAPIPermissionError("index_classify", "no permission"),
        )
        dp.context.api.get_namechange = AsyncMock(
            side_effect=TushareAPIPermissionError("namechange", "no permission"),
        )
        dp.cache.sync_dao.update_sync_status = AsyncMock(return_value=None)
        dp.strategies["sw_industry"] = SwIndustrySyncStrategy(dp.context)
        dp.strategies["name_change"] = NameChangeSyncStrategy(dp.context)
        dp.clear_cancel()
        progress: list = []
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(
                quick=True,
                progress_callback=lambda c, t, m: progress.append((c, t, m)),
            )

        assert result is None
        assert not any(m.key == "init_step_complete" for c, t, m in progress)
        skipped_tables = {
            call.args[0]
            for call in dp.cache.sync_dao.update_sync_status.await_args_list
            if call.kwargs.get("status") == "skipped_permission"
        }
        assert skipped_tables == {"sw_industry_classify", "stock_name_history"}
        # 降级不中断后续步骤（健康检查仍执行，尽量补齐数据）
        dp.check_data_health.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_base_dimension_partial_continues_but_not_complete(self):
        """UIR-F14-002：申万行业部分失败（partial）不中断名称变更同步，
        但终态不得上报完成（R21）。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["sw_industry"].run = AsyncMock(
            return_value=SyncResult(status="partial", errors=["member l3_code=850531.SI: timeout"]),
        )
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        progress: list = []
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(
                quick=True,
                progress_callback=lambda c, t, m: progress.append((c, t, m)),
            )

        assert result is None
        assert not any(m.key == "init_step_complete" for c, t, m in progress)
        dp.strategies["name_change"].run.assert_awaited_once()
        dp.check_data_health.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_base_dimension_cancel_aborts_before_name_change(self):
        """UIR-F14-002：基础维度同步中取消 → 立即返回 None，不继续后续策略。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.clear_cancel()

        async def _cancel_during_sw():
            dp._get_cancel_event().set()
            return SyncResult()

        dp.strategies["sw_industry"].run = AsyncMock(side_effect=_cancel_during_sw)
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            result = await dp.initialize_system()

        assert result is None
        dp.strategies["name_change"].run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_base_dimension_failure_can_be_reentered_idempotently(self):
        """UIR-F14-002：失败后重入同一初始化路径仍执行两策略（UPSERT 幂等补填）。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=MagicMock(status="completed"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            first = await dp.initialize_system(quick=True)
            second = await dp.initialize_system(quick=True)

        assert first == {"tier": 3}
        assert second == {"tier": 3}
        assert dp.strategies["sw_industry"].run.await_count == 2
        assert dp.strategies["name_change"].run.await_count == 2

    @pytest.mark.asyncio
    async def test_holder_partial_marks_init_degraded(self):
        """D05-F05：holder partial（少量表失败）不得让初始化假报完整成功。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=SyncResult())
        dp.strategies["holder"].run = AsyncMock(
            return_value=SyncResult(
                status="partial",
                errors=["stk_holdernumber period=20240331"],
            )
        )
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        progress: list = []
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(
                quick=True,
                progress_callback=lambda c, t, m: progress.append((c, t, m)),
            )

        assert result is None
        assert not any(m.key == "init_step_complete" for _, _, m in progress)
        dp.check_data_health.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_holder_errors_with_success_status_marks_init_degraded(self):
        """D05-F05：即使 status 未显式 partial，errors 缺口也必须被消费。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=SyncResult())
        dp.strategies["holder"].run = AsyncMock(
            return_value=SyncResult(errors=["pledge_stat"]),
        )
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(quick=True)

        assert result is None

    @pytest.mark.asyncio
    async def test_holder_cancelled_marks_init_not_complete(self):
        """D05-F05：holder 主动取消同样不得上报完整成功。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=SyncResult())
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult(status="cancelled"))
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(quick=True)

        assert result is None

    @pytest.mark.asyncio
    async def test_holder_permission_only_degrades_visibly_without_failing_init(self):
        """D2-03：holder 权限跳过（warnings-only partial）保留可见告警但不阻断初始化。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=SyncResult())
        dp.strategies["holder"].run = AsyncMock(
            return_value=SyncResult(
                status="partial",
                warnings=["top10_holders period=20240331: skipped (Tushare permission denied)"],
            )
        )
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        progress: list = []
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(
                quick=True,
                progress_callback=lambda c, t, m: progress.append((c, t, m)),
            )

        # 权限受限表不应把整个初始化判为失败（其他已完成的表保持可用）
        assert result == {"tier": 3}
        dp.check_data_health.assert_awaited_once()
        assert any(m.key == "init_step_complete" for _, _, m in progress)

    @pytest.mark.asyncio
    async def test_holder_permission_with_real_errors_still_degrades(self):
        """D2-03：混合真实错误时仍按失败降级（不得借权限告警绕过）。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=SyncResult())
        dp.strategies["holder"].run = AsyncMock(
            return_value=SyncResult(
                status="partial",
                errors=["pledge_stat"],
                warnings=["top10_holders period=20240331: skipped (Tushare permission denied)"],
            )
        )
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        dp.clear_cancel()
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(quick=True)

        assert result is None

    @pytest.mark.asyncio
    async def test_initialize_injects_per_run_cancel_event_and_restores(self):
        """D2-08：初始化每轮向 context 注入共享轮次取消事件，结束后还原宿主原值。"""
        dp = _make_dp()
        previous_event = MagicMock()
        dp.context.cancel_event = previous_event
        captured: dict = {}

        async def _concepts():
            captured["event"] = dp.context.cancel_event
            return 3

        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(side_effect=_concepts)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=SyncResult())
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(quick=True)

        assert result == {"tier": 3}
        assert isinstance(captured["event"], asyncio.Event)
        assert captured["event"].is_set() is False
        # 轮次结束后还原宿主原事件，避免污染后续操作
        assert dp.context.cancel_event is previous_event

    @pytest.mark.asyncio
    async def test_cancel_requested_after_concepts_skips_dimensions(self):
        """D2-08：concepts 阶段收到取消（正常返回 0）后不得继续启动基础维度/后续阶段。"""
        dp = _make_dp()
        injected: dict = {}

        async def _concepts_then_cancel():
            injected["event"] = dp.context.cancel_event
            await dp.request_cancel()
            return 0

        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(side_effect=_concepts_then_cancel)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            result = await dp.initialize_system()

        assert result is None
        # request_cancel 同步置位宿主注入的轮次事件
        assert injected["event"].is_set() is True
        dp.strategies["sw_industry"].run.assert_not_awaited()
        dp.strategies["name_change"].run.assert_not_awaited()
        dp.trade_calendar.ensure_calendar_range.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_macro_cancelled_aborts_before_holder(self):
        """D2-08：macro 返回 cancelled 时不得继续启动 holder，也不上报完成。"""
        dp = _make_dp()
        dp.sync_stock_basic = AsyncMock(return_value=5)
        dp.sync_concepts = AsyncMock(return_value=3)
        dp.trade_calendar.ensure_calendar_range = AsyncMock(return_value=True)
        dp.strategies["macro"].run = AsyncMock(return_value=SyncResult(status="cancelled"))
        dp.strategies["holder"].run = AsyncMock(return_value=SyncResult())
        dp.check_data_health = AsyncMock(return_value={"tier": 3})
        progress: list = []
        with (
            patch("data.data_dictionary.validate_schema_definitions"),
            patch("data.data_processor.I18n") as mock_i18n,
            patch("data.data_processor.ConfigHandler") as mock_ch,
            patch("data.data_processor.get_now", return_value=datetime.datetime(2024, 6, 14)),
        ):
            mock_i18n.get.side_effect = lambda k, **kw: k
            mock_ch.get_init_history_years.return_value = 1
            result = await dp.initialize_system(
                quick=True,
                progress_callback=lambda c, t, m: progress.append((c, t, m)),
            )

        assert result is None
        dp.strategies["holder"].run.assert_not_awaited()
        dp.check_data_health.assert_not_awaited()
        assert not any(m.key == "init_step_complete" for _, _, m in progress)

    def test_base_dimension_strategies_bind_cache_registered_daos(self):
        """UIR-F14-002：DAO 取自 CacheManager 注册实例（引擎重建时 sync_engines 可同步），
        不得自建（R13/R5 同一路径）。"""
        dp = _make_dp()
        assert dp.strategies["sw_industry"].classify_dao is dp.cache.sw_industry_classify_dao
        assert dp.strategies["sw_industry"].member_dao is dp.cache.sw_industry_member_dao
        assert dp.strategies["name_change"].dao is dp.cache.stock_name_history_dao


class TestDataProcessorCancelControl:
    def test_is_cancelled_default(self):
        proc = DataProcessor.__new__(DataProcessor)
        proc._cancel_event = None
        with patch("data.data_processor.get_loop_local") as mock_gll:
            mock_evt = MagicMock()
            mock_evt.is_set.return_value = False
            mock_gll.return_value = mock_evt
            assert proc.is_cancelled() is False

    def test_clear_cancel(self):
        proc = DataProcessor.__new__(DataProcessor)
        proc._cancel_event = None
        # FIND-R3-001: clear_cancel 访问 self.context.cancel_event（FIND-R1-004 修复），
        # __new__ 绕过 __init__ 需补 context 属性避免 AttributeError
        proc.context = MagicMock()
        proc.context.cancel_event = None
        with patch("data.data_processor.get_loop_local") as mock_gll:
            mock_evt = MagicMock()
            mock_gll.return_value = mock_evt
            proc.clear_cancel()
            mock_evt.clear.assert_called_once()


class TestDataProcessorCancelEvent:
    @pytest.mark.asyncio
    @patch("data.data_processor.TushareClient")
    @patch("data.data_processor.CacheManager")
    @patch("data.data_processor.TradeCalendarService")
    @patch("data.data_processor.ConfigHandler")
    async def test_get_cancel_event(self, mock_ch, mock_tc, mock_cache, mock_api):
        mock_ch.get_token.return_value = "test-token"
        dp = DataProcessor()
        evt = dp._get_cancel_event()
        assert evt is not None

    @pytest.mark.asyncio
    @patch("data.data_processor.TushareClient")
    @patch("data.data_processor.CacheManager")
    @patch("data.data_processor.TradeCalendarService")
    @patch("data.data_processor.ConfigHandler")
    async def test_is_cancelled_initially_false(self, mock_ch, mock_tc, mock_cache, mock_api):
        mock_ch.get_token.return_value = "test-token"
        dp = DataProcessor()
        assert dp.is_cancelled() is False


class TestDataProcessorClearCancel:
    @pytest.mark.asyncio
    @patch("data.data_processor.TushareClient")
    @patch("data.data_processor.CacheManager")
    @patch("data.data_processor.TradeCalendarService")
    @patch("data.data_processor.ConfigHandler")
    async def test_clear_cancel(self, mock_ch, mock_tc, mock_cache, mock_api):
        mock_ch.get_token.return_value = "test-token"
        dp = DataProcessor()
        dp._get_cancel_event().set()
        dp.clear_cancel()
        assert dp.is_cancelled() is False

    @pytest.mark.asyncio
    async def test_clear_cancel_propagates_to_context_cancel_event(self):
        """FIND-R1-006: A4 修复 — clear_cancel 传播到 context.cancel_event（覆盖 L180）。"""
        dp = _make_dp()
        # 注入 mock context.cancel_event（模拟 run_concept_sync DI）
        mock_cancel_event = MagicMock()
        dp.context.cancel_event = mock_cancel_event
        dp._get_cancel_event().set()
        dp.clear_cancel()
        assert dp.is_cancelled() is False
        mock_cancel_event.clear.assert_called_once_with()


class TestDataProcessorGetFundamentalScreeningData:
    @pytest.mark.asyncio
    async def test_delegates_to_cache(self):
        proc = DataProcessor.__new__(DataProcessor)
        proc.cache = MagicMock()
        proc.cache.screener_dao.get_fundamental_screening_data = AsyncMock(return_value=pd.DataFrame())
        await proc.get_fundamental_screening_data("20240614")
        proc.cache.screener_dao.get_fundamental_screening_data.assert_called_once_with("20240614")


class TestDataProcessorGetScreeningData:
    @pytest.mark.asyncio
    async def test_delegates_to_cache(self):
        proc = DataProcessor.__new__(DataProcessor)
        proc.cache = MagicMock()
        proc.cache.screener_dao.get_screening_data = AsyncMock(return_value=pd.DataFrame())
        await proc.get_screening_data("20240614")
        proc.cache.screener_dao.get_screening_data.assert_called_once_with("20240614")


class TestDataProcessorInit:
    @patch("data.data_processor.CacheManager")
    @patch("data.data_processor.TushareClient")
    @patch("data.data_processor.ConfigHandler")
    def test_init_sets_token(self, mock_ch, mock_tc, mock_cm):
        mock_ch.get_token.return_value = "test_token"
        dp = DataProcessor()
        assert dp._current_token == "test_token"

    @patch("data.data_processor.CacheManager")
    @patch("data.data_processor.TushareClient")
    @patch("data.data_processor.ConfigHandler")
    def test_init_creates_api(self, mock_ch, mock_tc, mock_cm):
        mock_ch.get_token.return_value = "test_token"
        DataProcessor()
        mock_tc.assert_called_once_with(token="test_token")


class TestDataProcessorRequestCancel:
    @pytest.mark.asyncio
    @patch("data.data_processor.TushareClient")
    @patch("data.data_processor.CacheManager")
    @patch("data.data_processor.TradeCalendarService")
    @patch("data.data_processor.ConfigHandler")
    async def test_request_cancel_sets_event(self, mock_ch, mock_tc, mock_cache, mock_api):
        mock_ch.get_token.return_value = "test-token"
        dp = DataProcessor()
        for _name, strategy in dp.strategies.items():
            strategy.cancel = MagicMock()
        await dp.request_cancel()
        assert dp.is_cancelled() is True

    @pytest.mark.asyncio
    async def test_request_cancel_propagates_to_context_cancel_event(self):
        """FIND-R1-006: A4 修复 — request_cancel 传播到 context.cancel_event。"""
        dp = _make_dp()
        for s in dp.strategies.values():
            s.cancel = MagicMock()
        # 注入 mock context.cancel_event（模拟 run_concept_sync DI）
        mock_cancel_event = MagicMock()
        dp.context.cancel_event = mock_cancel_event
        await dp.request_cancel()
        assert dp.is_cancelled() is True
        mock_cancel_event.set.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_request_cancel_context_cancel_event_none_safe(self):
        """FIND-R1-006: A4 修复 — context.cancel_event 为 None 时安全降级（不抛异常）。"""
        dp = _make_dp()
        for s in dp.strategies.values():
            s.cancel = MagicMock()
        # context.cancel_event 默认 None（无 run_concept_sync 注入）
        assert dp.context.cancel_event is None
        await dp.request_cancel()
        assert dp.is_cancelled() is True


class TestDataProcessorResetSingleton:
    def test_reset(self):
        DataProcessor._reset_singleton()
        assert DataProcessor._instance is None


class TestDataProcessorSingleton:
    @patch("data.data_processor.CacheManager")
    @patch("data.data_processor.TushareClient")
    @patch("data.data_processor.ConfigHandler")
    def test_singleton_same_instance(self, mock_ch, mock_tc, mock_cm):
        mock_ch.get_token.return_value = "test_token"
        dp1 = DataProcessor()
        dp2 = DataProcessor()
        assert dp1 is dp2


class TestDataProcessorStop:
    @pytest.mark.asyncio
    @patch("data.data_processor.TushareClient")
    @patch("data.data_processor.CacheManager")
    @patch("data.data_processor.TradeCalendarService")
    @patch("data.data_processor.ConfigHandler")
    async def test_stop_sets_cancel(self, mock_ch, mock_tc, mock_cache, mock_api):
        mock_ch.get_token.return_value = "test-token"
        dp = DataProcessor()
        for _name, strategy in dp.strategies.items():
            strategy.cancel = MagicMock()
        await dp.stop()
        assert dp.is_cancelled() is True

    @pytest.mark.asyncio
    @patch("data.data_processor.TushareClient")
    @patch("data.data_processor.CacheManager")
    @patch("data.data_processor.TradeCalendarService")
    @patch("data.data_processor.ConfigHandler")
    async def test_stop_handles_exception_in_strategy_cancel(self, mock_ch, mock_tc, mock_cache, mock_api):
        mock_ch.get_token.return_value = "test-token"
        dp = DataProcessor()
        # One strategy raises exception, others don't
        for name, strategy in dp.strategies.items():
            if name == "financial":
                strategy.cancel = MagicMock(side_effect=Exception("cancel failed"))
            else:
                strategy.cancel = MagicMock()

        # Should not raise exception overall
        await dp.stop()

        # Verify cancel event is still set
        assert dp.is_cancelled() is True

    @pytest.mark.asyncio
    async def test_stop_propagates_to_context_cancel_event(self):
        """FIND-R1-006: A4 修复 — stop 传播到 context.cancel_event（覆盖 L188）。"""
        dp = _make_dp()
        for s in dp.strategies.values():
            s.cancel = MagicMock()
        # 注入 mock context.cancel_event（模拟 run_concept_sync DI）
        mock_cancel_event = MagicMock()
        dp.context.cancel_event = mock_cancel_event
        await dp.stop()
        assert dp.is_cancelled() is True
        mock_cancel_event.set.assert_called_once_with()


class TestDataProcessorDegradedBranches:
    """取消/异常边界：策略取消失败不阻断其余清理；取消在来源间正确登记。"""

    @pytest.mark.asyncio
    async def test_request_cancel_isolates_failing_strategy(self, caplog):
        dp = _make_dp()
        dp.strategies = {"bad": MagicMock()}
        dp.strategies["bad"].cancel = MagicMock(side_effect=RuntimeError("boom"))

        with caplog.at_level(logging.ERROR):
            await dp.request_cancel()

        assert any("Failed to cancel bad" in record.getMessage() for record in caplog.records)

    def test_reinit_with_changed_token_refreshes(self):
        dp = _make_dp()
        dp._current_token = "old-token"
        dp.refresh_token = MagicMock()
        with patch("data.data_processor.ConfigHandler") as mock_ch:
            mock_ch.get_token.return_value = "new-token"
            DataProcessor.__init__(dp)
        dp.refresh_token.assert_called_once_with("new-token")

    @pytest.mark.asyncio
    async def test_close_logs_cache_close_failure_without_raising(self, caplog):
        dp = _make_dp()
        dp.cache.close = AsyncMock(side_effect=RuntimeError("close failed"))

        with caplog.at_level(logging.ERROR):
            await dp.close()

        assert any(
            "close" in record.getMessage().lower() for record in caplog.records if record.levelno >= logging.ERROR
        )

    @pytest.mark.asyncio
    async def test_cancel_between_concept_sources_marks_remaining_cancelled(self):
        from data.sync.concept_sync import CONCEPT_SOURCE_AKSHARE, CONCEPT_SOURCE_LIMIT_LIST

        dp = _make_dp()
        cancel = threading.Event()

        class _FakeAkshare:
            def __init__(self, ctx):
                self._ctx = ctx

            async def run(self):
                cancel.set()  # 第一来源执行中收到取消
                return SyncResult()

        class _FakeLimitList:
            def __init__(self, ctx):
                raise AssertionError("取消后不得启动剩余来源")

        with (
            patch("data.sync.concept_sync.AKShareConceptSyncStrategy", _FakeAkshare),
            patch("data.sync.concept_sync.LimitListSyncStrategy", _FakeLimitList),
        ):
            result = await dp.run_concept_sync(cancel_event=cancel)

        assert result.sources[CONCEPT_SOURCE_AKSHARE] == SyncStatus.SUCCESS.value
        assert result.sources[CONCEPT_SOURCE_LIMIT_LIST] == SyncStatus.CANCELLED.value
        assert CONCEPT_SOURCE_LIMIT_LIST in result.failed_sources

    @pytest.mark.asyncio
    async def test_run_concept_source_cancelled_before_start(self):
        dp = _make_dp()

        status, source_result = await dp._run_concept_source("src", MagicMock(), lambda: True)

        assert status == SyncStatus.CANCELLED.value
        assert source_result is None

    @pytest.mark.asyncio
    async def test_should_sync_financials_in_earnings_season(self):
        dp = _make_dp()
        dp.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": "2026-01-05"})

        with patch("data.data_processor.get_now", return_value=datetime.datetime(2026, 1, 15, tzinfo=datetime.UTC)):
            needed, reason = await dp.should_sync_financials()

        assert needed is True
        assert reason
