# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

"""services/scheduled_jobs/nightly_prediction 单元测试（review01-A2-1 下沉）。

原 SchedulerService._run_nightly_prediction / _prediction_logic 的业务测试迁移至此，
patch 目标从 ``utils.scheduler_service.*`` 改为 ``services.scheduled_jobs.nightly_prediction.*``。
AI 策略执行经 ``AISelectionRunner`` 注入（app 层），测试用替身 runner 验证编排行为。
"""

import asyncio
from datetime import date, datetime
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from core.i18n import I18n, Message
from data.persistence.daos.base_dao import DatabaseQueryError
from services.scheduled_jobs.nightly_prediction import build_nightly_prediction_job
from services.task_manager import (
    EXCLUSIVE_GROUP_MARKET_SYNC,
    AppTask,
    TaskIncompleteError,
    TaskManager,
    TaskStatus,
)

pytestmark = pytest.mark.unit

# 区分"未传 get_strategy_data"与"显式传 None（无上下文场景）"
_NO_DATA = object()


class _FakeSvc:
    """最小 SchedulerService 替身：提供 idempotency 状态与标记接口。"""

    def __init__(self) -> None:
        self._last_pred_date: str | None = None
        # D7-3/MINOR-01: 夜间预测前置条件以当日同步水位线为准。
        self._last_update_date: str | None = None
        self.marked_dates: list[str] = []
        # D11-S01: 记录被接纳的 task_id（job 提交后回调）。
        self.noted_tasks: list[tuple[str, str]] = []
        # D08-08: 失败原因登记/清除调用记录。
        self.failure_records: list[tuple[str, BaseException]] = []
        self.cleared: list[str] = []

    async def _mark_nightly_prediction_done_db(self, today_str: str) -> None:
        self.marked_dates.append(today_str)

    def note_submitted_task(self, job_id: str, task_id: str | None) -> None:
        if task_id:
            self.noted_tasks.append((job_id, task_id))

    def record_job_failure(self, job_id: str, exc: BaseException) -> None:
        self.failure_records.append((job_id, exc))

    def clear_job_failure(self, job_id: str) -> None:
        self.cleared.append(job_id)


def _accepting_task_manager() -> MagicMock:
    """TaskManager 替身：无在途实例（is_unique_key_active=False），允许正常提交。"""
    tm = MagicMock()
    tm.is_unique_key_active.return_value = False
    return tm


def _make_job(svc: _FakeSvc, runner=None):
    """构造 job（注入 runner），返回可调用 job。"""
    if runner is None:
        runner = AsyncMock(return_value=pd.DataFrame())
    return build_nightly_prediction_job(runner), runner


