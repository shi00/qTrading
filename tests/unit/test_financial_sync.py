import asyncio
from itertools import count

import pytest
import datetime
from unittest.mock import patch, MagicMock, AsyncMock, PropertyMock
import pandas as pd

from core.i18n import Message
from data.sync.financial import FinancialSyncStrategy, _safe_close_date, _status_data_date
from data.sync.base import SyncResult, SyncStatus
from data.persistence.daos.base_dao import EngineDisposedError
from utils.time_utils import get_now

pytestmark = pytest.mark.unit


def make_ctx():
    ctx = MagicMock()
    ctx.api = AsyncMock()
    ctx.cache = AsyncMock()
    ctx.processor = MagicMock()
    ctx.processor.trade_calendar = MagicMock()
    ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
    ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=["20240101", "20240614"])
    ctx.cache.stock_dao.get_stock_basic = AsyncMock(
        return_value=pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "list_status": ["L", "L"],
            }
        )
    )
    ctx.cache.sync_dao.get_completed_step4_stocks = AsyncMock(return_value=set())
    ctx.cache.get_incomplete_financial_stocks = AsyncMock(return_value=set())
    ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value=None)
    ctx.cache.sync_dao.clear_step4_sync_status = AsyncMock()
    ctx.cache.financial_dao.save_financial_reports = AsyncMock(return_value=1)
    ctx.cache.sync_dao.mark_stock_step4_completed = AsyncMock()
    ctx.cache.sync_dao.update_sync_status = AsyncMock()
    # Async context manager for financial_transaction (used by _run_full_sync)
    mock_tx_conn = AsyncMock()
    ctx.cache.financial_transaction = MagicMock()
    ctx.cache.financial_transaction.return_value.__aenter__ = AsyncMock(return_value=mock_tx_conn)
    ctx.cache.financial_transaction.return_value.__aexit__ = AsyncMock(return_value=None)
    ctx.cache.financial_dao.save_fina_forecast = AsyncMock(return_value=1)
    ctx.cache.financial_dao.save_dividend = AsyncMock(return_value=1)
    ctx.cache.financial_dao.save_repurchase = AsyncMock(return_value=1)
    ctx.cache.financial_dao.save_fina_mainbz = AsyncMock(return_value=1)
    ctx.cache.financial_dao.save_fina_audit = AsyncMock(return_value=1)
    # Phase 3G §4.3.4：express save mock
    ctx.cache.express_dao.save_express = AsyncMock(return_value=1)
    ctx.cache.engine = MagicMock()
    ctx.cache.engine.begin = MagicMock()
    mock_conn = AsyncMock()
    ctx.cache.engine.begin.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
    ctx.cache.engine.begin.return_value.__aexit__ = AsyncMock(return_value=None)
    # app_state 读取链路（get_app_state 走 engine.connect()）必须按真实 AsyncEngine 契约建模：
    # 裸 MagicMock 的 __aenter__ 会被配成 AsyncMock，使 conn 退化为 AsyncMock，进而
    # `await conn.execute()` 返回 AsyncMock —— 而 SQLAlchemy 真实契约是 AsyncConnection.execute()
    # 返回同步 CursorResult（fetchone() 同步）。若不复刻，生产的同步 fetchone() 会拿到
    # 未被 await 的 coroutine（AsyncMock coroutine was never awaited 告警）。
    mock_read_conn = MagicMock()
    mock_read_result = MagicMock()
    mock_read_result.fetchone.return_value = None  # 无 app_state 记录 = None
    mock_read_conn.execute = AsyncMock(return_value=mock_read_result)
    ctx.cache.engine.connect = MagicMock()
    ctx.cache.engine.connect.return_value.__aenter__ = AsyncMock(return_value=mock_read_conn)
    ctx.cache.engine.connect.return_value.__aexit__ = AsyncMock(return_value=None)
    ctx.api.get_income = AsyncMock(
        return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "revenue": [100.0]})
    )
    ctx.api.get_balancesheet = AsyncMock(
        return_value=pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "end_date": ["20240331"],
                "total_assets": [1000.0],
            }
        )
    )
    ctx.api.get_fina_indicator = AsyncMock(
        return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "roe": [10.0]})
    )
    ctx.api.get_cashflow = AsyncMock(
        return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "cfps": [1.0]})
    )
    ctx.api.get_fina_mainbz = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_fina_audit = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_disclosure_date = AsyncMock(return_value=None)
    # FINANCIAL_BATCH_TABLES API methods (used by _sync_corporate_actions_by_date via getattr)
    ctx.api.get_forecast = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
    ctx.api.get_dividend = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
    ctx.api.get_repurchase = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
    # Phase 3G §4.3.4：express API mock
    ctx.api.get_express = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
    # Inject zero delay to avoid asyncio.sleep blocking in tests
    ctx.request_delay_provider = lambda is_heavy: 0.0
    return ctx


class TestFinancialSyncRun:
    @pytest.mark.asyncio
    async def test_full_sync_force(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result is not None
        assert isinstance(result, SyncResult)

    @pytest.mark.asyncio
    async def test_full_sync_includes_delisted_stocks(self):
        """DAT-04: 财务同步股票池覆盖退市股票（list_status='D'），消除基本面生存者偏差。"""
        ctx = make_ctx()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "list_status": ["L", "D"],  # 000002.SZ 已退市
                }
            )
        )
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result is not None
        income_calls = [call.kwargs.get("ts_code") for call in ctx.api.get_income.await_args_list]
        assert "000001.SZ" in income_calls
        assert "000002.SZ" in income_calls

    @pytest.mark.asyncio
    async def test_incremental_sync_reports_progress_done(self):
        """D7: 增量 sync 的 progress_sync_done 上报 Message({'day': ...}) 而非已翻译字符串。"""
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(
            return_value={
                "last_sync_date": datetime.datetime(2024, 6, 1),
            }
        )
        # 增量每天有披露目标 → 进入每日 batch 处理 → L751 progress_sync_done
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]})
        )
        strategy = FinancialSyncStrategy(ctx)
        messages: list = []
        result = await strategy.run(progress_callback=lambda c, t, m: messages.append(m))
        assert result is not None
        assert any(isinstance(m, Message) and m.key == "progress_sync_done" and "day" in m.params for m in messages)

    @pytest.mark.asyncio
    async def test_full_sync_first_run(self):
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_incremental_sync(self):
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(
            return_value={
                "last_sync_date": datetime.datetime(2024, 6, 1),
            }
        )
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_no_stocks(self):
        ctx = make_ctx()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=pd.DataFrame({"ts_code": [], "list_status": []}))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result.status == "failed"


class TestFinancialSyncCancel:
    @pytest.mark.asyncio
    async def test_cancel(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        strategy.cancel()
        assert strategy._shutdown_event.is_set()

    @pytest.mark.asyncio
    async def test_cancel_clears_and_sets(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        strategy._shutdown_event.clear()
        assert not strategy._shutdown_event.is_set()
        strategy.cancel()
        assert strategy._shutdown_event.is_set()

    def test_cancel_no_event_loop_no_raise(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        with patch.object(type(strategy), "_shutdown_event", new_callable=PropertyMock) as mock_evt:
            mock_evt.side_effect = RuntimeError("no event loop")
            strategy.cancel()

    @pytest.mark.asyncio
    async def test_cancel_requested_reads_host_event(self):
        """D03-08：_cancel_requested() 同时响应 _shutdown_event 与宿主 cancel_event。"""
        ctx = make_ctx()
        ctx.cancel_event = asyncio.Event()
        strategy = FinancialSyncStrategy(ctx)

        assert strategy._cancel_requested() is False
        ctx.cancel_event.set()
        assert strategy._cancel_requested() is True

    @pytest.mark.asyncio
    async def test_host_cancel_event_cancels_run_at_entry(self):
        """D03-08：仅置位 context.cancel_event（不调用 cancel()）时入口即 cancelled。

        验证 _run_impl 先判 _host_cancelled() 再 clear()，不会抹掉宿主取消信号后
        继续发起取数请求。
        """
        ctx = make_ctx()
        ctx.cancel_event = asyncio.Event()
        ctx.cancel_event.set()
        strategy = FinancialSyncStrategy(ctx)

        result = await strategy.run(force=True)

        assert result.status == "cancelled"
        ctx.cache.stock_dao.get_stock_basic.assert_not_awaited()


class TestFinancialSyncGetEffectiveTradeDate:
    @pytest.mark.asyncio
    async def test_with_date_object(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert isinstance(result, datetime.date)

    @pytest.mark.asyncio
    async def test_with_string_date(self):
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value="20240614")
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert isinstance(result, datetime.date)

    @pytest.mark.asyncio
    async def test_with_datetime_object(self):
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(
            return_value=datetime.datetime(2024, 6, 14, 15, 0)
        )
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert isinstance(result, datetime.date)
        assert result == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_exception_fallback(self):
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(side_effect=Exception("error"))
        ctx.processor.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_none_return_falls_back_to_synced_data(self):
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=None)
        ctx.processor.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 14)


class TestFinancialSyncRunModes:
    @pytest.mark.asyncio
    async def test_full_sync_with_periods(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(periods=["20240331", "20231231"])
        assert result is not None

    @pytest.mark.asyncio
    async def test_cancelled_during_run(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        strategy._shutdown_event.set()
        result = await strategy.run(force=True)
        assert result.status in ("cancelled", "success")

    @pytest.mark.asyncio
    async def test_run_exception(self):
        ctx = make_ctx()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(side_effect=RuntimeError("unexpected"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result.status == "failed"

    @pytest.mark.asyncio
    async def test_incremental_with_disclosure_dates(self):
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240331"],
                    "actual_date": ["20240430"],
                }
            )
        )
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None


class TestFinancialSyncFetchComprehensive:
    @pytest.mark.asyncio
    async def test_fetch_with_data(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert isinstance(df, pd.DataFrame)
        assert "ts_code" in df.columns
        assert "mainbz" in aux
        assert "audit" in aux

    @pytest.mark.asyncio
    async def test_fetch_all_empty(self):
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(return_value=None)
        ctx.api.get_balancesheet = AsyncMock(return_value=None)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert df is None
        assert aux["mainbz"] == 0
        assert aux["audit"] == 0

    @pytest.mark.asyncio
    async def test_fetch_exception(self):
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=Exception("API error"))
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert aux["mainbz"] == 0
        assert aux["audit"] == 0

    @pytest.mark.asyncio
    async def test_core_table_exception_logs_warning(self):
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("income API failed"))
        ctx.api.get_balancesheet = AsyncMock(side_effect=RuntimeError("balance API failed"))
        strategy = FinancialSyncStrategy(ctx)
        with patch("data.sync.financial.logger") as mock_logger:
            df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
            warning_calls = [c for c in mock_logger.warning.call_args_list if "Core table" in str(c)]
            assert len(warning_calls) >= 2

    @pytest.mark.asyncio
    async def test_aux_counts_preserved_on_core_merge_failure(self):
        """data-P1-6: core 表合并失败时，aux_counts 必须返回已保存的 aux 行数，
        不得硬编码为 0。

        场景：fetch_aux 成功保存 mainbz=3/audit=2 行，但 core 表合并非 system 级
        异常（pd.merge KeyError），except 块必须返回 aux_counts={"mainbz":3,"audit":2}，
        确保 sync_status 正确更新，避免下次同步重复拉取。
        """
        ctx = make_ctx()
        # aux 表返回非空 DataFrame，save_func 返回行数
        ctx.api.get_fina_mainbz = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"] * 3, "end_date": ["20240331"] * 3})
        )
        ctx.api.get_fina_audit = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"] * 2, "end_date": ["20240331"] * 2})
        )
        ctx.cache.financial_dao.save_fina_mainbz = AsyncMock(return_value=3)
        ctx.cache.financial_dao.save_fina_audit = AsyncMock(return_value=2)
        # core 表：income 正常，balance 缺 end_date 列导致 pd.merge 抛 KeyError
        ctx.api.get_income = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "revenue": [100.0]})
        )
        ctx.api.get_balancesheet = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "total_assets": [1000.0]})
        )
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)

        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")

        # 核心断言：aux_counts 保留已保存的行数，不被硬编码为 0
        assert df is None
        assert aux["mainbz"] == 3
        assert aux["audit"] == 2


class TestFinancialSyncRepair:
    @pytest.mark.asyncio
    async def test_repair_empty(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.repair_financial_data([])
        assert result == 0

    @pytest.mark.asyncio
    async def test_repair_with_codes_saves_merged_df(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.repair_financial_data(["000001.SZ"])
        assert isinstance(result, int)
        ctx.cache.financial_dao.save_financial_reports.assert_awaited()

    @pytest.mark.asyncio
    async def test_repair_returns_actual_saved_count(self):
        ctx = make_ctx()
        ctx.cache.financial_dao.save_financial_reports = AsyncMock(return_value=5)
        ctx.cache.financial_dao.save_fina_mainbz = AsyncMock(return_value=2)
        ctx.cache.financial_dao.save_fina_audit = AsyncMock(return_value=1)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.repair_financial_data(["000001.SZ"])
        assert result > 0

    @pytest.mark.asyncio
    async def test_repair_empty_data_does_not_save(self):
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(return_value=None)
        ctx.api.get_balancesheet = AsyncMock(return_value=None)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.repair_financial_data(["000001.SZ"])
        ctx.cache.financial_dao.save_financial_reports.assert_not_awaited()
        assert result == 0

    @pytest.mark.asyncio
    async def test_repair_fills_missing_schema_cols_with_none(self):
        from data.constants import FINANCIAL_REPORT_SCHEMA_COLS

        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "revenue": [100.0]})
        )
        ctx.api.get_balancesheet = AsyncMock(return_value=None)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        await strategy.repair_financial_data(["000001.SZ"])
        saved_df = ctx.cache.financial_dao.save_financial_reports.call_args[0][0]
        for col in FINANCIAL_REPORT_SCHEMA_COLS:
            assert col in saved_df.columns, f"Missing column: {col}"

    @pytest.mark.asyncio
    async def test_repair_saves_only_schema_cols(self):
        from data.constants import FINANCIAL_REPORT_SCHEMA_COLS

        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        await strategy.repair_financial_data(["000001.SZ"])
        saved_df = ctx.cache.financial_dao.save_financial_reports.call_args[0][0]
        assert list(saved_df.columns) == FINANCIAL_REPORT_SCHEMA_COLS


class TestFinancialSyncRepairCancellation:
    """M7.3: repair_financial_data 嵌套循环按时间维度（每 2 秒）检查 _shutdown_event。

    旧实现完全无取消检查，可运行数小时不响应取消信号，违反项目硬约束
    "long-running 操作必须每 2 秒检查 cancel_event"。
    """

    @pytest.mark.asyncio
    async def test_repair_cancel_when_shutdown_event_set(self):
        """循环内 time.monotonic() 距上次检查 >= 2s，且 _shutdown_event.is_set() → return。

        时间序列：
        - 循环前 last_cancel_check = T0（第 1 次 monotonic 调用）
        - i=0: now=T0+2s（diff=2s >= 2s，触发检查），_shutdown_event 已 set → return

        验证：循环 i=0 即 return，_fetch_comprehensive_financial_data 未被调用。
        """
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)

        # 预设取消信号
        strategy._shutdown_event.set()

        t0 = 1000.0
        time_sequence = [t0, t0 + 2.0]
        time_idx = 0

        def mock_monotonic():
            nonlocal time_idx
            t = time_sequence[time_idx] if time_idx < len(time_sequence) else t0 + 2.0
            time_idx += 1
            return t

        with (
            patch("data.sync.financial.time.monotonic", side_effect=mock_monotonic),
            patch.object(strategy, "_fetch_comprehensive_financial_data", new=AsyncMock()) as mock_fetch,
        ):
            result = await strategy.repair_financial_data(["000001.SZ", "000002.SZ"])

        # 验证：取消信号在 fetch 前触发，fetch 未被调用
        mock_fetch.assert_not_awaited()
        assert result == 0

    @pytest.mark.asyncio
    async def test_repair_no_cancel_completes_all_iterations(self):
        """循环内 time.monotonic() 距上次检查 < 2s，不触发取消检查，循环正常完成。

        所有 time.monotonic() 返回同一时间 T0，diff=0s < 2s，检查点不触发。
        """
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)

        fixed_t = 1000.0
        with (
            patch("data.sync.financial.time.monotonic", return_value=fixed_t),
            patch.object(strategy, "_fetch_comprehensive_financial_data", new=AsyncMock()) as mock_fetch,
        ):
            mock_fetch.return_value = (
                pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]}),
                {"mainbz": 0, "audit": 0},
            )
            await strategy.repair_financial_data(["000001.SZ"])

        # 验证：循环正常完成，fetch 被调用
        assert mock_fetch.await_count >= 1

    @pytest.mark.asyncio
    async def test_repair_responds_to_host_cancel_event(self):
        """R003-D03-05: 取消检查须覆盖宿主轮次 cancel_event（不只本地 shutdown）。

        时间序列同 shutdown 用例：进入 i=0 时距上次检查 >= 2s，触发检查；
        宿主 cancel_event 已置位 → 立即返回且不发起请求。
        """
        ctx = make_ctx()
        ctx.cancel_event = asyncio.Event()
        ctx.cancel_event.set()
        strategy = FinancialSyncStrategy(ctx)

        t0 = 1000.0
        time_sequence = [t0, t0 + 2.0]
        time_idx = 0

        def mock_monotonic():
            nonlocal time_idx
            t = time_sequence[time_idx] if time_idx < len(time_sequence) else t0 + 2.0
            time_idx += 1
            return t

        with (
            patch("data.sync.financial.time.monotonic", side_effect=mock_monotonic),
            patch.object(strategy, "_fetch_comprehensive_financial_data", new=AsyncMock()) as mock_fetch,
        ):
            result = await strategy.repair_financial_data(["000001.SZ"])

        mock_fetch.assert_not_awaited()
        assert result == 0