class TestRunNightlyPrediction:
    @pytest.mark.asyncio
    async def test_disabled(self):
        svc = _FakeSvc()
        job, _ = _make_job(svc)
        with patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch:
            mock_ch.is_auto_update_enabled.return_value = False
            await job(svc)

    @pytest.mark.asyncio
    async def test_already_done(self):
        svc = _FakeSvc()
        svc._last_pred_date = "20240615"
        job, _ = _make_job(svc)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await job(svc)

    @pytest.mark.asyncio
    async def test_not_trading_day(self):
        svc = _FakeSvc()
        job, _ = _make_job(svc)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=False)
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await job(svc)

    @pytest.mark.asyncio
    async def test_unknown_trading_day_skips(self):
        """is_trading_day 返回 None（离线日历超可信区间）时告警并跳过、不提交（D2-7）。"""
        svc = _FakeSvc()
        job, _ = _make_job(svc)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.logger.warning") as mock_warn,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=None)
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await job(svc)
            mock_warn.assert_called_once_with(
                "[Scheduler] Prediction skipped (%s status unknown: offline calendar beyond trusted interval, D2-7)",
                date(2024, 6, 15).strftime("%Y%m%d"),
            )

    @pytest.mark.asyncio
    async def test_calendar_fails_holiday_weekday_skips(self):
        """D7-4/MINOR-02: 日历查询失败且离线日历判定非交易日（法定节假日，weekday<5）时跳过。

        回归防线：旧实现退回 ``get_now().weekday() >= 5``，节假日（weekday<5）会继续提交付费
        AI 预测，且 prepare_market_data 只取到上一交易日数据。
        """
        svc = _FakeSvc()
        holiday = date(2024, 10, 1)  # 国庆节，周二
        assert holiday.weekday() < 5
        job, _ = _make_job(svc)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch(
                "services.scheduled_jobs.nightly_prediction.TaskManager",
                return_value=_accepting_task_manager(),
            ) as mock_tm,
            patch("services.scheduled_jobs.nightly_prediction.OfflineCalendar") as mock_offline,
            patch("services.scheduled_jobs.nightly_prediction.logger.info") as mock_info,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(side_effect=Exception("cal error"))
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = holiday
            mock_offline.is_trading_day.return_value = False
            await job(svc)
            mock_offline.is_trading_day.assert_called_once_with(holiday)
            mock_tm.return_value.submit_task.assert_not_called()
            assert svc.marked_dates == []
            mock_info.assert_called_once_with("[Scheduler] 离线日历判定 %s 非交易日，跳过预测", holiday)

    @pytest.mark.asyncio
    async def test_calendar_fails_offline_false_skips(self):
        """D7-4/MINOR-02: 日历查询失败、离线日历判定非交易日（周末）时跳过，不提交任务。"""
        svc = _FakeSvc()
        weekend = date(2024, 6, 15)  # 周六
        assert weekend.weekday() >= 5
        job, _ = _make_job(svc)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch(
                "services.scheduled_jobs.nightly_prediction.TaskManager",
                return_value=_accepting_task_manager(),
            ) as mock_tm,
            patch("services.scheduled_jobs.nightly_prediction.OfflineCalendar") as mock_offline,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(side_effect=Exception("cal error"))
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = weekend
            mock_offline.is_trading_day.return_value = False
            await job(svc)
            mock_offline.is_trading_day.assert_called_once_with(weekend)
            mock_tm.return_value.submit_task.assert_not_called()
            assert svc.marked_dates == []

    @pytest.mark.asyncio
    async def test_calendar_fails_offline_none_skips(self):
        """D7-4/MINOR-02: 离线日历超可信区间返回 None 时保守跳过（不提交、不标记完成）。"""
        svc = _FakeSvc()
        today = date(2024, 6, 15)
        job, _ = _make_job(svc)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch(
                "services.scheduled_jobs.nightly_prediction.TaskManager",
                return_value=_accepting_task_manager(),
            ) as mock_tm,
            patch("services.scheduled_jobs.nightly_prediction.OfflineCalendar") as mock_offline,
            patch("services.scheduled_jobs.nightly_prediction.logger.warning") as mock_warn,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(side_effect=Exception("cal error"))
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = today
            mock_offline.is_trading_day.return_value = None
            await job(svc)
            mock_offline.is_trading_day.assert_called_once_with(today)
            mock_tm.return_value.submit_task.assert_not_called()
            assert svc.marked_dates == []
            mock_warn.assert_called_once_with("[Scheduler] 预测交易日无法判定（离线日历超可信区间），跳过本次")

    @pytest.mark.asyncio
    async def test_calendar_fails_offline_true_submits(self):
        """D7-4/MINOR-02: 日历查询失败但离线日历确认是交易日、且当日同步完整时，继续提交预测。"""
        svc = _FakeSvc()
        svc._last_update_date = "20240615"
        today = date(2024, 6, 15)
        job, _ = _make_job(svc)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch(
                "services.scheduled_jobs.nightly_prediction.TaskManager",
                return_value=_accepting_task_manager(),
            ) as mock_tm,
            patch("services.scheduled_jobs.nightly_prediction.OfflineCalendar") as mock_offline,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(side_effect=Exception("cal error"))
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = today
            mock_offline.is_trading_day.return_value = True
            await job(svc)
            mock_offline.is_trading_day.assert_called_once_with(today)
            submit_kwargs = mock_tm.return_value.submit_task.call_args.kwargs
            assert submit_kwargs.get("unique_key") == "nightly_prediction"
            assert submit_kwargs.get("cancellable") is False

    @pytest.mark.asyncio
    async def test_trading_day_submits_task(self):
        svc = _FakeSvc()
        # D7-3/MINOR-01: 当日同步完整成功（水位线=今天）才允许提交。
        svc._last_update_date = "20240615"
        job, _ = _make_job(svc)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch(
                "services.scheduled_jobs.nightly_prediction.TaskManager",
                return_value=_accepting_task_manager(),
            ) as mock_tm,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=True)
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            mock_tm_instance = _accepting_task_manager()
            mock_tm_instance.submit_task.return_value = "pred-task-1"
            mock_tm.return_value = mock_tm_instance
            await job(svc)
            # 强断言：提交任务的关键参数（unique_key 去重 + cancellable）
            submit_kwargs = mock_tm_instance.submit_task.call_args.kwargs
            assert submit_kwargs.get("unique_key") == "nightly_prediction"
            assert submit_kwargs.get("cancellable") is False
            assert callable(submit_kwargs.get("coroutine_factory"))
            # D8-05: 任务名/task_type 传 Message 结构化对象，切换语言后任务中心可重译。
            assert submit_kwargs.get("name") == Message("sched_task_prediction", {"date": "20240615"})
            assert submit_kwargs.get("task_type") == Message("task_type_ai_screening")
            # D11-S01: 被接纳的 task_id 回传给调度快照
            assert svc.noted_tasks == [("nightly_prediction", "pred-task-1")]
            # D04-11: 与日更/补偿/回填同组串行，避免读到同步中的半成品行情表。
            assert submit_kwargs.get("exclusive_group") == EXCLUSIVE_GROUP_MARKET_SYNC

    @pytest.mark.asyncio
    async def test_in_flight_instance_skips_without_submit(self):
        """D8-05: 同名任务仍在排队/运行时直接跳过（不查日历、不提交、不消耗补偿机会）。"""
        svc = _FakeSvc()
        svc._last_update_date = "20240615"
        job, _ = _make_job(svc)
        in_flight = MagicMock()
        in_flight.is_unique_key_active.return_value = True
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=in_flight),
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            result = await job(svc)
        assert result is None
        in_flight.submit_task.assert_not_called()
        mock_dp.assert_not_called()  # 在途探测先于交易日历查询
        assert svc.marked_dates == []

    @pytest.mark.asyncio
    async def test_sync_incomplete_skips_submit(self):
        """D7-3/MINOR-01: 当日同步未完整成功时前置检查跳过——不提交任务、不标记完成，
        并以可诊断日志（含水位线值）说明原因。"""
        svc = _FakeSvc()
        svc._last_update_date = "20240614"  # 非当日
        job, _ = _make_job(svc)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch(
                "services.scheduled_jobs.nightly_prediction.TaskManager",
                return_value=_accepting_task_manager(),
            ) as mock_tm,
            patch("services.scheduled_jobs.nightly_prediction.logger.warning") as mock_warn,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=True)
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await job(svc)
            mock_tm.return_value.submit_task.assert_not_called()
            assert svc.marked_dates == []
            mock_warn.assert_called_once_with(
                "[Scheduler] Prediction skipped (%s: daily sync not complete, last_update_date=%s)",
                "20240615",
                "20240614",
            )

    @pytest.mark.asyncio
    async def test_sync_incomplete_unknown_baseline_logs_placeholder(self):
        """水位线为空（从未同步过）时日志以占位符呈现，避免 "None" 造成误读。"""
        svc = _FakeSvc()
        job, _ = _make_job(svc)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch(
                "services.scheduled_jobs.nightly_prediction.TaskManager",
                return_value=_accepting_task_manager(),
            ) as mock_tm,
            patch("services.scheduled_jobs.nightly_prediction.logger.warning") as mock_warn,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=True)
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await job(svc)
            mock_tm.return_value.submit_task.assert_not_called()
            mock_warn.assert_called_once_with(
                "[Scheduler] Prediction skipped (%s: daily sync not complete, last_update_date=%s)",
                "20240615",
                "<none>",
            )