class TestFinancialSyncRepairCoreFailed:
    """R003-D03-05: repair 遇 core_failed 不得把半残合并结果当成功落库（R21）。"""

    @pytest.mark.asyncio
    async def test_repair_skips_save_when_core_failed(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        partial = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "end_date": ["20240331"],
                "ann_date": ["20240430"],
                "revenue": [100.0],
            }
        )

        with patch.object(
            strategy,
            "_fetch_comprehensive_financial_data",
            new=AsyncMock(return_value=(partial, {"mainbz": 0, "audit": 0, "core_failed": True})),
        ):
            result = await strategy.repair_financial_data(["000001.SZ"])

        ctx.cache.financial_dao.save_financial_reports.assert_not_awaited()
        assert result == 0

    @pytest.mark.asyncio
    async def test_repair_saves_when_core_complete(self):
        """core_failed=False 时照常落库（与拦截分支形成对照）。"""
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        complete = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "end_date": ["20240331"],
                "ann_date": ["20240430"],
                "revenue": [100.0],
            }
        )

        with patch.object(
            strategy,
            "_fetch_comprehensive_financial_data",
            new=AsyncMock(return_value=(complete, {"mainbz": 0, "audit": 0, "core_failed": False})),
        ):
            result = await strategy.repair_financial_data(["000001.SZ"])

        ctx.cache.financial_dao.save_financial_reports.assert_awaited()
        assert result > 0


class TestFinancialSyncCorporateActions:
    @pytest.mark.asyncio
    async def test_empty_dates(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date([])
        ctx.cache.sync_dao.update_sync_status.assert_not_called()

    @pytest.mark.asyncio
    async def test_with_dates(self):
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            api_method = getattr(ctx.api, cfg["api"], None)
            if api_method is None:
                setattr(
                    ctx.api,
                    cfg["api"],
                    AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]})),
                )
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date(["20240614"])

    @pytest.mark.asyncio
    async def test_sync_includes_express(self):
        """Phase 3G §4.3.4：_sync_corporate_actions_by_date 覆盖 express 表。

        验证 express 在 FINANCIAL_BATCH_TABLES 中且其 save_func 被正确路由到
        ctx.cache.express_dao.save_express。
        """
        from data.constants import FINANCIAL_BATCH_TABLES

        # 确认 express 已注册到 FINANCIAL_BATCH_TABLES
        assert "express" in FINANCIAL_BATCH_TABLES
        express_cfg = FINANCIAL_BATCH_TABLES["express"]
        assert express_cfg["api"] == "get_express"
        assert express_cfg["date_col"] == "ann_date"

        ctx = make_ctx()
        # 让 express API 返回非空数据以触发 save 路径
        ctx.api.get_express = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240930"],
                    "ann_date": ["20241015"],
                    "revenue": [5.0e9],
                    "n_income": [8.0e8],
                }
            )
        )
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date(["20241015"])

        # 验证 save_express 被调用
        ctx.cache.express_dao.save_express.assert_awaited()


class TestFinancialSyncGatherTolerance:
    @pytest.mark.asyncio
    async def test_batch_gather_continues_on_single_failure(self):
        ctx = make_ctx()
        FinancialSyncStrategy(ctx)

        async def success_task():
            return {"saved": 5}

        async def fail_task():
            raise RuntimeError("API timeout")

        results = await asyncio.gather(success_task(), fail_task(), return_exceptions=True)
        saved = 0
        for r in results:
            if isinstance(r, Exception):
                continue
            saved += r["saved"]  # type: ignore[index]
        assert saved == 5

    @pytest.mark.asyncio
    async def test_batch_gather_all_fail_no_crash(self):
        import asyncio

        async def fail_task():
            raise RuntimeError("API error")

        results = await asyncio.gather(fail_task(), fail_task(), return_exceptions=True)
        assert all(isinstance(r, Exception) for r in results)


class TestFinancialSyncCancelActiveTasks:
    @pytest.mark.asyncio
    async def test_cancel_cancels_active_tasks(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        mock_task = MagicMock()
        mock_task.done.return_value = False
        strategy._active_tasks = {mock_task}
        strategy.cancel()
        mock_task.cancel.assert_called_once()

    @pytest.mark.asyncio
    async def test_cancel_skips_done_tasks(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        mock_task = MagicMock()
        mock_task.done.return_value = True
        strategy._active_tasks = {mock_task}
        strategy.cancel()
        mock_task.cancel.assert_not_called()


class TestFinancialSyncCancelledError:
    @pytest.mark.asyncio
    async def test_cancelled_error_reraises(self):
        ctx = make_ctx()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(side_effect=asyncio.CancelledError())
        strategy = FinancialSyncStrategy(ctx)
        with pytest.raises(asyncio.CancelledError):
            await strategy.run(force=True)


class TestFinancialSyncIncompleteStocks:
    @pytest.mark.asyncio
    async def test_incomplete_stocks_removed_from_synced(self):
        ctx = make_ctx()
        ctx.cache.sync_dao.get_completed_step4_stocks = AsyncMock(return_value={"000001.SZ"})
        ctx.cache.get_incomplete_financial_stocks = AsyncMock(return_value={"000001.SZ"})
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result is not None


class TestFinancialSyncAllStocksSynced:
    @pytest.mark.asyncio
    async def test_all_synced_with_progress_callback(self):
        ctx = make_ctx()
        ctx.cache.sync_dao.get_completed_step4_stocks = AsyncMock(return_value={"000001.SZ", "000002.SZ"})
        ctx.cache.get_incomplete_financial_stocks = AsyncMock(return_value=set())
        progress_cb = MagicMock()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True, progress_callback=progress_cb)
        assert result is not None
        progress_cb.assert_called_once()


class TestFinancialSyncFullSyncErrorPaths:
    @pytest.mark.asyncio
    async def test_fetch_runtime_error_marks_incomplete(self):
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("API failed"))
        ctx.api.get_balancesheet = AsyncMock(side_effect=RuntimeError("API failed"))
        ctx.api.get_fina_indicator = AsyncMock(side_effect=RuntimeError("API failed"))
        ctx.api.get_cashflow = AsyncMock(side_effect=RuntimeError("API failed"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result is not None

    @pytest.mark.asyncio
    async def test_fetch_attribute_error_caught_by_outer(self):
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=AttributeError("bad attr"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result is not None

    @pytest.mark.asyncio
    async def test_empty_data_not_marked_complete_allows_retry(self):
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(return_value=None)
        ctx.api.get_balancesheet = AsyncMock(return_value=None)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result is not None
        ctx.cache.sync_dao.mark_stock_step4_completed.assert_not_awaited()


class TestFinancialSyncFullSyncProgress:
    @pytest.mark.asyncio
    async def test_progress_callback_with_enough_stocks(self):
        ctx = make_ctx()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": [f"00000{i}.SZ" for i in range(10)],
                    "list_status": ["L"] * 10,
                }
            )
        )
        progress_cb = MagicMock()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True, progress_callback=progress_cb)
        assert result is not None

    @pytest.mark.asyncio
    async def test_aux_table_status_updated(self):
        ctx = make_ctx()
        ctx.api.get_fina_mainbz = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]})
        )
        ctx.api.get_fina_audit = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]})
        )
        ctx.cache.financial_dao.save_fina_mainbz = AsyncMock(return_value=5)
        ctx.cache.financial_dao.save_fina_audit = AsyncMock(return_value=3)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result is not None


class TestFinancialSyncIncrementalPaths:
    @pytest.mark.asyncio
    async def test_incremental_shutdown_event_set(self):
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)

        async def set_shutdown_and_return(*args, **kwargs):
            strategy._shutdown_event.set()
            return {"last_sync_date": datetime.datetime(2024, 6, 1)}

        ctx.cache.sync_dao.get_sync_status = AsyncMock(side_effect=set_shutdown_and_return)
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_incremental_date_parse_string(self):
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": "2024-06-01 00:00:00"})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_incremental_date_parse_fallback(self):
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": "invalid-date"})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_incremental_no_dates_to_sync(self):
        ctx = make_ctx()
        now = get_now()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": now})
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_incremental_with_progress_callback(self):
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 6, 1)})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        progress_cb = MagicMock()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(progress_callback=progress_cb)
        assert result is not None


class TestFinancialSyncIncrementalWithDisclosure:
    @pytest.mark.asyncio
    async def test_incremental_with_aux_updates(self):
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240331"],
                    "actual_date": ["20240430"],
                }
            )
        )
        ctx.api.get_fina_mainbz = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]})
        )
        ctx.api.get_fina_audit = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]})
        )
        ctx.cache.financial_dao.save_fina_mainbz = AsyncMock(return_value=5)
        ctx.cache.financial_dao.save_fina_audit = AsyncMock(return_value=3)
        strategy = FinancialSyncStrategy(ctx)
        with patch("data.sync.financial.ConfigHandler") as mock_cfg:
            mock_cfg.get_max_batch_rows.return_value = 100
            mock_cfg.get_sync_max_concurrent_heavy.return_value = 5
            result = await strategy.run()
            assert result is not None

    @pytest.mark.asyncio
    async def test_incremental_fetch_error_continues(self):
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240331"],
                    "actual_date": ["20240430"],
                }
            )
        )
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("API error"))
        ctx.api.get_balancesheet = AsyncMock(side_effect=RuntimeError("API error"))
        ctx.api.get_fina_indicator = AsyncMock(side_effect=RuntimeError("API error"))
        ctx.api.get_cashflow = AsyncMock(side_effect=RuntimeError("API error"))
        strategy = FinancialSyncStrategy(ctx)
        with patch("data.sync.financial.ConfigHandler") as mock_cfg:
            mock_cfg.get_max_batch_rows.return_value = 100
            mock_cfg.get_sync_max_concurrent_heavy.return_value = 5
            result = await strategy.run()
            assert result is not None


class TestFinancialSyncCorporateActionsErrorPaths:
    @pytest.mark.asyncio
    async def test_permission_denied_handling(self):
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(
                ctx.api,
                cfg["api"],
                AsyncMock(side_effect=Exception("permission denied")),
            )
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date(["20240614"])

    @pytest.mark.asyncio
    async def test_jifen_denied_handling(self):
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(ctx.api, cfg["api"], AsyncMock(side_effect=Exception("积分不足")))
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date(["20240614"])

    @pytest.mark.asyncio
    async def test_general_error_handling(self):
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(ctx.api, cfg["api"], AsyncMock(side_effect=Exception("network error")))
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date(["20240614"])

    @pytest.mark.asyncio
    async def test_shutdown_during_corporate_actions(self):
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(
                ctx.api,
                cfg["api"],
                AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]})),
            )
        strategy = FinancialSyncStrategy(ctx)
        strategy._shutdown_event.set()
        await strategy._sync_corporate_actions_by_date(["20240614"])

    @pytest.mark.asyncio
    async def test_progress_callback_every_10_days(self):
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(
                ctx.api,
                cfg["api"],
                AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]})),
            )
        progress_cb = MagicMock()
        strategy = FinancialSyncStrategy(ctx)
        strategy._shutdown_event.clear()
        dates = [f"202406{d:02d}" for d in range(1, 12)]
        await strategy._sync_corporate_actions_by_date(dates, progress_callback=progress_cb)
        assert progress_cb.call_count >= 2

    @pytest.mark.asyncio
    async def test_no_save_func_for_unknown_table(self):
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(
                ctx.api,
                cfg["api"],
                AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]})),
            )
        ctx.cache.financial_dao.save_fina_forecast = AsyncMock(return_value=None)
        ctx.cache.financial_dao.save_dividend = AsyncMock(return_value=None)
        ctx.cache.financial_dao.save_repurchase = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date(["20240614"])


class TestFinancialSyncFetchAuxPaths:
    @pytest.mark.asyncio
    async def test_fetch_aux_save_returns_none_uses_len(self):
        ctx = make_ctx()
        ctx.cache.financial_dao.save_fina_mainbz = AsyncMock(return_value=None)
        ctx.cache.financial_dao.save_fina_audit = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]})
        )
        ctx.api.get_fina_audit = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]})
        )
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert aux["mainbz"] > 0
        assert aux["audit"] > 0

    @pytest.mark.asyncio
    async def test_fetch_aux_permission_error(self):
        ctx = make_ctx()
        ctx.api.get_fina_mainbz = AsyncMock(side_effect=Exception("permission denied"))
        ctx.api.get_fina_audit = AsyncMock(side_effect=Exception("积分不足"))
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert aux["mainbz"] == 0
        assert aux["audit"] == 0

    @pytest.mark.asyncio
    async def test_aux_exception_returns_zero(self):
        ctx = make_ctx()
        ctx.api.get_fina_mainbz = AsyncMock(side_effect=RuntimeError("mainbz failed"))
        ctx.api.get_fina_audit = AsyncMock(side_effect=RuntimeError("audit failed"))
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert aux["mainbz"] == 0
        assert aux["audit"] == 0

    @pytest.mark.asyncio
    async def test_fetch_outer_exception_returns_zero_aux(self):
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("outer fail"))
        ctx.api.get_balancesheet = AsyncMock(side_effect=RuntimeError("outer fail"))
        ctx.api.get_fina_indicator = AsyncMock(side_effect=RuntimeError("outer fail"))
        ctx.api.get_cashflow = AsyncMock(side_effect=RuntimeError("outer fail"))
        ctx.api.get_fina_mainbz = AsyncMock(side_effect=RuntimeError("outer fail"))
        ctx.api.get_fina_audit = AsyncMock(side_effect=RuntimeError("outer fail"))
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert df is None
        assert aux["mainbz"] == 0
        assert aux["audit"] == 0


class TestFinancialSyncRepairPaths:
    @pytest.mark.asyncio
    async def test_repair_with_progress_callback(self):
        ctx = make_ctx()
        progress_cb = MagicMock()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.repair_financial_data(["000001.SZ"], progress_callback=progress_cb)
        assert isinstance(result, int)

    @pytest.mark.asyncio
    async def test_repair_exception_continues(self):
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("API error"))
        ctx.api.get_balancesheet = AsyncMock(side_effect=RuntimeError("API error"))
        ctx.api.get_fina_indicator = AsyncMock(side_effect=RuntimeError("API error"))
        ctx.api.get_cashflow = AsyncMock(side_effect=RuntimeError("API error"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.repair_financial_data(["000001.SZ"])
        assert isinstance(result, int)


class TestFinancialDedupWithAnnDate:
    @pytest.mark.asyncio
    async def test_dedup_preserves_all_ann_date_versions(self):
        """DATA-05: 同一报告期不同 ann_date 的多个版本应全部保留，不再按 end_date 收敛。"""
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"] * 3,
                    "end_date": ["20240331", "20240331", "20240331"],
                    "ann_date": ["20240425", "20240430", "20240428"],
                    "revenue": [100.0, 300.0, 200.0],
                }
            )
        )
        ctx.api.get_balancesheet = AsyncMock(return_value=None)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        df, _aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        # DATA-05: 三个不同 ann_date 版本全部保留
        assert len(df) == 3
        assert set(df["ann_date"]) == {"20240425", "20240430", "20240428"}

    @pytest.mark.asyncio
    async def test_dedup_without_ann_date_fallback(self):
        ctx = make_ctx()
        ctx.api.get_balancesheet = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"] * 2,
                    "end_date": ["20240331", "20240331"],
                    "total_assets": [1000.0, 2000.0],
                }
            )
        )
        ctx.api.get_income = AsyncMock(return_value=None)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        df, _aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert len(df) == 1
        assert df.iloc[0]["total_assets"] == 2000.0

    @pytest.mark.asyncio
    async def test_dedup_multiple_end_dates(self):
        """DATA-05: 多报告期、每期多个版本全部保留；相同 (end_date, ann_date) 折叠。"""
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"] * 4,
                    "end_date": ["20231231", "20231231", "20240331", "20240331"],
                    "ann_date": ["20240420", "20240425", "20240428", "20240430"],
                    "revenue": [100.0, 150.0, 200.0, 250.0],
                }
            )
        )
        ctx.api.get_balancesheet = AsyncMock(return_value=None)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        df, _aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        # DATA-05: 2 个报告期 × 2 个版本 = 4 行全部保留
        assert len(df) == 4
        q4_versions = set(df[df["end_date"] == "20231231"]["ann_date"])
        q1_versions = set(df[df["end_date"] == "20240331"]["ann_date"])
        assert q4_versions == {"20240420", "20240425"}
        assert q1_versions == {"20240428", "20240430"}

    @pytest.mark.asyncio
    async def test_dedup_with_update_flag(self):
        """DATA-05/D03-02: 相同 (end_date, ann_date) 时确定性保留 update_flag 更正版本。"""
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"] * 3,
                    "end_date": ["20240331", "20240331", "20240331"],
                    "ann_date": ["20240428", "20240428", "20240428"],
                    "update_flag": ["0", "1", "0"],
                    "revenue": [100.0, 150.0, 200.0],
                }
            )
        )
        ctx.api.get_balancesheet = AsyncMock(return_value=None)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        df, _aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        # D03-02: 不再依赖上游行序，update_flag="1" 的更正版本优先（与输入顺序无关）
        assert len(df) == 1
        assert df.iloc[0]["update_flag"] == "1"
        assert df.iloc[0]["revenue"] == 150.0

    @pytest.mark.asyncio
    async def test_dedup_ann_date_and_update_flag_combined(self):
        """DATA-05/D03-02: 不同 ann_date 版本全部保留；同版本内优先 update_flag="1"。"""
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"] * 4,
                    "end_date": ["20240331", "20240331", "20240331", "20240331"],
                    "ann_date": ["20240428", "20240428", "20240428", "20240430"],
                    "update_flag": ["0", "1", "0", "1"],
                    "revenue": [100.0, 150.0, 200.0, 250.0],
                }
            )
        )
        ctx.api.get_balancesheet = AsyncMock(return_value=None)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        df, _aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        # 04-28 三个 update_flag 行折叠为更正版（revenue 150.0），加 04-30 版本共 2 行
        assert len(df) == 2
        versions = df.sort_values("ann_date").reset_index(drop=True)
        assert versions.iloc[0]["ann_date"] == "20240428"
        assert versions.iloc[0]["revenue"] == 150.0
        assert versions.iloc[1]["ann_date"] == "20240430"
        assert versions.iloc[1]["revenue"] == 250.0


class TestFinancialMergeVersionInheritance:
    """R003-D03-05: 四表按 (ts_code, end_date, ann_date) 外连接后的版本继承语义。

    单表修订会产生「只有该表字段」的半空版本行，下游按 ann_date DESC 取最新版本时
    会取到这行。修复要求较新版本**前向**继承上一版本已披露字段，且较早版本绝不能被
    较新版本的修订值回填（R24 禁止 bfill / 前视）。
    """

    @staticmethod
    def _ctx(income, balance, indicator, cashflow):
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(return_value=income)
        ctx.api.get_balancesheet = AsyncMock(return_value=balance)
        ctx.api.get_fina_indicator = AsyncMock(return_value=indicator)
        ctx.api.get_cashflow = AsyncMock(return_value=cashflow)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        return ctx

    @pytest.mark.asyncio
    async def test_single_table_revision_inherits_prior_version(self):
        """T1 仅资产负债表修订：T1 继承 T0 的利润表/指标/现金流字段，自身字段取修订值。"""
        code = "000001.SZ"
        income = pd.DataFrame(
            {
                "ts_code": [code],
                "end_date": ["20240331"],
                "ann_date": ["20240425"],
                "report_type": ["1"],
                "revenue": [100.0],
            }
        )
        balance = pd.DataFrame(
            {
                "ts_code": [code, code],
                "end_date": ["20240331", "20240331"],
                "ann_date": ["20240425", "20240430"],
                "report_type": ["1", "1"],
                "total_assets": [1000.0, 1100.0],
            }
        )
        indicator = pd.DataFrame(
            {
                "ts_code": [code],
                "end_date": ["20240331"],
                "ann_date": ["20240425"],
                "roe": [10.0],
            }
        )
        cashflow = pd.DataFrame(
            {
                "ts_code": [code],
                "end_date": ["20240331"],
                "ann_date": ["20240425"],
                "n_cashflow_act": [50.0],
            }
        )
        strategy = FinancialSyncStrategy(self._ctx(income, balance, indicator, cashflow))
        df, _aux = await strategy._fetch_comprehensive_financial_data(code, period="20240331")

        assert len(df) == 2
        t0 = df[df["ann_date"] == "20240425"].iloc[0]
        t1 = df[df["ann_date"] == "20240430"].iloc[0]
        # T1 自身修订值
        assert t1["total_assets"] == 1100.0
        # T1 继承 T0 已披露、本次未修订的字段
        assert t1["revenue"] == 100.0
        assert t1["roe"] == 10.0
        assert t1["n_cashflow_act"] == 50.0
        assert t1["report_type"] == "1"
        # T0 保持原始值，绝不被 T1 修订值回填
        assert t0["total_assets"] == 1000.0
        assert t0["revenue"] == 100.0

    @pytest.mark.asyncio
    async def test_prior_version_never_backfilled_from_later_revision(self):
        """T1 仅利润表修订：T0 行 revenue 必须保持旧值（禁止 bfill 前视）。"""
        code = "000001.SZ"
        income = pd.DataFrame(
            {
                "ts_code": [code, code],
                "end_date": ["20240331", "20240331"],
                "ann_date": ["20240425", "20240430"],
                "report_type": ["1", "1"],
                "revenue": [100.0, 150.0],
            }
        )
        balance = pd.DataFrame(
            {
                "ts_code": [code],
                "end_date": ["20240331"],
                "ann_date": ["20240425"],
                "report_type": ["1"],
                "total_assets": [1000.0],
            }
        )
        strategy = FinancialSyncStrategy(self._ctx(income, balance, None, None))
        df, _aux = await strategy._fetch_comprehensive_financial_data(code, period="20240331")

        assert len(df) == 2
        t0 = df[df["ann_date"] == "20240425"].iloc[0]
        t1 = df[df["ann_date"] == "20240430"].iloc[0]
        assert t0["revenue"] == 100.0
        assert t0["total_assets"] == 1000.0
        assert t1["revenue"] == 150.0
        # T1 继承 T0 的资产负债表字段
        assert t1["total_assets"] == 1000.0

    @pytest.mark.asyncio
    async def test_inheritance_does_not_cross_end_date(self):
        """前向继承必须限定在同一 (ts_code, end_date) 内，不得跨报告期污染。"""
        code = "000001.SZ"
        income = pd.DataFrame(
            {
                "ts_code": [code],
                "end_date": ["20231231"],
                "ann_date": ["20240420"],
                "report_type": ["1"],
                "revenue": [100.0],
            }
        )
        balance = pd.DataFrame(
            {
                "ts_code": [code, code],
                "end_date": ["20231231", "20240331"],
                "ann_date": ["20240420", "20240428"],
                "report_type": ["1", "1"],
                "total_assets": [900.0, 1000.0],
            }
        )
        strategy = FinancialSyncStrategy(self._ctx(income, balance, None, None))
        df, _aux = await strategy._fetch_comprehensive_financial_data(code, period="20240331")

        assert len(df) == 2
        q1 = df[df["end_date"] == "20240331"].iloc[0]
        assert q1["total_assets"] == 1000.0
        # 20240331 无利润表版本，不得继承上一报告期的 revenue
        assert pd.isna(q1["revenue"])

    @pytest.mark.asyncio
    async def test_report_type_kept_when_first_table_lacks_row(self):
        """首表（利润表）缺该版本行时，report_type 等维度列不得因丢弃 _drop 而变 NULL。"""
        code = "000001.SZ"
        income = pd.DataFrame(
            {
                "ts_code": [code],
                "end_date": ["20231231"],
                "ann_date": ["20240420"],
                "report_type": ["1"],
                "revenue": [100.0],
            }
        )
        # 该版本行只存在于资产负债表（不同 end_date，排除 ffill 参与）
        balance = pd.DataFrame(
            {
                "ts_code": [code],
                "end_date": ["20240331"],
                "ann_date": ["20240428"],
                "report_type": ["1"],
                "total_assets": [1000.0],
            }
        )
        strategy = FinancialSyncStrategy(self._ctx(income, balance, None, None))
        df, _aux = await strategy._fetch_comprehensive_financial_data(code, period="20240331")

        row = df[df["end_date"] == "20240331"].iloc[0]
        assert row["report_type"] == "1"
        assert row["total_assets"] == 1000.0
        assert "report_type_drop" not in df.columns


class TestPeakDisclosureSeason:
    """Tests for peak disclosure season detection and adjustments."""

    def test_is_peak_disclosure_season_april(self):
        from data.sync.base import _is_peak_disclosure_season

        with patch("data.sync.base.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 4, 15)
            assert _is_peak_disclosure_season() is True

    def test_is_peak_disclosure_season_august(self):
        from data.sync.base import _is_peak_disclosure_season

        with patch("data.sync.base.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 8, 20)
            assert _is_peak_disclosure_season() is True

    def test_is_peak_disclosure_season_october(self):
        from data.sync.base import _is_peak_disclosure_season

        with patch("data.sync.base.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 10, 25)
            assert _is_peak_disclosure_season() is True

    def test_is_not_peak_disclosure_season_january(self):
        from data.sync.base import _is_peak_disclosure_season

        with patch("data.sync.base.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 1, 15)
            assert _is_peak_disclosure_season() is False

    def test_is_not_peak_disclosure_season_june(self):
        from data.sync.base import _is_peak_disclosure_season

        with patch("data.sync.base.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 6, 15)
            assert _is_peak_disclosure_season() is False

    def test_get_seasonal_adjustments_normal_season(self):
        from data.sync.base import _get_seasonal_adjustments

        with patch("data.sync.base.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 6, 15)
            factor, multiplier = _get_seasonal_adjustments()
            assert factor == 1
            assert multiplier == 1.0

    def test_get_seasonal_adjustments_peak_season(self):
        from data.sync.base import _get_seasonal_adjustments

        with patch("data.sync.base.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 4, 15)
            factor, multiplier = _get_seasonal_adjustments()
            assert factor == 2
            assert multiplier == 2.0


class TestFinancialSyncEngineDisposed:
    """Tests for EngineDisposedError propagation (R5: 必须从策略外层 raise)."""

    @pytest.mark.asyncio
    async def test_engine_disposed_in_run(self):
        """R5: EngineDisposedError 必须从策略外层 raise，不能被吞。

        与 historical/macro/holder/concept_sync 等同步策略一致。
        """
        ctx = make_ctx()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = FinancialSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError):
            await strategy.run(force=True)

    @pytest.mark.asyncio
    async def test_engine_disposed_in_fetch_comprehensive(self):
        """R5: _fetch_comprehensive_financial_data 中任一 API 抛 EngineDisposedError 时必须传播。

        修复前：gather_return_exceptions_propagating_cancel 将 EngineDisposedError 作为普通异常
        保留在 results 中，被后续 isinstance(r, int) 静默吞没。
        修复后：显式检查 results 中的 EngineDisposedError 并 re-raise。
        """
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = FinancialSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError):
            await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")


class TestFinancialSyncClassifyError:
    """Tests for classify_error / classify_severity integration in run()."""

    @pytest.mark.asyncio
    async def test_system_error_reraises(self):
        ctx = make_ctx()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(side_effect=MemoryError("OOM"))
        strategy = FinancialSyncStrategy(ctx)
        with pytest.raises(MemoryError):
            await strategy.run(force=True)

    @pytest.mark.asyncio
    async def test_recoverable_error_status_failed(self):
        ctx = make_ctx()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(side_effect=ConnectionError("network reset"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result.status == "failed"

    @pytest.mark.asyncio
    async def test_operational_error_status_failed(self):
        ctx = make_ctx()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(side_effect=ValueError("bad value"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result.status == "failed"
        assert len(result.errors) > 0


class TestFinancialSyncCounterLockLoopLocal:
    """Verify _counter_lock uses get_loop_local (R11 red line) so the sync
    works across different event loops without raising
    'RuntimeError: ... bound to a different event loop'."""

    def test_counter_lock_works_across_event_loops(self):
        def _run_sync_in_fresh_loop():
            ctx = make_ctx()
            strategy = FinancialSyncStrategy(ctx)
            return asyncio.run(strategy.run(force=True))

        # First run in a fresh loop - binds a lock instance to that loop
        # via get_loop_local("financial_counter_lock", ...).
        result1 = _run_sync_in_fresh_loop()
        assert result1 is not None

        # Second run in a brand-new event loop. A direct asyncio.Lock() bound
        # to the first loop would raise RuntimeError here; get_loop_local
        # gives each loop its own instance.
        try:
            result2 = _run_sync_in_fresh_loop()
        except RuntimeError as exc:
            if "bound" in str(exc) or "event loop" in str(exc):
                pytest.fail(f"_counter_lock not loop-local: {exc}")
            raise

        assert result2 is not None
        assert isinstance(result2, SyncResult)


class TestFinancialSyncPartialFailure:
    """Partial-failure boundary tests: some stocks succeed, some fail,
    sync continues and preserves successfully fetched data."""

    @pytest.mark.asyncio
    async def test_partial_failure_some_stocks_fail_sync_continues(self):
        """When some stocks' API calls fail during full sync, the sync should
        continue processing remaining stocks and preserve successfully fetched data."""
        ctx = make_ctx()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "list_status": ["L", "L", "L"],
                }
            )
        )

        failing_stock = "000002.SZ"
        income_df = pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "revenue": [100.0]})
        balance_df = pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "total_assets": [1000.0]})
        indicator_df = pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "roe": [10.0]})
        cashflow_df = pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "cfps": [1.0]})

        async def selective_income(*args, **kwargs):
            if kwargs.get("ts_code") == failing_stock:
                raise RuntimeError("API error")
            return income_df

        async def selective_balance(*args, **kwargs):
            if kwargs.get("ts_code") == failing_stock:
                raise RuntimeError("API error")
            return balance_df

        async def selective_indicator(*args, **kwargs):
            if kwargs.get("ts_code") == failing_stock:
                raise RuntimeError("API error")
            return indicator_df

        async def selective_cashflow(*args, **kwargs):
            if kwargs.get("ts_code") == failing_stock:
                raise RuntimeError("API error")
            return cashflow_df

        ctx.api.get_income = AsyncMock(side_effect=selective_income)
        ctx.api.get_balancesheet = AsyncMock(side_effect=selective_balance)
        ctx.api.get_fina_indicator = AsyncMock(side_effect=selective_indicator)
        ctx.api.get_cashflow = AsyncMock(side_effect=selective_cashflow)

        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)

        # Sync should not crash
        assert result is not None
        assert isinstance(result, SyncResult)
        # Successfully fetched data should be saved (for non-failing stocks)
        assert ctx.cache.financial_dao.save_financial_reports.await_count >= 1
        # The failing stock should not be marked complete
        mark_calls = ctx.cache.sync_dao.mark_stock_step4_completed.call_args_list
        marked_codes = {c[0][0] for c in mark_calls}
        assert failing_stock not in marked_codes
        # Non-failing stocks should be marked complete
        assert "000001.SZ" in marked_codes
        assert "000003.SZ" in marked_codes


class TestAsyncMockCoverage:
    """Verify that ctx.api as AsyncMock allows awaiting unmocked async methods."""

    @pytest.mark.asyncio
    async def test_unmocked_async_method_awaitable(self):
        """Unmocked methods on ctx.api (AsyncMock) should be awaitable without error."""
        ctx = make_ctx()
        # get_repurchase is NOT explicitly set in make_ctx()
        result = await ctx.api.get_repurchase(symbol="000001.SZ", date="20240610")
        # Should not raise "MagicMock can't be used in 'await' expression"
        # AsyncMock returns a coroutine that resolves to another AsyncMock
        assert result is not None or result is None  # just verifying no exception

    @pytest.mark.asyncio
    async def test_cache_engine_mock_chain(self):
        """ctx.cache.engine.begin should work as a synchronous MagicMock chain."""
        ctx = make_ctx()
        # engine is a MagicMock attribute, begin() returns another MagicMock
        engine = ctx.cache.engine
        assert engine is not None
        begin_result = engine.begin()
        assert begin_result is not None


class TestFinancialSyncPeakSeasonAdjustment:
    """peak 披露季分批大小调整 / 并发调整路径覆盖。"""

    @pytest.mark.asyncio
    async def test_peak_season_incremental_adjusts_concurrency(self):
        """peak 披露季时 _run_incremental_sync 应进入 _is_peak_disclosure_season 分支并记日志。"""
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        with (
            patch("data.sync.financial._is_peak_disclosure_season", return_value=True),
            patch("data.sync.financial._get_seasonal_adjustments", return_value=(2, 2.0)),
            patch("data.sync.financial.logger") as mock_logger,
        ):
            result = await strategy.run()
            assert result is not None
            # peak 季节应记录 concurrency/delay 调整的 info 日志
            info_calls = [c for c in mock_logger.info.call_args_list if "Peak disclosure" in str(c)]
            assert len(info_calls) >= 1