class TestNightlyPredictionLogicClosure:
    """验证 _prediction_logic 编排：数据准备 → runner.run → ReviewManager.save_results。"""

    async def _execute_logic(
        self,
        svc: _FakeSvc,
        runner,
        mock_tm: MagicMock,
        *,
        get_strategy_data=_NO_DATA,
        mock_rm: MagicMock | None = None,
        probe: AsyncMock | None = None,
    ) -> tuple[MagicMock, MagicMock]:
        """在完整 patch 上下文中执行 job 并 await factory（patch 须覆盖 factory 执行）。

        ``probe``: D04-11 付费前只读幂等探测（``get_history_records``）的替身，
        默认返回空表 = 「当日尚无历史记录，正常跑付费 AI」。
        """
        if mock_rm is None:
            mock_rm = MagicMock()
        if probe is None:
            probe = AsyncMock(return_value=pd.DataFrame())
        mock_rm.cache.screener_dao.get_history_records = probe
        if get_strategy_data is _NO_DATA:
            get_strategy_data = {"trade_date": "20240614"}
        # D7-3/MINOR-01: 当日同步完整成功（水位线=今天）才允许提交，与 mock_now 同源。
        svc._last_update_date = "20240614"
        job = build_nightly_prediction_job(runner)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=mock_tm),
            patch("services.scheduled_jobs.nightly_prediction.ReviewManager", return_value=mock_rm),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=True)
            mock_dp_instance.init_data = AsyncMock()
            mock_dp_instance.prepare_market_data = AsyncMock()
            mock_dp_instance.get_strategy_data = AsyncMock(return_value=get_strategy_data)
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value = datetime(2024, 6, 14, 20, 30)
            await job(svc)
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            await factory("test_task")
        return mock_tm, mock_rm

    async def _execute_logic_result(
        self,
        svc: _FakeSvc,
        runner,
        mock_tm: MagicMock,
        mock_rm: MagicMock,
        *,
        probe: AsyncMock | None = None,
    ) -> str:
        """执行 job factory 并返回 _prediction_logic 的结果（异常原样上抛）。

        ``probe``: D04-11 幂等探测替身，默认空表（当日无历史 → 正常运行付费 AI）。
        """
        if probe is None:
            probe = AsyncMock(return_value=pd.DataFrame())
        mock_rm.cache.screener_dao.get_history_records = probe
        svc._last_update_date = "20240614"
        job = build_nightly_prediction_job(runner)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=mock_tm),
            patch("services.scheduled_jobs.nightly_prediction.ReviewManager", return_value=mock_rm),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=True)
            mock_dp_instance.init_data = AsyncMock()
            mock_dp_instance.prepare_market_data = AsyncMock()
            mock_dp_instance.get_strategy_data = AsyncMock(return_value={"trade_date": "20240614"})
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value = datetime(2024, 6, 14, 20, 30)
            await job(svc)
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            return await factory("test_task")

    @pytest.mark.asyncio
    async def test_prediction_logic_with_empty_result(self):
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        runner = AsyncMock(return_value=pd.DataFrame())
        await self._execute_logic(svc, runner, mock_tm)
        # 空结果 → 不标记 done（允许重试）
        assert svc.marked_dates == []

    @pytest.mark.asyncio
    async def test_stale_analysis_date_skips_paid_runner_and_watermark(self):
        """D8-05: 上下文交易日非今日（行情未同步到今日、回退上一交易日）时——

        付费 AI runner 之前的前置日期门直接失败：不运行 AI、不落库、不写今日完成水位
        （R21：禁止把旧交易日结果伪装为今日已完成）。
        """
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        runner = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]}))
        with pytest.raises(TaskIncompleteError) as exc_info:
            await self._execute_logic(
                svc,
                runner,
                mock_tm,
                get_strategy_data={"trade_date": "20240613"},
            )
        assert isinstance(exc_info.value.description, Message)
        assert exc_info.value.description.key == "sched_pred_skipped_stale_data"
        runner.assert_not_awaited()
        assert svc.marked_dates == []

    @pytest.mark.asyncio
    async def test_prediction_logic_with_results(self):
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        result_df = pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]})
        runner = AsyncMock(return_value=result_df)
        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=1)
        await self._execute_logic(svc, runner, mock_tm, mock_rm=mock_rm)
        # 强断言：保存次数 + 保存的策略名 + 标记今日完成
        assert mock_rm.save_results.call_count == 1
        assert mock_rm.save_results.call_args.args[0] == "strategy_ai_nightly_name"
        assert svc.marked_dates == ["20240614"]

    @pytest.mark.asyncio
    async def test_existing_results_skip_paid_runner_and_complete_watermark(self):
        """D04-11：当日已落库但水位未写（上次崩在「save_results 与写水位」之间）时——
        不重跑付费 AI、不重复落库，仅补写完成水位并返回明确的「已完成」信息（不伪造新结果）。"""
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        runner = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]}))
        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=1)
        probe = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ", "600000.SH"], "score": [80, 70]}))

        message = await self._execute_logic_result(svc, runner, mock_tm, mock_rm, probe=probe)

        # 探测口径须与落库同源（策略名 i18n key + 上下文交易日），否则漏检或误检
        probe.assert_awaited_once_with(trade_date="20240614", strategy_name="strategy_ai_nightly_name")
        runner.assert_not_awaited()
        mock_rm.save_results.assert_not_awaited()
        assert svc.marked_dates == ["20240614"]
        assert message == I18n.get("sched_pred_skipped_existing", count=2, date="20240614")

    @pytest.mark.asyncio
    async def test_idempotency_probe_failure_does_not_block_paid_run(self):
        """D04-11：探测异常只记录、不阻断正常流程——误判方向偏「多跑一次」而非「漏跑」。"""
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        result_df = pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]})
        runner = AsyncMock(return_value=result_df)
        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=1)
        probe = AsyncMock(side_effect=RuntimeError("db down"))

        await self._execute_logic(svc, runner, mock_tm, mock_rm=mock_rm, probe=probe)

        runner.assert_awaited_once()
        assert mock_rm.save_results.call_count == 1
        assert svc.marked_dates == ["20240614"]

    @pytest.mark.asyncio
    async def test_idempotency_probe_propagates_cancellation(self):
        """R2：探测期间被取消必须原样传播，不得被 except Exception 吞没。"""
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        runner = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]}))
        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=1)
        probe = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await self._execute_logic_result(svc, runner, mock_tm, mock_rm, probe=probe)

        assert isinstance(exc_info.value, asyncio.CancelledError)
        runner.assert_not_awaited()
        assert svc.marked_dates == []

    @pytest.mark.asyncio
    async def test_prediction_logic_message_uses_persisted_count(self):
        """D05-001: 成功文案与完成标记基于 DAO 的真实落库数（同键去重后 1），
        而非输入候选数（2）——避免「宣称保存 2 条、实际只落 1 条」。"""
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        result_df = pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "score": [80, 70]})
        runner = AsyncMock(return_value=result_df)
        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=1)

        message = await self._execute_logic_result(svc, runner, mock_tm, mock_rm)

        assert message == I18n.get("sched_pred_done_found", count=1)
        assert svc.marked_dates == ["20240614"]

    @pytest.mark.asyncio
    async def test_prediction_logic_save_failure_does_not_mark_done(self):
        """D05-001: save_results 抛异常（SQL 失败）时任务失败，不得发成功文案或标记完成。"""
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        result_df = pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]})
        runner = AsyncMock(return_value=result_df)
        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(side_effect=RuntimeError("db down"))

        with pytest.raises(RuntimeError, match="db down"):
            await self._execute_logic_result(svc, runner, mock_tm, mock_rm)
        assert svc.marked_dates == []

    @pytest.mark.asyncio
    async def test_prediction_logic_passes_exec_warnings(self):
        """CRITICAL-02 (R21/BT-03): 夜间预测须把执行期 warnings 透传 save_results，
        否则该路径产出的历史记录会被历史回看标为「未记录执行上下文」。"""
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        result_df = pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]})
        warning = Message("strategy_ai_risk_check_skipped")

        async def runner(context):
            context["warnings"] = [warning]
            return result_df

        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=1)
        await self._execute_logic(svc, runner, mock_tm, mock_rm=mock_rm)

        assert mock_rm.save_results.call_args.kwargs["exec_warnings"] == [warning]

    @pytest.mark.asyncio
    async def test_prediction_logic_saved_zero_does_not_mark_done(self):
        """D4-C1/D11-F03: save_results 落库 0 条（预算超限/政策未确认/AI 全失败）→
        抛 TaskIncompleteError（映射 FAILED），不标记完成，允许重试。"""
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        # 非空 df 但全被 ai_status 过滤 → save_results 返回 0
        result_df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["budget_exceeded"]})
        runner = AsyncMock(return_value=result_df)
        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=0)
        with pytest.raises(TaskIncompleteError) as exc_info:
            await self._execute_logic(svc, runner, mock_tm, mock_rm=mock_rm)
        assert exc_info.value.reason == "persisted 0 records"
        assert mock_rm.save_results.call_count == 1
        assert svc.marked_dates == []

    @pytest.mark.asyncio
    async def test_prediction_logic_saved_zero_unpriced_returns_specific_message(self):
        """B1（review-pr1073）：unpriced 保守拒绝须与"无候选"可区分。

        夜间任务无确认能力 → guard 拒绝并写 ``context[\"_ai_unpriced_prompt\"]`` → 落库 0 条
        应返回专门 i18n 消息（而非与"无候选"同款），供 UI/日志诊断；仍不标记完成允许重试。
        """
        svc = _FakeSvc()
        # D7-3/MINOR-01: 前置条件为当日同步完整成功（与 mock_now 同源）。
        svc._last_update_date = "20240614"
        mock_tm = _accepting_task_manager()
        result_df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["budget_unpriced_prompt"]})

        async def _runner_unpriced_blocked(context):
            context["_ai_unpriced_prompt"] = True
            return result_df

        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=0)
        # D04-11: 幂等探测替身——当日无历史记录，正常进入付费 AI 与落库分支。
        mock_rm.cache.screener_dao.get_history_records = AsyncMock(return_value=pd.DataFrame())
        job = build_nightly_prediction_job(_runner_unpriced_blocked)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=mock_tm),
            patch("services.scheduled_jobs.nightly_prediction.ReviewManager", return_value=mock_rm),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=True)
            mock_dp_instance.init_data = AsyncMock()
            mock_dp_instance.prepare_market_data = AsyncMock()
            mock_dp_instance.get_strategy_data = AsyncMock(return_value={"trade_date": "20240614"})
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value = datetime(2024, 6, 14, 20, 30)
            await job(svc)
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            with pytest.raises(TaskIncompleteError) as exc_info:
                await factory("test_task")

        assert exc_info.value.description == I18n.get("sched_pred_done_unpriced_blocked")
        assert svc.marked_dates == []  # 不标记完成，允许重试

    @pytest.mark.asyncio
    async def test_scheduler_stores_i18n_key(self):
        """R.3.1: nightly_prediction 应存储 "strategy_ai_nightly_name" (i18n key) 而非 identifier。"""
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        result_df = pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]})
        runner = AsyncMock(return_value=result_df)
        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=1)
        await self._execute_logic(svc, runner, mock_tm, mock_rm=mock_rm)

        assert mock_rm.save_results.call_count == 1
        stored_strategy_name = mock_rm.save_results.call_args.args[0]
        assert stored_strategy_name == "strategy_ai_nightly_name"
        assert stored_strategy_name != "AI_Auto_Nightly"

    @pytest.mark.asyncio
    async def test_nightly_prediction_ai_progress_forwards_message(self):
        """D7(E4): _ai_progress 将 runner 的 Message 透传给 update_progress，不拼接前缀。"""
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        result_df = pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]})

        async def _runner_with_progress(context):
            on_progress = context.get("on_progress")
            if on_progress:
                on_progress(50, 100, Message("ai_progress_done", {"done": 50, "total": 100}))
            return result_df

        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=1)
        await self._execute_logic(svc, _runner_with_progress, mock_tm, mock_rm=mock_rm)

        ai_calls = [c for c in mock_tm.update_progress.call_args_list if isinstance(c.args[2], Message)]
        assert any(c.args[2].key == "ai_progress_done" and c.args[1] == 0.7 for c in ai_calls)

    @pytest.mark.asyncio
    async def test_prediction_logic_no_context_raises(self):
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        runner = AsyncMock(return_value=pd.DataFrame())
        with pytest.raises(RuntimeError) as exc_info:
            await self._execute_logic(svc, runner, mock_tm, get_strategy_data=None)
        # as exc_info + 后续断言：异常已抛出（i18n 消息不硬编码）+ 未标记完成
        assert exc_info.value is not None
        assert svc.marked_dates == []

    @pytest.mark.asyncio
    async def test_prediction_logic_db_query_error_raises(self):
        """DAT-26: get_strategy_data 抛 DatabaseQueryError（suppress_errors=False 后
        DB 故障显式传播）→ 收敛为 sched_pred_no_context，未标记完成。"""
        svc = _FakeSvc()
        # D7-3/MINOR-01: 前置条件为当日同步完整成功（与 mock_now 同源）。
        svc._last_update_date = "20240614"
        mock_tm = _accepting_task_manager()
        runner = AsyncMock(return_value=pd.DataFrame())

        async def _fail_get_strategy_data() -> None:
            raise DatabaseQueryError("query failed")

        job = build_nightly_prediction_job(runner)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=mock_tm),
            patch("services.scheduled_jobs.nightly_prediction.ReviewManager") as mock_rm,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=True)
            mock_dp_instance.init_data = AsyncMock()
            mock_dp_instance.prepare_market_data = AsyncMock()
            mock_dp_instance.get_strategy_data = _fail_get_strategy_data
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value = datetime(2024, 6, 14, 20, 30)
            await job(svc)
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]

            with pytest.raises(RuntimeError) as exc_info:
                await factory("test_task")

        # DatabaseQueryError 被转译为通用 no-context 消息，未标记完成、未落库
        assert exc_info.value.args == (I18n.get("sched_pred_no_context"),)
        assert svc.marked_dates == []
        mock_rm.return_value.save_results.assert_not_called()

    @pytest.mark.asyncio
    async def test_prediction_logic_no_trade_date_raises(self):
        svc = _FakeSvc()
        mock_tm = _accepting_task_manager()
        result_df = pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]})
        runner = AsyncMock(return_value=result_df)
        # 非空 context（避免触发 no_context 分支）但缺 trade_date → 应在付费 AI 之前拒绝保存
        with pytest.raises(RuntimeError, match="missing trade_date"):
            await self._execute_logic(
                svc,
                runner,
                mock_tm,
                get_strategy_data={"screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]})},
            )
        runner.assert_not_awaited()
        assert svc.marked_dates == []

    @pytest.mark.asyncio
    async def test_prediction_calendar_fails_uses_offline_fallback(self):
        """日历查询失败时退回离线日历三态判定（D7-4）：离线确认为交易日则提交任务。

        patch OfflineCalendar 而非依赖真实离线日历数据/当前年份，避免环境数据依赖。
        """
        svc = _FakeSvc()
        job, _ = _make_job(svc)
        mock_tm = _accepting_task_manager()
        today = date(2024, 6, 12)
        # D7-3/MINOR-01: 前置条件为当日同步完整成功（与 mock_now 同源）。
        svc._last_update_date = "20240612"
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=mock_tm),
            patch("services.scheduled_jobs.nightly_prediction.OfflineCalendar") as mock_offline,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(side_effect=Exception("cal err"))
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = today
            mock_offline.is_trading_day.return_value = True
            await job(svc)
            # 强断言：日历查询失败退回离线日历（True）后仍提交任务，且提交契约成立
            mock_offline.is_trading_day.assert_called_once_with(today)
            submit_kwargs = mock_tm.submit_task.call_args.kwargs
            assert submit_kwargs.get("unique_key") == "nightly_prediction"
            assert submit_kwargs.get("cancellable") is False
            assert callable(submit_kwargs.get("coroutine_factory"))

    @pytest.mark.asyncio
    async def test_empty_candidates_via_real_runner_stays_completed(self):
        """D11-F03: 合法空候选（result_df 为空）经真实 _task_runner 后仍 COMPLETED、progress=1。"""
        svc = _FakeSvc()
        svc._last_update_date = "20240614"
        mock_tm = _accepting_task_manager()
        runner = AsyncMock(return_value=pd.DataFrame())
        job = build_nightly_prediction_job(runner)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=mock_tm),
            patch("services.scheduled_jobs.nightly_prediction.ReviewManager"),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=True)
            mock_dp_instance.init_data = AsyncMock()
            mock_dp_instance.prepare_market_data = AsyncMock()
            mock_dp_instance.get_strategy_data = AsyncMock(return_value={"trade_date": "20240614"})
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value = datetime(2024, 6, 14, 20, 30)
            await job(svc)
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]

            mgr = TaskManager()
            mgr._get_semaphore = MagicMock(
                return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None))
            )
            mgr._persist_task = MagicMock()
            mgr._notify_subscribers = MagicMock()
            mgr._evict_on_complete = MagicMock()
            task = AppTask(name="test", status=TaskStatus.QUEUED, cancellable=False)
            task._cancel_event = threading.Event()
            mgr._tasks[task.id] = task
            task._coroutine_gen = lambda: factory("test_task")
            await mgr._task_runner(task.id)

        assert task.status == TaskStatus.COMPLETED
        assert task.progress == 1.0