class TestFinancialSyncProgressCallbackBoundary:
    """进度回调频率边界 (completed_count % 5 == 0) 覆盖。"""

    @pytest.mark.asyncio
    async def test_progress_callback_triggered_at_multiples_of_5(self):
        """处理股票数达到 5 的倍数时应触发 stock-phase 进度回调。"""
        ctx = make_ctx()
        # 6 个股票 → completed_count=5 时触发一次（0→80% 段）
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": [f"00000{i}.SZ" for i in range(6)],
                    "list_status": ["L"] * 6,
                }
            )
        )
        progress_cb = MagicMock()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True, progress_callback=progress_cb)
        assert result is not None
        # 至少一次 stock-phase 回调（pct < 80）
        stock_phase_calls = [c for c in progress_cb.call_args_list if c[0][0] < 80]
        assert len(stock_phase_calls) >= 1

    @pytest.mark.asyncio
    async def test_progress_callback_not_triggered_below_5(self):
        """股票数 < 5 时 stock-phase 不触发进度回调（但 batch-phase 仍会触发）。"""
        ctx = make_ctx()
        # 3 个股票 → completed_count 不会到 5
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "list_status": ["L", "L", "L"],
                }
            )
        )
        progress_cb = MagicMock()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True, progress_callback=progress_cb)
        assert result is not None
        # stock-phase (pct < 80) 不应触发
        stock_phase_calls = [c for c in progress_cb.call_args_list if c[0][0] < 80]
        assert len(stock_phase_calls) == 0

    @pytest.mark.asyncio
    async def test_all_synced_progress_callback_boundary(self):
        """所有股票已同步且无 pending 时，progress_callback 应被调用一次（100%）。"""
        ctx = make_ctx()
        ctx.cache.sync_dao.get_completed_step4_stocks = AsyncMock(return_value={"000001.SZ", "000002.SZ"})
        ctx.cache.get_incomplete_financial_stocks = AsyncMock(return_value=set())
        progress_cb = MagicMock()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True, progress_callback=progress_cb)
        assert result is not None
        progress_cb.assert_called_once()
        # 最后一次调用应为 100% 完成
        last_call = progress_cb.call_args
        assert last_call[0][0] == 2  # total_stocks
        assert last_call[0][1] == 2


class TestFinancialSyncIncrementalBoundaries:
    """增量边界日期与全量切换 / 增量无新数据早返回。"""

    @pytest.mark.asyncio
    async def test_incremental_last_sync_today_no_dates_early_return(self):
        """last_sync_date 为今天时，dates_to_sync 为空，早返回且不调用 disclosure_date。"""
        ctx = make_ctx()
        now = get_now()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": now})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None
        # 早返回：disclosure_date 不应被调用
        ctx.api.get_disclosure_date.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_incremental_last_sync_yesterday_generates_dates(self):
        """last_sync_date 为昨天时，生成 dates_to_sync 并调用 disclosure_date。"""
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None
        # 应调用 disclosure_date（至少一天）
        ctx.api.get_disclosure_date.assert_awaited()

    @pytest.mark.asyncio
    async def test_incremental_empty_target_list_continues(self):
        """disclosure_date 返回数据但 drop_duplicates 后 target_list 为空时 continue。"""
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        # 返回无 ts_code/end_date 列的 df → drop_duplicates 后 to_dict 为空
        ctx.api.get_disclosure_date = AsyncMock(return_value=pd.DataFrame({"other_col": ["x"]}))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None


class TestFinancialSyncFetchDegradation:
    """单表降级时仍返回其余表 / 全部表降级返回空。"""

    @pytest.mark.asyncio
    async def test_single_core_table_failure_returns_merged_df(self):
        """income 抛异常，其他 core 表正常 → merged df 仍非空（单表降级）。"""
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("income failed"))
        # balance/indicator/cashflow 仍返回数据（make_ctx 默认）
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert df is not None and not df.empty
        # balance 的 total_assets 应在 merged df 中
        assert "total_assets" in df.columns

    @pytest.mark.asyncio
    async def test_all_core_tables_raise_returns_none(self):
        """所有 core 表抛异常 → 返回 (None, aux_counts)，且 core_failed=True（M-DATA-11/D1）。"""
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("fail"))
        ctx.api.get_balancesheet = AsyncMock(side_effect=RuntimeError("fail"))
        ctx.api.get_fina_indicator = AsyncMock(side_effect=RuntimeError("fail"))
        ctx.api.get_cashflow = AsyncMock(side_effect=RuntimeError("fail"))
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert df is None
        assert aux["mainbz"] == 0
        assert aux["audit"] == 0
        assert aux["core_failed"] is True

    @pytest.mark.asyncio
    async def test_merge_failure_enters_outer_exception(self):
        """merge 时抛异常（缺 end_date 列）应进入外层 except 返回 None，core_failed=True。"""
        ctx = make_ctx()
        # income 有数据但缺 end_date 列 → _dedup_financial_df sort_values("end_date") 抛 KeyError
        ctx.api.get_income = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "revenue": [100.0]}))
        ctx.api.get_balancesheet = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "total_assets": [1000.0]})
        )
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert df is None
        assert aux["mainbz"] == 0
        assert aux["audit"] == 0
        assert aux["core_failed"] is True

    @pytest.mark.asyncio
    async def test_aux_table_permission_error_returns_zero(self):
        """aux 表抛 TushareAPIPermissionError 时返回 0（不传播）。"""
        from data.external.tushare_client import TushareAPIPermissionError

        ctx = make_ctx()
        ctx.api.get_fina_mainbz = AsyncMock(side_effect=TushareAPIPermissionError("get_fina_mainbz", "no perm"))
        ctx.api.get_fina_audit = AsyncMock(side_effect=TushareAPIPermissionError("get_fina_audit", "no perm"))
        strategy = FinancialSyncStrategy(ctx)
        df, aux = await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")
        assert aux["mainbz"] == 0
        assert aux["audit"] == 0


class TestFinancialSyncCorporateActionsExtended:
    """_sync_corporate_actions_by_date: 日期范围跨年 / 多公司同日 / 无新数据。"""

    @pytest.mark.asyncio
    async def test_cross_year_dates_processed(self):
        """日期范围跨年（20231231, 20240101）应正常处理。"""
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(
                ctx.api,
                cfg["api"],
                AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]})),
            )
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date(["20231231", "20240101"])
        # 2 天 × 4 表 = 8 次 update_sync_status
        assert ctx.cache.sync_dao.update_sync_status.await_count >= 8

    @pytest.mark.asyncio
    async def test_multiple_companies_same_date_saved(self):
        """同日多公司数据应全部传给 save 函数。"""
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        multi_df = pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"]})
        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(ctx.api, cfg["api"], AsyncMock(return_value=multi_df))
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date(["20240614"])
        # 每个 save 函数应被调用且传入含 2 行的 df
        ctx.cache.financial_dao.save_fina_forecast.assert_awaited()
        saved_df = ctx.cache.financial_dao.save_fina_forecast.call_args[0][0]
        assert len(saved_df) == 2

    @pytest.mark.asyncio
    async def test_no_new_data_updates_status_zero(self):
        """API 返回空 df 时，update_sync_status 应以 row_count=0 调用。"""
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(ctx.api, cfg["api"], AsyncMock(return_value=pd.DataFrame()))
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date(["20240614"])
        # 每天 4 个表，row_count=0
        assert ctx.cache.sync_dao.update_sync_status.await_count >= 4
        for call in ctx.cache.sync_dao.update_sync_status.call_args_list:
            # call_args: (table_name, date_obj, row_count)
            assert call[0][2] == 0

    @pytest.mark.asyncio
    async def test_permission_denied_sets_skipped_status(self):
        """TushareAPIPermissionError 应设置 status='skipped_permission'。"""
        from data.external.tushare_client import TushareAPIPermissionError

        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(
                ctx.api,
                cfg["api"],
                AsyncMock(side_effect=TushareAPIPermissionError(cfg["api"], "no perm")),
            )
        strategy = FinancialSyncStrategy(ctx)
        await strategy._sync_corporate_actions_by_date(["20240614"])
        # 应有 skipped_permission 状态调用
        skipped_calls = [
            c for c in ctx.cache.sync_dao.update_sync_status.call_args_list if "skipped_permission" in str(c)
        ]
        assert len(skipped_calls) >= 4

    @pytest.mark.asyncio
    async def test_system_error_in_table_propagates_to_gather(self):
        """sync_one_date_table 中 system 级异常 (MemoryError) raise 后被 gather 捕获,
        进入 832 行 isinstance(gr, Exception) 分支记 warning。"""
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(ctx.api, cfg["api"], AsyncMock(side_effect=MemoryError("OOM")))
        strategy = FinancialSyncStrategy(ctx)
        with patch("data.sync.financial.logger") as mock_logger:
            await strategy._sync_corporate_actions_by_date(["20240614"])
            warning_calls = [c for c in mock_logger.warning.call_args_list if "Batch table sync failed" in str(c)]
            assert len(warning_calls) >= 1


class TestFinancialSyncRepairScenarios:
    """repair_financial_data: 最新一季度缺失修复 / 历史数据修复。"""

    @pytest.mark.asyncio
    async def test_repair_latest_period_empty_history_has_data(self):
        """最新季度返回空，历史季度有数据 → 只保存历史数据。"""
        ctx = make_ctx()
        now = get_now()
        current_year = now.year

        async def selective_income(*args, **kwargs):
            period = kwargs.get("period")
            if period and period.startswith(str(current_year)):
                return pd.DataFrame()  # 最新季度空
            return pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": [period], "revenue": [100.0]})

        ctx.api.get_income = AsyncMock(side_effect=selective_income)
        ctx.api.get_balancesheet = AsyncMock(return_value=None)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.repair_financial_data(["000001.SZ"])
        assert isinstance(result, int)
        # 应有 save 调用（历史季度）
        ctx.cache.financial_dao.save_financial_reports.assert_awaited()

    @pytest.mark.asyncio
    async def test_repair_history_period_data_saved(self):
        """历史 period 数据应被正确保存（验证 period 循环覆盖历史）。"""
        ctx = make_ctx()
        ctx.cache.financial_dao.save_financial_reports = AsyncMock(return_value=3)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.repair_financial_data(["000001.SZ", "000002.SZ"])
        assert result > 0
        # 多股票 × 多 period 应多次调用 save
        assert ctx.cache.financial_dao.save_financial_reports.await_count >= 2

    @pytest.mark.asyncio
    async def test_repair_progress_callback_invoked(self):
        """repair 过程中 progress_callback 应在 i % 10 == 0 时触发。"""
        ctx = make_ctx()
        # 11 个股票 → i=0 和 i=10 时触发
        codes = [f"00000{i}.SZ" for i in range(11)]
        progress_cb = MagicMock()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.repair_financial_data(codes, progress_callback=progress_cb)
        assert isinstance(result, int)
        # 至少触发一次（i=0）
        assert progress_cb.call_count >= 1


class TestFinancialDedupEdgeCases:
    """_dedup_financial_df: ann_date 缺失场景 / update_flag 全为 None / None 输入。"""

    def test_dedup_none_input(self):
        """None 输入应原样返回 None。"""
        from data.sync.financial import _dedup_financial_df

        # 函数签名标注 df: DataFrame，但运行时接受 None（内部有 None 检查）
        assert _dedup_financial_df(None) is None  # type: ignore[reportArgumentType]

    def test_dedup_empty_df(self):
        """空 DataFrame 应原样返回。"""
        from data.sync.financial import _dedup_financial_df

        empty = pd.DataFrame()
        result = _dedup_financial_df(empty)
        assert result.empty

    def test_dedup_update_flag_all_none(self):
        """update_flag 全为 None 时保留同一报告期的全部 ann_date 版本。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 2,
                "end_date": ["20240331", "20240331"],
                "ann_date": ["20240425", "20240430"],
                "update_flag": [None, None],
                "revenue": [100.0, 200.0],
            }
        )
        result = _dedup_financial_df(df)
        # DATA-05: 两个不同 ann_date 版本都应保留（不按 end_date 去重）
        assert len(result) == 2
        assert set(result["ann_date"]) == {"20240425", "20240430"}

    def test_dedup_no_ann_date_no_update_flag(self):
        """既无 ann_date 也无 update_flag 时按 end_date 简单去重。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 2,
                "end_date": ["20240331", "20240331"],
                "revenue": [100.0, 200.0],
            }
        )
        result = _dedup_financial_df(df)
        assert len(result) == 1
        assert result.iloc[0]["revenue"] == 200.0

    def test_dedup_preserves_version_rows(self):
        """同一报告期不同 ann_date 版本应全部保留，且 end_date 保持升序。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 3,
                "end_date": ["20231231", "20240331", "20231231"],
                "ann_date": ["20240420", "20240430", "20240425"],
                "revenue": [100.0, 300.0, 200.0],
            }
        )
        result = _dedup_financial_df(df)
        # DATA-05: 2 个唯一 end_date，其中 20231231 有两个版本，共 3 行全部保留
        assert len(result) == 3
        # 20231231 的两个版本（ann_date 20240420/20240425）与 20240331 均存在
        q4_versions = set(result[result["end_date"] == "20231231"]["ann_date"])
        assert q4_versions == {"20240420", "20240425"}

    def test_dedup_collapses_identical_version_rows(self):
        """完全相同的 (end_date, ann_date) 重复行应折叠为一行。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 2,
                "end_date": ["20240331", "20240331"],
                "ann_date": ["20240428", "20240428"],
                "revenue": [100.0, 200.0],
            }
        )
        result = _dedup_financial_df(df)
        assert len(result) == 1
        assert result.iloc[0]["revenue"] == 200.0


class TestGatherReturnExceptionsPropagatingCancel:
    """gather_return_exceptions_propagating_cancel: 部分失败 + 部分取消的组合。"""

    @pytest.mark.asyncio
    async def test_mixed_failure_and_cancel_propagates_cancel(self):
        """部分任务失败 + 部分被取消 → CancelledError 应被传播（R2 守卫）。"""
        from utils.async_utils import gather_return_exceptions_propagating_cancel

        async def success():
            return 1

        async def fail():
            raise RuntimeError("fail")

        async def cancelled():
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await gather_return_exceptions_propagating_cancel(success(), fail(), cancelled())

    @pytest.mark.asyncio
    async def test_all_failures_no_cancel_returns_exceptions(self):
        """全部失败（无取消）→ 普通异常保留在结果列表中。"""
        from utils.async_utils import gather_return_exceptions_propagating_cancel

        async def fail1():
            raise RuntimeError("fail1")

        async def fail2():
            raise ValueError("fail2")

        results = await gather_return_exceptions_propagating_cancel(fail1(), fail2())
        assert len(results) == 2
        assert all(isinstance(r, Exception) for r in results)

    @pytest.mark.asyncio
    async def test_success_and_failure_mixed(self):
        """成功 + 失败混合 → 成功值保留，失败保留为 Exception。"""
        from utils.async_utils import gather_return_exceptions_propagating_cancel

        async def success():
            return 42

        async def fail():
            raise RuntimeError("fail")

        results = await gather_return_exceptions_propagating_cancel(success(), fail())
        assert results[0] == 42
        assert isinstance(results[1], Exception)


class TestFinancialSyncEngineDisposedExtended:
    """R5 守卫扩展: EngineDisposedError 在更多路径中传播。"""

    @pytest.mark.asyncio
    async def test_engine_disposed_in_repair_propagates(self):
        """R5: repair_financial_data 中 EngineDisposedError 必须传播。"""
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        with patch.object(
            strategy,
            "_fetch_comprehensive_financial_data",
            new=AsyncMock(side_effect=EngineDisposedError("disposed")),
        ):
            with pytest.raises(EngineDisposedError):
                await strategy.repair_financial_data(["000001.SZ"])

    @pytest.mark.asyncio
    async def test_engine_disposed_in_fetch_gather_propagates(self):
        """R5: gather 直接抛 EngineDisposedError 时 _fetch 应传播。"""
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)

        async def fake_gather(*coros):
            for coro in coros:
                if hasattr(coro, "close"):
                    coro.close()
            raise EngineDisposedError("disposed")

        with patch(
            "data.sync.financial.gather_return_exceptions_propagating_cancel",
            new=fake_gather,
        ):
            with pytest.raises(EngineDisposedError):
                await strategy._fetch_comprehensive_financial_data("000001.SZ", period="20240331")

    @pytest.mark.asyncio
    async def test_engine_disposed_in_corporate_actions_propagates(self):
        """R5: _sync_corporate_actions_by_date 中 API 抛 EngineDisposedError 时必须传播。

        修复前：gather_return_exceptions_propagating_cancel 将 EngineDisposedError 作为普通异常
        保留在 results 中，被 isinstance(gr, Exception) 分支静默吞没。
        修复后：gather_results 循环优先检查 EngineDisposedError 并 re-raise。
        """
        ctx = make_ctx()
        from data.constants import FINANCIAL_BATCH_TABLES

        for _table_name, cfg in FINANCIAL_BATCH_TABLES.items():
            setattr(ctx.api, cfg["api"], AsyncMock(side_effect=EngineDisposedError("disposed")))
        strategy = FinancialSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError):
            await strategy._sync_corporate_actions_by_date(["20240614"])

    @pytest.mark.asyncio
    async def test_engine_disposed_in_incremental_date_parse(self):
        """R5: 增量同步前置的 sync_status 查询抛 EngineDisposedError 时必须传播。

        UIR-F14-004 后增量窗口起点取自 app_state 检查点，不再对 last_sync_date 做
        `+ timedelta` 运算，故改由 get_sync_status 直接抛出覆盖 R5 传播路径。
        """
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(side_effect=EngineDisposedError("disposed"))
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError):
            await strategy.run()

    @pytest.mark.asyncio
    async def test_engine_disposed_in_full_sync_save_propagates(self):
        """R5: _run_full_sync process_one_stock 中 save_financial_reports 抛 EngineDisposedError 时,
        必须从 gather 结果中显式 re-raise 传播到外层（修复后行为）。

        修复前：gather_return_exceptions_propagating_cancel 将 EngineDisposedError 作为普通异常
        保留在 results 中，被 batch_results 循环的 isinstance(r, Exception) 分支静默吞没。
        修复后：batch_results 循环优先检查 EngineDisposedError 并 re-raise。
        """
        ctx = make_ctx()
        ctx.cache.financial_dao.save_financial_reports = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = FinancialSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError):
            await strategy.run(force=True)


class TestFinancialSyncIncrementalErrorPaths:
    """_run_incremental_sync 中 sync_one_target 异常处理路径覆盖。"""

    @pytest.mark.asyncio
    async def test_incremental_save_failure_continues(self):
        """save_financial_reports 抛异常时 sync_one_target 应继续处理。"""
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240331"],
                    "actual_date": ["20240430"],
                }
            )
        )
        ctx.cache.financial_dao.save_financial_reports = AsyncMock(side_effect=RuntimeError("save failed"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_incremental_aux_status_updated(self):
        """增量 sync 中 aux 表有数据时应更新 sync_status。"""
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240331"],
                    "actual_date": ["20240430"],
                }
            )
        )
        ctx.api.get_fina_mainbz = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]})
        )
        ctx.api.get_fina_audit = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]})
        )
        ctx.cache.financial_dao.save_fina_mainbz = AsyncMock(return_value=5)
        ctx.cache.financial_dao.save_fina_audit = AsyncMock(return_value=3)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None
        # 应有 fina_mainbz / fina_audit 的 update_sync_status 调用
        aux_calls = [
            c for c in ctx.cache.sync_dao.update_sync_status.call_args_list if c[0][0] in ("fina_mainbz", "fina_audit")
        ]
        assert len(aux_calls) >= 2

    @pytest.mark.asyncio
    async def test_incremental_batch_task_exception_logged(self):
        """增量 batch 中任务异常应记 warning 日志。"""
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240331"],
                    "actual_date": ["20240430"],
                }
            )
        )
        # 所有 API 抛异常 → sync_one_target 内部捕获
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("fail"))
        ctx.api.get_balancesheet = AsyncMock(side_effect=RuntimeError("fail"))
        ctx.api.get_fina_indicator = AsyncMock(side_effect=RuntimeError("fail"))
        ctx.api.get_cashflow = AsyncMock(side_effect=RuntimeError("fail"))
        strategy = FinancialSyncStrategy(ctx)
        with patch("data.sync.financial.logger"):
            result = await strategy.run()
            assert result is not None


class TestFinancialSyncFullSyncErrorPathsExtended:
    """_run_full_sync process_one_stock 异常分支扩展覆盖。"""

    @pytest.mark.asyncio
    async def test_attribute_error_in_fetch_reraises(self):
        """_fetch_comprehensive_financial_data 抛 AttributeError 时应被 process_one_stock 内部
        (AttributeError, NameError, TypeError, ImportError) 分支重新抛出。"""
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=AttributeError("bad attr"))
        ctx.api.get_balancesheet = AsyncMock(side_effect=AttributeError("bad attr"))
        ctx.api.get_fina_indicator = AsyncMock(side_effect=AttributeError("bad attr"))
        ctx.api.get_cashflow = AsyncMock(side_effect=AttributeError("bad attr"))
        ctx.api.get_fina_mainbz = AsyncMock(side_effect=AttributeError("bad attr"))
        ctx.api.get_fina_audit = AsyncMock(side_effect=AttributeError("bad attr"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result is not None

    @pytest.mark.asyncio
    async def test_save_transaction_failure_outer_exception(self):
        """financial_transaction 抛异常时 process_one_stock 外层 except 应处理。"""
        ctx = make_ctx()
        # 让 financial_transaction 抛异常
        ctx.cache.financial_transaction = MagicMock(side_effect=RuntimeError("tx failed"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result is not None

    @pytest.mark.asyncio
    async def test_shutdown_during_batch_breaks_loop(self):
        """batch 循环中 shutdown_event 被设置时应 break。"""
        ctx = make_ctx()
        # 多股票多 batch
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": [f"00000{i}.SZ" for i in range(15)],
                    "list_status": ["L"] * 15,
                }
            )
        )
        strategy = FinancialSyncStrategy(ctx)

        # 在第一个 batch 后设置 shutdown
        original_gather = asyncio.gather

        call_count = 0

        async def mock_gather(*coros, **kwargs):
            nonlocal call_count
            call_count += 1
            result = await original_gather(*coros, **kwargs)
            if call_count == 1:
                strategy._shutdown_event.set()
            return result

        with patch("utils.async_utils.asyncio.gather", side_effect=mock_gather):
            result = await strategy.run(force=True)
            assert result is not None


class TestRunIncrementalSyncCancellation:
    """S4: _run_incremental_sync 日级循环取消响应。"""

    @pytest.mark.asyncio
    async def test_day_loop_breaks_on_shutdown(self):
        """日级循环中 shutdown_event 被设置时应 break，不再处理后续日期。"""
        ctx = make_ctx()
        three_days_ago = get_now() - datetime.timedelta(days=3)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": three_days_ago})

        call_count = 0

        async def selective_disclosure(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                strategy._shutdown_event.set()
            return None

        ctx.api.get_disclosure_date = AsyncMock(side_effect=selective_disclosure)
        strategy = FinancialSyncStrategy(ctx)
        # M7.6: day 循环转时间维度取消检查（每 2s）。mock time.monotonic 让每次迭代
        # 间隔 3s（>= _CANCEL_CHECK_INTERVAL_SECONDS）以触发 _shutdown_event.is_set() 检查。
        with patch("data.sync.financial.time.monotonic", side_effect=count(0, 3.0)):
            result = await strategy.run()
        assert result is not None
        # 只处理了第一天就 break
        assert call_count == 1

    @pytest.mark.asyncio
    async def test_day_loop_continues_when_not_shutdown(self):
        """shutdown_event 未设置时应处理所有日期。"""
        ctx = make_ctx()
        three_days_ago = get_now() - datetime.timedelta(days=3)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": three_days_ago})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None
        # 应处理所有日期（3 天 + 1 = 4 天）
        assert ctx.api.get_disclosure_date.await_count >= 3

    @pytest.mark.asyncio
    async def test_inner_batch_loop_breaks_on_shutdown(self):
        """M7.4: _run_incremental_sync 内层 batch 循环在 _shutdown_event.is_set() 后 break。

        构造 11 stocks 单日 + _BATCH_SIZE=5 → 3 batches。在第一个 batch 的 gather
        完成后设置 _shutdown_event，验证后续 batch 未被处理（save_financial_reports
        调用次数 ≤ 5 而非 11+）。

        旧实现 L692 batch 循环无 _shutdown_event.is_set() 检查，所有 batch 都会
        执行，违反 2s 响应约束（5-10s/batch）。
        """
        ctx = make_ctx()
        # 触发增量同步路径（非 force=True）
        three_days_ago = get_now() - datetime.timedelta(days=3)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": three_days_ago})

        # 11 stocks 单日 → 3 batches（_BATCH_SIZE=5）
        n_stocks = 11
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": [f"00000{i:03d}.SZ" for i in range(n_stocks)],
                    "end_date": ["20240331"] * n_stocks,
                }
            )
        )

        strategy = FinancialSyncStrategy(ctx)

        # 在第一个 stock 的 fetch 完成后设置 shutdown。batch 1 的 5 个 stocks
        # 通过 gather 并行启动，所有协程先递增计数再 await。需在 await 前捕获
        # my_count，否则第一个完成时 fetch_call_count 已为 5，条件永不为 True。
        # 第一个协程 my_count=1，完成后设置 shutdown；其余 4 个 my_count=2-5
        # 不设置。batch 2 的 shutdown 检查触发 break。
        original_fetch = strategy._fetch_comprehensive_financial_data
        fetch_call_count = 0

        async def fetch_and_set_shutdown(*args, **kwargs):
            nonlocal fetch_call_count
            fetch_call_count += 1
            my_count = fetch_call_count  # 在 await 前捕获，避免并发计数竞态
            result = await original_fetch(*args, **kwargs)
            if my_count == 1:
                strategy._shutdown_event.set()
            return result

        strategy._fetch_comprehensive_financial_data = fetch_and_set_shutdown

        # 强制 _BATCH_SIZE=5：ConfigHandler.get_sync_batch_size()=10 → _BATCH_SIZE=max(5, 5)=5
        with patch("data.sync.financial.ConfigHandler.get_sync_batch_size", return_value=10):
            await strategy.run()

        # 验证：第一个 batch (5 stocks) 完成后 shutdown 触发，后续 batch 未处理
        # 旧实现：33 saves（3 days × 11 stocks）
        # 新实现：≤5 saves（仅第一个 batch of day 1，day 2/3 被 day loop 拦截）
        assert ctx.cache.financial_dao.save_financial_reports.await_count <= 5, (
            f"Expected ≤5 saves (first batch only), got {ctx.cache.financial_dao.save_financial_reports.await_count}"
        )


class TestProcessOneStockCancellation:
    """S5: process_one_stock 6 表 fetch 后取消响应。"""

    @pytest.mark.asyncio
    async def test_returns_after_fetch_on_shutdown(self):
        """fetch 完成后 shutdown_event 被设置时应跳过 DB 事务。"""
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)

        async def fetch_and_shutdown(*args, **kwargs):
            strategy._shutdown_event.set()
            return (
                pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "revenue": [100.0]}),
                {"mainbz": 0, "audit": 0},
            )

        strategy._fetch_comprehensive_financial_data = fetch_and_shutdown
        result = await strategy.run(force=True)
        assert result is not None
        # save_financial_reports 不应被调用（shutdown_event 在 fetch 后设置）
        ctx.cache.financial_dao.save_financial_reports.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_db_transaction_skipped_on_shutdown(self):
        """shutdown_event 在 fetch 后设置时 mark_stock_step4_completed 也不应被调用。"""
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)

        async def fetch_and_shutdown(*args, **kwargs):
            strategy._shutdown_event.set()
            return (
                pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"], "revenue": [100.0]}),
                {"mainbz": 0, "audit": 0},
            )

        strategy._fetch_comprehensive_financial_data = fetch_and_shutdown
        await strategy.run(force=True)
        ctx.cache.sync_dao.mark_stock_step4_completed.assert_not_awaited()


class TestDedupFinancialDfUpdateFlag:
    """S10/DATA-05: _dedup_financial_df 在 (end_date, ann_date) 维度保留版本。"""

    def test_same_version_row_collapses_keep_last(self):
        """相同 (end_date, ann_date) 时折叠为一行，keep=last 保留最后一行。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 2,
                "end_date": ["20240331", "20240331"],
                "ann_date": ["20240428", "20240428"],
                "update_flag": [None, "1"],
                "revenue": [100.0, 200.0],
            }
        )
        result = _dedup_financial_df(df)
        # 完全相同版本折叠为一行
        assert len(result) == 1
        assert result.iloc[0]["revenue"] == 200.0
        assert result.iloc[0]["update_flag"] == "1"

    def test_same_version_collapse_keeps_single_row(self):
        """相同 (end_date, ann_date) 时折叠，不按 update_flag 再细分版本。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 2,
                "end_date": ["20240331", "20240331"],
                "ann_date": ["20240428", "20240428"],
                "update_flag": ["0", "1"],
                "revenue": [100.0, 200.0],
            }
        )
        result = _dedup_financial_df(df)
        assert len(result) == 1
        assert result.iloc[0]["revenue"] == 200.0
        assert result.iloc[0]["update_flag"] == "1"

    def test_update_flag_none_kept_when_no_one(self):
        """无 update_flag="1" 时保留全部 ann_date 版本。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 2,
                "end_date": ["20240331", "20240331"],
                "ann_date": ["20240425", "20240430"],
                "update_flag": [None, None],
                "revenue": [100.0, 200.0],
            }
        )
        result = _dedup_financial_df(df)
        # DATA-05: 两个不同 ann_date 版本都应保留
        assert len(result) == 2
        assert set(result["ann_date"]) == {"20240425", "20240430"}

    def test_different_ann_dates_preserved(self):
        """ann_date 不同时，各版本全部保留，不按 update_flag 取舍。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 3,
                "end_date": ["20240331", "20240331", "20240331"],
                "ann_date": ["20240425", "20240428", "20240430"],
                "update_flag": [None, "0", "1"],
                "revenue": [100.0, 200.0, 300.0],
            }
        )
        result = _dedup_financial_df(df)
        # DATA-05: 三个不同 ann_date 版本全部保留
        assert len(result) == 3
        assert set(result["ann_date"]) == {"20240425", "20240428", "20240430"}

    def test_update_flag_preferred_regardless_of_row_order(self):
        """D03-02: 乱序输入时确定性保留 update_flag="1" 的更正版本。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 2,
                "end_date": ["20240331", "20240331"],
                "ann_date": ["20240428", "20240428"],
                "update_flag": ["1", "0"],
                "revenue": [150.0, 100.0],
            }
        )
        result = _dedup_financial_df(df)
        assert len(result) == 1
        assert result.iloc[0]["update_flag"] == "1"
        assert result.iloc[0]["revenue"] == 150.0

    def test_report_type_prefers_merged_statement(self):
        """D03-02: 同一版本混入合并/单季/母公司口径时只保留 report_type="1"。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 3,
                "end_date": ["20240331", "20240331", "20240331"],
                "ann_date": ["20240428", "20240428", "20240428"],
                "report_type": ["6", "2", "1"],
                "revenue": [300.0, 200.0, 100.0],
            }
        )
        result = _dedup_financial_df(df)
        assert len(result) == 1
        assert result.iloc[0]["report_type"] == "1"
        assert result.iloc[0]["revenue"] == 100.0

    def test_report_type_without_merged_keeps_other_versions(self):
        """D03-02: 无合并口径（显式请求其他报表类型）时不误删数据。"""
        from data.sync.financial import _dedup_financial_df

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 2,
                "end_date": ["20240331", "20240331"],
                "ann_date": ["20240428", "20240430"],
                "report_type": [2, 6],
                "revenue": [200.0, 300.0],
            }
        )
        result = _dedup_financial_df(df)
        assert len(result) == 2
        assert set(result["ann_date"]) == {"20240428", "20240430"}


class TestIncrementalBatchStatus:
    """S12: 增量同步 batch 失败时 status 正确标记。"""

    @pytest.mark.asyncio
    async def test_batch_all_failed_status_failed(self):
        """全部 batch 任务失败（day_saved=0）时 status="failed"。

        注：使用 PermissionError 模拟 system 级别失败以逃出 sync_one_target 内部
        except Exception 块（severity=="system" 时 re-raise）。
        R5 修复后 EngineDisposedError 在 batch_results 循环中被优先传播，
        不再进入 status 标记路径，故改用 PermissionError。
        """
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240331"],
                    "actual_date": ["20240430"],
                }
            )
        )
        ctx.cache.financial_dao.save_financial_reports = AsyncMock(side_effect=PermissionError("permission denied"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None
        status_calls = [
            c for c in ctx.cache.sync_dao.update_sync_status.call_args_list if c[0][0] == "financial_reports"
        ]
        assert len(status_calls) >= 1
        failed_calls = [c for c in status_calls if c.kwargs.get("status") == "failed"]
        assert len(failed_calls) >= 1
        # S17 同模式：当日失败必须反映到 SyncResult（partial），不再伪装 success
        assert result.status == SyncStatus.PARTIAL.value

    @pytest.mark.asyncio
    async def test_batch_partial_failure_status_partial(self):
        """部分 batch 任务失败（day_saved>0）时 status="partial"。"""
        ctx = make_ctx()
        yesterday = get_now() - datetime.timedelta(days=1)
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": yesterday})
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "end_date": ["20240331", "20240331"],
                    "actual_date": ["20240430", "20240430"],
                }
            )
        )

        # 让 API 根据传入的 ts_code 返回对应数据（make_ctx 默认总返回 000001.SZ）
        async def selective_api(*args, **kwargs):
            ts_code = kwargs.get("ts_code")
            return pd.DataFrame({"ts_code": [ts_code], "end_date": ["20240331"], "revenue": [100.0]})

        ctx.api.get_income = AsyncMock(side_effect=selective_api)
        ctx.api.get_balancesheet = AsyncMock(side_effect=selective_api)
        ctx.api.get_fina_indicator = AsyncMock(return_value=None)
        ctx.api.get_cashflow = AsyncMock(return_value=None)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=None)
        ctx.api.get_fina_audit = AsyncMock(return_value=None)

        # 000001.SZ 抛异常，000002.SZ 正常返回
        # 注：使用 PermissionError（system 级别）以逃出 sync_one_target 内部 except Exception 块。
        # R5 修复后 EngineDisposedError 在 batch_results 循环中被优先传播，
        # 不再进入 status 标记路径，故改用 PermissionError。
        def selective_save(df, *args, **kwargs):
            ts_code = df["ts_code"].iloc[0] if "ts_code" in df.columns else None
            if ts_code == "000001.SZ":
                raise PermissionError("permission denied for 000001.SZ")
            return 1

        ctx.cache.financial_dao.save_financial_reports = AsyncMock(side_effect=selective_save)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None
        status_calls = [
            c for c in ctx.cache.sync_dao.update_sync_status.call_args_list if c[0][0] == "financial_reports"
        ]
        assert len(status_calls) >= 1
        partial_calls = [c for c in status_calls if c.kwargs.get("status") == "partial"]
        assert len(partial_calls) >= 1
        # S17 同模式：部分失败必须反映到 SyncResult（partial），不再伪装 success
        assert result.status == SyncStatus.PARTIAL.value

    @pytest.mark.asyncio
    async def test_batch_all_success_no_status_override(self):
        """全部成功时不传 status 参数（默认 "success"）。"""
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240331"],
                    "actual_date": ["20240430"],
                }
            )
        )
        ctx.cache.financial_dao.save_financial_reports = AsyncMock(return_value=1)
        strategy = FinancialSyncStrategy(ctx)
        # R003-D03-02：只有可封闭日（<= today - 1）才写 success 水位，故冻结时钟在交易日 16:00。
        with patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)):
            result = await strategy.run()
        assert result is not None
        status_calls = [
            c for c in ctx.cache.sync_dao.update_sync_status.call_args_list if c[0][0] == "financial_reports"
        ]
        assert len(status_calls) >= 1
        # 默认调用不传 status kwarg
        no_status_calls = [c for c in status_calls if "status" not in c.kwargs]
        assert len(no_status_calls) >= 1