class TestJobFailureRecordingWrapper:
    """D08-08: job 的异步执行包装登记失败原因 / 成功清除，且按执行期取交易日。"""

    @staticmethod
    def _mock_processor(mock_dp) -> MagicMock:
        inst = MagicMock()
        inst.trade_calendar = MagicMock()
        inst.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        inst.init_data = AsyncMock()
        inst.prepare_market_data = AsyncMock()
        inst.get_strategy_data = AsyncMock(return_value={"trade_date": "20240614"})
        mock_dp.return_value = inst
        return inst

    @pytest.mark.asyncio
    async def test_factory_records_failure_on_exception(self):
        """用例 A：异步执行体抛普通异常 → 经包装登记失败原因（面板可读）。"""
        svc = _FakeSvc()
        svc._last_update_date = "20240614"
        mock_tm = _accepting_task_manager()
        job = build_nightly_prediction_job(AsyncMock())
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=mock_tm),
            patch("services.scheduled_jobs.nightly_prediction.ReviewManager"),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            processor = self._mock_processor(mock_dp)
            processor.init_data = AsyncMock(side_effect=RuntimeError("db down"))
            mock_now.return_value = datetime(2024, 6, 14, 20, 30)
            await job(svc)
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            with pytest.raises(RuntimeError, match="db down"):
                await factory("task-1")

        assert len(svc.failure_records) == 1
        assert svc.failure_records[0][0] == "nightly_prediction"
        assert "db down" in str(svc.failure_records[0][1])
        assert svc.cleared == []

    @pytest.mark.asyncio
    async def test_factory_clears_failure_on_success(self):
        """用例 B：任务成功 → 清除失败状态。"""
        svc = _FakeSvc()
        svc._last_update_date = "20240614"
        mock_tm = _accepting_task_manager()
        job = build_nightly_prediction_job(AsyncMock(return_value=pd.DataFrame()))
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=mock_tm),
            patch("services.scheduled_jobs.nightly_prediction.ReviewManager"),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            self._mock_processor(mock_dp)
            mock_now.return_value = datetime(2024, 6, 14, 20, 30)
            await job(svc)
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            await factory("task-1")

        assert svc.cleared == ["nightly_prediction"]
        assert svc.failure_records == []

    @pytest.mark.asyncio
    async def test_factory_propagates_cancelled_error_without_recording(self):
        """用例 C：asyncio.CancelledError 原样传播且不计为失败（R2）。"""
        svc = _FakeSvc()
        svc._last_update_date = "20240614"
        mock_tm = _accepting_task_manager()
        job = build_nightly_prediction_job(AsyncMock())
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=mock_tm),
            patch("services.scheduled_jobs.nightly_prediction.ReviewManager"),
            patch(
                "services.scheduled_jobs.nightly_prediction._prediction_logic",
                new=AsyncMock(side_effect=asyncio.CancelledError()),
            ),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            self._mock_processor(mock_dp)
            mock_now.return_value = datetime(2024, 6, 14, 20, 30)
            await job(svc)
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await factory("task-1")

        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert svc.failure_records == []
        assert svc.cleared == []

    @pytest.mark.asyncio
    async def test_factory_uses_execution_date_not_submission_date(self):
        """用例 D：跨日重试按执行期日期判定，而非提交时固化日期。

        提交日 20240614，执行日 20240615（行情同步到 20240615）：若仍用提交日，
        会因 ``trade_date(20240615) != today(20240614)`` 误判陈旧数据而失败；
        执行期取日期后应正常落库并以执行日标记完成水位。
        """
        svc = _FakeSvc()
        svc._last_update_date = "20240614"
        runner = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "score": [80]}))
        mock_tm = _accepting_task_manager()
        job = build_nightly_prediction_job(runner)
        mock_rm = MagicMock()
        mock_rm.save_results = AsyncMock(return_value=1)
        with (
            patch("services.scheduled_jobs.nightly_prediction.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.nightly_prediction.DataProcessor") as mock_dp,
            patch("services.scheduled_jobs.nightly_prediction.get_now") as mock_now,
            patch("services.scheduled_jobs.nightly_prediction.TaskManager", return_value=mock_tm),
            patch("services.scheduled_jobs.nightly_prediction.ReviewManager", return_value=mock_rm),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            processor = self._mock_processor(mock_dp)
            # 提交发生在 2024-06-14
            mock_now.return_value = datetime(2024, 6, 14, 20, 30)
            await job(svc)
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            # 跨日重试：执行期已到 2024-06-15，行情数据同步到 20240615
            mock_now.return_value = datetime(2024, 6, 15, 9, 0)
            processor.get_strategy_data = AsyncMock(return_value={"trade_date": "20240615"})
            await factory("task-1")

        # 使用执行日（20240615）落库并推进水位，而非提交日（20240614）
        assert svc.marked_dates == ["20240615"]