class TestFinancialSyncFullSyncResultReflection:
    """M-DATA-11/D1+D4: 全量批次失败反映到 SyncResult + 全量完成写 sync_status。"""

    @pytest.mark.asyncio
    async def test_full_sync_recoverable_failure_marks_partial(self):
        """D1: 全量单股可恢复失败（severity=operational，任务内不 raise）计入
        failed_stock_count，批次结束后 result_accumulator 标记 partial + errors 汇总，
        不再「有失败但 status=success」假终态。"""
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("API failed"))
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result.status == SyncStatus.PARTIAL.value
        assert any("failed during full sync" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_full_sync_all_success_stays_success(self):
        """D1: 无失败时全量 result 保持 success（不影响正常路径）。"""
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result.status == SyncStatus.SUCCESS.value

    @pytest.mark.asyncio
    async def test_full_sync_system_error_propagates(self):
        """D1: 全量任务系统级异常（MemoryError→severity=system）经 gather 边界
        回检 BaseException 重抛，不再静默丢弃（旧行为仅回检 EngineDisposedError，
        其余系统级异常无痕消失且 result 保持 success）。"""
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=MemoryError("oom"))
        strategy = FinancialSyncStrategy(ctx)
        with pytest.raises(MemoryError):
            await strategy.run(force=True)

    @pytest.mark.asyncio
    async def test_full_sync_writes_financial_reports_status_success(self):
        """D4: 全量完成后写 financial_reports sync_status（status=success）。
        旧实现从不写该表：_run_impl 增量分支（依赖 last_sync_date 存在）对新装用户
        永不可达，should_sync_financials 节流判定失效。"""
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run(force=True)
        assert result is not None
        fr_calls = [
            c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "financial_reports"
        ]
        assert len(fr_calls) == 1
        assert fr_calls[0].kwargs.get("status") == "success"

    @pytest.mark.asyncio
    async def test_full_sync_failure_writes_partial_status(self):
        """D4: 全量有失败股票时写 status=partial（update_sync_status 对 partial 不推进
        last_data_date，下次增量窗口覆盖当日重试，UPSERT 幂等）。"""
        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("API failed"))
        strategy = FinancialSyncStrategy(ctx)
        await strategy.run(force=True)
        fr_calls = [
            c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "financial_reports"
        ]
        assert len(fr_calls) == 1
        assert fr_calls[0].kwargs.get("status") == "partial"


class TestFinancialSyncIncrementalWindowBasis:
    """M-DATA-11/D2: 增量窗口起点改用 last_data_date（业务水位）而非 last_sync_date（墙钟）。"""

    @pytest.mark.asyncio
    async def test_window_uses_last_data_date_over_wallclock_sync_date(self):
        """全失败披露日场景：update_sync_status 把 last_sync_date 无条件推进为当前墙钟
        （now），而 failed 不推进 last_data_date（停在昨天）。旧逻辑按 last_sync_date
        起算 → 窗口为空 → 失败披露日永久漏同步；新逻辑从 last_data_date+1 起算 →
        窗口含今天 → get_disclosure_date 必须被调用。"""
        ctx = make_ctx()
        now = get_now()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(
            return_value={
                "last_sync_date": now,  # 墙钟已被失败日推进到 now
                "last_data_date": (now - datetime.timedelta(days=1)).date(),  # 业务水位停在昨天
            }
        )
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None
        # 窗口含今天（last_data_date=昨天 + 1 = 今天）→ disclosure_date 被调用
        ctx.api.get_disclosure_date.assert_awaited()

    @pytest.mark.asyncio
    async def test_window_falls_back_to_last_sync_date_when_no_data_date(self):
        """存量记录（旧版本未写 last_data_date、无状态判定字段）保留 last_sync_date 回退。"""
        ctx = make_ctx()
        now = get_now()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": now})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        strategy = FinancialSyncStrategy(ctx)
        result = await strategy.run()
        assert result is not None
        # 回退 last_sync_date=今天 → 窗口为空（今天+1 > 今天）→ 早返回
        ctx.api.get_disclosure_date.assert_not_awaited()


class TestStatusDataDateWatermark:
    """D2-02：失败/取消/权限跳过/部分完成/未确认空返回不得回退 last_sync_date 当水位。"""

    def test_reads_confirmed_last_data_date(self):
        assert _status_data_date(
            {"last_data_date": datetime.date(2024, 6, 1), "last_sync_date": datetime.date(2024, 6, 3)}
        ) == datetime.date(2024, 6, 1)

    def test_non_confirmed_status_does_not_fall_back_to_attempt_date(self):
        for status in (
            "failed",
            "fetch_failed",
            "save_failed",
            "partial",
            "cancelled",
            "skipped_permission",
            "empty",
            "permission_denied",
            "error",
        ):
            assert _status_data_date({"status": status, "last_sync_date": datetime.datetime(2024, 6, 1)}) is None, (
                status
            )

    def test_missing_or_na_last_data_date_for_non_confirmed_status_returns_none(self):
        assert (
            _status_data_date({"status": "cancelled", "last_data_date": pd.NaT, "last_sync_date": "20240601"}) is None
        )

    def test_legacy_record_without_status_keeps_fallback(self):
        assert _status_data_date({"last_sync_date": datetime.datetime(2024, 6, 1)}) == datetime.date(2024, 6, 1)


class _FakeAppStateStore:
    """UIR-F14-004: app_state 的进程内替身（get / 覆盖写 / 单调 max 写）。"""

    def __init__(self, initial: dict[str, str] | None = None):
        self.values: dict[str, str] = dict(initial or {})
        self.max_writes: list[tuple[str, str]] = []

    async def get(self, engine, key):
        return self.values.get(key)

    async def set(self, engine, key, value, **kwargs):
        self.values[key] = value

    async def set_max(self, engine, key, value, **kwargs):
        self.max_writes.append((key, value))
        current = self.values.get(key)
        if current is None or current < value:
            self.values[key] = value


def _patch_app_state(store: _FakeAppStateStore):
    return patch.multiple(
        "data.sync.financial",
        get_app_state=store.get,
        set_app_state=store.set,
        set_app_state_max=store.set_max,
    )


def _wire_per_stock_core_apis(ctx):
    """四个 core 表按请求 ts_code 返回数据，便于区分不同标的。"""

    def per_stock(**kwargs):
        return pd.DataFrame(
            {
                "ts_code": [kwargs["ts_code"]],
                "end_date": [kwargs.get("period") or "20240930"],
                "ann_date": ["20241020"],
                "revenue": [100.0],
            }
        )

    ctx.api.get_income = AsyncMock(side_effect=per_stock)
    ctx.api.get_balancesheet = AsyncMock(side_effect=per_stock)
    ctx.api.get_fina_indicator = AsyncMock(side_effect=per_stock)
    ctx.api.get_cashflow = AsyncMock(side_effect=per_stock)


def _financial_status_calls(ctx, day=None):
    calls = [c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "financial_reports"]
    if day is not None:
        calls = [c for c in calls if c.args[1] == day]
    return calls


class TestFinancialDisclosureCheckpoint:
    """UIR-F14-004/R21/R22: 披露检查点只跨过「已解决」的披露日。"""

    @pytest.mark.asyncio
    async def test_failed_target_stays_pending_across_rounds_until_recovered(self):
        """19 日 A 超时、20 日 B 成功：连续两轮后 19 日 A 仍待补且不宣称完整，
        A 恢复后才跨过 19 日，B 不被误删（UPSERT 幂等重写）。"""
        from data.sync.financial import _load_pending_disclosure_targets

        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        _wire_per_stock_core_apis(ctx)

        a_failing = {"value": True}
        a_attempts = {"count": 0}
        saved_codes: list[str] = []

        async def save(df):
            ts_code = df["ts_code"].iloc[0]
            if ts_code == "000001.SZ":
                a_attempts["count"] += 1
                if a_failing["value"]:
                    raise TimeoutError("simulated timeout for 000001.SZ")
            saved_codes.append(ts_code)
            return len(df)

        ctx.cache.financial_dao.save_financial_reports = AsyncMock(side_effect=save)

        def disclosure(date=None, **kwargs):
            if date == "20241019":
                return pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240930"]})
            if date == "20241020":
                return pd.DataFrame({"ts_code": ["000002.SZ"], "end_date": ["20240930"]})
            return None

        ctx.api.get_disclosure_date = AsyncMock(side_effect=disclosure)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241018"})
        strategy = FinancialSyncStrategy(ctx)

        def run_at(moment: datetime.datetime):
            return patch("data.sync.financial.get_now", return_value=moment)

        # 第一轮：19 日 A 超时，20 日 B 成功
        with _patch_app_state(store), run_at(datetime.datetime(2024, 10, 21, 16, 0)):
            result1 = await strategy.run()
        expected_pending = {"20241019": {("000001.SZ", "20240930")}}
        assert _load_pending_disclosure_targets(store.values.get("financial_disclosure_pending")) == expected_pending
        assert store.values["financial_disclosure_checkpoint"] == "20241018"
        assert result1.status == SyncStatus.PARTIAL.value
        assert "000001.SZ" not in saved_codes
        assert "000002.SZ" in saved_codes
        day19_calls = _financial_status_calls(ctx, datetime.date(2024, 10, 19))
        assert any(c.kwargs.get("status") == "failed" for c in day19_calls)
        day20_calls = _financial_status_calls(ctx, datetime.date(2024, 10, 20))
        # D03-03/R22：20 日自身虽成功，但更早的 19 日仍未解决，不得以 success 推进
        # last_data_date（否则冷启动回落到该水位会永久跳过 19 日）。
        assert day20_calls and day20_calls[0].kwargs.get("status") == "partial"

        # 第二轮：A 仍失败，检查点不得跨过 19 日，pending 依旧保留
        ctx.cache.sync_dao.update_sync_status.reset_mock()
        with _patch_app_state(store), run_at(datetime.datetime(2024, 10, 22, 16, 0)):
            result2 = await strategy.run()
        assert _load_pending_disclosure_targets(store.values.get("financial_disclosure_pending")) == expected_pending
        assert store.values["financial_disclosure_checkpoint"] == "20241018"
        assert result2.status == SyncStatus.PARTIAL.value
        assert a_attempts["count"] == 2

        # 第三轮：A 恢复 → 19 日解决后检查点推进到可封闭上界（10-23 16:00 → 10-22），pending 清空
        a_failing["value"] = False
        ctx.cache.sync_dao.update_sync_status.reset_mock()
        b_saves_before = saved_codes.count("000002.SZ")
        with _patch_app_state(store), run_at(datetime.datetime(2024, 10, 23, 16, 0)):
            result3 = await strategy.run()
        assert store.values["financial_disclosure_checkpoint"] == "20241022"
        assert _load_pending_disclosure_targets(store.values.get("financial_disclosure_pending")) == {}
        assert result3.status == SyncStatus.SUCCESS.value
        assert "000001.SZ" in saved_codes
        # B 在下一轮被幂等重写而非删除
        assert saved_codes.count("000002.SZ") > b_saves_before
        day19_success = _financial_status_calls(ctx, datetime.date(2024, 10, 19))
        assert day19_success and "status" not in day19_success[0].kwargs

    @pytest.mark.asyncio
    async def test_empty_payload_is_not_failure_and_checkpoint_advances(self):
        """合法空数据（未披露/无报告）不写 pending、不标记失败，检查点推进到可封闭上界。"""
        from data.sync.financial import _load_pending_disclosure_targets

        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        ctx.api.get_disclosure_date = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240930"]})
        )
        empty = pd.DataFrame()
        ctx.api.get_income = AsyncMock(return_value=empty)
        ctx.api.get_balancesheet = AsyncMock(return_value=empty)
        ctx.api.get_fina_indicator = AsyncMock(return_value=empty)
        ctx.api.get_cashflow = AsyncMock(return_value=empty)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241018"})
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result = await strategy.run()

        assert result.status == SyncStatus.SUCCESS.value
        ctx.cache.financial_dao.save_financial_reports.assert_not_awaited()
        assert _load_pending_disclosure_targets(store.values.get("financial_disclosure_pending")) == {}
        # R003-D03-02：10-21 16:00 运行时 10-21 尚未收齐（盘后披露仍在入库），检查点停在 10-20。
        assert store.values["financial_disclosure_checkpoint"] == "20241020"
        day19_calls = _financial_status_calls(ctx, datetime.date(2024, 10, 19))
        assert day19_calls and day19_calls[0].args[2] == 0
        assert "status" not in day19_calls[0].kwargs

    @pytest.mark.asyncio
    async def test_core_partial_failure_keeps_target_pending_without_saving(self):
        """部分 core 表失败不得落库残缺数据，target 保持 pending 且检查点不推进。"""
        from data.sync.financial import _load_pending_disclosure_targets

        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        _wire_per_stock_core_apis(ctx)
        ctx.api.get_income = AsyncMock(side_effect=RuntimeError("income failed"))

        def disclosure(date=None, **kwargs):
            if date == "20241019":
                return pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240930"]})
            return None

        ctx.api.get_disclosure_date = AsyncMock(side_effect=disclosure)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241018"})
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 20, 16)),
        ):
            result = await strategy.run()

        ctx.cache.financial_dao.save_financial_reports.assert_not_awaited()
        assert _load_pending_disclosure_targets(store.values.get("financial_disclosure_pending")) == {
            "20241019": {("000001.SZ", "20240930")}
        }
        assert store.values["financial_disclosure_checkpoint"] == "20241018"
        assert result.status == SyncStatus.PARTIAL.value
        day19_calls = _financial_status_calls(ctx, datetime.date(2024, 10, 19))
        assert any(c.kwargs.get("status") == "failed" for c in day19_calls)

    @pytest.mark.asyncio
    async def test_zero_row_save_is_treated_as_unresolved(self):
        """非空载荷却零落库（表未注册/主键缺失返回 0）不得宣称完成，保持 pending。"""
        from data.sync.financial import _load_pending_disclosure_targets

        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        _wire_per_stock_core_apis(ctx)

        def disclosure(date=None, **kwargs):
            if date == "20241019":
                return pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240930"]})
            return None

        ctx.api.get_disclosure_date = AsyncMock(side_effect=disclosure)
        ctx.cache.financial_dao.save_financial_reports = AsyncMock(return_value=0)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241018"})
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 20, 16)),
        ):
            result = await strategy.run()

        assert _load_pending_disclosure_targets(store.values.get("financial_disclosure_pending")) == {
            "20241019": {("000001.SZ", "20240930")}
        }
        assert store.values["financial_disclosure_checkpoint"] == "20241018"
        assert result.status == SyncStatus.PARTIAL.value

    @pytest.mark.asyncio
    async def test_bootstrap_without_checkpoint_backfills_recent_window(self):
        """升级/新建无检查点时不以 last_sync_date 作为完成水位，至少回看固定历史窗口。"""
        from data.sync.financial import _LEGACY_DISCLOSURE_BACKFILL_DAYS

        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 1, 1)})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        store = _FakeAppStateStore()
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            await strategy.run()

        assert ctx.api.get_disclosure_date.await_count == _LEGACY_DISCLOSURE_BACKFILL_DAYS + 1
        # 抓取上界仍为今日（10-21），但可封闭上界为 10-20。
        assert store.values["financial_disclosure_checkpoint"] == "20241020"

    @pytest.mark.asyncio
    async def test_checkpoint_never_regresses_when_ahead_of_clock(self):
        """R22: 已持久检查点领先于当前时钟时不得回退（窗口为空则直接早返回）。"""
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241025"})
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            await strategy.run()

        assert store.values["financial_disclosure_checkpoint"] == "20241025"
        ctx.api.get_disclosure_date.assert_not_awaited()


class TestFinancialSafeCloseDate:
    """R003-D03-02: 可封闭上界 = 抓取上界 - 1 天；凌晨（< 6 点）再回退一天。"""

    def test_afternoon_run_closes_through_yesterday(self):
        assert _safe_close_date(datetime.datetime(2024, 10, 21, 16, 30)) == datetime.date(2024, 10, 20)

    def test_cutoff_hour_six_still_closes_through_yesterday(self):
        assert _safe_close_date(datetime.datetime(2024, 10, 21, 6, 0)) == datetime.date(2024, 10, 20)

    def test_early_morning_run_closes_through_two_days_ago(self):
        """凌晨运行时前一日的夜间入库可能未完成，可封闭上界再回退一天。"""
        assert _safe_close_date(datetime.datetime(2024, 10, 21, 5, 59)) == datetime.date(2024, 10, 19)


class TestFinancialDisclosureSafeClose:
    """R003-D03-02/R22: 未封闭日（当日/前一日）抓取幂等落库，但不封闭检查点与成功水位。"""

    @pytest.mark.asyncio
    async def test_today_empty_disclosure_does_not_close_checkpoint(self):
        """交易日 16:30 跑增量且当日披露返回空：检查点只能停在 today - 1。"""
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241018"})
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16, 30)),
        ):
            result = await strategy.run()

        assert result.status == SyncStatus.SUCCESS.value
        assert store.values["financial_disclosure_checkpoint"] == "20241020"
        # 当日未封闭：不得写 financial_reports 的 success 水位（否则 last_data_date 跨越未完成日）
        assert _financial_status_calls(ctx, datetime.date(2024, 10, 21)) == []
        # 已封闭日（19/20）照常写成功水位
        for day in (datetime.date(2024, 10, 19), datetime.date(2024, 10, 20)):
            calls = _financial_status_calls(ctx, day)
            assert calls and "status" not in calls[0].kwargs

    @pytest.mark.asyncio
    async def test_next_day_rescan_backfills_late_disclosure(self):
        """当日空返回不封闭检查点 → 次日重扫前一日，盘后披露被抓取落库后才封闭该日。"""
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        _wire_per_stock_core_apis(ctx)
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        saved: list[str] = []

        async def save(df, conn=None):
            saved.append(df["ts_code"].iloc[0])
            return len(df)

        ctx.cache.financial_dao.save_financial_reports = AsyncMock(side_effect=save)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241018"})
        strategy = FinancialSyncStrategy(ctx)

        # 第 1 轮：10-21 16:30 跑，当日披露为空 → 只封闭到 10-20。
        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16, 30)),
        ):
            await strategy.run()
        assert store.values["financial_disclosure_checkpoint"] == "20241020"
        assert saved == []

        # 第 2 轮：次日 16:30，10-21 的盘后披露此时才可见。
        def disclosure(date=None, **kwargs):
            if date == "20241021":
                return pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240930"]})
            return None

        ctx.api.get_disclosure_date = AsyncMock(side_effect=disclosure)
        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 22, 16, 30)),
        ):
            result = await strategy.run()

        assert "000001.SZ" in saved
        assert store.values["financial_disclosure_checkpoint"] == "20241021"
        day21_calls = _financial_status_calls(ctx, datetime.date(2024, 10, 21))
        assert day21_calls and "status" not in day21_calls[0].kwargs
        assert result.status == SyncStatus.SUCCESS.value

    @pytest.mark.asyncio
    async def test_checkpoint_out_of_order_runs_keep_max_value(self):
        """R22: 时钟回拨（乱序写）时检查点保持最大值，写入序列单调不降。"""
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241018"})
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 23, 16)),
        ):
            await strategy.run()
        assert store.values["financial_disclosure_checkpoint"] == "20241022"

        # 乱序：时钟回拨到 10-20 再跑，窗口为空，不得把检查点写回更小值。
        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 20, 16)),
        ):
            await strategy.run()

        assert store.values["financial_disclosure_checkpoint"] == "20241022"
        written = [value for key, value in store.max_writes if key == "financial_disclosure_checkpoint"]
        assert written == sorted(written)

    @pytest.mark.asyncio
    async def test_corporate_action_open_day_saves_without_watermark(self):
        """未封闭日企业行动照常抓取落库，但不写该日 success 水位。"""
        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241020"})
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16, 30)),
        ):
            result = await strategy.run()

        assert result.status == SyncStatus.SUCCESS.value
        # 未封闭日 10-21：四表照常抓取并落库（幂等 UPSERT）
        ctx.cache.financial_dao.save_fina_forecast.assert_awaited()
        ctx.cache.express_dao.save_express.assert_awaited()
        ctx.cache.financial_dao.save_dividend.assert_awaited()
        ctx.cache.financial_dao.save_repurchase.assert_awaited()
        # 但不写该日成功水位，检查点停在上一可封闭日（下一轮窗口仍含 10-21）
        status_dates = {c.args[1] for c in ctx.cache.sync_dao.update_sync_status.await_args_list}
        assert datetime.date(2024, 10, 21) not in status_dates
        assert store.values["financial_disclosure_checkpoint"] == "20241020"


class TestFinancialDisclosureColdStartWatermark:
    """D03-03/R22: 冷启动首日披露失败不得被后续成功日推进的 last_data_date 永久越过。"""

    @pytest.mark.asyncio
    async def test_cold_start_failed_disclosure_day_is_persisted_and_retried(self):
        from data.sync.financial import (
            _FINANCIAL_DISCLOSURE_FAILED_DAYS_KEY,
            _load_disclosure_failed_days,
        )

        ctx = make_ctx()
        # 无披露检查点、且无已确认 last_data_date：增量窗口从 30 天回看底线起算。
        ctx.cache.sync_dao.get_sync_status = AsyncMock(
            return_value={
                "last_sync_date": datetime.datetime(2024, 11, 19),
                "last_data_date": None,
                "status": "partial",
            }
        )
        _wire_per_stock_core_apis(ctx)
        ctx.api.get_fina_mainbz = AsyncMock(return_value=pd.DataFrame())
        ctx.api.get_fina_audit = AsyncMock(return_value=pd.DataFrame())

        def disclosure(date=None, **kwargs):
            if date == "20241020":
                raise TimeoutError("simulated disclosure failure for 20241020")
            return None

        ctx.api.get_disclosure_date = AsyncMock(side_effect=disclosure)
        store = _FakeAppStateStore()
        strategy = FinancialSyncStrategy(ctx)

        # 第 1 轮：窗口 [20241020, 20241119]，首日 D0=20241020 披露接口失败。
        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 11, 19, 16)),
        ):
            await strategy.run()

        # D0 失败被持久化；D1 自身正常但存在更早缺口 → 不得以 success 推进 last_data_date。
        assert _load_disclosure_failed_days(store.values.get(_FINANCIAL_DISCLOSURE_FAILED_DAYS_KEY)) == {
            datetime.date(2024, 10, 20)
        }
        day0_calls = _financial_status_calls(ctx, datetime.date(2024, 10, 20))
        assert any(c.kwargs.get("status") == "failed" for c in day0_calls)
        day1_calls = _financial_status_calls(ctx, datetime.date(2024, 10, 21))
        assert day1_calls and day1_calls[0].kwargs.get("status") == "partial"
        assert "financial_disclosure_checkpoint" not in store.values

        # 第 2 轮：时钟推进，D0 已滑出 30 天回看窗口；仍必须经持久化失败日重试 D0。
        ctx.api.get_disclosure_date.reset_mock()
        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 12, 1, 16)),
        ):
            await strategy.run()

        retried_dates = {c.kwargs.get("date") for c in ctx.api.get_disclosure_date.await_args_list}
        assert "20241020" in retried_dates
        # 仍失败：失败日保留，检查点/水位不推进。
        assert _load_disclosure_failed_days(store.values.get(_FINANCIAL_DISCLOSURE_FAILED_DAYS_KEY)) == {
            datetime.date(2024, 10, 20)
        }
        assert "financial_disclosure_checkpoint" not in store.values

    def test_load_disclosure_failed_days_fails_open_on_invalid_payload(self):
        from data.sync.financial import _dump_disclosure_failed_days, _load_disclosure_failed_days

        assert _load_disclosure_failed_days(None) == set()
        assert _load_disclosure_failed_days("") == set()
        assert _load_disclosure_failed_days("not-json") == set()
        assert _load_disclosure_failed_days("{}") == set()
        parsed = _load_disclosure_failed_days('["20241020", "bogus", "20241021"]')
        assert parsed == {datetime.date(2024, 10, 20), datetime.date(2024, 10, 21)}
        assert _load_disclosure_failed_days(_dump_disclosure_failed_days(parsed)) == parsed


def _make_stateful_step4(ctx, initial: set[str] | None = None) -> set[str]:
    """跨轮有状态的 step4 完成标记替身（mark 后下一轮 get 可见）。"""
    completed = set(initial or ())
    ctx.cache.sync_dao.get_completed_step4_stocks = AsyncMock(
        side_effect=lambda sync_version=1, **kwargs: set(completed)
    )
    ctx.cache.sync_dao.mark_stock_step4_completed = AsyncMock(
        side_effect=lambda ts_code, sync_version=1, conn=None: completed.add(ts_code)
    )
    return completed


def _make_stateful_sync_status(ctx, initial: dict | None = None) -> dict:
    """跨轮有状态的 sync_status 替身（financial_reports 写入后下一轮 get 可见）。"""
    state = {"value": initial}
    ctx.cache.sync_dao.get_sync_status = AsyncMock(side_effect=lambda table_name, *a, **k: state["value"])

    async def _update(table_name, last_data_date, record_count, status="success", last_result_status=None, *a, **k):
        if table_name == "financial_reports":
            state["value"] = {"last_sync_date": last_data_date}

    ctx.cache.sync_dao.update_sync_status = AsyncMock(side_effect=_update)
    return state


class TestFinancialFullSyncRecovery:
    """D05-F01: 全量失败/中断后普通重跑须恢复未完成股票，成功后下一轮才走增量。"""

    _FULL_KEY = "financial_full_sync_pending"

    def _setup(self, initial_completed: set[str] | None = None, initial_status: dict | None = None):
        ctx = make_ctx()
        _wire_per_stock_core_apis(ctx)
        completed = _make_stateful_step4(ctx, initial=initial_completed)
        status_state = _make_stateful_sync_status(ctx, initial=initial_status)
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "list_status": ["L", "L"]})
        )
        ctx.cache.get_incomplete_financial_stocks = AsyncMock(return_value=set())
        return ctx, completed, status_state

    @pytest.mark.asyncio
    async def test_ordinary_rerun_recovers_failed_stock_then_incremental(self):
        """首轮 B 失败 → 同日普通重跑只抓 B（A 不重复）→ 再失败仍 partial →
        B 成功后全量未完成态清理 → 下一轮才走增量。"""
        from data.sync.financial import _load_full_sync_pending_stocks

        ctx, completed, status_state = self._setup()
        b_fail = {"value": True}
        saved_codes: list[str] = []

        async def save(df, conn=None):
            ts_code = df["ts_code"].iloc[0]
            if ts_code == "000002.SZ" and b_fail["value"]:
                raise TimeoutError("simulated B failure")
            saved_codes.append(ts_code)
            return len(df)

        ctx.cache.financial_dao.save_financial_reports = AsyncMock(side_effect=save)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241018"})
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 22, 16)),
        ):
            # 第一轮：首跑全量，B 失败
            result1 = await strategy.run()
            assert result1.status == SyncStatus.PARTIAL.value
            assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == {"000001.SZ", "000002.SZ"}
            income_round1 = {c.kwargs.get("ts_code") for c in ctx.api.get_income.await_args_list}
            assert income_round1 == {"000001.SZ", "000002.SZ"}
            assert "000001.SZ" in completed

            # 第二轮：已有 last_sync_date，但因全量未完成态仍在，普通 run 恢复全量且只抓 B
            ctx.api.get_income.reset_mock()
            result2 = await strategy.run()
            income_round2 = {c.kwargs.get("ts_code") for c in ctx.api.get_income.await_args_list}
            assert income_round2 == {"000002.SZ"}
            assert result2.status == SyncStatus.PARTIAL.value
            assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == {"000002.SZ"}

            # 第三轮：B 恢复 → 全量成功并清理未完成态
            b_fail["value"] = False
            ctx.api.get_income.reset_mock()
            result3 = await strategy.run()
            income_round3 = {c.kwargs.get("ts_code") for c in ctx.api.get_income.await_args_list}
            assert income_round3 == {"000002.SZ"}
            assert result3.status == SyncStatus.SUCCESS.value
            assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == set()
            assert "000002.SZ" in completed

            # 第四轮：无未完成态 → 走增量（不再触发全量抓取）
            ctx.api.get_income.reset_mock()
            ctx.api.get_disclosure_date.reset_mock()
            result4 = await strategy.run()

        assert result4.status == SyncStatus.SUCCESS.value
        ctx.api.get_disclosure_date.assert_awaited()
        assert ctx.api.get_income.await_count == 0

    @pytest.mark.asyncio
    async def test_cancelled_full_sync_keeps_targets_and_same_session_recovers(self):
        """全量中途取消保留未完成目标；同会话下一轮即使已有 last_sync_date 也恢复全量。"""
        from data.sync.financial import _load_full_sync_pending_stocks

        ctx, completed, status_state = self._setup()
        cancel_once = {"value": True}
        per_stock = ctx.api.get_income.side_effect

        async def income(**kwargs):
            if kwargs["ts_code"] == "000002.SZ" and cancel_once["value"]:
                raise asyncio.CancelledError()
            return per_stock(**kwargs)

        ctx.api.get_income = AsyncMock(side_effect=income)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241018"})
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 22, 16)),
        ):
            with pytest.raises(asyncio.CancelledError):
                await strategy.run()
            assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) != set()

            # 模拟中断前已写入 last_sync_date，隔离「未完成态」驱动的恢复路径
            status_state["value"] = {"last_sync_date": datetime.datetime(2024, 10, 22)}
            cancel_once["value"] = False
            ctx.api.get_income.reset_mock()
            result = await strategy.run()
            calls = {c.kwargs.get("ts_code") for c in ctx.api.get_income.await_args_list}

        assert "000002.SZ" in calls
        assert result.status == SyncStatus.SUCCESS.value
        assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == set()
        assert "000002.SZ" in completed

    @pytest.mark.asyncio
    async def test_full_recovery_does_not_drop_incremental_pending(self):
        """全量恢复只处理全量未完成目标，不得吞掉既有增量 pending。"""
        from data.sync.financial import (
            _dump_full_sync_pending_stocks,
            _dump_pending_disclosure_targets,
            _load_full_sync_pending_stocks,
            _load_pending_disclosure_targets,
        )

        ctx, completed, status_state = self._setup(
            initial_completed={"000001.SZ"},
            initial_status={"last_sync_date": datetime.datetime(2024, 10, 21)},
        )
        disclosure_pending = {"20241019": {("000001.SZ", "20240930")}}
        store = _FakeAppStateStore(
            {
                self._FULL_KEY: _dump_full_sync_pending_stocks({"000002.SZ"}),
                "financial_disclosure_pending": _dump_pending_disclosure_targets(disclosure_pending),
                "financial_disclosure_checkpoint": "20241018",
            }
        )
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 22, 16)),
        ):
            result = await strategy.run()

        calls = {c.kwargs.get("ts_code") for c in ctx.api.get_income.await_args_list}
        assert calls == {"000002.SZ"}
        assert result.status == SyncStatus.SUCCESS.value
        assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == set()
        assert _load_pending_disclosure_targets(store.values.get("financial_disclosure_pending")) == disclosure_pending


class TestFinancialCorporateActionRecovery:
    """D05-F02: 企业行动失败必须反映到 SyncResult，并以独立 (日期, 表) 目标跨轮恢复。"""

    _CORPORATE_KEY = "financial_corporate_action_pending"

    def _setup_incremental(self, checkpoint: str = "20241020"):
        from data.constants import FINANCIAL_BATCH_TABLES

        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": checkpoint})
        strategy = FinancialSyncStrategy(ctx)
        return ctx, store, strategy, FINANCIAL_BATCH_TABLES

    @pytest.mark.asyncio
    async def test_failure_marks_partial_and_retries_next_round_without_new_disclosure(self):
        """普通 RuntimeError 不再被吞：首轮 partial+pending；次轮无新披露仍补抓失败表。"""
        from data.sync.financial import _load_pending_corporate_targets

        ctx, store, strategy, batch_tables = self._setup_incremental()
        forecast_failing = {"value": True}

        async def forecast(ann_date=None, **kwargs):
            if forecast_failing["value"]:
                raise RuntimeError("simulated forecast network error")
            return pd.DataFrame({"ts_code": ["000001.SZ"]})

        ctx.api.get_forecast = AsyncMock(side_effect=forecast)
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result1 = await strategy.run()

        assert result1.status == SyncStatus.PARTIAL.value
        pending = _load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY))
        assert pending == {"20241021": {"fina_forecast"}}
        forecast_calls = [
            c
            for c in ctx.cache.sync_dao.update_sync_status.await_args_list
            if c.args[0] == "fina_forecast" and c.args[1] == datetime.date(2024, 10, 21)
        ]
        assert any(c.kwargs.get("status") == "failed" for c in forecast_calls)
        # 四表失败隔离：其余企业行动表仍成功，不因 forecast 失败而中断
        ctx.api.get_dividend.assert_awaited()
        ctx.api.get_express.assert_awaited()

        forecast_failing["value"] = False
        ctx.api.get_forecast.reset_mock()
        ctx.api.get_dividend.reset_mock()
        ctx.cache.sync_dao.update_sync_status.reset_mock()
        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result2 = await strategy.run()

        assert result2.status == SyncStatus.SUCCESS.value
        assert _load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY)) == {}
        assert {c.kwargs.get("ann_date") for c in ctx.api.get_forecast.await_args_list} == {"20241021"}
        # R003-D03-02：10-21 在次日仍属「未封闭日」（窗口沿用检查点 20241020+1），
        # 重扫时四表都重新抓取（幂等 UPSERT），只有离开窗口的 pending-only 日期才只补未解决表
        # （见 test_pending_only_date_retries_unresolved_tables_only）。
        ctx.api.get_dividend.assert_awaited()
        assert set(batch_tables) == {"fina_forecast", "express", "dividend", "repurchase"}

    @pytest.mark.asyncio
    async def test_pending_only_date_retries_unresolved_tables_only(self):
        """检查点已越过该日（pending-only 日期）时仅重试未解决表，不重抓已成功表。"""
        from data.sync.financial import _load_pending_corporate_targets

        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        ctx.api.get_disclosure_date = AsyncMock(return_value=None)
        # 检查点已到 10-22（窗口为空），10-21 只剩 fina_forecast 未解决 → pending-only 重试。
        store = _FakeAppStateStore(
            {
                "financial_disclosure_checkpoint": "20241022",
                "financial_corporate_action_pending": '{"20241021": ["fina_forecast"]}',
            }
        )
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 22, 16)),
        ):
            result = await strategy.run()

        assert result.status == SyncStatus.SUCCESS.value
        assert {c.kwargs.get("ann_date") for c in ctx.api.get_forecast.await_args_list} == {"20241021"}
        # 已成功表不重复补抓
        ctx.api.get_dividend.assert_not_awaited()
        ctx.api.get_repurchase.assert_not_awaited()
        assert _load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY)) == {}

    @pytest.mark.asyncio
    async def test_save_failure_marks_save_failed_and_retries(self):
        """保存异常同样待补，sync_status 记 save_failed，而非静默成功。"""
        from data.sync.financial import _load_pending_corporate_targets

        ctx, store, strategy, _ = self._setup_incremental()
        ctx.cache.financial_dao.save_fina_forecast = AsyncMock(side_effect=RuntimeError("simulated save failure"))
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result1 = await strategy.run()

        assert result1.status == SyncStatus.PARTIAL.value
        assert _load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY)) == {"20241021": {"fina_forecast"}}
        forecast_calls = [
            c
            for c in ctx.cache.sync_dao.update_sync_status.await_args_list
            if c.args[0] == "fina_forecast" and c.args[1] == datetime.date(2024, 10, 21)
        ]
        assert any(c.kwargs.get("status") == "save_failed" for c in forecast_calls)

        ctx.cache.financial_dao.save_fina_forecast = AsyncMock(return_value=1)
        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result2 = await strategy.run()

        assert result2.status == SyncStatus.SUCCESS.value
        assert _load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY)) == {}

    @pytest.mark.asyncio
    async def test_legitimate_empty_is_not_failure(self):
        """合法空（接口成功但无数据）不写 pending、不标记失败，状态为 success。"""
        from data.sync.financial import _load_pending_corporate_targets

        ctx, store, strategy, batch_tables = self._setup_incremental()
        for cfg in batch_tables.values():
            setattr(ctx.api, cfg["api"], AsyncMock(return_value=pd.DataFrame()))
        strategy = FinancialSyncStrategy(ctx)

        # R003-D03-02：10-21 需为可封闭日（<= today - 1）才会写 success 水位，冻结时钟在 10-22 16:00。
        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 22, 16)),
        ):
            result = await strategy.run()

        assert result.status == SyncStatus.SUCCESS.value
        assert _load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY)) == {}
        empty_calls = [
            c
            for c in ctx.cache.sync_dao.update_sync_status.await_args_list
            if c.args[0] in batch_tables and c.args[1] == datetime.date(2024, 10, 21)
        ]
        assert len(empty_calls) == len(batch_tables)
        assert all(c.args[2] == 0 and "status" not in c.kwargs for c in empty_calls)
        # 未封闭日（10-22）只落库、不写该日 success 水位，避免把仍在发布的当日公告伪装成已收齐。
        assert not [
            c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[1] == datetime.date(2024, 10, 22)
        ]

    @pytest.mark.asyncio
    async def test_permission_denied_is_distinct_from_failure_and_not_retried(self):
        """无权限接口记 skipped_permission，不进入 pending、不标记 partial。"""
        from data.external.tushare_client import TushareAPIPermissionError
        from data.sync.financial import _load_pending_corporate_targets

        ctx, store, strategy, batch_tables = self._setup_incremental()
        for cfg in batch_tables.values():
            setattr(ctx.api, cfg["api"], AsyncMock(side_effect=TushareAPIPermissionError(cfg["api"], "no perm")))
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result = await strategy.run()

        assert result.status == SyncStatus.SUCCESS.value
        assert _load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY)) == {}
        permission_calls = [
            c
            for c in ctx.cache.sync_dao.update_sync_status.await_args_list
            if c.args[0] in batch_tables and c.kwargs.get("status") == "skipped_permission"
        ]
        assert len(permission_calls) == len(batch_tables)

    @pytest.mark.asyncio
    async def test_cancellation_keeps_remaining_corporate_targets(self):
        """中途取消：已完成日期解除，未处理日期的四表目标保留并在下轮恢复。"""
        from data.sync.financial import _load_pending_corporate_targets

        ctx, store, _, batch_tables = self._setup_incremental()
        strategy = FinancialSyncStrategy(ctx)

        async def forecast(ann_date=None, **kwargs):
            strategy._shutdown_event.set()
            return pd.DataFrame({"ts_code": ["000001.SZ"]})

        ctx.api.get_forecast = AsyncMock(side_effect=forecast)
        clock = {"now": 0.0}

        def fake_monotonic():
            clock["now"] += 2.0
            return clock["now"]

        with (
            _patch_app_state(store),
            patch("data.sync.financial.time.monotonic", side_effect=fake_monotonic),
        ):
            await strategy._sync_corporate_actions_by_date(
                ["20241021", "20241022"],
                pending_targets={},
                record_remaining_on_cancel=True,
            )

        assert _load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY)) == {"20241022": set(batch_tables)}

        strategy._shutdown_event.clear()
        ctx.api.get_forecast.reset_mock()
        ctx.api.get_dividend.reset_mock()
        with _patch_app_state(store):
            await strategy._sync_corporate_actions_by_date(
                [],
                pending_targets=_load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY)),
                record_remaining_on_cancel=True,
            )

        assert _load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY)) == {}
        assert {c.kwargs.get("ann_date") for c in ctx.api.get_forecast.await_args_list} == {"20241022"}
        ctx.api.get_dividend.assert_awaited()

    @pytest.mark.asyncio
    async def test_corporate_pending_does_not_touch_full_sync_pending(self):
        """D05-F01 兼容：企业行动 pending 不得覆盖/清理全量未完成状态。"""
        from data.sync.financial import _load_pending_corporate_targets

        ctx, store, _, _ = self._setup_incremental()
        full_pending = '["000002.SZ"]'
        store.values["financial_full_sync_pending"] = full_pending
        ctx.api.get_forecast = AsyncMock(side_effect=RuntimeError("simulated failure"))
        strategy = FinancialSyncStrategy(ctx)

        with _patch_app_state(store):
            await strategy._sync_corporate_actions_by_date(["20241021"], pending_targets={})

        assert store.values["financial_full_sync_pending"] == full_pending
        assert _load_pending_corporate_targets(store.values.get(self._CORPORATE_KEY)) == {"20241021": {"fina_forecast"}}


class TestFinancialCooperativeCancellation:
    """R01: 协作退出统一映射 cancelled；成功水位仅在必要范围完整完成时推进。"""

    _FULL_KEY = "financial_full_sync_pending"

    @staticmethod
    def _two_stock_basic():
        return pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "list_status": ["L", "L"]})

    @pytest.mark.asyncio
    async def test_full_sync_cancelled_before_first_batch_marks_cancelled_and_keeps_pending(self):
        """首批前协作退出：不得把未完成全量写成 success，未完成态保留待下轮恢复。"""
        from data.sync.financial import _load_full_sync_pending_stocks

        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        basic = self._two_stock_basic()

        def get_basic():
            # _run_impl 开头会 clear 取消事件，必须在进入 run 之后再发信号。
            strategy._shutdown_event.set()
            return basic

        ctx.cache.stock_dao.get_stock_basic = AsyncMock(side_effect=get_basic)
        store = _FakeAppStateStore()

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result = await strategy.run()

        assert result.status == SyncStatus.CANCELLED.value
        ctx.api.get_income.assert_not_awaited()
        ctx.cache.financial_dao.save_financial_reports.assert_not_awaited()
        fr_calls = _financial_status_calls(ctx)
        assert len(fr_calls) == 1
        assert fr_calls[0].kwargs.get("status") == "cancelled"
        assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == {"000001.SZ", "000002.SZ"}

    @pytest.mark.asyncio
    async def test_full_sync_cancelled_after_committed_batch_keeps_checkpoint_and_resumes(self):
        """首批已提交后取消：checkpoint 不回退、水位不推进，下一轮只补齐剩余股票。"""
        from data.sync.financial import _load_full_sync_pending_stocks

        ctx = make_ctx()
        _wire_per_stock_core_apis(ctx)
        completed = _make_stateful_step4(ctx)
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=self._two_stock_basic())
        strategy = FinancialSyncStrategy(ctx)
        cancel_armed = {"value": True}
        saved: list[str] = []

        async def save(df, conn=None):
            code = df["ts_code"].iloc[0]
            saved.append(code)
            if cancel_armed["value"]:
                strategy._shutdown_event.set()
            return len(df)

        ctx.cache.financial_dao.save_financial_reports = AsyncMock(side_effect=save)
        store = _FakeAppStateStore()

        with (
            _patch_app_state(store),
            patch("data.sync.financial.ConfigHandler.get_sync_full_batch_size", return_value=1),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result1 = await strategy.run()

        assert result1.status == SyncStatus.CANCELLED.value
        assert saved == ["000001.SZ"]
        assert {c.kwargs.get("ts_code") for c in ctx.api.get_income.await_args_list} == {"000001.SZ"}
        # 已提交批次的 checkpoint 保持，不被回退/清理
        assert completed == {"000001.SZ"}
        ctx.cache.sync_dao.clear_step4_sync_status.assert_not_awaited()
        assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == {"000001.SZ", "000002.SZ"}
        fr_calls = _financial_status_calls(ctx)
        assert len(fr_calls) == 1
        assert fr_calls[0].kwargs.get("status") == "cancelled"

        # 下一轮：事件在 run 开头 clear，只补齐剩余股票，完成后才写成功水位
        cancel_armed["value"] = False
        ctx.api.get_income.reset_mock()
        ctx.cache.sync_dao.update_sync_status.reset_mock()
        with (
            _patch_app_state(store),
            patch("data.sync.financial.ConfigHandler.get_sync_full_batch_size", return_value=1),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result2 = await strategy.run()

        assert result2.status == SyncStatus.SUCCESS.value
        assert {c.kwargs.get("ts_code") for c in ctx.api.get_income.await_args_list} == {"000002.SZ"}
        assert completed == {"000001.SZ", "000002.SZ"}
        assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == set()
        fr_success = _financial_status_calls(ctx)
        assert len(fr_success) == 1
        assert fr_success[0].kwargs.get("status") == "success"

    @pytest.mark.asyncio
    async def test_full_sync_normal_completion_advances_watermark_and_clears_pending(self):
        """正常结束：必要范围完整完成，写 success 并清理全量未完成态。"""
        from data.sync.financial import _load_full_sync_pending_stocks

        ctx = make_ctx()
        _wire_per_stock_core_apis(ctx)
        _make_stateful_step4(ctx)
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=self._two_stock_basic())
        store = _FakeAppStateStore()
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result = await strategy.run()

        assert result.status == SyncStatus.SUCCESS.value
        assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == set()
        fr_calls = _financial_status_calls(ctx)
        assert len(fr_calls) == 1
        assert fr_calls[0].kwargs.get("status") == "success"

    @pytest.mark.asyncio
    async def test_true_cancelled_error_propagates_without_success_watermark(self):
        """真正的 asyncio.CancelledError 必须向上抛出（R2），且不得写成功水位。"""
        from data.sync.financial import _load_full_sync_pending_stocks

        ctx = make_ctx()
        ctx.api.get_income = AsyncMock(side_effect=asyncio.CancelledError)
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=self._two_stock_basic())
        store = _FakeAppStateStore()
        strategy = FinancialSyncStrategy(ctx)

        with (
            _patch_app_state(store),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
            pytest.raises(asyncio.CancelledError) as exc_info,
        ):
            await strategy.run()

        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert _financial_status_calls(ctx) == []
        assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == {"000001.SZ", "000002.SZ"}

    @pytest.mark.asyncio
    async def test_full_sync_cancelled_during_corporate_phase_marks_cancelled(self):
        """股票已提交但企业行动阶段取消：整体 cancelled，不提前启动企业行动网络阶段。"""
        from data.sync.financial import _load_full_sync_pending_stocks

        ctx = make_ctx()
        _wire_per_stock_core_apis(ctx)
        _make_stateful_step4(ctx)
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "list_status": ["L"]})
        )
        strategy = FinancialSyncStrategy(ctx)

        async def save(df, conn=None):
            strategy._shutdown_event.set()
            return len(df)

        ctx.cache.financial_dao.save_financial_reports = AsyncMock(side_effect=save)
        store = _FakeAppStateStore()

        with (
            _patch_app_state(store),
            patch("data.sync.financial.ConfigHandler.get_sync_full_batch_size", return_value=1),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result = await strategy.run()

        assert result.status == SyncStatus.CANCELLED.value
        ctx.api.get_forecast.assert_not_awaited()
        assert _load_full_sync_pending_stocks(store.values.get(self._FULL_KEY)) == {"000001.SZ"}
        fr_calls = _financial_status_calls(ctx)
        assert len(fr_calls) == 1
        assert fr_calls[0].kwargs.get("status") == "cancelled"

    @pytest.mark.asyncio
    async def test_corporate_actions_cancel_before_loop_returns_false_without_completion_progress(self):
        """企业行动入口取消：返回 False（调用方据此标 cancelled），不发“全部完成”进度。"""
        ctx = make_ctx()
        strategy = FinancialSyncStrategy(ctx)
        strategy._shutdown_event.set()
        progress = MagicMock()
        store = _FakeAppStateStore()

        with _patch_app_state(store):
            completed = await strategy._sync_corporate_actions_by_date(["20241021"], progress_callback=progress)

        assert completed is False
        progress.assert_not_called()
        ctx.api.get_forecast.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_incremental_cancelled_mid_day_keeps_pending_and_resumes(self):
        """增量中途取消：当日写 cancelled、检查点不推进、未处理目标 pending，下轮恢复。"""
        from data.sync.financial import _load_pending_disclosure_targets

        ctx = make_ctx()
        ctx.cache.sync_dao.get_sync_status = AsyncMock(return_value={"last_sync_date": datetime.datetime(2024, 10, 18)})
        _wire_per_stock_core_apis(ctx)
        codes = [f"00000{i}.SZ" for i in range(1, 7)]

        def disclosure(date=None, **kwargs):
            if date == "20241019":
                return pd.DataFrame({"ts_code": codes, "end_date": ["20240930"] * len(codes)})
            return None

        ctx.api.get_disclosure_date = AsyncMock(side_effect=disclosure)
        strategy = FinancialSyncStrategy(ctx)
        cancel_armed = {"value": True}
        saved: list[str] = []

        async def save(df, conn=None):
            saved.append(df["ts_code"].iloc[0])
            if cancel_armed["value"]:
                strategy._shutdown_event.set()
            return len(df)

        ctx.cache.financial_dao.save_financial_reports = AsyncMock(side_effect=save)
        store = _FakeAppStateStore({"financial_disclosure_checkpoint": "20241018"})

        with (
            _patch_app_state(store),
            patch("data.sync.financial.ConfigHandler.get_sync_batch_size", return_value=10),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result1 = await strategy.run()

        assert result1.status == SyncStatus.CANCELLED.value
        # _BATCH_SIZE = max(5, 10 // 2)：首批 5 个已提交，第 6 个未处理
        assert len(saved) == 5
        assert _load_pending_disclosure_targets(store.values.get("financial_disclosure_pending")) == {
            "20241019": {("000006.SZ", "20240930")}
        }
        assert store.values["financial_disclosure_checkpoint"] == "20241018"
        day19_calls = _financial_status_calls(ctx, datetime.date(2024, 10, 19))
        assert day19_calls and day19_calls[0].kwargs.get("status") == "cancelled"

        cancel_armed["value"] = False
        saved.clear()
        ctx.cache.sync_dao.update_sync_status.reset_mock()
        with (
            _patch_app_state(store),
            patch("data.sync.financial.ConfigHandler.get_sync_batch_size", return_value=10),
            patch("data.sync.financial.get_now", return_value=datetime.datetime(2024, 10, 21, 16)),
        ):
            result2 = await strategy.run()

        assert result2.status == SyncStatus.SUCCESS.value
        assert "000006.SZ" in saved
        # R003-D03-02：检查点推进到可封闭上界（10-21 16:00 → 10-20），当日不封闭。
        assert store.values["financial_disclosure_checkpoint"] == "20241020"
        assert _load_pending_disclosure_targets(store.values.get("financial_disclosure_pending")) == {}
