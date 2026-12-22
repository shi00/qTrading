# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import inspect
import pytest
import pandas as pd
from datetime import date, datetime, timedelta
from unittest.mock import patch, MagicMock, AsyncMock, PropertyMock, ANY
from zoneinfo import ZoneInfo

from core.i18n import I18n, Message
from data.sync.base import SyncResult, SyncStatus
from data.sync.concept_sync import ConceptSyncResult
from services.task_manager import (
    EXCLUSIVE_GROUP_MARKET_SYNC,
    TERMINAL_STATUSES,
    AppTask,
    TaskCancelledError,
    TaskIncompleteError,
    TaskManager,
    TaskStatus,
)
from utils.scheduler_service import SchedulerService, _SCHEDULED_JOB_IDS
from utils.thread_pool import TaskType, ThreadPoolManager

pytestmark = pytest.mark.unit


def _make_svc():
    with patch("utils.scheduler_service.ConfigHandler") as mock_ch:
        mock_ch.get_setting.return_value = None
        mock_ch.is_auto_update_enabled.return_value = True
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        svc = SchedulerService()
    return svc


def _get_patches(mock_dp, mock_tm, now_val):
    return (
        patch("utils.scheduler_service.ConfigHandler"),
        patch("data.data_processor.DataProcessor", return_value=mock_dp),
        patch("utils.scheduler_service.get_now", return_value=now_val),
        patch("services.task_manager.TaskManager", return_value=mock_tm),
    )


async def _dummy_job(svc):
    """D6-6: 满足 _REQUIRED_JOBS 装配校验的占位 job（仅用于不验证业务逻辑的 start 路径测试）。"""
    return None


class TestSchedulerServiceInit:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_init_creates_scheduler(self, mock_ch):
        mock_ch.get_setting.return_value = None
        svc = SchedulerService()
        assert svc.scheduler is not None
        assert svc._last_update_date is None

    @patch("utils.scheduler_service.ConfigHandler")
    def test_init_reads_config(self, mock_ch):
        mock_ch.get_setting.side_effect = lambda k: "20240614" if "daily" in k else None
        svc = SchedulerService()
        assert svc._last_update_date == "20240614"


class TestSchedulerServicePersistRunDate:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_persist(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.save_config = MagicMock()
        SchedulerService._persist_run_date("test_key", "20240615")
        mock_ch.save_config.assert_called_once()


class TestSchedulerServicePersistRunDateDb:
    """REVIEW-06 TO-02/TO-04: 幂等键 DB 写入——单调写（set_app_state_max）+ 引擎状态守卫（engine_provider）。"""

    @pytest.mark.asyncio
    async def test_engine_normal_uses_set_app_state_max(self):
        """TO-02: 引擎可用时走 set_app_state_max 单调写（而非 set_app_state 无条件覆盖）。"""
        svc = _make_svc()
        mock_engine = MagicMock()
        svc._persist_run_date = MagicMock()
        with (
            patch("data.persistence.engine_provider.get_engine", return_value=mock_engine),
            patch("data.persistence.engine_provider.is_disposed", return_value=False),
            patch("data.persistence.app_state_service.set_app_state_max", new_callable=AsyncMock) as mock_max,
            patch("data.persistence.app_state_service.set_app_state", new_callable=AsyncMock),
        ):
            await svc._persist_run_date_db("sched_last_daily_update", "scheduler_last_daily_update", "20240620")
            mock_max.assert_awaited_once_with(mock_engine, "sched_last_daily_update", "20240620")
        # config 缓存始终写
        svc._persist_run_date.assert_called_once_with("scheduler_last_daily_update", "20240620")

    @pytest.mark.asyncio
    async def test_monotonic_write_sequence_keeps_max(self):
        """TO-02/R22: 乱序写入（先 20 后 19）——DB 层 GREATEST 由 set_app_state_max 保证，内存层 max 不倒退。"""
        svc = _make_svc()
        svc._last_update_date = None
        svc._persist_run_date_db = AsyncMock()
        await svc._mark_daily_update_done_db("20240620")
        await svc._mark_daily_update_done_db("20240619")
        assert svc._last_update_date == "20240620"
        assert svc._persist_run_date_db.await_count == 2
        # 传给 DB 层的均为各自当日值；内存 max 防倒退
        assert svc._persist_run_date_db.await_args.args == (
            "sched_last_daily_update",
            "scheduler_last_daily_update",
            "20240619",
        )

    @pytest.mark.asyncio
    async def test_concurrent_catchup_and_daily_update_keeps_max(self):
        """TO-02/R22: 补偿（daily_sync_catchup）与日更（daily_sync）并发写同一水位键——
        后完成者（补偿写 missed[-1] 旧值）不倒退水位，内存与 DB 侧均取两者最大值。

        时序构造（确定性，不依赖竞态）：gather 中日更（写 today=20260920）在前、补偿（写
        missed[-1]=20260919）在后——单线程事件循环 FIFO 下后启动者的内存赋值后执行；
        DB 替身在 set_app_state_max 的 await 点 sleep(0) 强制让出控制权，使两 task 真正
        交织，模拟 last-writer-wins 倒退风险场景。
        config 缓存为 last-writer-wins 启动缓存（DB 才是 SoT，C-P1-6），故只断言写入次数。
        """
        svc = _make_svc()
        svc._last_update_date = None
        svc._persist_run_date = MagicMock()
        mock_engine = MagicMock()
        db_state: dict[str, str] = {}

        async def _fake_set_app_state_max(engine, key, value):
            # PG INSERT..ON CONFLICT..WHERE config_value < EXCLUDED 的 GREATEST 语义替身
            # （真实 where 语义由 test_app_state_service 结构断言独立守护）
            await asyncio.sleep(0)  # 确定性交织：让出控制权，另一 task 得以插入执行
            if value > db_state.get(key, ""):
                db_state[key] = value

        with (
            patch("data.persistence.engine_provider.get_engine", return_value=mock_engine),
            patch("data.persistence.engine_provider.is_disposed", return_value=False),
            patch(
                "data.persistence.app_state_service.set_app_state_max",
                new_callable=AsyncMock,
                side_effect=_fake_set_app_state_max,
            ) as mock_max,
        ):
            await asyncio.gather(
                svc._mark_daily_update_done_db("20260920"),  # 日更（daily_sync）写 today
                svc._mark_daily_update_done_db("20260919"),  # 补偿（daily_sync_catchup）写 missed[-1]
            )

        # a) 内存水位取两者最大值：后完成者写旧值不倒退
        assert svc._last_update_date == "20260920"
        # b) 两次 DB 单调写均提交；DB 侧（GREATEST 语义）最终水位同为最大值
        assert mock_max.await_count == 2
        assert db_state["sched_last_daily_update"] == "20260920"
        assert svc._persist_run_date.call_count == 2

    @pytest.mark.asyncio
    async def test_nightly_prediction_monotonic(self):
        """TO-02: nightly 预测幂等键内存侧同样单调。"""
        svc = _make_svc()
        svc._last_pred_date = None
        svc._persist_run_date_db = AsyncMock()
        await svc._mark_nightly_prediction_done_db("20240620")
        await svc._mark_nightly_prediction_done_db("20240619")
        assert svc._last_pred_date == "20240620"

    @pytest.mark.asyncio
    async def test_engine_none_skips_db_keeps_config(self):
        """TO-04: 引擎未就绪（None）→ 跳过 DB 写、仅写配置缓存（沉默降级，与 _load_db_state 一致）。"""
        svc = _make_svc()
        svc._persist_run_date = MagicMock()
        with (
            patch("data.persistence.engine_provider.get_engine", return_value=None),
            patch("data.persistence.app_state_service.set_app_state_max", new_callable=AsyncMock) as mock_max,
        ):
            await svc._persist_run_date_db("sched_last_daily_update", "scheduler_last_daily_update", "20240620")
            mock_max.assert_not_called()
        svc._persist_run_date.assert_called_once_with("scheduler_last_daily_update", "20240620")

    @pytest.mark.asyncio
    async def test_engine_disposed_warns_and_skips_db(self):
        """TO-04: 引擎已释放（disposed）→ warning 告警 + 跳过 DB 写（避免 EngineDisposedError 逃逸），仅写配置。"""
        svc = _make_svc()
        mock_engine = MagicMock()
        svc._persist_run_date = MagicMock()
        with (
            patch("data.persistence.engine_provider.get_engine", return_value=mock_engine),
            patch("data.persistence.engine_provider.is_disposed", return_value=True),
            patch("data.persistence.app_state_service.set_app_state_max", new_callable=AsyncMock) as mock_max,
            patch("utils.scheduler_service.logger.warning") as mock_warn,
        ):
            await svc._persist_run_date_db("sched_last_daily_update", "scheduler_last_daily_update", "20240620")
            mock_max.assert_not_called()
            warning_calls = [c for c in mock_warn.call_args_list]
            assert any("引擎已释放" in str(c.args[0]) for c in warning_calls)
        svc._persist_run_date.assert_called_once_with("scheduler_last_daily_update", "20240620")

    @pytest.mark.asyncio
    async def test_config_write_submitted_to_thread_pool(self):
        """A-03: 配置缓存写经 ThreadPoolManager.run_async(TaskType.IO) 提交（不在事件循环线程同步执行）。

        用假 run_async 记录提交参数并断言：任务类型为 IO、被调函数为 _persist_run_date、
        位置参数为 (config_key, value)；假替身同步代为执行以保证既有写语义（await 完成后返回）。
        """
        svc = _make_svc()
        svc._persist_run_date = MagicMock()
        recorded: dict = {}

        async def _fake_run_async(self_pool, task_type, func, *args, **kwargs):
            recorded["task_type"] = task_type
            recorded["func"] = func
            recorded["args"] = args
            return func(*args, **kwargs)

        with (
            patch("data.persistence.engine_provider.get_engine", return_value=None),
            patch.object(ThreadPoolManager, "run_async", _fake_run_async),
        ):
            await svc._persist_run_date_db("sched_last_daily_update", "scheduler_last_daily_update", "20240620")

        assert recorded["task_type"] is TaskType.IO
        assert recorded["func"] is svc._persist_run_date
        assert recorded["args"] == ("scheduler_last_daily_update", "20240620")
        # 假替身代为执行：写语义保持（await 完成后才返回）
        svc._persist_run_date.assert_called_once_with("scheduler_last_daily_update", "20240620")


class TestSchedulerServiceStop:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_stop_running(self, mock_ch):
        mock_ch.get_setting.return_value = None
        svc = SchedulerService()
        svc.scheduler = MagicMock()
        svc.scheduler.running = True
        mock_loop = MagicMock()
        mock_loop.is_closed.return_value = False
        with patch("utils.scheduler_service.asyncio.get_running_loop", return_value=mock_loop):
            svc.stop()
        svc.scheduler.shutdown.assert_called_once_with(wait=False)

    @patch("utils.scheduler_service.ConfigHandler")
    def test_stop_not_running(self, mock_ch):
        mock_ch.get_setting.return_value = None
        svc = SchedulerService()
        svc.scheduler = MagicMock()
        svc.scheduler.running = False
        svc.stop()
        svc.scheduler.shutdown.assert_not_called()


class TestSchedulerServiceOnJobEvents:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_on_job_missed(self, mock_ch):
        mock_ch.get_setting.return_value = None
        svc = SchedulerService()
        event = MagicMock()
        event.job_id = "test_job"
        event.scheduled_run_time = datetime(2024, 1, 1, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        svc._on_job_missed(event)

    @pytest.mark.asyncio
    @patch("utils.scheduler_service.ConfigHandler")
    async def test_on_job_missed_retains_catchup_task(self, mock_ch):
        """F1 (OSS 检视): misfire 补偿 create_task 保存在实例集合并随完成自动移除。

        事件循环仅持弱引用，无强引用时补偿任务可能在执行中途被 GC 静默丢失
        （漏跑且无日志）。本用例验证：可补偿 job misfire 时 task 被持有，
        且 add_done_callback(discard) 在完成后释放引用。
        """
        mock_ch.get_setting.return_value = None
        svc = SchedulerService()
        event = MagicMock()
        event.job_id = "daily_update"
        event.scheduled_run_time = datetime(2026, 9, 22, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        with (
            patch(
                "utils.scheduler_service.get_now",
                return_value=datetime(2026, 9, 22, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
            ),
            patch.object(svc, "_catch_up_missed_updates", new=AsyncMock()) as mock_catchup,
        ):
            svc._on_job_missed(event)
            assert len(svc._catchup_tasks) == 1, "补偿任务必须被实例集合持引用"
            task = next(iter(svc._catchup_tasks))
            await task
            assert len(svc._catchup_tasks) == 0, "任务完成后应从集合移除（discard）"
            mock_catchup.assert_awaited_once_with(include_today=True, bypass_backoff=True)

    @pytest.mark.asyncio
    @patch("utils.scheduler_service.ConfigHandler")
    async def test_on_job_missed_unknown_job_falls_back_to_catchup(self, mock_ch):
        """D11-F04: 未知 job 回落旧行为（仅行情补偿），不吞掉 misfire 事件。"""
        mock_ch.get_setting.return_value = None
        svc = SchedulerService()
        event = MagicMock()
        event.job_id = "test_job"
        event.scheduled_run_time = datetime(2026, 9, 22, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        with (
            patch(
                "utils.scheduler_service.get_now",
                return_value=datetime(2026, 9, 22, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
            ),
            patch.object(svc, "_catch_up_missed_updates", new=AsyncMock()) as mock_catchup,
        ):
            svc._on_job_missed(event)
            assert len(svc._catchup_tasks) == 1
            await asyncio.gather(*list(svc._catchup_tasks))
            mock_catchup.assert_awaited_once_with(include_today=True, bypass_backoff=True)

    @patch("utils.scheduler_service.ConfigHandler")
    def test_on_job_error_cancelled(self, mock_ch):
        import asyncio

        mock_ch.get_setting.return_value = None
        svc = SchedulerService()
        event = MagicMock()
        event.job_id = "test_job"
        event.exception = asyncio.CancelledError()
        svc._on_job_error(event)

    @patch("utils.scheduler_service.logger")
    @patch("utils.scheduler_service.ConfigHandler")
    def test_on_job_error_other(self, mock_ch, mock_logger):
        mock_ch.get_setting.return_value = None
        svc = SchedulerService()
        event = MagicMock()
        event.job_id = "test_job"
        event.exception = RuntimeError("sensitive token=sk-secret123")
        svc._on_job_error(event)
        from utils.sanitizers import DataSanitizer

        mock_logger.error.assert_called_once_with(
            "[Scheduler] Job '%s' raised an exception: %s",
            "test_job",
            DataSanitizer.sanitize_error(event.exception, show_traceback=True),
            exc_info=True,
        )
        args, _ = mock_logger.error.call_args
        assert "sk-secret123" not in str(args)


class TestSchedulerServiceCheckConfigSync:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_returns_dict(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "09:30"
        mock_ch.is_auto_update_enabled.return_value = True
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        mock_ch.is_concept_schedule_enabled.return_value = False
        mock_ch.get_nightly_prediction_time.return_value = "21:00"
        svc = SchedulerService()
        result = svc._check_config_sync()
        assert result["time"] == "09:30"
        assert result["enabled"] is True
        assert result["concept_time"] == "10:00"
        assert result["concept_enabled"] is False
        # UIR-F20-001: 夜间预测时间必须在快照内，否则仅改该时间不会被看门狗感知
        assert result["nightly_time"] == "21:00"


class TestSchedulerServiceScheduleJobs:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_schedule_jobs_adds_daily_update(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        mock_ch.get_nightly_prediction_time.return_value = "20:30"
        svc = SchedulerService()
        svc._schedule_jobs()
        job = svc.scheduler.get_job("daily_update")
        assert job.id == "daily_update"

    @patch("utils.scheduler_service.ConfigHandler")
    def test_schedule_jobs_adds_nightly_prediction(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        mock_ch.get_nightly_prediction_time.return_value = "20:30"
        svc = SchedulerService()
        svc._schedule_jobs()
        job = svc.scheduler.get_job("nightly_prediction")
        assert job.id == "nightly_prediction"

    @patch("utils.scheduler_service.ConfigHandler")
    def test_schedule_jobs_nightly_prediction_uses_configured_time(self, mock_ch):
        """Task 7.3: nightly_prediction 时辰从 ConfigHandler 读取 (原硬编码 20:30)。"""
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        mock_ch.get_nightly_prediction_time.return_value = "21:45"
        svc = SchedulerService()
        svc._schedule_jobs()
        job = svc.scheduler.get_job("nightly_prediction")
        assert job is not None
        hour_field = next(f for f in job.trigger.fields if f.name == "hour")
        minute_field = next(f for f in job.trigger.fields if f.name == "minute")
        assert "21" in str(hour_field)
        assert "45" in str(minute_field)
        # D7-3/MINOR-01: 计划时刻须与注册的 cron 同源缓存，供看门狗谓词复用。
        assert svc._nightly_hm == (21, 45)

    @patch("utils.scheduler_service.ConfigHandler")
    def test_schedule_jobs_adds_concept_sync_daily(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        mock_ch.get_nightly_prediction_time.return_value = "20:30"
        svc = SchedulerService()
        svc._schedule_jobs()
        job = svc.scheduler.get_job("concept_sync_daily_refresh")
        assert job is not None
        # Trigger must be daily: str(trigger) must NOT restrict day_of_week to a specific day (e.g. sat)
        trigger_str = str(job.trigger)
        assert "sat" not in trigger_str.lower()
        # Hour must match configured value (10:00)
        hour_field = next(f for f in job.trigger.fields if f.name == "hour")
        assert "10" in str(hour_field)

    @patch("utils.scheduler_service.ConfigHandler")
    def test_schedule_jobs_invalid_time_defaults(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = None
        mock_ch.get_concept_schedule_time.return_value = "invalid"
        mock_ch.get_nightly_prediction_time.return_value = None
        svc = SchedulerService()
        svc._schedule_jobs()
        job = svc.scheduler.get_job("daily_update")
        assert job.id == "daily_update"

    @patch("utils.scheduler_service.ConfigHandler")
    def test_schedule_jobs_removes_existing(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        mock_ch.get_nightly_prediction_time.return_value = "20:30"
        svc = SchedulerService()
        svc._schedule_jobs()
        svc._schedule_jobs()
        job = svc.scheduler.get_job("daily_update")
        assert job.id == "daily_update"


class TestSchedulerServiceCronTimezone:
    """D11-F02: 四个 CronTrigger 必须显式绑定 scheduler 时区（Asia/Shanghai）。

    APScheduler 3.11.3 的 CronTrigger 在 timezone 缺省时回落到 ``get_localzone()``（主机
    本地时区），而 ``BaseScheduler._create_trigger`` 对已是 BaseTrigger 的参数原样返回，
    不会套用 ``AsyncIOScheduler(timezone="Asia/Shanghai")``。故非上海主机的墙钟会偏移。
    本用例用不同 host 本地时区（UTC / Asia/Shanghai）替换 get_localzone 模拟主机环境，
    断言四个 job 的 trigger 自带时区且下次触发的上海墙钟时刻不随主机变化。
    """

    _EXPECTED_HM: dict[str, tuple[int, int]] = {
        "daily_update": (16, 30),
        "concept_sync_daily_refresh": (10, 0),
        "review_backfill": (17, 0),
        "nightly_prediction": (20, 30),
    }

    @pytest.mark.parametrize("host_tz", ["UTC", "Asia/Shanghai"])
    def test_cron_triggers_carry_scheduler_timezone(self, host_tz):
        # 固定上海交易日 2026-09-22（周二）；固定 now 为当日 00:05，早于全部计划时刻。
        fixed_shanghai_now = datetime(2026, 9, 22, 0, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
        now_in_host_tz = fixed_shanghai_now.astimezone(ZoneInfo(host_tz))

        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("apscheduler.triggers.cron.get_localzone", return_value=ZoneInfo(host_tz)),
        ):
            mock_ch.get_setting.return_value = None
            mock_ch.get_auto_update_time.return_value = "16:30"
            mock_ch.get_concept_schedule_time.return_value = "10:00"
            mock_ch.get_nightly_prediction_time.return_value = "20:30"
            svc = SchedulerService()
            svc._schedule_jobs()

        for job_id, (hour, minute) in self._EXPECTED_HM.items():
            job = svc.scheduler.get_job(job_id)
            assert job is not None
            # trigger 自带时区，且与 scheduler 时区一致（而非 host local tz）。
            assert job.trigger.timezone == svc.scheduler.timezone
            assert str(job.trigger.timezone) == "Asia/Shanghai"
            expected = datetime(2026, 9, 22, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai"))
            next_fire = job.trigger.get_next_fire_time(None, now_in_host_tz)
            assert next_fire == expected
            assert next_fire.utcoffset() == timedelta(hours=8)


class TestSchedulerServiceWatchConfigChanges:
    @pytest.mark.asyncio
    @patch("utils.scheduler_service.ConfigHandler")
    @patch("utils.scheduler_service.ThreadPoolManager")
    async def test_first_call_sets_config(self, mock_tpm, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(
            return_value={
                "time": "09:30",
                "enabled": True,
                "concept_time": "10:00",
                "concept_enabled": False,
            }
        )
        svc = SchedulerService()
        await svc._watch_config_changes()
        assert svc._last_known_config["time"] == "09:30"

    @pytest.mark.asyncio
    @patch("utils.scheduler_service.ConfigHandler")
    @patch("utils.scheduler_service.ThreadPoolManager")
    async def test_config_change_triggers_reload(self, mock_tpm, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(
            return_value={
                "time": "10:00",
                "enabled": True,
                "concept_time": "10:00",
                "concept_enabled": False,
            }
        )
        svc = SchedulerService()
        svc._last_known_config = {
            "time": "09:30",
            "enabled": True,
            "concept_time": "10:00",
            "concept_enabled": False,
        }
        svc._schedule_jobs = MagicMock()
        await svc._watch_config_changes()
        svc._schedule_jobs.assert_called_once()

    @pytest.mark.asyncio
    @patch("utils.scheduler_service.ConfigHandler")
    @patch("utils.scheduler_service.ThreadPoolManager")
    async def test_no_change_no_reload(self, mock_tpm, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        config = {
            "time": "09:30",
            "enabled": True,
            "concept_time": "10:00",
            "concept_enabled": False,
        }
        mock_tpm_instance.run_async = AsyncMock(return_value=config)
        svc = SchedulerService()
        svc._last_known_config = config.copy()
        svc._schedule_jobs = MagicMock()
        await svc._watch_config_changes()
        svc._schedule_jobs.assert_not_called()


class TestWatchNightlyPredictionTimeChange:
    """UIR-F20-001: 仅修改夜间预测时间也必须触发重排。

    快照只含 daily/concept 字段时，用户改 `nightly_prediction_time` 不会被感知，
    nightly_prediction 仍按旧 cron 执行。下列用例以真实 `_schedule_jobs` 断言
    「旧 job 被替换、新时间生效、无重复 job」，而非仅断言 `_schedule_jobs` 被调用。
    """

    @staticmethod
    def _configure(mock_ch, nightly_time: str) -> None:
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.is_auto_update_enabled.return_value = True
        mock_ch.get_concept_schedule_time.return_value = "18:00"
        mock_ch.is_concept_schedule_enabled.return_value = True
        mock_ch.get_nightly_prediction_time.return_value = nightly_time

    @staticmethod
    def _nightly_job_hm(svc) -> tuple[str, str]:
        job = svc.scheduler.get_job("nightly_prediction")
        assert job is not None
        hour = next(f for f in job.trigger.fields if f.name == "hour")
        minute = next(f for f in job.trigger.fields if f.name == "minute")
        return str(hour), str(minute)

    @pytest.mark.asyncio
    @patch("utils.scheduler_service.ConfigHandler")
    @patch("utils.scheduler_service.ThreadPoolManager")
    async def test_nightly_time_change_reschedules_job(self, mock_tpm, mock_ch):
        self._configure(mock_ch, "20:30")
        svc = SchedulerService()
        svc._schedule_jobs()
        assert self._nightly_job_hm(svc) == ("20", "30")

        # 看门狗首轮以真实快照建立基线（须含 nightly_time）
        svc._last_known_config = svc._check_config_sync()
        assert svc._last_known_config["nightly_time"] == "20:30"

        # 用户仅修改夜间预测时间，其余调度配置不变
        mock_ch.get_nightly_prediction_time.return_value = "21:15"
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        # 直接同步执行真实 _check_config_sync，等价于线程池内读取配置
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda _task_type, fn: fn())
        svc._catch_up_missed_updates = AsyncMock()
        svc._catch_up_nightly_prediction = AsyncMock()

        await svc._watch_config_changes()

        assert self._nightly_job_hm(svc) == ("21", "15")
        assert [j.id for j in svc.scheduler.get_jobs()].count("nightly_prediction") == 1
        assert svc._nightly_hm == (21, 15)
        assert svc._last_known_config["nightly_time"] == "21:15"

    @pytest.mark.asyncio
    @patch("utils.scheduler_service.ConfigHandler")
    @patch("utils.scheduler_service.ThreadPoolManager")
    async def test_unchanged_nightly_time_no_reload(self, mock_tpm, mock_ch):
        """同值不变更（含 nightly_time 相同）不得触发重排，避免每 30 秒重注册 job。"""
        self._configure(mock_ch, "21:15")
        svc = SchedulerService()
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda _task_type, fn: fn())
        svc._catch_up_missed_updates = AsyncMock()
        svc._catch_up_nightly_prediction = AsyncMock()
        svc._last_known_config = svc._check_config_sync()
        svc._schedule_jobs = MagicMock()

        await svc._watch_config_changes()

        svc._schedule_jobs.assert_not_called()

    @pytest.mark.asyncio
    @patch("utils.scheduler_service.ConfigHandler")
    @patch("utils.scheduler_service.ThreadPoolManager")
    async def test_invalid_nightly_time_falls_back_without_crash(self, mock_tpm, mock_ch):
        """非法夜间时间（手改配置）不得阻断重排：回落默认 20:30 且快照记录原始值。"""
        self._configure(mock_ch, "20:30")
        svc = SchedulerService()
        svc._schedule_jobs()
        svc._last_known_config = svc._check_config_sync()

        mock_ch.get_nightly_prediction_time.return_value = "25:99"
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda _task_type, fn: fn())
        svc._catch_up_missed_updates = AsyncMock()
        svc._catch_up_nightly_prediction = AsyncMock()

        await svc._watch_config_changes()

        assert self._nightly_job_hm(svc) == ("20", "30")
        assert svc._nightly_hm == (20, 30)
        # 快照记录配置原始值：下一轮同值不再重复重排
        assert svc._last_known_config["nightly_time"] == "25:99"


class TestSchedulerServiceGetStatus:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_get_status(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.is_auto_update_enabled.return_value = True
        mock_ch.get_auto_update_time.return_value = "16:30"
        svc = SchedulerService()
        status = svc.get_status()
        assert status["enabled"] is True
        assert status["scheduled_time"] == "16:30"
        assert "running" in status
        assert "last_update" in status
        assert "next_run" in status


class TestSchedulerServiceSingleton:
    def test_singleton_returns_same_instance(self):
        with patch("utils.scheduler_service.ConfigHandler") as mock_ch:
            mock_ch.get_setting.return_value = None
            svc1 = SchedulerService()
            svc2 = SchedulerService()
            assert svc1 is svc2

    def test_reset_singleton_allows_new_instance(self):
        with patch("utils.scheduler_service.ConfigHandler") as mock_ch:
            mock_ch.get_setting.return_value = None
            svc1 = SchedulerService()
            SchedulerService._reset_singleton()
            svc2 = SchedulerService()
            assert svc1 is not svc2

    def test_reset_singleton_shuts_down_running_scheduler(self):
        with patch("utils.scheduler_service.ConfigHandler") as mock_ch:
            mock_ch.get_setting.return_value = None
            svc = SchedulerService()
            svc.scheduler.shutdown = MagicMock()
            mock_loop = MagicMock()
            mock_loop.is_closed.return_value = False
            # patch 前保存类上的原始 descriptor（property 对象本身），供退出后做 identity 比对。
            original_running_descriptor = inspect.getattr_static(type(svc.scheduler), "running")
            # R7: running 是类级 property（只读），不得裸赋值到类属性；用 patch.object
            # 在用例结束后自动恢复，避免 PropertyMock 残留污染后续用例的真实调度行为。
            with (
                patch.object(type(svc.scheduler), "running", new_callable=PropertyMock, return_value=True),
                patch("utils.scheduler_service.asyncio.get_running_loop", return_value=mock_loop),
            ):
                SchedulerService._reset_singleton()
            svc.scheduler.shutdown.assert_called_once_with(wait=False)
            # 断言 1：with 退出后类上 descriptor 必须恢复为同一个原始 property 对象
            # （identity 比对而非 isinstance），防止 patch 污染 AsyncIOScheduler 类属性却无人发现。
            assert isinstance(original_running_descriptor, property)
            assert inspect.getattr_static(type(svc.scheduler), "running") is original_running_descriptor
            # 断言 2：重置后新建的 scheduler 实例必须是干净的未运行状态
            # （PropertyMock 已随 with 退出撤销，不得把 True 泄漏给新实例）。
            new_svc = SchedulerService()
            assert new_svc.scheduler.running is False

    def test_reset_singleton_sets_instance_to_none(self):
        with patch("utils.scheduler_service.ConfigHandler") as mock_ch:
            mock_ch.get_setting.return_value = None
            SchedulerService()
            SchedulerService._reset_singleton()
            assert SchedulerService._instance is None


class TestGetStatusWithJob:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_status_with_next_run(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.is_auto_update_enabled.return_value = True
        mock_ch.get_auto_update_time.return_value = "16:30"
        svc = SchedulerService()
        mock_job = MagicMock()
        mock_job.next_run_time = datetime(2024, 6, 15, 16, 30)
        svc.scheduler.get_job = MagicMock(return_value=mock_job)
        status = svc.get_status()
        assert "2024" in status["next_run"]

    @patch("utils.scheduler_service.ConfigHandler")
    def test_status_no_job(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.is_auto_update_enabled.return_value = True
        mock_ch.get_auto_update_time.return_value = "16:30"
        svc = SchedulerService()
        svc.scheduler.get_job = MagicMock(return_value=None)
        status = svc.get_status()
        assert status["next_run"] == "N/A"


class TestRunDailyUpdate:
    @pytest.mark.asyncio
    async def test_disabled(self):
        svc = _make_svc()
        with patch("utils.scheduler_service.ConfigHandler") as mock_ch:
            mock_ch.is_auto_update_enabled.return_value = False
            await svc._run_daily_update()

    @pytest.mark.asyncio
    async def test_already_updated(self):
        svc = _make_svc()
        today_str = "20240615"
        svc._last_update_date = today_str
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now") as mock_now,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_now_dt = MagicMock()
            mock_now_dt.date.return_value = date(2024, 6, 15)
            mock_now.return_value = mock_now_dt
            await svc._run_daily_update()

    @pytest.mark.asyncio
    async def test_not_trading_day(self):
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("data.data_processor.DataProcessor") as mock_dp,
            patch("utils.scheduler_service.get_now") as mock_now,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=False)
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await svc._run_daily_update()

    @pytest.mark.asyncio
    async def test_unknown_trading_day_skips(self):
        """is_trading_day 返回 None（离线日历超可信区间）时告警并跳过、不提交（D2-7）。"""
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("data.data_processor.DataProcessor") as mock_dp,
            patch("utils.scheduler_service.get_now") as mock_now,
            patch("utils.scheduler_service.logger.warning") as mock_warn,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=None)
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await svc._run_daily_update()
            mock_warn.assert_called_once_with(
                "[Scheduler] Update skipped (%s status unknown: offline calendar beyond trusted interval, D2-7)",
                date(2024, 6, 15).strftime("%Y%m%d"),
            )

    @pytest.mark.asyncio
    async def test_calendar_check_fails_weekend(self):
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("data.data_processor.DataProcessor") as mock_dp,
            patch("utils.scheduler_service.get_now") as mock_now,
            patch(
                "data.domain_services.offline_calendar.OfflineCalendar.is_trading_day",
                return_value=False,
            ) as mock_offline,
            patch("services.task_manager.TaskManager") as mock_tm,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(side_effect=Exception("cal error"))
            mock_dp.return_value = mock_dp_instance
            today = date(2024, 6, 15)  # Saturday (非交易日)
            mock_now_dt = MagicMock()
            mock_now_dt.date.return_value = today
            mock_now_dt.weekday.return_value = 5
            mock_now.return_value = mock_now_dt
            mock_tm_instance = MagicMock()
            mock_tm.return_value = mock_tm_instance
            await svc._run_daily_update()
            # D6-2: 日历检查失败时降级到离线日历三态判定（非交易日→跳过，不再依赖 weekday）
            mock_offline.assert_called_once_with(today)
            mock_tm_instance.submit_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_calendar_check_fails_weekday_offline_trading_day_proceeds(self):
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("data.data_processor.DataProcessor") as mock_dp,
            patch("utils.scheduler_service.get_now") as mock_now,
            patch(
                "data.domain_services.offline_calendar.OfflineCalendar.is_trading_day",
                return_value=True,
            ) as mock_offline,
            patch("services.task_manager.TaskManager") as mock_tm,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(side_effect=Exception("cal error"))
            mock_dp.return_value = mock_dp_instance
            today = date(2024, 6, 14)  # Friday（工作日且为交易日）
            mock_now.return_value.date.return_value = today
            mock_tm_instance = MagicMock()
            mock_tm.return_value = mock_tm_instance
            await svc._run_daily_update()
            # D6-2: 离线日历判定交易日（True）→ 继续提交
            mock_offline.assert_called_once_with(today)
            mock_tm_instance.submit_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_calendar_check_fails_offline_unknown_skips(self):
        """D6-2: 日历检查失败且离线日历返回 None（超可信区间）→ 保守跳过，交由补偿机制回补。"""
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("data.data_processor.DataProcessor") as mock_dp,
            patch("utils.scheduler_service.get_now") as mock_now,
            patch(
                "data.domain_services.offline_calendar.OfflineCalendar.is_trading_day",
                return_value=None,
            ) as mock_offline,
            patch("services.task_manager.TaskManager") as mock_tm,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(side_effect=Exception("cal error"))
            mock_dp.return_value = mock_dp_instance
            today = date(2024, 6, 14)
            mock_now.return_value.date.return_value = today
            mock_tm_instance = MagicMock()
            mock_tm.return_value = mock_tm_instance
            await svc._run_daily_update()
            mock_offline.assert_called_once_with(today)
            mock_tm_instance.submit_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_trading_day_submits_task(self):
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("data.data_processor.DataProcessor") as mock_dp,
            patch("utils.scheduler_service.get_now") as mock_now,
            patch("services.task_manager.TaskManager") as mock_tm,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=True)
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            mock_tm_instance = MagicMock()
            mock_tm_instance.submit_task.return_value = "task-abc"
            mock_tm.return_value = mock_tm_instance
            await svc._run_daily_update()
            mock_tm_instance.submit_task.assert_called_once()
            # D7-5/MINOR-03: 日更写行情表 → 必须入同组互斥
            kwargs = mock_tm_instance.submit_task.call_args.kwargs
            assert kwargs["unique_key"] == "daily_sync"
            assert kwargs["exclusive_group"] == EXCLUSIVE_GROUP_MARKET_SYNC
            # D11-S01: 提交被接纳 → 快照记录最近 task_id
            assert svc.get_jobs_status_snapshot()[0].last_task_id == "task-abc"

    @pytest.mark.asyncio
    async def test_trading_day_submit_returns_none_warns(self):
        """D6-5: submit_task 返回 None（无事件循环/去重命中）时记 warning 且不抛错。"""
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("data.data_processor.DataProcessor") as mock_dp,
            patch("utils.scheduler_service.get_now") as mock_now,
            patch("services.task_manager.TaskManager") as mock_tm,
            patch("utils.scheduler_service.logger.warning") as mock_warn,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_dp_instance = MagicMock()
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.is_trading_day = AsyncMock(return_value=True)
            mock_dp.return_value = mock_dp_instance
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            mock_tm_instance = MagicMock()
            mock_tm_instance.submit_task.return_value = None
            mock_tm.return_value = mock_tm_instance
            await svc._run_daily_update()
            mock_tm_instance.submit_task.assert_called_once()
            # 强断言：warning 出现且携带"not submitted"语义
            warning_calls = [c for c in mock_warn.call_args_list]
            assert any("Daily update task not submitted" in str(c.args[0]) for c in warning_calls)
            # D11-S01: 未接纳不得记录（不把 None 伪装成已提交成功）
            assert svc.get_jobs_status_snapshot()[0].last_task_id is None
            assert "daily_update" not in svc._job_last_task_id


class TestRunConceptSync:
    @pytest.mark.asyncio
    async def test_disabled(self):
        svc = _make_svc()
        with patch("utils.scheduler_service.ConfigHandler") as mock_ch:
            mock_ch.is_concept_schedule_enabled.return_value = False
            await svc._run_concept_sync()

    @pytest.mark.asyncio
    async def test_already_done(self):
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now") as mock_now,
        ):
            mock_ch.is_concept_schedule_enabled.return_value = True
            today_str = "20240615"
            mock_now.return_value.strftime.return_value = today_str
            svc._last_concept_sync_date = today_str
            await svc._run_concept_sync()

    @pytest.mark.asyncio
    async def test_submits_task(self):
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now") as mock_now,
            patch("services.task_manager.TaskManager") as mock_tm,
        ):
            mock_ch.is_concept_schedule_enabled.return_value = True
            mock_now.return_value.strftime.return_value = "20240615"
            svc._last_concept_sync_date = None
            mock_tm_instance = MagicMock()
            mock_tm_instance.submit_task.return_value = "task-concept"
            mock_tm.return_value = mock_tm_instance
            await svc._run_concept_sync()
            mock_tm_instance.submit_task.assert_called_once()
            by_id = {s.job_id: s for s in svc.get_jobs_status_snapshot()}
            assert by_id["concept_sync_daily_refresh"].last_task_id == "task-concept"

    @pytest.mark.asyncio
    async def test_submit_returns_none_warns(self):
        """D6-5: AI 概念任务未提交（去重命中/无事件循环）时记 warning 且不抛错。"""
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now") as mock_now,
            patch("services.task_manager.TaskManager") as mock_tm,
            patch("utils.scheduler_service.logger.warning") as mock_warn,
        ):
            mock_ch.is_concept_schedule_enabled.return_value = True
            mock_now.return_value.strftime.return_value = "20240615"
            svc._last_concept_sync_date = None
            mock_tm_instance = MagicMock()
            mock_tm_instance.submit_task.return_value = None
            mock_tm.return_value = mock_tm_instance
            await svc._run_concept_sync()
            mock_tm_instance.submit_task.assert_called_once()
            warning_calls = [c for c in mock_warn.call_args_list]
            assert any("Concept sync task not submitted" in str(c.args[0]) for c in warning_calls)
            # D11-S01: 未接纳保持 None
            assert svc._job_last_task_id.get("concept_sync_daily_refresh") is None


class TestSchedulerDispatchNightlyPrediction:
    """review01-A2-1: svc._run_nightly_prediction 仅调度注册的 job（业务编排已下沉）。

    夜间预测业务逻辑（enabled/idempotency/交易日检查 + AI 选股 + 保存）已迁移至
    ``services/scheduled_jobs/nightly_prediction.py``，对应业务测试见
    ``tests/unit/test_nightly_prediction_job.py``。本类验证 SchedulerService 的
    依赖注入调度机制（register_job → 调用）。
    """

    @pytest.mark.asyncio
    async def test_unregistered_job_warns_and_returns(self):
        svc = _make_svc()
        with patch("utils.scheduler_service.logger") as mock_logger:
            await svc._run_nightly_prediction()
        # 强断言：警告消息包含"未注册"提示（而非仅 .called 布尔标志）
        warning_calls = [c for c in mock_logger.warning.call_args_list]
        assert any("not registered" in str(c.args[0]) for c in warning_calls)

    @pytest.mark.asyncio
    async def test_registered_job_is_invoked_with_svc(self):
        svc = _make_svc()
        mock_job = AsyncMock()
        svc.register_job("nightly_prediction", mock_job)
        await svc._run_nightly_prediction()
        mock_job.assert_awaited_once_with(svc)

    def test_register_job_stores_and_reset_clears(self):
        svc = _make_svc()
        mock_job = MagicMock()
        svc.register_job("nightly_prediction", mock_job)
        assert svc._registered_jobs["nightly_prediction"] is mock_job
        # reset 后新实例注册表为空（新实例 __init__ 初始化 _registered_jobs）
        SchedulerService._reset_singleton()
        svc2 = _make_svc()
        assert "nightly_prediction" not in svc2._registered_jobs


class TestSchedulerDispatchReviewBackfill:
    """D2-4: svc._run_review_backfill 仅调度注册的 T+5 回填 job（业务逻辑在 services 层）。"""

    @pytest.mark.asyncio
    async def test_unregistered_job_warns_and_returns(self):
        svc = _make_svc()
        with patch("utils.scheduler_service.logger") as mock_logger:
            await svc._run_review_backfill()
        warning_calls = [c for c in mock_logger.warning.call_args_list]
        assert any("not registered" in str(c.args[0]) for c in warning_calls)

    @pytest.mark.asyncio
    async def test_registered_job_is_invoked_with_svc(self):
        svc = _make_svc()
        mock_job = AsyncMock()
        svc.register_job("review_backfill", mock_job)
        await svc._run_review_backfill()
        mock_job.assert_awaited_once_with(svc)


class TestScheduleJobsInvalidTime:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_invalid_auto_update_time(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "invalid"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        mock_ch.get_nightly_prediction_time.return_value = "20:30"
        svc = SchedulerService()
        svc._schedule_jobs()
        assert svc.scheduler.get_job("daily_update") is not None  # noqa: weak-assertion APScheduler job 注册存在性，trigger 配置由专项测试覆盖

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("16:30", (16, 30)),
            ("0:00", (0, 0)),
            ("23:59", (23, 59)),
            ("25:99", (16, 30)),
            ("24:00", (16, 30)),
            ("16:-5", (16, 30)),
            ("16:60", (16, 30)),
            ("", (16, 30)),
            ("16:30:00", (16, 30)),
            ("invalid", (16, 30)),
            (None, (16, 30)),
        ],
    )
    def test_parse_schedule_hm_bounds(self, value, expected):
        """M02a P2: 越界/畸形调度配置一律回落默认（CronTrigger 对越界值抛 ValueError）。"""
        assert SchedulerService._parse_schedule_hm(value, (16, 30)) == expected

    @patch("utils.scheduler_service.ConfigHandler")
    def test_out_of_range_times_do_not_break_scheduling(self, mock_ch):
        """M02a P2: "25:99"/"24:00"/"16:-5" 不得令 _schedule_jobs 抛异常（否则应用启动失败）。"""
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "25:99"
        mock_ch.get_concept_schedule_time.return_value = "24:00"
        mock_ch.get_nightly_prediction_time.return_value = "16:-5"
        svc = SchedulerService()
        svc._schedule_jobs()  # 不得抛 ValueError

        daily_job = svc.scheduler.get_job("daily_update")
        concept_job = svc.scheduler.get_job("concept_sync_daily_refresh")
        assert daily_job is not None
        assert concept_job is not None
        assert "16" in str(next(f for f in daily_job.trigger.fields if f.name == "hour"))
        assert "30" in str(next(f for f in daily_job.trigger.fields if f.name == "minute"))
        assert "18" in str(next(f for f in concept_job.trigger.fields if f.name == "hour"))
        # 看门狗谓词与 cron 同源缓存，须同步回落默认
        assert svc._nightly_hm == (20, 30)

    @patch("utils.scheduler_service.ConfigHandler")
    def test_none_concept_sync_time(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = None
        mock_ch.get_nightly_prediction_time.return_value = "20:30"
        svc = SchedulerService()
        svc._schedule_jobs()
        assert svc.scheduler.get_job("concept_sync_daily_refresh") is not None  # noqa: weak-assertion APScheduler job 注册存在性，trigger 配置由专项测试覆盖

    @patch("utils.scheduler_service.ConfigHandler")
    def test_review_backfill_job_registered(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = None
        mock_ch.get_nightly_prediction_time.return_value = "20:30"
        svc = SchedulerService()
        svc._schedule_jobs()
        assert svc.scheduler.get_job("review_backfill") is not None  # noqa: weak-assertion APScheduler job 注册存在性，trigger 配置由专项测试覆盖


class TestSchedulerJobOrdering:
    """REVIEW-06 TO-03: 依赖 job（回填/概念/预测）晚于日更的顺序校验。"""

    def _run_schedule(self, auto_time, concept_sync_time, nightly_time, logger_mock):
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.logger.warning", logger_mock),
        ):
            mock_ch.get_setting.return_value = None
            mock_ch.get_auto_update_time.return_value = auto_time
            mock_ch.get_concept_schedule_time.return_value = concept_sync_time
            mock_ch.get_nightly_prediction_time.return_value = nightly_time
            svc._schedule_jobs()
        return svc

    def _order_warnings(self, logger_mock):
        return [c for c in logger_mock.call_args_list if "早于日更" in str(c.args[0])]

    def test_default_order_no_warning(self):
        """默认配置 16:30/17:00/18:00/20:30 → 依赖 job 均晚于日更，无顺序告警。"""
        logger_mock = MagicMock()
        self._run_schedule("16:30", "18:00", "20:30", logger_mock)
        assert self._order_warnings(logger_mock) == []

    def test_daily_late_warns_all_dependent(self):
        """auto_update_time=21:00（晚于全部依赖 job）→ 三个依赖 job 均告警（消费 T-1 数据）。"""
        logger_mock = MagicMock()
        self._run_schedule("21:00", "18:00", "20:30", logger_mock)
        warns = self._order_warnings(logger_mock)
        # 断言消息（含格式化参数）包含三个依赖 job 名，且恰好三条告警
        joined = " ".join(str(w) for w in warns)
        assert "review_backfill" in joined
        assert "concept_sync_daily_refresh" in joined
        assert "nightly_prediction" in joined
        assert len(warns) == 3

    def test_daily_after_backfill_only_warns_backfill(self):
        """auto_update_time=17:30 → 仅 review_backfill（17:00）违反；概念/预测仍晚于日更。"""
        logger_mock = MagicMock()
        self._run_schedule("17:30", "18:00", "20:30", logger_mock)
        warns = self._order_warnings(logger_mock)
        joined = " ".join(str(w) for w in warns)
        assert "review_backfill" in joined
        assert "concept_sync_daily_refresh" not in joined

    def test_equal_time_warns(self):
        """依赖 job 与日更同刻 → 视为顺序未保证，告警。"""
        logger_mock = MagicMock()
        self._run_schedule("20:30", "20:30", "20:30", logger_mock)
        assert len(self._order_warnings(logger_mock)) == 3

    def test_validate_job_ordering_equality_boundary(self):
        """直接调用校验方法：相等时间（不晚于）即违反。"""
        logger_mock = MagicMock()
        with patch("utils.scheduler_service.logger.warning", logger_mock):
            SchedulerService._validate_job_ordering((16, 30), (16, 30), (16, 31), (15, 0))
        warns = self._order_warnings(logger_mock)
        joined = " ".join(str(w) for w in warns)
        assert "review_backfill" in joined
        assert "concept_sync_daily_refresh" not in joined
        assert "nightly_prediction" in joined


class TestSchedulerServiceStatus:
    def test_get_status_returns_dict(self):
        with (
            patch(
                "utils.scheduler_service.ConfigHandler.is_auto_update_enabled",
                return_value=True,
            ),
            patch(
                "utils.scheduler_service.ConfigHandler.get_auto_update_time",
                return_value="16:30",
            ),
        ):
            svc = SchedulerService()
            status = svc.get_status()
            assert isinstance(status, dict)
            assert "enabled" in status
            assert "scheduled_time" in status
            assert "running" in status

    def test_get_status_enabled(self):
        with (
            patch(
                "utils.scheduler_service.ConfigHandler.is_auto_update_enabled",
                return_value=True,
            ),
            patch(
                "utils.scheduler_service.ConfigHandler.get_auto_update_time",
                return_value="16:30",
            ),
        ):
            svc = SchedulerService()
            status = svc.get_status()
            assert status["enabled"] is True

    def test_get_status_disabled(self):
        with (
            patch(
                "utils.scheduler_service.ConfigHandler.is_auto_update_enabled",
                return_value=False,
            ),
            patch(
                "utils.scheduler_service.ConfigHandler.get_auto_update_time",
                return_value="16:30",
            ),
        ):
            svc = SchedulerService()
            status = svc.get_status()
            assert status["enabled"] is False


class TestSchedulerStart:
    def test_start_already_running(self):
        svc = _make_svc()
        svc.scheduler = MagicMock()
        svc.scheduler.running = True
        svc.start()
        svc.scheduler.add_job.assert_not_called()

    @patch("utils.scheduler_service.ConfigHandler")
    def test_start_success(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        svc = SchedulerService()
        svc.register_job("nightly_prediction", _dummy_job)
        svc.scheduler = MagicMock()
        svc.scheduler.timezone = ZoneInfo("Asia/Shanghai")
        svc.scheduler.running = False
        svc.start()
        svc.scheduler.start.assert_called_once()
        assert svc.scheduler.add_job.call_count == 6  # 多次调用预期 (4 schedule_jobs + config_watchdog + load_db_state)

    @patch("utils.scheduler_service.ConfigHandler")
    def test_start_exception(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        svc = SchedulerService()
        svc.register_job("nightly_prediction", _dummy_job)
        svc.scheduler = MagicMock()
        svc.scheduler.timezone = ZoneInfo("Asia/Shanghai")
        svc.scheduler.running = False
        svc.scheduler.start.side_effect = Exception("start error")
        svc.start()


class TestWatchConfigChangesMore:
    @pytest.mark.asyncio
    async def test_cancelled_error(self):
        svc = _make_svc()
        with patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError):
                await svc._watch_config_changes()

    @pytest.mark.asyncio
    async def test_general_exception(self):
        svc = _make_svc()
        with patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=Exception("tpm error"))
            await svc._watch_config_changes()

    @pytest.mark.asyncio
    async def test_enabled_change_triggers_reload(self):
        svc = _make_svc()
        with patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(
                return_value={
                    "time": "09:30",
                    "enabled": False,
                    "concept_time": "10:00",
                    "concept_enabled": False,
                }
            )
            svc._last_known_config = {
                "time": "09:30",
                "enabled": True,
                "concept_time": "10:00",
                "concept_enabled": False,
            }
            svc._schedule_jobs = MagicMock()
            await svc._watch_config_changes()
            svc._schedule_jobs.assert_called_once()

    @pytest.mark.asyncio
    async def test_concept_sync_change_triggers_reload(self):
        svc = _make_svc()
        with patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(
                return_value={
                    "time": "09:30",
                    "enabled": True,
                    "concept_time": "11:00",
                    "concept_enabled": True,
                }
            )
            svc._last_known_config = {
                "time": "09:30",
                "enabled": True,
                "concept_time": "10:00",
                "concept_enabled": False,
            }
            svc._schedule_jobs = MagicMock()
            await svc._watch_config_changes()
            svc._schedule_jobs.assert_called_once()


class TestStopNotRunning:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_stop_logs_not_running(self, mock_ch):
        mock_ch.get_setting.return_value = None
        svc = SchedulerService()
        svc.scheduler = MagicMock()
        svc.scheduler.running = False
        svc.stop()
        svc.scheduler.shutdown.assert_not_called()


class TestStartDeep:
    @patch("utils.scheduler_service.ConfigHandler")
    def test_start_adds_listeners(self, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        svc = SchedulerService()
        svc.register_job("nightly_prediction", _dummy_job)
        svc.scheduler = MagicMock()
        svc.scheduler.running = False
        svc._schedule_jobs = MagicMock()
        svc.start()
        assert svc.scheduler.add_listener.call_count >= 2

    @patch("utils.scheduler_service.ConfigHandler")
    def test_start_missing_required_job_raises(self, mock_ch):
        """D6-6: 必需 job 未注册时 start() 启动期即抛 RuntimeError，而非静默跳过。"""
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        svc = SchedulerService()
        svc.scheduler = MagicMock()
        svc.scheduler.running = False
        with pytest.raises(RuntimeError, match="必需的定时 job 未注册"):
            svc.start()
        svc.scheduler.start.assert_not_called()

    @patch("utils.scheduler_service.ConfigHandler")
    def test_start_required_job_registered_proceeds(self, mock_ch):
        """D6-6: 装配完整（必需 job 已注册）时 start() 正常继续调度。"""
        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        svc = SchedulerService()
        svc.register_job("nightly_prediction", _dummy_job)
        svc.scheduler = MagicMock()
        svc.scheduler.running = False
        svc._schedule_jobs = MagicMock()
        svc.start()
        svc.scheduler.start.assert_called_once()


class TestSchedulerListenerIdempotency:
    """D08-09: APScheduler shutdown() 不清空 _listeners，重复 start() 不得重复注册监听器。"""

    @staticmethod
    def _count(listeners, callback, event_type):
        # 按回调身份与事件类型计数（绑定方法相等性按 __self__/__func__ 比较）。
        return sum(1 for cb, mask in listeners if cb == callback and mask == event_type)

    @patch("utils.scheduler_service.ConfigHandler")
    def test_start_stop_start_registers_listeners_once(self, mock_ch):
        from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED

        mock_ch.get_setting.return_value = None
        mock_ch.get_auto_update_time.return_value = "16:30"
        mock_ch.get_concept_schedule_time.return_value = "10:00"
        mock_ch.get_nightly_prediction_time.return_value = "20:30"

        svc = SchedulerService()
        svc.register_job("nightly_prediction", _dummy_job)
        # 不真实启动事件循环：add_listener/shutdown 保留真实实现，仅跳过调度执行，
        # 以便直接断言 scheduler._listeners 的注册结果。
        svc.scheduler.start = MagicMock()

        svc.start()
        assert self._count(svc.scheduler._listeners, svc._on_job_missed, EVENT_JOB_MISSED) == 1
        assert self._count(svc.scheduler._listeners, svc._on_job_error, EVENT_JOB_ERROR) == 1

        svc.stop()
        svc.start()

        listeners = svc.scheduler._listeners
        assert self._count(listeners, svc._on_job_missed, EVENT_JOB_MISSED) == 1
        assert self._count(listeners, svc._on_job_error, EVENT_JOB_ERROR) == 1


class TestWatchConfigChangesDeep:
    @pytest.mark.asyncio
    @patch("utils.scheduler_service.ConfigHandler")
    @patch("utils.scheduler_service.ThreadPoolManager")
    async def test_concept_sync_config_change(self, mock_tpm, mock_ch):
        mock_ch.get_setting.return_value = None
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(
            return_value={
                "time": "09:30",
                "enabled": True,
                "concept_time": "11:00",
                "concept_enabled": True,
            }
        )
        svc = SchedulerService()
        svc._last_known_config = {
            "time": "09:30",
            "enabled": True,
            "concept_time": "10:00",
            "concept_enabled": False,
        }
        svc._schedule_jobs = MagicMock()
        await svc._watch_config_changes()
        svc._schedule_jobs.assert_called_once()


class TestDailyUpdateLogicClosure:
    @pytest.mark.asyncio
    async def test_daily_update_logic_with_result_none(self):
        svc = _make_svc()
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=None)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            # D11-F03: 结果为 None（无法判定完整性）→ 抛 TaskIncompleteError（映射 FAILED），不伪成功。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await factory("test_task")
            assert isinstance(exc_info.value.description, Message)
            assert exc_info.value.description.key == "sched_daily_incomplete"

    @pytest.mark.asyncio
    async def test_daily_update_logic_with_sync_result_days_rows(self):
        svc = _make_svc()
        # D1-2: 用真实 SyncResult 承载完整性；is_complete=True → 写入幂等键
        # D1-4: 完成消息按 days/rows 双参呈现——42 为条数，1 为交易日数
        mock_result = SyncResult(days_processed=1, rows_written=42)
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            result_msg = await factory("test_task")
            assert isinstance(result_msg, Message)
            # D1-4: 消息应包含条数 42（用户据此判断是否真的拉到数据）
            assert result_msg.params == {"days": 1, "rows": 42}
            assert svc._last_update_date == "20240614"

    @pytest.mark.asyncio
    async def test_daily_update_logic_appends_untradable_count(self):
        """MAJOR-02: 不可成交计数 > 0 时，完成消息追加按 locale 渲染的说明（用户可见）。"""
        svc = _make_svc()
        mock_result = SyncResult(days_processed=1, rows_written=42, review_untradable_count=5)
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            result_msg = await factory("test_task")
            assert isinstance(result_msg, str)
            assert I18n.get("sched_daily_done", days=1, rows=42) in result_msg
            assert I18n.get("review_untradable_skipped", count=5) in result_msg

    @pytest.mark.asyncio
    async def test_daily_update_logic_no_untradable_keeps_message(self):
        """MAJOR-02: 不可成交计数为 0 时不追加说明，保持 locale-neutral 的 Message。"""
        svc = _make_svc()
        mock_result = SyncResult(days_processed=1, rows_written=42, review_untradable_count=0)
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            result_msg = await factory("test_task")
            assert isinstance(result_msg, Message)
            assert result_msg.params == {"days": 1, "rows": 42}

    @pytest.mark.asyncio
    async def test_daily_update_empty_day_warns(self):
        svc = _make_svc()
        # D1-4: 处理了交易日却 0 行落库（days>0, rows=0）→ 显式警告，区分"拉到空"与"拉到数据"
        mock_result = SyncResult(days_processed=1, rows_written=0)
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with (
            patches[0] as mock_ch,
            patches[1],
            patches[2],
            patches[3],
            patch("utils.scheduler_service.logger.warning") as mock_warn,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            await factory("test_task")
            # D1-4: 断言空日警告被触发且携带正确交易日数（1）；未调用时 call_args 为 None 触发 AttributeError，强断言
            assert mock_warn.call_args.args[1] == 1

    @pytest.mark.asyncio
    async def test_daily_update_logic_with_critical_failure_not_marked(self):
        svc = _make_svc()
        # D1-2: 关键表失败 → is_complete=False → 不写入幂等键（即使 errors 也有值，幂等判定以 failed_critical_tables 为准）
        mock_result = SyncResult(errors=["some error"], failed_critical_tables=["daily_quotes"])
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            # D11-F03: 关键表失败 → 抛 TaskIncompleteError（映射 FAILED），水位不推进。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await factory("test_task")
            assert exc_info.value.description.key == "sched_daily_incomplete"
            assert exc_info.value.description.params == {"tables": "daily_quotes"}
            assert svc._last_update_date != "20240614"

    @pytest.mark.asyncio
    async def test_daily_update_logic_optional_failure_still_marked(self):
        svc = _make_svc()
        # D1-2: 仅非关键表失败 → is_complete 仍 True → 仍写入幂等键（降级由 UI 提示，不阻断幂等）
        mock_result = SyncResult(added=30, failed_optional_tables=["limit_list"])
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            await factory("test_task")
            assert svc._last_update_date == "20240614"

    @pytest.mark.asyncio
    async def test_daily_update_logic_financial_failed_not_marked(self):
        """R02: 行情成功 + 财务失败（聚合 status=failed、无关键表）→ FAILED 且不推进水位。"""
        svc = _make_svc()
        mock_result = SyncResult(status=SyncStatus.FAILED.value, days_processed=1, rows_written=10)
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            with pytest.raises(TaskIncompleteError) as exc_info:
                await factory("test_task")
            assert exc_info.value.description.key == "sched_daily_incomplete"
            assert exc_info.value.reason is not None
            assert "status=failed" in exc_info.value.reason
        assert svc._last_update_date != "20240614"

    @pytest.mark.asyncio
    async def test_daily_update_logic_financial_cancelled_not_marked(self):
        """R02: 行情成功 + 财务取消 → 取消终态，不推进水位（不伪装失败）。"""
        svc = _make_svc()
        mock_result = SyncResult(status=SyncStatus.CANCELLED.value, days_processed=1)
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            with pytest.raises(TaskCancelledError) as exc_info:
                await factory("test_task")
            assert exc_info.value.description.key == "task_cancelled_desc"
        assert svc._last_update_date != "20240614"

    @pytest.mark.asyncio
    async def test_daily_update_logic_partial_advances_watermark(self):
        """R02: 聚合 partial（无关键表）→ 水位推进，完成消息保持行情天数/行数语义。"""
        svc = _make_svc()
        mock_result = SyncResult(status=SyncStatus.PARTIAL.value, days_processed=1, rows_written=12)
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            result_msg = await factory("test_task")
            assert isinstance(result_msg, Message)
            assert result_msg.params == {"days": 1, "rows": 12}
        assert svc._last_update_date == "20240614"

    @pytest.mark.asyncio
    async def test_daily_update_logic_dataframe_result(self):
        svc = _make_svc()
        mock_result = pd.DataFrame({"ts_code": ["000001.SZ"]})
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            # D11-F03: 旧 fallback 结果无 is_complete → 视为无法判定，抛 TaskIncompleteError。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await factory("test_task")
            assert exc_info.value.description.key == "sched_daily_incomplete"
            assert svc._last_update_date != "20240614"

    @pytest.mark.asyncio
    async def test_daily_update_logic_empty_dataframe(self):
        svc = _make_svc()
        mock_result = pd.DataFrame()
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            # D11-F03: 空 DataFrame 无 is_complete → 抛 TaskIncompleteError。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await factory("test_task")
            assert exc_info.value.description.key == "sched_daily_incomplete"
            assert svc._last_update_date != "20240614"

    @pytest.mark.asyncio
    async def test_daily_update_logic_int_result(self):
        svc = _make_svc()
        mock_result = 15
        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        mock_dp.run_daily_update = AsyncMock(return_value=mock_result)
        mock_tm = MagicMock()
        now_val = datetime(2024, 6, 14, 16, 30)

        patches = _get_patches(mock_dp, mock_tm, now_val)
        with patches[0] as mock_ch, patches[1], patches[2], patches[3]:
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            # D11-F03: 整型旧结果无 is_complete → 抛 TaskIncompleteError。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await factory("test_task")
            assert exc_info.value.description.key == "sched_daily_incomplete"
            assert svc._last_update_date != "20240614"


class TestConceptSyncLogicClosure:
    @pytest.mark.asyncio
    async def test_concept_sync_logic_closure(self):
        svc = _make_svc()
        mock_dp = MagicMock()
        mock_dp.run_concept_sync = AsyncMock(return_value=SyncResult(status="success"))
        mock_tm = MagicMock()
        sentinel_cancel_event = MagicMock()
        mock_tm.get_cancel_event.return_value = sentinel_cancel_event
        mock_tm.update_progress.return_value = True
        now_val = datetime(2024, 6, 15, 10, 0)

        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=now_val),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
        ):
            mock_ch.is_concept_schedule_enabled.return_value = True
            svc._persist_run_date_db = AsyncMock()
            await svc._run_concept_sync()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            result_msg = await factory("test_task")
            assert isinstance(result_msg, Message)
            assert result_msg.key == "sched_concept_sync_done"
            # 验证通过 get_cancel_event 访问器获取取消事件（而非穿透 _cancel_event）
            mock_tm.get_cancel_event.assert_called_once_with("test_task")
            # 验证 run_concept_sync 被调用且仅同步免费数据源（无 LLM 分支）
            call_kwargs = mock_dp.run_concept_sync.call_args.kwargs
            assert "manual_trigger" not in call_kwargs
            # 验证 cancel_event 被正确传递给 run_concept_sync（P0-2 取消链路）
            assert call_kwargs.get("cancel_event") is sentinel_cancel_event
            # UIR-F14-003: 所需来源全部完成 → 推进水位并持久化
            assert svc._last_concept_sync_date == "20240615"
            svc._persist_run_date_db.assert_awaited_once_with(
                "sched_last_concept_sync",
                "scheduler_last_concept_sync",
                "20240615",
            )

    @pytest.mark.asyncio
    async def test_incomplete_does_not_advance_watermark_and_reruns(self):
        """UIR-F14-003: AKShare failed + 停写清理成功 → 不推进成功日期、任务显式 partial。"""
        svc = _make_svc()
        partial_result = ConceptSyncResult(
            sources={"akshare": "failed", "limit_list": "success"},
            failed_sources=["akshare"],
            status="partial",
        )
        mock_dp = MagicMock()
        mock_dp.run_concept_sync = AsyncMock(return_value=partial_result)
        mock_tm = MagicMock()
        mock_tm.get_cancel_event.return_value = MagicMock()
        mock_tm.update_progress.return_value = True
        now_val = datetime(2024, 6, 15, 10, 0)

        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=now_val),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
        ):
            mock_ch.is_concept_schedule_enabled.return_value = True
            svc._persist_run_date_db = AsyncMock()
            await svc._run_concept_sync()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            # D11-F03: 部分完成 → 抛 TaskIncompleteError（映射 FAILED），description 为具体原因。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await factory("test_task")

            assert exc_info.value.description.key == "sched_concept_sync_partial"
            assert exc_info.value.description.params["sources"] == "akshare=failed | limit_list=success"
            assert svc._last_concept_sync_date is None
            svc._persist_run_date_db.assert_not_awaited()
            assert "concept_sync_daily_refresh" in svc._job_last_failure_reason

            # 同日重跑：水位未推进 → already-done 守卫不跳过，再次提交任务重试失败源
            await svc._run_concept_sync()
            assert mock_tm.submit_task.call_count == 2

    @pytest.mark.asyncio
    async def test_failed_status_uses_failed_message(self):
        """全部来源失败 → 任务显式 failed（不得呈现为完成），且不推进水位。"""
        svc = _make_svc()
        failed_result = ConceptSyncResult(
            sources={"akshare": "failed", "limit_list": "failed"},
            failed_sources=["akshare", "limit_list"],
            status="failed",
        )
        mock_dp = MagicMock()
        mock_dp.run_concept_sync = AsyncMock(return_value=failed_result)
        mock_tm = MagicMock()
        mock_tm.get_cancel_event.return_value = MagicMock()
        mock_tm.update_progress.return_value = True
        now_val = datetime(2024, 6, 15, 10, 0)

        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=now_val),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
        ):
            mock_ch.is_concept_schedule_enabled.return_value = True
            svc._persist_run_date_db = AsyncMock()
            await svc._run_concept_sync()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            # D11-F03: 全部失败 → 抛 TaskIncompleteError（映射 FAILED），水位不推进。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await factory("test_task")

            assert exc_info.value.description.key == "sched_concept_sync_failed"
            assert svc._last_concept_sync_date is None
            svc._persist_run_date_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancelled_result_raises_and_does_not_mark_done(self):
        """取消不标 done：cancelled 终态向 TaskManager 传播 CancelledError，水位不推进。"""
        svc = _make_svc()
        cancelled_result = ConceptSyncResult(
            sources={"akshare": "cancelled", "limit_list": "cancelled"},
            failed_sources=["akshare", "limit_list"],
            status="cancelled",
        )
        mock_dp = MagicMock()
        mock_dp.run_concept_sync = AsyncMock(return_value=cancelled_result)
        mock_tm = MagicMock()
        mock_tm.get_cancel_event.return_value = MagicMock()
        mock_tm.update_progress.return_value = True
        now_val = datetime(2024, 6, 15, 10, 0)

        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=now_val),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
        ):
            mock_ch.is_concept_schedule_enabled.return_value = True
            svc._persist_run_date_db = AsyncMock()
            await svc._run_concept_sync()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            with pytest.raises(asyncio.CancelledError):
                await factory("test_task")

            assert svc._last_concept_sync_date is None
            svc._persist_run_date_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_t8_update_progress_false_raises_cancelled(self):
        """T8 fix: update_progress 返回 False 时立即 raise CancelledError 早退。"""
        import asyncio

        svc = _make_svc()
        mock_dp = MagicMock()
        mock_dp.run_concept_sync = AsyncMock()
        mock_tm = MagicMock()
        mock_tm.get_cancel_event.return_value = MagicMock()
        mock_tm.update_progress = MagicMock(return_value=False)  # 模拟任务已取消
        now_val = datetime(2024, 6, 15, 10, 0)

        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=now_val),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
        ):
            mock_ch.is_concept_schedule_enabled.return_value = True
            await svc._run_concept_sync()
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            with pytest.raises(asyncio.CancelledError):
                await factory("test_task")
            # 验证后续的 run_concept_sync 未执行（早退生效）
            mock_dp.run_concept_sync.assert_not_called()


class TestSafeShutdownSchedulerGenericError:
    """_safe_shutdown_scheduler 在 shutdown 抛非 RuntimeError 异常时走 log_classified 分支。

    PR #640 diff-coverage 补覆盖：utils/scheduler_service.py L85。
    """

    @pytest.mark.asyncio
    async def test_generic_error_log_via_log_classified(self, caplog):
        import logging

        scheduler = MagicMock()
        scheduler.running = True
        scheduler.shutdown.side_effect = ValueError("shutdown worker crashed")

        with caplog.at_level(logging.WARNING, logger="utils.scheduler_service"):
            SchedulerService._safe_shutdown_scheduler(scheduler, context="reset")

        assert any("[Scheduler] Error during shutdown" in r.message for r in caplog.records)


class TestSafeShutdownSchedulerLogOrdering:
    """D01-12：log_classified 前两个 %s 固定为 (code, sanitized_exc)，业务参数（context）须置后渲染。"""

    @pytest.mark.asyncio
    async def test_error_renders_context_after_code_and_error(self, caplog):
        import logging

        scheduler = MagicMock()
        scheduler.running = True
        scheduler.shutdown.side_effect = ValueError("shutdown worker crashed")

        with caplog.at_level(logging.ERROR, logger="utils.scheduler_service"):
            SchedulerService._safe_shutdown_scheduler(scheduler, context="reset")

        rendered = [
            r.getMessage() for r in caplog.records if r.name == "utils.scheduler_service" and r.levelno == logging.ERROR
        ]
        assert len(rendered) == 1
        assert rendered[0].endswith("context=reset")
        assert "(unknown: shutdown worker crashed)" in rendered[0]


class TestCatchUpMissedUpdates:
    """D6-1: 补偿机制 — 检查遗漏交易日并提交补偿任务。"""

    @pytest.fixture(autouse=True)
    def _enable_auto_update(self):
        """D11-F01: 补偿入口现受自动更新开关约束；本类验证补偿逻辑本身，显式开启。"""
        with patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=True):
            yield

    @pytest.mark.asyncio
    async def test_empty_baseline_empty_db_warns_and_returns(self):
        """REVIEW-06 TO-01: 基准为空（None/空串）+ daily_quotes 无数据 → 告警跳过且不提交（需先全量初始化）。"""
        for baseline in (None, ""):
            svc = _make_svc()
            svc._last_update_date = baseline
            mock_dp_instance = MagicMock()
            mock_dao = MagicMock()
            mock_dao.get_latest_trade_date = AsyncMock(return_value=None)
            mock_dp_instance.cache.quote_dao = mock_dao
            mock_tm_instance = MagicMock()
            mock_tm_instance.submit_task = MagicMock()
            with (
                patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
                patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
                patch("utils.scheduler_service.logger.warning") as mock_warn,
            ):
                await svc._catch_up_missed_updates()
                assert svc._last_update_date == baseline
                mock_tm_instance.submit_task.assert_not_called()
                warning_calls = [c for c in mock_warn.call_args_list]
                assert any("无补偿基准" in str(c.args[0]) for c in warning_calls)

    @pytest.mark.asyncio
    async def test_empty_baseline_bootstraps_from_db_and_submits(self):
        """REVIEW-06 TO-01: 基准为空串 + daily_quotes 有数据 → 以最新交易日自举并提交补偿（而非静默早退）。

        D7-3/MINOR-01 (复核): 自举值只作补偿区间下界，**不写入 `_last_update_date`**——水位是
        「当日同步完整成功」的权威判据，写入会让「行情表已有今日数据」冒充「当日同步完整」。
        """
        svc = _make_svc()
        svc._last_update_date = ""
        mock_dp_instance = MagicMock()
        mock_dao = MagicMock()
        mock_dao.get_latest_trade_date = AsyncMock(return_value=date(2024, 6, 10))
        mock_dp_instance.cache.quote_dao = mock_dao
        mock_dp_instance.trade_calendar = MagicMock()
        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(
            return_value=[date(2024, 6, 10), date(2024, 6, 11), date(2024, 6, 12), date(2024, 6, 13)]
        )
        mock_tm_instance = MagicMock()
        mock_now_val = MagicMock()
        mock_now_val.date.return_value = date(2024, 6, 15)
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("utils.scheduler_service.get_now", return_value=mock_now_val),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("utils.scheduler_service.logger.info") as mock_info,
        ):
            await svc._catch_up_missed_updates()
            # 水位保持为空（未被自举值冒充为「当日同步完整」）；自举值另存为下界
            assert svc._last_update_date == ""
            assert svc._bootstrap_baseline_date == "20240610"
            # 自举日志已记录
            info_calls = [c for c in mock_info.call_args_list]
            assert any("自举" in str(c.args[0]) for c in info_calls)
            # 补偿任务以基准+1 起的遗漏交易日提交（REVIEW-06 TO-01 闭环：未静默早退）
            kwargs = mock_tm_instance.submit_task.call_args.kwargs
            assert kwargs["missed_dates"] == [date(2024, 6, 11), date(2024, 6, 12), date(2024, 6, 13)]
            assert kwargs["unique_key"] == "daily_sync_catchup"
            assert kwargs["cancellable"] is True
            # D7-5/MINOR-03: 补偿同步写同一批行情表 → 与日更同组互斥
            assert kwargs["exclusive_group"] == EXCLUSIVE_GROUP_MARKET_SYNC

    @pytest.mark.asyncio
    async def test_empty_baseline_bootstrap_cached_across_cycles(self):
        """D7-3/MINOR-01 (复核): 水位持续为空时，自举下界在多轮看门狗间缓存复用，不重复查 DB。"""
        svc = _make_svc()
        svc._last_update_date = None
        mock_dp_instance = MagicMock()
        mock_dao = MagicMock()
        mock_dao.get_latest_trade_date = AsyncMock(return_value=date(2024, 6, 10))
        mock_dp_instance.cache.quote_dao = mock_dao
        mock_dp_instance.trade_calendar = MagicMock()
        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(return_value=[date(2024, 6, 10), date(2024, 6, 11)])
        mock_tm_instance = MagicMock()
        mock_now_val = MagicMock()
        mock_now_val.date.return_value = date(2024, 6, 15)
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("utils.scheduler_service.get_now", return_value=mock_now_val),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
        ):
            await svc._catch_up_missed_updates()
            await svc._catch_up_missed_updates()
        mock_dao.get_latest_trade_date.assert_awaited_once()
        assert svc._bootstrap_baseline_date == "20240610"
        assert svc._last_update_date is None

    @pytest.mark.asyncio
    async def test_bootstrap_cache_stale_still_covers_later_days(self):
        """D7-3/MINOR-01 (复核) R-2 核验: 自举下界一旦缓存即不刷新（水位仍为空时后续周期复用），
        但补偿区间上界 `end` 随看门狗推进 → 后续交易日仍被覆盖。缓存陈旧只造成"下界偏低"的保守
        过覆盖（已被同步层 check_data_exists 跳过），不会漏补遗漏交易日。"""
        svc = _make_svc()
        svc._last_update_date = None
        mock_dp_instance = MagicMock()
        mock_dao = MagicMock()
        mock_dao.get_latest_trade_date = AsyncMock(return_value=date(2024, 6, 10))
        mock_dp_instance.cache.quote_dao = mock_dao
        all_dates = [date(2024, 6, d) for d in (10, 11, 12, 13, 14, 15, 16, 17)]

        async def _get_trade_dates(start_date=None, end_date=None):
            s = start_date if start_date is not None else date.min
            e = end_date if end_date is not None else date.max
            return [x for x in all_dates if s <= x <= e]

        mock_dp_instance.trade_calendar = MagicMock()
        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(side_effect=_get_trade_dates)
        mock_tm_instance = MagicMock()
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
        ):
            # 首轮：今天=6/15 → 缓存下界=6/10，提交遗漏日 [6/11, 6/14]
            with patch("utils.scheduler_service.get_now") as mock_now:
                mock_now.return_value.date.return_value = date(2024, 6, 15)
                await svc._catch_up_missed_updates()
            assert mock_tm_instance.submit_task.call_args.kwargs["missed_dates"] == [
                date(2024, 6, 11),
                date(2024, 6, 12),
                date(2024, 6, 13),
                date(2024, 6, 14),
            ]
            # 次轮：今天推进到 6/16（缓存仍为 6/10，不刷新）→ 上界随 end 推进，6/15 仍被覆盖
            mock_tm_instance.submit_task.reset_mock()
            with patch("utils.scheduler_service.get_now") as mock_now:
                mock_now.return_value.date.return_value = date(2024, 6, 16)
                await svc._catch_up_missed_updates()
            assert date(2024, 6, 15) in mock_tm_instance.submit_task.call_args.kwargs["missed_dates"]
        # 下界仅查询一次（后续周期复用缓存）
        mock_dao.get_latest_trade_date.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_baseline_query_failure_warns_and_returns(self, caplog):
        """REVIEW-06 TO-01: 自举查询抛出异常（DB 不可用）→ 告警降级、不提交，交由后续周期重试。"""
        import logging

        svc = _make_svc()
        svc._last_update_date = None
        mock_dp_instance = MagicMock()
        mock_dao = MagicMock()
        mock_dao.get_latest_trade_date = AsyncMock(side_effect=ConnectionError("db down"))
        mock_dp_instance.cache.quote_dao = mock_dao
        mock_tm_instance = MagicMock()
        mock_tm_instance.submit_task = MagicMock()
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            caplog.at_level(logging.WARNING, logger="utils.scheduler_service"),
        ):
            await svc._catch_up_missed_updates()
            assert svc._last_update_date is None
            mock_tm_instance.submit_task.assert_not_called()
            assert any("自举查询失败" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_baseline_database_datetime_form(self):
        """REVIEW-06 TO-01: MAX(trade_date) 返回 str/datetime 时自举归一化为 YYYYMMDD。"""
        for raw, expected in (
            (date(2024, 6, 10), "20240610"),
            (datetime(2024, 6, 10, 0, 0), "20240610"),
            ("20240610", "20240610"),
        ):
            svc = _make_svc()
            svc._last_update_date = None
            mock_dp_instance = MagicMock()
            mock_dao = MagicMock()
            mock_dao.get_latest_trade_date = AsyncMock(return_value=raw)
            mock_dp_instance.cache.quote_dao = mock_dao
            mock_dp_instance.trade_calendar = MagicMock()
            mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[date(2024, 6, 10), date(2024, 6, 11)]
            )
            mock_tm_instance = MagicMock()
            mock_now_val = MagicMock()
            mock_now_val.date.return_value = date(2024, 6, 15)
            with (
                patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
                patch("utils.scheduler_service.get_now", return_value=mock_now_val),
                patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            ):
                await svc._catch_up_missed_updates()
                # 水位不被写入（D7-3/MINOR-01 复核）；自举归一化后的值另存为下界
                assert svc._last_update_date is None
                assert svc._bootstrap_baseline_date == expected

    @pytest.mark.asyncio
    async def test_up_to_date_no_submit(self):
        svc = _make_svc()
        svc._last_update_date = "20240614"
        with (
            patch("data.data_processor.DataProcessor"),
            patch("utils.scheduler_service.get_now") as mock_now,
            patch("services.task_manager.TaskManager") as mock_tm,
        ):
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            mock_tm_instance = MagicMock()
            mock_tm.return_value = mock_tm_instance
            await svc._catch_up_missed_updates()
            mock_tm_instance.submit_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_submits_catchup_task_with_independent_key(self):
        """D6-1 Q2 修订：补偿任务使用独立 unique_key 'daily_sync_catchup'，与常规同步解耦。"""
        svc = _make_svc()
        svc._last_update_date = "20240610"
        mock_dp_instance = MagicMock()
        mock_dp_instance.trade_calendar = MagicMock()
        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(
            return_value=[date(2024, 6, 10), date(2024, 6, 11), date(2024, 6, 12), date(2024, 6, 13)]
        )
        mock_tm_instance = MagicMock()
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("utils.scheduler_service.get_now") as mock_now,
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
        ):
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await svc._catch_up_missed_updates()
            kwargs = mock_tm_instance.submit_task.call_args.kwargs
            # 过滤基准日 20240610 后只剩 [11, 12, 13] 三天
            assert len(kwargs["missed_dates"]) == 3
            assert kwargs["unique_key"] == "daily_sync_catchup"
            assert kwargs["cancellable"] is True

    @pytest.mark.asyncio
    async def test_include_today_true_backfills_today(self):
        """D6-1 Q21: misfire 路径（include_today=True）回补范围延伸到今天（已收盘）。"""
        svc = _make_svc()
        svc._last_update_date = "20240613"
        mock_dp_instance = MagicMock()
        mock_dp_instance.trade_calendar = MagicMock()
        all_dates = [date(2024, 6, 13), date(2024, 6, 14), date(2024, 6, 15)]

        async def _get_trade_dates(start_date=None, end_date=None):
            # 模拟真实行为：按闭区间裁剪交易日列表（None 兜底避免可选操作数参与比较）
            s = start_date if start_date is not None else date.min
            e = end_date if end_date is not None else date.max
            return [d for d in all_dates if s <= d <= e]

        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(side_effect=_get_trade_dates)
        mock_tm_instance = MagicMock()
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("utils.scheduler_service.get_now") as mock_now,
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
        ):
            # 今天=6/15：misfire 路径（include_today=True）end=today=6/15，
            # 排除基准日 6/13 后回补 [14, 15]。
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await svc._catch_up_missed_updates(include_today=True)
            kwargs = mock_tm_instance.submit_task.call_args.kwargs
            assert kwargs["missed_dates"] == [date(2024, 6, 14), date(2024, 6, 15)]
            assert mock_dp_instance.trade_calendar.get_trade_dates.await_args.kwargs == {
                "start_date": date(2024, 6, 13),
                "end_date": date(2024, 6, 15),
            }
            # 对照：常规路径（include_today=False）end=昨天=6/14，同一天应不提交今天
            mock_tm_instance.submit_task.reset_mock()
            await svc._catch_up_missed_updates()
            kwargs_default = mock_tm_instance.submit_task.call_args.kwargs
            assert kwargs_default["missed_dates"] == [date(2024, 6, 14)]
            assert mock_dp_instance.trade_calendar.get_trade_dates.await_args.kwargs == {
                "start_date": date(2024, 6, 13),
                "end_date": date(2024, 6, 14),
            }

    @pytest.mark.asyncio
    async def test_submit_returns_none_warns(self):
        """D6-5: 补偿任务未提交（去重命中/无事件循环）时记 warning 且不抛错。"""
        svc = _make_svc()
        svc._last_update_date = "20240610"
        mock_dp_instance = MagicMock()
        mock_dp_instance.trade_calendar = MagicMock()
        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(return_value=[date(2024, 6, 11)])
        mock_tm_instance = MagicMock()
        mock_tm_instance.submit_task.return_value = None
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("utils.scheduler_service.get_now") as mock_now,
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("utils.scheduler_service.logger.warning") as mock_warn,
        ):
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await svc._catch_up_missed_updates()
            mock_tm_instance.submit_task.assert_called_once()
            warning_calls = [c for c in mock_warn.call_args_list]
            assert any("Catch-up task not submitted" in str(c.args[0]) for c in warning_calls)

    @pytest.mark.asyncio
    async def test_load_db_state_triggers_catchup(self):
        """D6-1 触发点 1：DB 幂等状态就绪后立即启动补偿检查。"""
        svc = _make_svc()
        mock_engine = MagicMock()
        svc._catch_up_missed_updates = AsyncMock()
        with (
            patch(
                "data.cache.cache_manager.CacheManager._instance",
                MagicMock(engine=mock_engine),
            ),
            patch(
                "data.persistence.app_state_service.get_app_state",
                AsyncMock(side_effect=["20240613", "20240614", "20240615"]),
            ) as mock_get_state,
        ):
            await svc._load_db_state()
        assert svc._last_update_date == "20240613"
        assert svc._db_state_loaded is True
        svc._catch_up_missed_updates.assert_awaited_once()
        assert mock_get_state.await_count == 3

    @pytest.mark.asyncio
    async def test_watch_config_changes_triggers_catchup(self):
        """D6-1 触发点 2：30 秒周期配置看门狗复用为补偿检查周期。"""
        svc = _make_svc()
        svc._last_update_date = "20240613"  # 非 None → 走完整补偿检查
        svc._catch_up_missed_updates = AsyncMock()
        config = {
            "time": "09:30",
            "enabled": True,
            "concept_time": "10:00",
            "concept_enabled": False,
        }
        svc._last_known_config = config.copy()
        with (
            patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm,
            # D7-3: 09:00 未过夜间预测时刻（默认 20:30）→ 看门狗不把今天纳入补偿范围。
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 9, 0, 0)),
        ):
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=config)
            await svc._watch_config_changes()
        svc._catch_up_missed_updates.assert_awaited_once_with(include_today=False)


class TestAutoUpdateGating:
    """D11-F01: 自动行情补偿必须受 ConfigHandler.is_auto_update_enabled() 约束。

    覆盖 loader（_load_db_state）/ 30s 看门狗（_watch_config_changes）/ misfire
    （_on_job_missed）三处真实入口，以及「关闭前已排队、关闭后才开始执行」的竞态。
    关闭自动更新时本就允许不补当天数据（用户重新开启后由下一轮补偿检查接手）；
    手动同步不经 _catch_up_missed_updates，故不受该守卫影响。
    """

    @staticmethod
    def _build_missed_setup():
        """构造「已存在遗漏交易日（6/13 水位，今天 6/15）」的真实提交路径替身。"""
        svc = _make_svc()
        svc._last_update_date = "20240613"
        all_dates = [date(2024, 6, 13), date(2024, 6, 14)]

        async def _get_trade_dates(start_date=None, end_date=None):
            s = start_date if start_date is not None else date.min
            e = end_date if end_date is not None else date.max
            return [d for d in all_dates if s <= d <= e]

        mock_dp = MagicMock()
        mock_dp.trade_calendar = MagicMock()
        mock_dp.trade_calendar.get_trade_dates = AsyncMock(side_effect=_get_trade_dates)
        mock_tm = MagicMock()
        mock_tm.submit_task = MagicMock(return_value="tid")
        mock_tm.get_all_tasks = MagicMock(return_value=[])
        return svc, mock_dp, mock_tm

    @pytest.mark.asyncio
    async def test_load_db_state_disabled_does_not_submit(self):
        """入口 1：启动 loader 完成后的补偿检查受开关约束，关闭时不提交。"""
        svc, mock_dp, mock_tm = self._build_missed_setup()
        with (
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=False),
            patch("data.cache.cache_manager.CacheManager._instance", MagicMock(engine=MagicMock())),
            patch(
                "data.persistence.app_state_service.get_app_state",
                AsyncMock(side_effect=[None, None, None]),
            ),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
            patch("utils.scheduler_service.get_now") as mock_now,
        ):
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await svc._load_db_state()
        assert svc._db_state_loaded is True
        assert mock_tm.submit_task.call_args_list == []
        assert mock_dp.trade_calendar.get_trade_dates.await_count == 0

    @pytest.mark.asyncio
    async def test_watch_config_changes_disabled_does_not_submit(self):
        """入口 2：30 秒看门狗复用为补偿周期，关闭时不提交。"""
        svc, mock_dp, mock_tm = self._build_missed_setup()
        config = {
            "time": "09:30",
            "enabled": False,
            "concept_time": "10:00",
            "concept_enabled": False,
            "nightly_time": "20:30",
        }
        svc._last_known_config = config.copy()
        with (
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=False),
            patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm,
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 9, 0, 0)),
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=config)
            await svc._watch_config_changes()
        assert mock_tm.submit_task.call_args_list == []
        assert mock_dp.trade_calendar.get_trade_dates.await_count == 0

    @pytest.mark.asyncio
    async def test_on_job_missed_disabled_does_not_submit(self):
        """入口 3：misfire（bypass_backoff=True）同样受开关约束，关闭时不提交。"""
        svc, mock_dp, mock_tm = self._build_missed_setup()
        event = MagicMock()
        event.job_id = "daily_update"
        event.scheduled_run_time = datetime(2024, 6, 15, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        with (
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=False),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
            patch("utils.scheduler_service.get_now") as mock_now,
        ):
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            svc._on_job_missed(event)
            for _ in range(5):
                await asyncio.sleep(0)
            if svc._catchup_tasks:
                await asyncio.gather(*list(svc._catchup_tasks))
        assert mock_tm.submit_task.call_args_list == []
        assert mock_dp.trade_calendar.get_trade_dates.await_count == 0

    @pytest.mark.asyncio
    async def test_disabled_returns_before_backoff_and_bootstrap(self):
        """守卫置于退避/自举/日历查询之前：关闭时零 IO、不改变任何内部状态。"""
        svc, mock_dp, mock_tm = self._build_missed_setup()
        svc._last_update_date = None  # 强制走自举分支，验证其不被触发
        svc._catchup_consecutive_failures = 2
        svc._catchup_next_retry_at = datetime(2024, 6, 15, 12, 0, 0)
        with (
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=False),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 11, 0, 0)),
            patch("utils.scheduler_service.logger.debug") as mock_debug,
        ):
            await svc._catch_up_missed_updates(include_today=True, bypass_backoff=True)
        assert mock_tm.submit_task.call_args_list == []
        assert mock_dp.cache.quote_dao.get_latest_trade_date.call_count == 0
        assert svc._bootstrap_baseline_date is None
        assert svc._catchup_consecutive_failures == 2
        assert any("自动更新已关闭" in str(c.args[0]) for c in mock_debug.call_args_list)

    @pytest.mark.asyncio
    async def test_enabled_with_missed_dates_still_submits(self):
        """回归保护：开关开启时，遗漏交易日仍照常提交（守卫不误杀自动补偿）。"""
        svc, mock_dp, mock_tm = self._build_missed_setup()
        with (
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=True),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
            patch("utils.scheduler_service.get_now") as mock_now,
        ):
            mock_now.return_value.date.return_value = date(2024, 6, 15)
            await svc._catch_up_missed_updates()
        kwargs = mock_tm.submit_task.call_args.kwargs
        assert kwargs["missed_dates"] == [date(2024, 6, 14)]
        assert kwargs["unique_key"] == "daily_sync_catchup"

    @pytest.mark.asyncio
    async def test_queued_catchup_cancelled_when_disabled_before_start(self):
        """关闭前已排队的补偿任务：获得组锁后二次判定使能 → 不执行业务 IO，抛 CancelledError（R2）。

        R2: CancelledError 必须上抛（由 TaskManager 映射 CANCELLED，而非伪成功）。
        R22: 不得推进水位、不得记录补偿失败。
        """
        svc = _make_svc()
        svc._last_update_date = "20240613"
        mock_dp = MagicMock()
        mock_dp.sync_daily_market_snapshot = AsyncMock()
        mock_tm = MagicMock()
        mock_tm.update_progress = MagicMock(return_value=True)
        with (
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=False),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
        ):
            with pytest.raises(asyncio.CancelledError):
                await svc._catchup_logic("task1", [date(2024, 6, 11)])
        assert mock_dp.sync_daily_market_snapshot.await_count == 0
        assert mock_tm.update_progress.call_count == 0
        assert svc._last_update_date == "20240613"
        assert svc._catchup_consecutive_failures == 0
        assert svc._catchup_next_retry_at is None


class TestLoadDbStateWatermarkMonotonic:
    """D11-F05: 启动加载水位与加载期间并发成功更新的单调合并（R22）。

    用 asyncio.Event 卡住 loader 在「已读到 DB 值、尚未赋值」的 await 点，再由另一
    协程推进 _mark_*_done_db，证明赋值规则按「加载开始时的本地成功更新代际」区分：
    有本地成功 → max 合并不回退；无本地成功 → DB 为启动正本（不做一律 max）。
    """

    @pytest.mark.asyncio
    async def test_daily_success_during_load_merges_max(self):
        """加载已读到 DB D29、未赋值时推进日更成功 D30 → 内存水位至少为 D30（不回退）。"""
        svc = _make_svc()
        mock_engine = MagicMock()
        svc._catch_up_missed_updates = AsyncMock()
        svc._persist_run_date = MagicMock()
        daily_read = asyncio.Event()
        release = asyncio.Event()

        async def _fake_get_state(engine, key):
            if key == "sched_last_daily_update":
                return "20260929"
            if key == "sched_last_nightly_prediction":
                # daily 已返回 D29，loader 尚未执行赋值，卡在这里制造真实交错。
                daily_read.set()
                await release.wait()
            return None

        with (
            patch("data.cache.cache_manager.CacheManager._instance", MagicMock(engine=mock_engine)),
            patch("data.persistence.app_state_service.get_app_state", AsyncMock(side_effect=_fake_get_state)),
            patch("data.persistence.engine_provider.get_engine", return_value=mock_engine),
            patch("data.persistence.engine_provider.is_disposed", return_value=False),
            patch("data.persistence.app_state_service.set_app_state_max", new_callable=AsyncMock) as mock_max,
            patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm,
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=None)
            loader = asyncio.create_task(svc._load_db_state())
            await asyncio.wait_for(daily_read.wait(), timeout=5)
            assert svc._last_update_date is None  # 尚未赋值
            await svc._mark_daily_update_done_db("20260930")
            release.set()
            await asyncio.wait_for(loader, timeout=5)

        assert svc._last_update_date == "20260930"
        assert svc._db_state_loaded is True
        svc._catch_up_missed_updates.assert_awaited_once()
        mock_max.assert_awaited_once_with(mock_engine, "sched_last_daily_update", "20260930")

    @pytest.mark.asyncio
    async def test_pred_success_during_load_merges_max(self):
        """同形路径：加载已读到预测 DB D29、未赋值时推进夜间预测成功 D30 → 不低于 D30。"""
        svc = _make_svc()
        mock_engine = MagicMock()
        svc._catch_up_missed_updates = AsyncMock()
        svc._persist_run_date = MagicMock()
        pred_read = asyncio.Event()
        release = asyncio.Event()

        async def _fake_get_state(engine, key):
            if key == "sched_last_nightly_prediction":
                return "20260929"
            if key == "sched_last_concept_sync":
                # pred 已返回 D29，loader 尚未执行赋值。
                pred_read.set()
                await release.wait()
            return None

        with (
            patch("data.cache.cache_manager.CacheManager._instance", MagicMock(engine=mock_engine)),
            patch("data.persistence.app_state_service.get_app_state", AsyncMock(side_effect=_fake_get_state)),
            patch("data.persistence.engine_provider.get_engine", return_value=mock_engine),
            patch("data.persistence.engine_provider.is_disposed", return_value=False),
            patch("data.persistence.app_state_service.set_app_state_max", new_callable=AsyncMock) as mock_max,
            patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm,
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=None)
            loader = asyncio.create_task(svc._load_db_state())
            await asyncio.wait_for(pred_read.wait(), timeout=5)
            assert svc._last_pred_date is None  # 尚未赋值
            await svc._mark_nightly_prediction_done_db("20260930")
            release.set()
            await asyncio.wait_for(loader, timeout=5)

        assert svc._last_pred_date == "20260930"
        assert svc._db_state_loaded is True
        mock_max.assert_awaited_once_with(mock_engine, "sched_last_nightly_prediction", "20260930")

    @pytest.mark.asyncio
    async def test_db_value_wins_over_stale_cache_without_success(self):
        """反向用例：加载期间无成功更新时 DB 为启动正本——DB=D29、缓存 D31 → 必须取 D29。"""
        svc = _make_svc()
        mock_engine = MagicMock()
        svc._last_update_date = "20260931"  # 错误/未来值的启动缓存（不可压过 DB）
        svc._catch_up_missed_updates = AsyncMock()
        svc._persist_run_date = MagicMock()

        async def _fake_get_state(engine, key):
            if key == "sched_last_daily_update":
                return "20260929"
            return None

        with (
            patch("data.cache.cache_manager.CacheManager._instance", MagicMock(engine=mock_engine)),
            patch("data.persistence.app_state_service.get_app_state", AsyncMock(side_effect=_fake_get_state)),
            patch("data.persistence.engine_provider.get_engine", return_value=mock_engine),
            patch("data.persistence.engine_provider.is_disposed", return_value=False),
            patch("data.persistence.app_state_service.set_app_state_max", new_callable=AsyncMock) as mock_max,
            patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm,
        ):
            await svc._load_db_state()

        assert svc._last_update_date == "20260929"
        assert svc._db_state_loaded is True
        svc._catch_up_missed_updates.assert_awaited_once()
        mock_max.assert_not_awaited()
        mock_tpm.return_value.run_async.assert_not_called()


class TestCatchupLogic:
    """D6-1: 补偿执行逻辑 — 逐日同步 + is_complete 判定幂等键。"""

    @pytest.fixture(autouse=True)
    def _enable_auto_update(self):
        """D11-F01: _catchup_logic 执行前二次判定使能；本类验证补偿逻辑本身，显式开启。"""
        with patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=True):
            yield

    @pytest.mark.asyncio
    async def test_complete_marks_done(self):
        svc = _make_svc()
        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock()
        mock_sr_instance = SyncResult()  # 真实对象：failed_critical_tables 空 → is_complete=True
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch(
                "data.sync.base.SyncResult",
                return_value=mock_sr_instance,
            ),
        ):
            # 保留真实 _mark_daily_update_done_db（内部推进 _last_update_date），
            # 仅 mock 其 DB/config 持久化（D6-1 幂等键推进由该方法完成）。
            svc._persist_run_date_db = AsyncMock()
            await svc._catchup_logic(
                "task1",
                [date(2024, 6, 11), date(2024, 6, 12)],
            )
            # is_complete=True → 写幂等键推进到最后一个遗漏交易日
            assert svc._last_update_date == "20240612"
            svc._persist_run_date_db.assert_awaited_once_with(
                "sched_last_daily_update",
                "scheduler_last_daily_update",
                "20240612",
            )

    @pytest.mark.asyncio
    async def test_incomplete_not_marked(self):
        svc = _make_svc()
        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock()
        mock_sr_instance = SyncResult(failed_critical_tables=["daily_quotes"])  # is_complete=False
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch(
                "data.sync.base.SyncResult",
                return_value=mock_sr_instance,
            ),
            patch("utils.scheduler_service.logger.warning") as mock_warn,
        ):
            svc._mark_daily_update_done_db = AsyncMock()
            # D11-F03: 关键表失败 → 抛 TaskIncompleteError（映射 FAILED），水位不推进。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await svc._catchup_logic("task1", [date(2024, 6, 11)])
            assert exc_info.value.description.key == "sched_catchup_partial"
            assert exc_info.value.reason is not None
            assert "daily_quotes" in exc_info.value.reason
            # 强断言：警告携带关键表失败清单，且不推进幂等键
            mock_warn.assert_called_once_with(
                "[Scheduler] Catch-up NOT complete (critical=%s), NOT marking done",
                ["daily_quotes"],
            )
            svc._mark_daily_update_done_db.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancelled_raises(self):
        svc = _make_svc()
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = False  # 模拟任务已取消
        with (
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
        ):
            with pytest.raises(asyncio.CancelledError):
                await svc._catchup_logic("task1", [date(2024, 6, 11)])

    @pytest.mark.asyncio
    async def test_cancel_watermark_db_failure_does_not_mask_cancelled(self):
        """R2：取消路径 finally 中水位落盘抛 DB 异常时，不得顶替 CancelledError 传播。"""
        svc = _make_svc()
        calls = {"n": 0}

        async def _sync(trade_date=None, sync_result=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise asyncio.CancelledError("simulated cancel on day 2")

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.log_classified") as mock_log,
            patch("utils.scheduler_service.logger.warning"),
        ):
            svc._mark_daily_update_done_db = AsyncMock(side_effect=RuntimeError("db down"))
            # 水位落盘失败被记录后，原取消异常继续向外传播（不被 RuntimeError 顶替）。
            with pytest.raises(asyncio.CancelledError):
                await svc._catchup_logic("task1", [date(2024, 6, 12), date(2024, 6, 13)])

        svc._mark_daily_update_done_db.assert_awaited_once_with("20240612")
        mock_log.assert_called_once_with(ANY, ANY, "db", ANY, "20240612", exc_info=True)
        assert isinstance(mock_log.call_args.args[1], RuntimeError), "须记录原始 DB 异常对象"

    @pytest.mark.asyncio
    async def test_single_day_failure_continues(self):
        """D6-1 Q3 修订：单日同步失败不中断整批。"""
        svc = _make_svc()
        mock_dp_instance = MagicMock()
        calls = {"n": 0}

        async def _sync(trade_date=None, sync_result=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("sync day1 failed")
            return None

        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch(
                "data.sync.base.SyncResult",
                return_value=SyncResult(),
            ),
            patch("utils.scheduler_service.logger.warning"),
        ):
            # D11-F03: 存在失败日 → 抛 TaskIncompleteError（映射 FAILED）。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await svc._catchup_logic("task1", [date(2024, 6, 11), date(2024, 6, 12)])
            assert exc_info.value.description.key == "sched_catchup_partial"
            assert exc_info.value.reason is not None
            assert "failed_days=['20240611']" in exc_info.value.reason
            # 两天都尝试同步（首日失败后继续次日）
            assert mock_dp_instance.sync_daily_market_snapshot.await_count == 2

    @pytest.mark.asyncio
    async def test_day_failure_log_renders_date_after_code_and_error(self, caplog):
        """D01-12：log_classified 前两个 %s 固定为 (code, sanitized_exc)，失败日期须置后渲染。"""
        import logging

        svc = _make_svc()

        async def _sync(trade_date=None, sync_result=None):
            raise ValueError("sync day1 failed")

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.logger.warning"),
            caplog.at_level(logging.ERROR, logger="utils.scheduler_service"),
        ):
            with pytest.raises(TaskIncompleteError) as exc_info:
                await svc._catchup_logic("task1", [date(2024, 6, 11)])
            assert exc_info.value.description.key == "sched_catchup_partial"
            assert "failed_days=['20240611']" in (exc_info.value.reason or "")

        rendered = [r.getMessage() for r in caplog.records if "Catch-up failed" in r.getMessage()]
        assert len(rendered) == 1
        assert rendered[0].endswith("date=20240611")
        assert "(unknown: sync day1 failed)" in rendered[0]

    @pytest.mark.asyncio
    async def test_cancel_watermark_failure_log_renders_watermark_after_code(self, caplog):
        """D01-12：取消路径水位落盘失败的日志同样须把 watermark 排在 (code, sanitized_exc) 之后。"""
        import logging

        svc = _make_svc()
        calls = {"n": 0}

        async def _sync(trade_date=None, sync_result=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise asyncio.CancelledError("simulated cancel on day 2")

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.logger.warning"),
            caplog.at_level(logging.ERROR, logger="utils.scheduler_service"),
        ):
            svc._mark_daily_update_done_db = AsyncMock(side_effect=RuntimeError("db down"))
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await svc._catchup_logic("task1", [date(2024, 6, 12), date(2024, 6, 13)])
            assert "simulated cancel on day 2" in str(exc_info.value)

        rendered = [r.getMessage() for r in caplog.records if "Failed to persist catch-up watermark" in r.getMessage()]
        assert len(rendered) == 1
        assert rendered[0].endswith("watermark=20240612")
        assert "(unknown: db down)" in rendered[0]

    @pytest.mark.asyncio
    async def test_mid_batch_exception_does_not_advance_to_last_day(self):
        """MAJOR-05: 中间某日同步异常（失败早于失败表登记段）→ 水位不得推进到末位，
        只推进到最后一个连续成功日；且部分推进之后失败退避仍生效。"""
        svc = _make_svc()
        calls = {"n": 0}

        async def _sync(trade_date=None, sync_result=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("day2 system failure before failure registration")

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        fixed_now = datetime(2024, 6, 15, 12, 0, 0)
        with (
            patch("utils.scheduler_service.get_now", return_value=fixed_now),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.logger.warning"),
        ):
            svc._persist_run_date_db = AsyncMock()
            # D11-F03: 未完成 → 抛 TaskIncompleteError；水位仅推进到连续成功日。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await svc._catchup_logic(
                    "task1",
                    [date(2024, 6, 12), date(2024, 6, 13), date(2024, 6, 14)],
                )
            assert exc_info.value.description.key == "sched_catchup_partial"
            assert exc_info.value.reason is not None
            assert "failed_days=['20240613']" in exc_info.value.reason

        # 只推进到第 1 日（20240612），绝不推进到末位（20240614）
        svc._persist_run_date_db.assert_awaited_once_with(
            "sched_last_daily_update",
            "scheduler_last_daily_update",
            "20240612",
        )
        assert svc._last_update_date == "20240612"
        # 部分推进位于记失败之前，故本次失败退避未被水位推进的清零逻辑抹掉
        assert svc._catchup_consecutive_failures == 1
        assert svc._catchup_next_retry_at == fixed_now + timedelta(seconds=30)
        # D7-6: 失败原因含「未记账的失败日」（reason 经 DataSanitizer 脱敏，故断言包含）
        assert "20240613" in svc._job_last_failure_reason["daily_update"]

    @pytest.mark.asyncio
    async def test_first_day_exception_does_not_advance_watermark(self):
        """MAJOR-05: 首日即失败（其后不存在可推进的连续成功日）→ 不推进水位，仅记失败退避。"""
        svc = _make_svc()
        calls = {"n": 0}

        async def _sync(trade_date=None, sync_result=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("day1 failure before failure registration")

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        fixed_now = datetime(2024, 6, 15, 12, 0, 0)
        with (
            patch("utils.scheduler_service.get_now", return_value=fixed_now),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.logger.warning"),
        ):
            svc._mark_daily_update_done_db = AsyncMock()
            # D11-F03: 首日失败 → 抛 TaskIncompleteError（映射 FAILED）。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await svc._catchup_logic("task1", [date(2024, 6, 12), date(2024, 6, 13)])
            assert exc_info.value.description.key == "sched_catchup_partial"
            assert exc_info.value.reason is not None
            assert "failed_days=['20240612']" in exc_info.value.reason

        svc._mark_daily_update_done_db.assert_not_called()
        assert svc._last_update_date is None
        assert svc._catchup_consecutive_failures == 1
        assert svc._catchup_next_retry_at == fixed_now + timedelta(seconds=30)

    @pytest.mark.asyncio
    async def test_critical_only_failure_day_not_treated_as_contiguous_success(self):
        """MAJOR-05/R21: 「无异常但关键表登记失败」的日子不算连续成功日——不得据其推进水位，
        否则该关键表失败日会被永久移出补偿区间（已知不可信被伪装为已完成）。"""
        svc = _make_svc()
        calls = {"n": 0}

        async def _sync(trade_date=None, sync_result=None):
            calls["n"] += 1
            if calls["n"] == 1:
                # historical.py 仅 quotes+basic 同时失败才 raise；仅其一失败时无异常、只登记失败表
                sync_result.failed_critical_tables.append("daily_quotes")
            elif calls["n"] == 2:
                raise RuntimeError("day2 failure before failure registration")

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 12, 0, 0)),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.logger.warning"),
        ):
            svc._mark_daily_update_done_db = AsyncMock()
            # D11-F03: 关键表失败日 → 抛 TaskIncompleteError（映射 FAILED），水位不推进。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await svc._catchup_logic(
                    "task1",
                    [date(2024, 6, 12), date(2024, 6, 13), date(2024, 6, 14)],
                )
            assert exc_info.value.description.key == "sched_catchup_partial"

        # 第 1 日关键表失败 → 不可作为连续成功日，水位不得推进（含不得推进到第 1 日）
        svc._mark_daily_update_done_db.assert_not_called()
        assert svc._last_update_date is None
        assert mock_dp_instance.sync_daily_market_snapshot.await_count == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize("not_ready_reason", ["empty", "permission", "short_write"])
    async def test_critical_not_ready_does_not_advance_watermark(self, not_ready_reason):
        """UIR-F14-001 Given 首日关键表因 EMPTY / 权限拒绝 / 严格短写被登记为不可就绪
        （同步层写入 failed_critical_tables），When 补偿逐日同步结束，
        Then is_complete=False，无可推进的连续成功日 → 水位不前移且记录失败退避。"""
        svc = _make_svc()
        calls = {"n": 0}

        async def _sync(trade_date=None, sync_result=None):
            calls["n"] += 1
            if calls["n"] == 1:
                sync_result.failed_critical_tables.append("daily_quotes")

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 12, 0, 0)),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.logger.warning"),
        ):
            svc._mark_daily_update_done_db = AsyncMock()
            # D11-F03: 关键表不可就绪 → 抛 TaskIncompleteError（映射 FAILED），水位不前移。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await svc._catchup_logic(
                    "task1",
                    [date(2024, 6, 12), date(2024, 6, 13), date(2024, 6, 14)],
                )
            assert exc_info.value.description.key == "sched_catchup_partial"

        svc._mark_daily_update_done_db.assert_not_called()
        assert svc._last_update_date is None
        assert svc._catchup_consecutive_failures == 1

    @pytest.mark.asyncio
    async def test_critical_only_failure_after_success_advances_watermark_to_last_success(self):
        """D08-04/R22: d1 完整成功、d2 仅关键表失败（不抛异常，故不在 failed_dates 中）——
        水位必须推进到 d1（既不滞留原值，也不越过 d2），且仍抛 TaskIncompleteError 告警。"""
        svc = _make_svc()

        async def _sync(trade_date=None, sync_result=None):
            if trade_date == date(2024, 6, 13):
                # historical.py 仅 quotes+basic 同时失败才 raise；仅其一失败时无异常、只登记失败表
                sync_result.failed_critical_tables.append("daily_quotes")

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        fixed_now = datetime(2024, 6, 15, 12, 0, 0)
        with (
            patch("utils.scheduler_service.get_now", return_value=fixed_now),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.logger.warning"),
        ):
            svc._persist_run_date_db = AsyncMock()
            # d2 未完整成功仍须告警（不得伪成功）
            with pytest.raises(TaskIncompleteError) as exc_info:
                await svc._catchup_logic("task1", [date(2024, 6, 12), date(2024, 6, 13)])
            assert exc_info.value.description.key == "sched_catchup_partial"
            assert "daily_quotes" in (exc_info.value.reason or "")

        # 水位推进到最后一个连续成功日 d1，不推进到 d2
        svc._persist_run_date_db.assert_awaited_once_with(
            "sched_last_daily_update",
            "scheduler_last_daily_update",
            "20240612",
        )
        assert svc._last_update_date == "20240612"
        # 水位推进先于记失败：退避未被清零，本次失败仍被记录
        assert svc._catchup_consecutive_failures == 1
        assert svc._catchup_next_retry_at == fixed_now + timedelta(seconds=30)
        # R22 单调性：乱序写入更旧水位不得使内存水位倒退
        await svc._mark_daily_update_done_db("20240610")
        assert svc._last_update_date == "20240612"

    @pytest.mark.asyncio
    async def test_optional_sparse_empty_does_not_block_watermark(self):
        """UIR-F14-001 Given 仅可选稀疏表登记失败/合法空，When 补偿全部成功，
        Then is_complete=True，水位推进到最后一个遗漏交易日（合法空不影响完整性）。"""
        svc = _make_svc()

        async def _sync(trade_date=None, sync_result=None):
            sync_result.failed_optional_tables.append("limit_list")

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.logger.warning"),
        ):
            svc._persist_run_date_db = AsyncMock()
            await svc._catchup_logic("task1", [date(2024, 6, 12), date(2024, 6, 13)])

        assert svc._last_update_date == "20240613"
        svc._persist_run_date_db.assert_awaited_once_with(
            "sched_last_daily_update",
            "scheduler_last_daily_update",
            "20240613",
        )

    @pytest.mark.asyncio
    async def test_cancelled_day_does_not_advance_watermark(self):
        """D02/C14 Given 单日同步因取消/停机中止（status=cancelled）且正常返回，
        Then 映射取消信号（TaskCancelledError → CANCELLED 终态），水位不前移（取消不记成功），
        且不记普通补偿失败退避（取消 ≠ 失败）。"""
        svc = _make_svc()

        async def _sync(trade_date=None, sync_result=None):
            sync_result.status = SyncStatus.CANCELLED.value

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 12, 0, 0)),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.logger.warning"),
        ):
            svc._mark_daily_update_done_db = AsyncMock()
            with pytest.raises(TaskCancelledError) as exc_info:
                await svc._catchup_logic("task1", [date(2024, 6, 12)])
            assert exc_info.value.description.key == "task_cancelled_desc"

        svc._mark_daily_update_done_db.assert_not_called()
        assert svc._last_update_date is None
        assert svc._catchup_consecutive_failures == 0

    @pytest.mark.asyncio
    async def test_result_cancelled_on_day2_stops_batch_and_keeps_day1_watermark(self):
        """D02/C14 Given d1 完整成功、d2 同步层以 status=cancelled 正常返回（无异常），
        Then 立即停止（不启动 d3），保留 d1 连续成功水位，抛取消信号（而非
        TaskIncompleteError/FAILED），且不记普通失败退避。"""
        svc = _make_svc()

        async def _sync(trade_date=None, sync_result=None):
            if trade_date == date(2024, 6, 13):
                sync_result.status = SyncStatus.CANCELLED.value

        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 12, 0, 0)),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
            patch("utils.scheduler_service.logger.warning"),
        ):
            svc._persist_run_date_db = AsyncMock()
            with pytest.raises(TaskCancelledError) as exc_info:
                await svc._catchup_logic(
                    "task1",
                    [date(2024, 6, 12), date(2024, 6, 13), date(2024, 6, 14)],
                )

        assert exc_info.value.description.key == "task_cancelled_desc"
        # 不跨 d2：d3 不启动
        assert mock_dp_instance.sync_daily_market_snapshot.await_count == 2
        # d1 连续成功水位保留
        svc._persist_run_date_db.assert_awaited_once_with(
            "sched_last_daily_update",
            "scheduler_last_daily_update",
            "20240612",
        )
        assert svc._last_update_date == "20240612"
        # 取消 ≠ 失败：不记补偿失败退避
        assert svc._catchup_consecutive_failures == 0
        assert svc._catchup_next_retry_at is None


class TestOnJobMissedCatchup:
    """D6-1: _on_job_missed 对业务 job 触发补偿检查。"""

    def test_business_job_triggers_catchup_loop(self):
        svc = _make_svc()
        event = MagicMock()
        event.job_id = "daily_update"
        event.scheduled_run_time = datetime(2024, 1, 1, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        mock_loop = MagicMock()
        created_task = MagicMock()
        mock_loop.create_task.return_value = created_task
        with (
            patch(
                "utils.scheduler_service.get_now",
                return_value=datetime(2024, 1, 1, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
            ),
            patch("utils.scheduler_service.asyncio.get_running_loop", return_value=mock_loop),
        ):
            svc._on_job_missed(event)
        # D03-001: create_task 接收代际守卫协程，业务补跑协程作为其参数持有。
        guard = mock_loop.create_task.call_args.args[0]
        assert guard.cr_code.co_name == "_run_misfire_guarded"
        coro = guard.cr_frame.f_locals["coro"]
        assert coro.cr_code.co_name == "_catch_up_missed_updates"
        # D6-1 Q21: misfire 已过计划时刻+宽限（已收盘），须回补今天（include_today=True），
        # 否则"当天永久跳过"依旧存在。
        assert coro.cr_frame.f_locals.get("include_today") is True
        coro.close()  # 测试中不真正调度，close 释放协程避免 RuntimeWarning
        guard.close()

    def test_non_business_job_falls_back_to_catchup(self):
        """D11-F04: 未知 job 回落旧行为（仅行情补偿），不再忽略。"""
        svc = _make_svc()
        event = MagicMock()
        event.job_id = "some_other_job"
        event.scheduled_run_time = datetime(2024, 1, 1, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        mock_loop = MagicMock()
        mock_loop.create_task.return_value = MagicMock()
        with (
            patch(
                "utils.scheduler_service.get_now",
                return_value=datetime(2024, 1, 1, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
            ),
            patch("utils.scheduler_service.asyncio.get_running_loop", return_value=mock_loop),
        ):
            svc._on_job_missed(event)
        guard = mock_loop.create_task.call_args.args[0]
        assert guard.cr_code.co_name == "_run_misfire_guarded"
        coro = guard.cr_frame.f_locals["coro"]
        assert coro.cr_code.co_name == "_catch_up_missed_updates"
        assert coro.cr_frame.f_locals.get("include_today") is True
        assert coro.cr_frame.f_locals.get("bypass_backoff") is True
        coro.close()
        guard.close()


class TestOnJobMissedDispatch:
    """D11-F04: misfire 按 job 分派补跑原任务。

    此前四个 job 一律只做行情补偿，概念同步/回填/夜间预测在日更已完成时不会补跑，
    misfire 被静默吞掉。本类验证分派、未知 job 回落、开关关闭与无 loop 路径。
    """

    _NOW = datetime(2024, 6, 15, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))

    @pytest.fixture(autouse=True)
    def _fixed_now(self):
        """D08-02: misfire 跨日守卫依赖「今天」，本类统一固定到 _NOW 当日。"""
        with patch("utils.scheduler_service.get_now", return_value=self._NOW):
            yield

    @classmethod
    def _event(cls, job_id: str) -> MagicMock:
        event = MagicMock()
        event.job_id = job_id
        event.scheduled_run_time = cls._NOW
        return event

    @staticmethod
    async def _drain(svc) -> None:
        """等待当前所有 misfire 投递任务完成（不依赖随机 sleep）。"""
        tasks = list(svc._catchup_tasks)
        if tasks:
            await asyncio.gather(*tasks)

    @staticmethod
    def _patch_business(svc) -> dict[str, AsyncMock]:
        mocks: dict[str, AsyncMock] = {}
        for attr in ("_run_concept_sync", "_run_review_backfill", "_run_nightly_prediction"):
            mock = AsyncMock()
            setattr(svc, attr, mock)
            mocks[attr] = mock
        return mocks

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("job_id", "attr"),
        [
            ("concept_sync_daily_refresh", "_run_concept_sync"),
            ("review_backfill", "_run_review_backfill"),
            ("nightly_prediction", "_run_nightly_prediction"),
        ],
    )
    async def test_business_job_runs_corresponding_coroutine_once(self, job_id, attr):
        """四个 job_id 各自只触发对应协程恰好一次（非 daily 的不走行情补偿）。"""
        svc = _make_svc()
        svc._catch_up_missed_updates = AsyncMock()
        mocks = self._patch_business(svc)
        svc._on_job_missed(self._event(job_id))
        assert len(svc._catchup_tasks) == 1, "每次 misfire 只投递一个补跑任务"
        await self._drain(svc)
        for name, mock in mocks.items():
            if name == attr:
                mock.assert_awaited_once()
            else:
                mock.assert_not_awaited()
        svc._catch_up_missed_updates.assert_not_awaited()
        assert svc._catchup_tasks == set()

    @pytest.mark.asyncio
    async def test_daily_update_only_market_catchup(self):
        """daily_update 保留行情补偿（include_today/bypass_backoff 语义不变）。"""
        svc = _make_svc()
        svc._catch_up_missed_updates = AsyncMock()
        mocks = self._patch_business(svc)
        svc._on_job_missed(self._event("daily_update"))
        assert len(svc._catchup_tasks) == 1
        await self._drain(svc)
        svc._catch_up_missed_updates.assert_awaited_once_with(include_today=True, bypass_backoff=True)
        for mock in mocks.values():
            mock.assert_not_awaited()
        assert svc._catchup_tasks == set()

    @pytest.mark.asyncio
    async def test_watermark_today_still_recovers_concept_review_nightly(self):
        """日更水位已是今天时，概念/回填/夜间 misfire 仍各自补跑（不因日更完成提前返回）。"""
        today_str = "20240615"
        svc = _make_svc()
        svc._last_update_date = today_str
        mock_tm = MagicMock()
        mock_tm.submit_task = MagicMock(return_value="tid")
        svc._registered_jobs["review_backfill"] = AsyncMock()
        svc._registered_jobs["nightly_prediction"] = AsyncMock()
        with (
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 18, 0, 0)),
            patch("utils.scheduler_service.ConfigHandler.is_concept_schedule_enabled", return_value=True),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
        ):
            for job_id in ("concept_sync_daily_refresh", "review_backfill", "nightly_prediction"):
                svc._on_job_missed(self._event(job_id))
                await self._drain(svc)
        kwargs = mock_tm.submit_task.call_args.kwargs
        assert kwargs["unique_key"] == "concept_sync"
        svc._registered_jobs["review_backfill"].assert_awaited_once_with(svc)
        svc._registered_jobs["nightly_prediction"].assert_awaited_once_with(svc)

    @pytest.mark.asyncio
    async def test_concept_disabled_misfire_makes_no_business_call(self):
        """概念自动开关关闭时，misfire 不提交任务、不推进水位（沿用内部开关判定）。"""
        svc = _make_svc()
        svc._last_concept_sync_date = None
        mock_tm = MagicMock()
        mock_tm.submit_task = MagicMock(return_value="tid")
        with (
            patch("utils.scheduler_service.ConfigHandler.is_concept_schedule_enabled", return_value=False),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
        ):
            svc._on_job_missed(self._event("concept_sync_daily_refresh"))
            await self._drain(svc)
        mock_tm.submit_task.assert_not_called()
        assert svc._last_concept_sync_date is None

    @pytest.mark.asyncio
    async def test_unknown_job_logs_warning_and_market_catchup(self):
        """未知 job_id 记录 warning 并回落旧行为（仅行情补偿）。"""
        svc = _make_svc()
        svc._catch_up_missed_updates = AsyncMock()
        mocks = self._patch_business(svc)
        with patch("utils.scheduler_service.logger.warning") as mock_warning:
            svc._on_job_missed(self._event("future_job"))
            await self._drain(svc)
        svc._catch_up_missed_updates.assert_awaited_once_with(include_today=True, bypass_backoff=True)
        for mock in mocks.values():
            mock.assert_not_awaited()
        assert any("Unknown job" in str(call.args[0]) for call in mock_warning.call_args_list)

    @pytest.mark.asyncio
    async def test_consecutive_misfires_enqueue_one_task_per_event(self):
        """同 job 连续 misfire：调度侧每次事件恰好一个 task，不累积、不重复投递。"""
        svc = _make_svc()
        svc._run_concept_sync = AsyncMock()
        svc._on_job_missed(self._event("concept_sync_daily_refresh"))
        assert len(svc._catchup_tasks) == 1
        await self._drain(svc)
        svc._run_concept_sync.assert_awaited_once()
        svc._on_job_missed(self._event("concept_sync_daily_refresh"))
        assert len(svc._catchup_tasks) == 1
        await self._drain(svc)
        assert svc._run_concept_sync.await_count == 2

    def test_no_running_loop_logs_debug_without_raising(self):
        """无运行 loop 时记录 debug 并返回，不抛到 APScheduler 线程。"""
        svc = _make_svc()
        with (
            patch("utils.scheduler_service.asyncio.get_running_loop", side_effect=RuntimeError("no loop")),
            patch("utils.scheduler_service.logger.debug") as mock_debug,
        ):
            svc._on_job_missed(self._event("concept_sync_daily_refresh"))
        assert svc._catchup_tasks == set()
        mock_debug.assert_called_once_with("[Scheduler] No running loop for catch-up on job missed, skipping")


class TestMisfireCrossDayGuard:
    """D08-02: 跨夜休眠、次日盘中唤醒时，昨日 misfire 不得按「今日任务」补偿。

    复现条件：CronTrigger 只产出昨日 scheduled_run_time，超过 1800s 宽限后必发
    EVENT_JOB_MISSED。若不校验日期，daily_update 会在盘中请求未收盘当日行情，
    概念同步可能用半成品推进「今日已同步」水位使收盘正更被幂等跳过，
    内部 job 也会误落入行情补偿分支。
    """

    _TODAY = datetime(2024, 6, 16, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))  # 次日盘中
    _YESTERDAY_RUN = datetime(2024, 6, 15, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))

    @classmethod
    def _event(cls, job_id: str, run_time: datetime | None = None) -> MagicMock:
        event = MagicMock()
        event.job_id = job_id
        event.scheduled_run_time = cls._YESTERDAY_RUN if run_time is None else run_time
        return event

    @staticmethod
    async def _drain(svc) -> None:
        tasks = list(svc._catchup_tasks)
        if tasks:
            await asyncio.gather(*tasks)

    @staticmethod
    def _patch_business(svc) -> dict[str, AsyncMock]:
        mocks: dict[str, AsyncMock] = {}
        for attr in ("_run_concept_sync", "_run_review_backfill", "_run_nightly_prediction"):
            mock = AsyncMock()
            setattr(svc, attr, mock)
            mocks[attr] = mock
        return mocks

    @pytest.mark.asyncio
    @pytest.mark.parametrize("job_id", ["daily_update", "future_job"])
    async def test_yesterday_misfire_excludes_today_from_market_catchup(self, job_id):
        """昨日 daily_update/未知 job：仅补到昨日，不在盘中回补未收盘的今日行情。"""
        svc = _make_svc()
        svc._catch_up_missed_updates = AsyncMock()
        with patch("utils.scheduler_service.get_now", return_value=self._TODAY):
            svc._on_job_missed(self._event(job_id))
            await self._drain(svc)
        svc._catch_up_missed_updates.assert_awaited_once_with(include_today=False, bypass_backoff=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "job_id",
        ["concept_sync_daily_refresh", "review_backfill", "nightly_prediction"],
    )
    async def test_yesterday_business_misfire_is_skipped(self, job_id):
        """昨日概念同步/回填/夜间预测：跳过补跑，交由当日正式 cron。"""
        svc = _make_svc()
        svc._catch_up_missed_updates = AsyncMock()
        mocks = self._patch_business(svc)
        with patch("utils.scheduler_service.get_now", return_value=self._TODAY):
            svc._on_job_missed(self._event(job_id))
            await self._drain(svc)
        assert svc._catchup_tasks == set()
        for mock in mocks.values():
            mock.assert_not_awaited()
        svc._catch_up_missed_updates.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("job_id", ["load_db_state", "config_watchdog"])
    async def test_internal_job_misfire_is_ignored(self, job_id):
        """内部 job（DateTrigger/IntervalTrigger）misfire 不具备业务补跑语义。"""
        svc = _make_svc()
        svc._catch_up_missed_updates = AsyncMock()
        mocks = self._patch_business(svc)
        with (
            patch("utils.scheduler_service.get_now", return_value=self._TODAY),
            patch("utils.scheduler_service.logger.debug") as mock_debug,
        ):
            svc._on_job_missed(self._event(job_id))
            await self._drain(svc)
        assert svc._catchup_tasks == set()
        svc._catch_up_missed_updates.assert_not_awaited()
        for mock in mocks.values():
            mock.assert_not_awaited()
        assert any("internal job" in str(call.args[0]) for call in mock_debug.call_args_list)

    @pytest.mark.asyncio
    async def test_same_day_misfire_still_includes_today(self):
        """同日 misfire（已过计划时刻+宽限、已收盘）仍须回补今天。"""
        svc = _make_svc()
        svc._catch_up_missed_updates = AsyncMock()
        svc._run_concept_sync = AsyncMock()
        run_time = datetime(2024, 6, 15, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        now = datetime(2024, 6, 15, 17, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
        with patch("utils.scheduler_service.get_now", return_value=now):
            svc._on_job_missed(self._event("daily_update", run_time=run_time))
            await self._drain(svc)
            svc._on_job_missed(self._event("concept_sync_daily_refresh", run_time=run_time))
            await self._drain(svc)
        svc._catch_up_missed_updates.assert_awaited_once_with(include_today=True, bypass_backoff=True)
        svc._run_concept_sync.assert_awaited_once()


class TestMisfireGraceTime:
    def test_misfire_grace_time_increased(self):
        """D6-1: misfire_grace_time 从 60s 提升到 1800s（30 分钟余量，缓解 misfire）。"""
        svc = _make_svc()
        # AsyncIOScheduler 将 job_defaults 存入私有 _job_defaults（APScheduler 无公共属性）
        defaults = svc.scheduler._job_defaults
        assert defaults["misfire_grace_time"] == 1800


class TestCatchupBackoff:
    """MAJOR-01/D7-1: 补偿失败按指数退避（30s→5min→30min→2h 封顶），
    防止 30 秒看门狗在持续性失败下无限固定频率重试（消耗配额 + 刷屏任务面板）。"""

    _FIXED_NOW = datetime(2024, 6, 15, 12, 0, 0)

    @pytest.fixture(autouse=True)
    def _enable_auto_update(self):
        """D11-F01: 补偿入口现受自动更新开关约束；本类验证退避语义，显式开启。"""
        with patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=True):
            yield

    async def _run_incomplete_catchup(self, svc):
        """驱动一次 _catchup_logic 并返回未完成结果（关键表失败）。"""
        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock()
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            # D11-F01: 该 helper 也被 TestGetJobsStatusSnapshot 复用，显式开启使能。
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=True),
            patch("utils.scheduler_service.get_now", return_value=self._FIXED_NOW),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch(
                "data.sync.base.SyncResult",
                return_value=SyncResult(failed_critical_tables=["daily_quotes"]),
            ),
            patch("utils.scheduler_service.logger.warning"),
        ):
            # D11-F03: 未完成 → 抛 TaskIncompleteError（映射 FAILED）。
            with pytest.raises(TaskIncompleteError) as exc_info:
                await svc._catchup_logic("task1", [date(2024, 6, 11)])
            assert exc_info.value.description.key == "sched_catchup_partial"
            assert exc_info.value.reason is not None
            assert "daily_quotes" in exc_info.value.reason

    @pytest.mark.asyncio
    async def test_incomplete_records_failure_and_schedules_retry(self):
        """未完成补偿 → 连续失败计数 +1，并按首档退避（30s）设置下次重试时间。"""
        svc = _make_svc()
        assert svc._catchup_consecutive_failures == 0
        assert svc._catchup_next_retry_at is None

        await self._run_incomplete_catchup(svc)

        assert svc._catchup_consecutive_failures == 1
        assert svc._catchup_next_retry_at == self._FIXED_NOW + timedelta(seconds=30)

    @pytest.mark.asyncio
    async def test_backoff_sequence_grows_and_caps(self):
        """连续失败按 30s→5min→30min→2h 递增，封顶后保持 2h（不再无限增长）。"""
        svc = _make_svc()
        expected_seconds = [30, 300, 1800, 7200, 7200]
        for i, delay in enumerate(expected_seconds, start=1):
            await self._run_incomplete_catchup(svc)
            assert svc._catchup_consecutive_failures == i
            assert svc._catchup_next_retry_at == self._FIXED_NOW + timedelta(seconds=delay)

    @pytest.mark.asyncio
    async def test_complete_resets_backoff(self):
        """补偿成功（is_complete）→ 失败计数与退避状态清零。"""
        svc = _make_svc()
        svc._catchup_consecutive_failures = 3
        svc._catchup_next_retry_at = self._FIXED_NOW + timedelta(minutes=30)
        mock_dp_instance = MagicMock()
        mock_dp_instance.sync_daily_market_snapshot = AsyncMock()
        mock_tm_instance = MagicMock()
        mock_tm_instance.update_progress.return_value = True
        with (
            patch("utils.scheduler_service.get_now", return_value=self._FIXED_NOW),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
            patch("data.sync.base.SyncResult", return_value=SyncResult()),
        ):
            svc._persist_run_date_db = AsyncMock()
            await svc._catchup_logic("task1", [date(2024, 6, 11)])

        assert svc._last_update_date == "20240611"
        assert svc._catchup_consecutive_failures == 0
        assert svc._catchup_next_retry_at is None

    @pytest.mark.asyncio
    async def test_watermark_advance_resets_backoff(self):
        """水位推进（日更成功写幂等键）→ 退避状态清零，后续新遗漏不受旧退避阻塞。"""
        svc = _make_svc()
        svc._catchup_consecutive_failures = 2
        svc._catchup_next_retry_at = self._FIXED_NOW + timedelta(minutes=5)
        svc._persist_run_date_db = AsyncMock()

        await svc._mark_daily_update_done_db("20240615")

        assert svc._catchup_consecutive_failures == 0
        assert svc._catchup_next_retry_at is None

    @pytest.mark.asyncio
    async def test_backoff_gate_skips_watchdog_submission(self):
        """退避窗口内（30 秒看门狗路径）不提交补偿任务 → 打断固定频率重试风暴。"""
        svc = _make_svc()
        svc._last_update_date = "20240610"
        svc._catchup_consecutive_failures = 1
        svc._catchup_next_retry_at = self._FIXED_NOW + timedelta(seconds=30)
        mock_dp_instance = MagicMock()
        mock_dp_instance.trade_calendar = MagicMock()
        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(return_value=[date(2024, 6, 11)])
        mock_tm_instance = MagicMock()
        with (
            patch("utils.scheduler_service.get_now", return_value=self._FIXED_NOW),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
        ):
            await svc._catch_up_missed_updates()
        mock_tm_instance.submit_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_backoff_elapsed_resumes_submission(self):
        """退避窗口已过 → 看门狗路径恢复提交。"""
        svc = _make_svc()
        svc._last_update_date = "20240610"
        svc._catchup_consecutive_failures = 1
        svc._catchup_next_retry_at = self._FIXED_NOW - timedelta(seconds=1)
        mock_dp_instance = MagicMock()
        mock_dp_instance.trade_calendar = MagicMock()
        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(return_value=[date(2024, 6, 10), date(2024, 6, 11)])
        mock_tm_instance = MagicMock()
        with (
            patch("utils.scheduler_service.get_now", return_value=self._FIXED_NOW),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
        ):
            await svc._catch_up_missed_updates()
        mock_tm_instance.submit_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_misfire_path_bypasses_backoff(self):
        """_on_job_missed 的 bypass_backoff=True 路径不受退避限制：misfire 为一次性事件
        （每天每 job 至多一次），且对应「下一个 cron 时刻」重试，避免当天数据永久丢失。

        D7-3 起"纳入今天"（include_today）与"绕过退避"（bypass_backoff）解耦：
        看门狗虽也传 include_today=True（已过预测时刻），但必须受退避约束。
        """
        svc = _make_svc()
        svc._last_update_date = "20240613"
        svc._catchup_consecutive_failures = 5
        svc._catchup_next_retry_at = self._FIXED_NOW + timedelta(hours=2)
        mock_dp_instance = MagicMock()
        mock_dp_instance.trade_calendar = MagicMock()
        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(return_value=[date(2024, 6, 13), date(2024, 6, 14)])
        mock_tm_instance = MagicMock()
        with (
            patch("utils.scheduler_service.get_now", return_value=self._FIXED_NOW),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
        ):
            await svc._catch_up_missed_updates(include_today=True, bypass_backoff=True)
        mock_tm_instance.submit_task.assert_called_once()
        kwargs = mock_tm_instance.submit_task.call_args.kwargs
        assert kwargs["unique_key"] == "daily_sync_catchup"

    @pytest.mark.asyncio
    async def test_include_today_without_bypass_still_respects_backoff(self):
        """D7-3: 仅 include_today=True（看门狗已过预测时刻路径）仍受退避约束——
        否则 MAJOR-01 的 30 秒固定频率重试风暴会经该路径复发。"""
        svc = _make_svc()
        svc._last_update_date = "20240613"
        svc._catchup_consecutive_failures = 1
        svc._catchup_next_retry_at = self._FIXED_NOW + timedelta(seconds=30)
        mock_dp_instance = MagicMock()
        mock_dp_instance.trade_calendar = MagicMock()
        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(return_value=[date(2024, 6, 13), date(2024, 6, 14)])
        mock_tm_instance = MagicMock()
        with (
            patch("utils.scheduler_service.get_now", return_value=self._FIXED_NOW),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
        ):
            await svc._catch_up_missed_updates(include_today=True)
        mock_tm_instance.submit_task.assert_not_called()


class TestNightlyPredictionCatchup:
    """D7-3/MINOR-01: 看门狗在「数据就绪 + 当日未预测 + 已过预测时刻」时补触发一次预测。"""

    _NOW = datetime(2024, 6, 15, 21, 0, 0)  # 已过默认 20:30
    _TODAY = "20240615"

    def _svc_with_job(self, task_id: str | None = "pred-task-1"):
        """构造已注册 nightly_prediction 的 svc；job 返回被接纳的 task_id（None=未接纳）。"""
        svc = _make_svc()
        svc._registered_jobs["nightly_prediction"] = AsyncMock(return_value=task_id)
        svc._last_update_date = self._TODAY
        return svc

    @pytest.mark.asyncio
    async def test_triggers_once_when_data_ready_and_not_predicted(self):
        svc = self._svc_with_job()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._catch_up_nightly_prediction()
            job = svc._registered_jobs["nightly_prediction"]
            job.assert_awaited_once_with(svc)
            assert svc._nightly_catchup_triggered_date == self._TODAY
            # 已补触发当日 → 即使预测仍未标记完成（无候选/预算超限允许重试），
            # 也不重复补触发（避免每 30 秒重跑付费 AI 选股）。
            await svc._catch_up_nightly_prediction()
            job.assert_awaited_once_with(svc)

    @pytest.mark.asyncio
    async def test_does_not_consume_mark_when_task_not_accepted(self):
        """D8-05: 同名任务在途（TaskManager 去重返回 None）时不消耗当日补偿机会。

        旧实现在提交前先写 _nightly_catchup_triggered_date，cron 任务运行期间被看门狗
        耗尽；原任务稍后失败时当日再无补偿。现改为仅在 job 返回被接纳的 task_id 时记录。
        """
        svc = self._svc_with_job(task_id=None)
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._catch_up_nightly_prediction()
            job = svc._registered_jobs["nightly_prediction"]
            job.assert_awaited_once_with(svc)
            assert svc._nightly_catchup_triggered_date is None
            # 在途任务结束后（下一次返回被接纳的 task_id）仍可正常补偿。
            job.return_value = "pred-task-2"
            await svc._catch_up_nightly_prediction()
            assert job.await_count == 2
            assert svc._nightly_catchup_triggered_date == self._TODAY

    @pytest.mark.asyncio
    async def test_no_trigger_after_prediction_done(self):
        """`_last_pred_date == today` 后不再触发。"""
        svc = self._svc_with_job()
        svc._last_pred_date = self._TODAY
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._catch_up_nightly_prediction()
        svc._registered_jobs["nightly_prediction"].assert_not_awaited()
        assert svc._nightly_catchup_triggered_date is None

    @pytest.mark.asyncio
    async def test_no_trigger_when_sync_incomplete(self):
        svc = self._svc_with_job()
        svc._last_update_date = "20240614"
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._catch_up_nightly_prediction()
        svc._registered_jobs["nightly_prediction"].assert_not_awaited()
        assert svc._nightly_catchup_triggered_date is None

    @pytest.mark.asyncio
    async def test_bootstrap_today_verifies_and_preserves_nightly_chain(self):
        """D7-3/MINOR-01 (复核) + REVIEW-06 TO-01: 水位为空 + daily_quotes 已含今日数据时——

        ① 自举值不得冒充「当日同步完整」（水位保持为空，同轮不补触发夜间预测，避免用部分同步的
        不完整数据出 AI 选股结论并落库，MINOR-01 不复现）；
        ② 但仍对今日提交一次**校验性补偿**（下界回退一天把 frontier 日纳入），交同步层
        `check_data_exists` / is_complete 判定其完整性——完整则推进水位、夜间预测链路接通
        （R-1 回归："数据完整但水位为空"时夜间预测永久丢失被堵住），不完整则水位留空。
        """
        svc = _make_svc()
        svc._registered_jobs["nightly_prediction"] = AsyncMock()
        svc._last_update_date = None
        mock_dp_instance = MagicMock()
        mock_dao = MagicMock()
        mock_dao.get_latest_trade_date = AsyncMock(return_value=date(2024, 6, 15))  # == 今日（数据前沿）
        mock_dp_instance.cache.quote_dao = mock_dao
        mock_dp_instance.trade_calendar = MagicMock()
        mock_dp_instance.trade_calendar.get_trade_dates = AsyncMock(return_value=[date(2024, 6, 15)])
        mock_tm_instance = MagicMock()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
            patch("data.data_processor.DataProcessor", return_value=mock_dp_instance),
            patch("services.task_manager.TaskManager", return_value=mock_tm_instance),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            # 看门狗同轮：先补偿检查（已过预测时刻 → 纳入今天），紧接着尝试补触发夜间预测
            await svc._catch_up_missed_updates(include_today=True)
            # ① 水位未被自举值写入（不会同轮被误判为「当日同步完整」而放行）
            assert svc._last_update_date is None
            assert svc._bootstrap_baseline_date == self._TODAY
            # ② 校验性补偿已提交：下界回退一天（6/14）以把 frontier 日（今日）纳入
            kwargs = mock_tm_instance.submit_task.call_args.kwargs
            assert kwargs["missed_dates"] == [date(2024, 6, 15)]
            assert kwargs["unique_key"] == "daily_sync_catchup"
            assert mock_dp_instance.trade_calendar.get_trade_dates.await_args.kwargs == {
                "start_date": date(2024, 6, 14),
                "end_date": date(2024, 6, 15),
            }
            # 同轮水位仍为空 → 不误放行夜间预测（避免用不完整数据出选股结论）
            await svc._catch_up_nightly_prediction()
            svc._registered_jobs["nightly_prediction"].assert_not_awaited()
            assert svc._nightly_catchup_triggered_date is None
            # 校验性补偿完整成功后（is_complete 推进水位）→ 夜间预测链路接通（D7-3 不破）
            svc._last_update_date = self._TODAY
            await svc._catch_up_nightly_prediction()
            svc._registered_jobs["nightly_prediction"].assert_awaited_once_with(svc)

    @pytest.mark.asyncio
    async def test_no_trigger_before_prediction_time(self):
        svc = self._svc_with_job()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 9, 0, 0)),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._catch_up_nightly_prediction()
        svc._registered_jobs["nightly_prediction"].assert_not_awaited()
        assert svc._nightly_catchup_triggered_date is None

    @pytest.mark.asyncio
    async def test_no_trigger_when_job_unregistered(self):
        svc = _make_svc()  # 未注册 job
        svc._last_update_date = self._TODAY
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._catch_up_nightly_prediction()  # 不抛错
        assert svc._nightly_catchup_triggered_date is None

    @pytest.mark.asyncio
    async def test_no_trigger_when_auto_update_disabled(self):
        svc = self._svc_with_job()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
        ):
            mock_ch.is_auto_update_enabled.return_value = False
            await svc._catch_up_nightly_prediction()
        svc._registered_jobs["nightly_prediction"].assert_not_awaited()
        assert svc._nightly_catchup_triggered_date is None

    @pytest.mark.asyncio
    async def test_watchdog_includes_today_after_prediction_time(self):
        """D7-3: 已过预测时刻 → 看门狗把"今天"纳入补偿范围（否则水位推不到今天）。"""
        svc = _make_svc()
        svc._catch_up_missed_updates = AsyncMock()
        svc._catch_up_nightly_prediction = AsyncMock()
        config = {
            "time": "09:30",
            "enabled": True,
            "concept_time": "10:00",
            "concept_enabled": False,
        }
        svc._last_known_config = config.copy()
        with (
            patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
        ):
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=config)
            await svc._watch_config_changes()
        svc._catch_up_missed_updates.assert_awaited_once_with(include_today=True)
        svc._catch_up_nightly_prediction.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_is_past_prediction_time_uses_nightly_hm(self):
        """谓词以 _schedule_jobs 解析出的预测时刻 `_nightly_hm` 为准（默认 20:30）。"""
        svc = _make_svc()
        assert svc._nightly_hm == (20, 30)
        with patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 20, 30, 0)):
            assert svc._is_past_nightly_prediction_time() is True
        with patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 20, 29, 0)):
            assert svc._is_past_nightly_prediction_time() is False


class TestWatchdogMarketSyncGuard:
    """D7-5/MINOR-03: 看门狗在同组（行情表写入）任务或缓存清理运行/排队中跳过本轮补偿检查。

    跳过只影响补偿检查分支；`_catch_up_nightly_prediction` 不在报告范围内、照常执行。
    """

    _NOW = datetime(2024, 6, 15, 21, 0, 0)
    _CONFIG = {
        "time": "09:30",
        "enabled": True,
        "concept_time": "10:00",
        "concept_enabled": False,
    }

    def _svc(self):
        svc = _make_svc()
        svc._catch_up_missed_updates = AsyncMock()
        svc._catch_up_nightly_prediction = AsyncMock()
        svc._last_known_config = dict(self._CONFIG)
        return svc

    def _task_manager_with(self, *tasks):
        """替身：TaskManager().get_all_tasks() 返回给定真实 AppTask 列表。"""
        mock_cls = MagicMock()
        mock_cls.return_value.get_all_tasks.return_value = list(tasks)
        return mock_cls

    async def _run_watchdog(self, svc, mock_tm_cls):
        with (
            patch("utils.scheduler_service.ThreadPoolManager") as mock_tpm,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
            patch("services.task_manager.TaskManager", mock_tm_cls),
        ):
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=self._CONFIG)
            await svc._watch_config_changes()

    @pytest.mark.asyncio
    async def test_skips_when_group_task_running(self):
        svc = self._svc()
        active = AppTask(name="daily", exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC, status=TaskStatus.RUNNING)
        await self._run_watchdog(svc, self._task_manager_with(active))
        svc._catch_up_missed_updates.assert_not_awaited()
        svc._catch_up_nightly_prediction.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_when_group_task_queued(self):
        """排队中的同组任务也计入（提交只会排在组锁之后，无意义）。"""
        svc = self._svc()
        queued = AppTask(name="catchup", exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC, status=TaskStatus.QUEUED)
        await self._run_watchdog(svc, self._task_manager_with(queued))
        svc._catch_up_missed_updates.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_when_cache_clear_running(self):
        svc = self._svc()
        clearing = AppTask(name="cache_clear", unique_key="cache_clear", status=TaskStatus.RUNNING)
        await self._run_watchdog(svc, self._task_manager_with(clearing))
        svc._catch_up_missed_updates.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_proceeds_when_no_busy_task(self):
        svc = self._svc()
        await self._run_watchdog(svc, self._task_manager_with())
        svc._catch_up_missed_updates.assert_awaited_once_with(include_today=True)

    @pytest.mark.asyncio
    async def test_proceeds_when_group_task_already_terminal(self):
        """终态同组任务不构成忙碌（组锁早已释放）。"""
        svc = self._svc()
        done = AppTask(name="daily", exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC, status=TaskStatus.COMPLETED)
        await self._run_watchdog(svc, self._task_manager_with(done))
        svc._catch_up_missed_updates.assert_awaited_once_with(include_today=True)

    @pytest.mark.asyncio
    async def test_unrelated_running_task_does_not_skip(self):
        """非行情表任务（如 AI 选股）运行中不影响补偿检查。"""
        svc = self._svc()
        other = AppTask(name="screening", unique_key="nightly_prediction", status=TaskStatus.RUNNING)
        await self._run_watchdog(svc, self._task_manager_with(other))
        svc._catch_up_missed_updates.assert_awaited_once_with(include_today=True)

    def test_is_market_sync_busy_reads_public_snapshot(self):
        """谓词只读公开快照：无任务 → False；同组运行 → True。"""
        svc = _make_svc()
        with patch("services.task_manager.TaskManager", self._task_manager_with()):
            assert svc._is_market_sync_busy() is False
        active = AppTask(name="daily", exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC, status=TaskStatus.RUNNING)
        with patch("services.task_manager.TaskManager", self._task_manager_with(active)):
            assert svc._is_market_sync_busy() is True


class TestGetJobsStatusSnapshot:
    """D7-6: SchedulerService.get_jobs_status_snapshot() 只读快照口径。

    断言重点：覆盖全部已注册 job 且顺序稳定；缺失字段一律 None（R21，不得伪造成
    0/空串）；daily_update 的连续失败次数与 D7-1 退避状态同源（不另立第二份计数）。
    """

    _FIXED_NOW = datetime(2024, 6, 15, 12, 0, 0)

    def test_covers_all_jobs_in_order(self):
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        snapshot = svc.get_jobs_status_snapshot()
        assert [s.job_id for s in snapshot] == [
            "daily_update",
            "review_backfill",
            "concept_sync_daily_refresh",
            "nightly_prediction",
        ]

    def test_missing_fields_are_none_not_fake_values(self):
        """无水位/无失败记录/无计划时刻时全部为 None；daily_update 计数为权威 0（非 None）。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        by_id = {s.job_id: s for s in svc.get_jobs_status_snapshot()}

        for job_id in ("review_backfill", "concept_sync_daily_refresh", "nightly_prediction"):
            assert by_id[job_id].last_success_at is None
            assert by_id[job_id].consecutive_failures is None

        for job_id in by_id:
            assert by_id[job_id].last_failure_reason is None
            assert by_id[job_id].next_run_at is None
            # D11-S01: 未触发/未提交的 job 最近任务为 None，不得用空串伪装
            assert by_id[job_id].last_task_id is None

        # daily_update 是唯一有权威计数的 job：初始为真实 0，而非「未记录」的 None
        assert by_id["daily_update"].consecutive_failures == 0
        assert by_id["daily_update"].last_success_at is None

    def test_daily_update_count_same_source_as_backoff(self):
        """连续失败次数直接反映 _catchup_consecutive_failures（D7-1 同源），重置后归零。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        svc._catchup_consecutive_failures = 3
        assert svc.get_jobs_status_snapshot()[0].consecutive_failures == 3

        svc._reset_catchup_backoff()
        assert svc.get_jobs_status_snapshot()[0].consecutive_failures == 0

    def test_last_success_reads_watermarks(self):
        """last_success_at 取既有幂等水位；review_backfill 无统一水位来源 → None。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        svc._last_update_date = "20240614"
        svc._last_pred_date = "20240613"
        svc._last_concept_sync_date = "20240612"

        by_id = {s.job_id: s for s in svc.get_jobs_status_snapshot()}
        assert by_id["daily_update"].last_success_at == "20240614"
        assert by_id["nightly_prediction"].last_success_at == "20240613"
        assert by_id["concept_sync_daily_refresh"].last_success_at == "20240612"
        assert by_id["review_backfill"].last_success_at is None

    def test_next_run_from_apscheduler_job(self):
        """next_run_at 走 APScheduler job；未注册（get_job→None）时为 None。"""
        svc = _make_svc()
        mock_job = MagicMock()
        mock_job.next_run_time = datetime(2024, 6, 15, 16, 30)
        svc.scheduler.get_job = MagicMock(return_value=mock_job)
        assert svc.get_jobs_status_snapshot()[0].next_run_at == "2024-06-15 16:30:00"

        svc.scheduler.get_job = MagicMock(return_value=None)
        assert svc.get_jobs_status_snapshot()[0].next_run_at is None

    @pytest.mark.asyncio
    async def test_catchup_failure_records_reason_then_reset_clears(self):
        """补偿未完成写入 daily_update 失败原因（脱敏）；成功/水位推进后清除。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)

        await TestCatchupBackoff()._run_incomplete_catchup(svc)
        reason = svc.get_jobs_status_snapshot()[0].last_failure_reason
        assert reason is not None
        assert "daily_quotes" in reason

        svc._reset_catchup_backoff()
        assert svc.get_jobs_status_snapshot()[0].last_failure_reason is None

    def test_on_job_error_records_reason_for_business_job(self):
        """业务 job 抛异常 → 记录脱敏后的失败原因。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        event = MagicMock()
        event.job_id = "nightly_prediction"
        event.exception = ValueError("boom-xyz")
        with patch("utils.scheduler_service.logger"):
            svc._on_job_error(event)

        reason = next(s for s in svc.get_jobs_status_snapshot() if s.job_id == "nightly_prediction").last_failure_reason
        assert "boom-xyz" in (reason or "")

    def test_on_job_error_ignores_cancelled_error(self):
        """CancelledError（优雅停机）不得记为失败（R2 语义，面板不得显示为故障）。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        event = MagicMock()
        event.job_id = "daily_update"
        event.exception = asyncio.CancelledError()
        with patch("utils.scheduler_service.logger"):
            svc._on_job_error(event)

        assert svc.get_jobs_status_snapshot()[0].last_failure_reason is None

    def test_on_job_error_ignores_non_business_job(self):
        """非业务 job（如 config_watchdog）失败不写入面板状态，避免无界增长。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        event = MagicMock()
        event.job_id = "config_watchdog"
        event.exception = ValueError("boom")
        with patch("utils.scheduler_service.logger"):
            svc._on_job_error(event)

        assert svc._job_last_failure_reason == {}


class TestJobFailureRecording:
    """D08-08: 异步提交任务失败原因登记（record/clear），供调度面板读取。

    nightly_prediction / review_backfill 经 ``TaskManager`` 异步执行，失败不经过
    APScheduler 的 ``EVENT_JOB_ERROR`` 通路；由 job 包装显式登记。取消类异常不算失败。
    """

    def test_record_sanitizes_and_snapshot_reads(self):
        """用例 A：普通异常 → 面板可读到脱敏后的失败原因。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        svc.record_job_failure("nightly_prediction", ValueError("nightly run failed api_key=supersecret123"))

        reason = next(s for s in svc.get_jobs_status_snapshot() if s.job_id == "nightly_prediction").last_failure_reason
        assert reason is not None
        assert "nightly run failed" in reason
        # R9：敏感值必须脱敏，不得明文落状态
        assert "supersecret123" not in reason

    def test_clear_removes_failure(self):
        """用例 B：任务成功后清除失败状态。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        svc.record_job_failure("review_backfill", ValueError("boom"))
        svc.clear_job_failure("review_backfill")

        reason = next(s for s in svc.get_jobs_status_snapshot() if s.job_id == "review_backfill").last_failure_reason
        assert reason is None

    def test_record_skips_cancelled_error(self):
        """用例 C：asyncio.CancelledError 不计为失败（R2）。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        svc.record_job_failure("nightly_prediction", asyncio.CancelledError())

        assert svc._job_last_failure_reason == {}

    def test_record_skips_task_cancelled_error(self):
        """用例 C（协作取消）：TaskCancelledError 映射 CANCELLED，不记为失败。"""
        svc = _make_svc()
        svc.scheduler.get_job = MagicMock(return_value=None)
        svc.record_job_failure("review_backfill", TaskCancelledError(Message("task_cancelled_desc")))

        assert svc._job_last_failure_reason == {}


class TestSchedulerEntryLevel:
    """D11-T04: 入口级串联——从真实入口驱动，经真实 TaskManager.submit_task → _task_runner 到任务终态。

    覆盖修复：F01（自动更新关闭时 loader/看门狗/misfire 均不提交 daily_sync_catchup）、
    F03（日更不完整映射 FAILED、合法成功仍 COMPLETED）、F04（misfire 按 job 分派，日更已完成
    时概念/回填/夜间预测仍补跑）。

    覆盖分工：F02（trigger timezone）与 F05（loader 水位代际）的真实断言分别在 PR #1958/#1960，
    本类不重复实现；loader 用例仅断言「水位来源明确」（取自 DB 值），不依赖未合入的水位代际修复。

    确定性：全部用 Event/AsyncMock/真实 AsyncIOScheduler 受控驱动，不 sleep 猜时序、不连真实网络/DB；
    单例由 tests/unit/conftest.py 的 _reset_all_singletons autouse fixture 前后复位（R7）。
    """

    _NOW = datetime(2024, 6, 15, 16, 30)  # 固定「今天」，与 get_now 补丁同源
    _TODAY = "20240615"

    # ---- 替身构造 ----
    @staticmethod
    def _svc() -> SchedulerService:
        """构造 SchedulerService（__init__ 读取 ConfigHandler 时以替身隔离真实配置）。"""
        with patch("utils.scheduler_service.ConfigHandler") as mock_ch:
            mock_ch.get_setting.return_value = None
            mock_ch.is_auto_update_enabled.return_value = True
            mock_ch.get_auto_update_time.return_value = "16:30"
            mock_ch.get_concept_schedule_time.return_value = "18:00"
            mock_ch.is_concept_schedule_enabled.return_value = True
            mock_ch.get_nightly_prediction_time.return_value = "20:30"
            return SchedulerService()

    @staticmethod
    def _task_manager() -> TaskManager:
        """真实 TaskManager 实例（绑定当前测试 loop），由真实 submit_task → runner 驱动。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        return mgr

    @staticmethod
    async def _drain_loop(times: int = 5) -> None:
        """受控让出事件循环（非计时等待），让 call_soon_threadsafe 投递的回调得以执行。"""
        for _ in range(times):
            await asyncio.sleep(0)

    @staticmethod
    def _processor(trade_dates, *, daily_result: SyncResult | None = None):
        """DataProcessor 替身：交易日历/日更/补偿/概念同步全部为 AsyncMock，无真实 IO。"""

        async def _get_trade_dates(start_date=None, end_date=None):
            return [
                d
                for d in trade_dates
                if (start_date is None or d >= start_date) and (end_date is None or d <= end_date)
            ]

        dp = MagicMock()
        dp.trade_calendar = MagicMock()
        dp.trade_calendar.get_trade_dates = AsyncMock(side_effect=_get_trade_dates)
        dp.trade_calendar.is_trading_day = AsyncMock(return_value=True)
        dp.cache = MagicMock()
        dp.cache.quote_dao = MagicMock()
        dp.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=max(trade_dates) if trade_dates else None)
        dp.sync_daily_market_snapshot = AsyncMock()
        dp.run_daily_update = AsyncMock(
            return_value=daily_result if daily_result is not None else SyncResult(days_processed=1, rows_written=1)
        )
        dp.run_concept_sync = AsyncMock(return_value=SyncResult(status="success"))
        return dp

    @staticmethod
    def _missed_event(job_id: str):
        event = MagicMock()
        event.job_id = job_id
        event.scheduled_run_time = datetime(2024, 6, 15, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        return event

    class _TaskObserver:
        """订阅真实 TaskManager，按 unique_key 捕获提交的任务并等待终态（事件驱动，无 sleep）。"""

        def __init__(self, mgr: TaskManager):
            self.mgr = mgr
            self._ids: dict[str, str] = {}
            self._appeared: dict[str, asyncio.Event] = {}
            self._terminal: dict[str, asyncio.Event] = {}

        def __enter__(self):
            self.mgr.subscribe(self._on_update)
            return self

        def __exit__(self, *exc):
            self.mgr.unsubscribe(self._on_update)

        def _on_update(self, tasks) -> None:
            for t in tasks:
                key = t.unique_key
                if not key:
                    continue
                self._ids[key] = t.id
                self._appeared.setdefault(key, asyncio.Event()).set()
                if t.status in TERMINAL_STATUSES:
                    self._terminal.setdefault(key, asyncio.Event()).set()

        def seen(self, key: str) -> bool:
            return key in self._ids

        async def wait_terminal(self, key: str, timeout: float = 5.0):
            if key not in self._ids:
                await asyncio.wait_for(self._appeared.setdefault(key, asyncio.Event()).wait(), timeout)
            assert key in self._ids, f"任务 {key} 未经真实 submit_task 提交"
            await asyncio.wait_for(self._terminal.setdefault(key, asyncio.Event()).wait(), timeout)
            return self.mgr.get_task(self._ids[key])

    # ---- a) start 入口 ----
    @pytest.mark.asyncio
    async def test_start_entry_registers_four_jobs_and_shuts_down_cleanly(self):
        """真实 AsyncIOScheduler：四个业务 job 存在、展示顺序正确、next_run_time 可计算、顺序告警不误报。"""
        svc = self._svc()
        svc.register_job("nightly_prediction", _dummy_job)
        # 隔离启动期一次性 job 的真实副作用（loader 会触达 DB，看门狗会读配置）
        svc._load_db_state = AsyncMock()
        svc._watch_config_changes = AsyncMock()
        with (
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.logger.warning") as mock_warn,
        ):
            mock_ch.get_setting.return_value = None
            mock_ch.get_auto_update_time.return_value = "16:30"
            mock_ch.get_concept_schedule_time.return_value = "18:00"
            mock_ch.get_nightly_prediction_time.return_value = "20:30"
            svc.start()
            try:
                assert svc.scheduler.running is True
                jobs = {j.id: j for j in svc.scheduler.get_jobs()}
                assert set(_SCHEDULED_JOB_IDS) <= jobs.keys()
                assert {"config_watchdog", "load_db_state"} <= jobs.keys()
                for job_id in _SCHEDULED_JOB_IDS:
                    next_run = jobs[job_id].next_run_time
                    assert isinstance(next_run, datetime)
                    assert next_run.tzinfo is not None  # next_run_time 可计算且带时区
                # 状态快照（与 _SCHEDULED_JOB_IDS 同源）展示顺序即注册契约顺序
                assert [s.job_id for s in svc.get_jobs_status_snapshot()] == list(_SCHEDULED_JOB_IDS)
                assert svc._nightly_hm == (20, 30)
                # 默认 16:30 / 17:00 / 18:00 / 20:30 顺序合法 → 不得误报「早于日更」
                assert [c for c in mock_warn.call_args_list if "早于日更" in str(c.args[0])] == []
            finally:
                svc.stop()
            await self._drain_loop()
        # shutdown 后无残留 job / 运行态 / 补偿任务
        assert svc.scheduler.running is False
        assert svc.scheduler.get_jobs() == []
        assert svc._catchup_tasks == set()

    # ---- b) loader 入口 ----
    @pytest.mark.asyncio
    async def test_loader_disabled_does_not_submit_with_real_task_manager(self):
        """F01：自动更新关闭 + 存在遗漏日 → loader 经真实 submit_task 路径不产生 daily_sync_catchup。"""
        svc = self._svc()
        svc._persist_run_date_db = AsyncMock()
        mgr = self._task_manager()
        dp = self._processor([date(2024, 6, 13), date(2024, 6, 14)])
        with (
            patch("services.task_manager.ConfigHandler.get_max_concurrent_tasks", return_value=5),
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=False),
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
            patch("data.cache.cache_manager.CacheManager._instance", MagicMock(engine=MagicMock())),
            patch(
                "data.persistence.app_state_service.get_app_state",
                AsyncMock(side_effect=["20240613", None, None]),
            ),
            patch("data.data_processor.DataProcessor", return_value=dp),
        ):
            await svc._load_db_state()
        # 水位来源明确：loader 直接取自 DB 权威值（F05 代际语义不在此断言）
        assert svc._last_update_date == "20240613"
        assert svc._db_state_loaded is True
        # 真实 submit_task 会同步登记 unique_key，故无需等待即可断言「未提交」
        assert "daily_sync_catchup" not in mgr._active_keys
        assert dp.trade_calendar.get_trade_dates.await_count == 0

    @pytest.mark.asyncio
    async def test_loader_enabled_submits_catchup_and_reaches_terminal(self):
        """开启自动更新 + 存在遗漏日 → loader 真实提交补偿任务并跑到终态（F01 回归保护）。"""
        svc = self._svc()
        svc._persist_run_date_db = AsyncMock()
        mgr = self._task_manager()
        dp = self._processor([date(2024, 6, 13), date(2024, 6, 14)])
        with (
            patch("services.task_manager.ConfigHandler.get_max_concurrent_tasks", return_value=5),
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=True),
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
            patch("data.cache.cache_manager.CacheManager._instance", MagicMock(engine=MagicMock())),
            patch(
                "data.persistence.app_state_service.get_app_state",
                AsyncMock(side_effect=["20240613", None, None]),
            ),
            patch("data.data_processor.DataProcessor", return_value=dp),
            self._TaskObserver(mgr) as obs,
        ):
            await svc._load_db_state()
            assert svc._last_update_date == "20240613"  # loader 完成时水位来源=DB
            task = await obs.wait_terminal("daily_sync_catchup")
        assert task.status == TaskStatus.COMPLETED
        # 补偿完整成功后水位推进到最后一个遗漏交易日
        assert svc._last_update_date == "20240614"

    @pytest.mark.asyncio
    async def test_loader_catchup_result_cancelled_maps_to_cancelled_and_keeps_watermark(self):
        """D02/C14：补偿 d2 以 status=cancelled 正常返回（无异常）→ 任务 CANCELLED 终态
        （≠ FAILED/COMPLETED），d3 不启动，d1 连续成功水位保留，不记普通失败退避。"""
        svc = self._svc()
        svc._persist_run_date_db = AsyncMock()
        mgr = self._task_manager()
        dp = self._processor([date(2024, 6, 12), date(2024, 6, 13), date(2024, 6, 14)])
        synced: list[date] = []

        async def _sync(trade_date=None, sync_result=None):
            synced.append(trade_date)
            if trade_date == date(2024, 6, 13):
                sync_result.status = SyncStatus.CANCELLED.value

        dp.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)
        with (
            patch("services.task_manager.ConfigHandler.get_max_concurrent_tasks", return_value=5),
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=True),
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
            patch("data.cache.cache_manager.CacheManager._instance", MagicMock(engine=MagicMock())),
            patch(
                "data.persistence.app_state_service.get_app_state",
                AsyncMock(side_effect=["20240611", None, None]),
            ),
            patch("data.data_processor.DataProcessor", return_value=dp),
            self._TaskObserver(mgr) as obs,
        ):
            await svc._load_db_state()
            task = await obs.wait_terminal("daily_sync_catchup")

        assert task.status == TaskStatus.CANCELLED
        assert isinstance(task.description, Message)
        assert task.description.key == "task_cancelled_desc"
        # 不跨 d2：d3 不启动
        assert synced == [date(2024, 6, 12), date(2024, 6, 13)]
        assert svc._last_update_date == "20240612"
        assert svc._catchup_consecutive_failures == 0
        svc._persist_run_date_db.assert_any_await(
            "sched_last_daily_update",
            "scheduler_last_daily_update",
            "20240612",
        )

    # ---- c) 看门狗入口（单轮） ----
    @pytest.mark.asyncio
    async def test_watchdog_single_round_gates_compensation_by_switch(self):
        """F01：单轮看门狗——False 不提交；True+遗漏日提交；True→False 的下一轮不再提交。"""
        svc = self._svc()
        svc._persist_run_date_db = AsyncMock()
        svc._last_update_date = "20240613"  # 已有水位，避免测试关注点被基线自举分支掩盖
        mgr = self._task_manager()
        dp = self._processor([date(2024, 6, 13), date(2024, 6, 14)])
        cfg_on = {
            "time": "16:30",
            "enabled": True,
            "concept_time": "18:00",
            "concept_enabled": True,
            "nightly_time": "20:30",
        }
        cfg_off = {**cfg_on, "enabled": False}
        tpm_instance = MagicMock()
        tpm_instance.run_async = AsyncMock(side_effect=[dict(cfg_on), dict(cfg_on), dict(cfg_off)])
        with (
            patch("services.task_manager.ConfigHandler.get_max_concurrent_tasks", return_value=5),
            patch("data.data_processor.DataProcessor", return_value=dp),
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 9, 0)),
            patch("utils.scheduler_service.ThreadPoolManager", return_value=tpm_instance),
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            self._TaskObserver(mgr) as obs,
        ):
            mock_ch.get_setting.return_value = None
            mock_ch.get_auto_update_time.return_value = "16:30"
            mock_ch.get_concept_schedule_time.return_value = "18:00"
            mock_ch.get_nightly_prediction_time.return_value = "20:30"
            mock_ch.is_auto_update_enabled.return_value = True

            # 第 1 轮：建立配置基线（首轮仅记录，不做补偿检查）
            await svc._watch_config_changes()
            assert obs.seen("daily_sync_catchup") is False
            assert dp.trade_calendar.get_trade_dates.await_count == 0

            # 第 2 轮：enabled=True + 遗漏日 → 提交补偿并跑到终态
            await svc._watch_config_changes()
            task = await obs.wait_terminal("daily_sync_catchup")
            assert task.status == TaskStatus.COMPLETED
            assert dp.trade_calendar.get_trade_dates.await_count == 1

            # 第 3 轮：True→False → 不再提交（不新增任务、不查询交易日历）
            mock_ch.is_auto_update_enabled.return_value = False
            await svc._watch_config_changes()
            assert "daily_sync_catchup" not in mgr._active_keys
            assert dp.trade_calendar.get_trade_dates.await_count == 1

    # ---- d) misfire 入口 ----
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "job_id",
        ["daily_update", "concept_sync_daily_refresh", "review_backfill", "nightly_prediction"],
    )
    async def test_on_job_missed_dispatches_to_per_job_entry(self, job_id):
        """F04：四个 job_id 经 _on_job_missed 真实投递（await 完成）后，对应业务入口被调用/任务被提交。"""
        svc = self._svc()
        svc._persist_run_date_db = AsyncMock()
        svc._last_update_date = "20240613"
        svc._last_concept_sync_date = None
        mgr = self._task_manager()
        dp = self._processor([date(2024, 6, 13), date(2024, 6, 14), date(2024, 6, 15)])
        job_mock = AsyncMock()
        if job_id in ("review_backfill", "nightly_prediction"):
            svc.register_job(job_id, job_mock)
        with (
            patch("services.task_manager.ConfigHandler.get_max_concurrent_tasks", return_value=5),
            patch("data.data_processor.DataProcessor", return_value=dp),
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
            self._TaskObserver(mgr) as obs,
        ):
            mock_ch.get_setting.return_value = None
            mock_ch.is_auto_update_enabled.return_value = True
            mock_ch.is_concept_schedule_enabled.return_value = True
            svc._on_job_missed(self._missed_event(job_id))
            await asyncio.gather(*list(svc._catchup_tasks))

            if job_id in ("review_backfill", "nightly_prediction"):
                job_mock.assert_awaited_once_with(svc)
                assert obs.seen("daily_sync_catchup") is False
                assert obs.seen("concept_sync") is False
            elif job_id == "concept_sync_daily_refresh":
                task = await obs.wait_terminal("concept_sync")
                assert task.status == TaskStatus.COMPLETED
                assert svc._last_concept_sync_date == self._TODAY
            else:
                task = await obs.wait_terminal("daily_sync_catchup")
                assert task.status == TaskStatus.COMPLETED
                # misfire 路径 include_today=True：今天（6/15）也被回补
                assert svc._last_update_date == self._TODAY

    @pytest.mark.asyncio
    async def test_misfire_other_jobs_still_run_when_daily_watermark_is_today(self):
        """F04：日更已成功（水位=今天）时，concept/review/nightly 仍各自补跑，不被水位短路。"""
        svc = self._svc()
        svc._persist_run_date_db = AsyncMock()
        svc._last_update_date = self._TODAY  # 日更已完成
        svc._last_concept_sync_date = None
        nightly = AsyncMock()
        review = AsyncMock()
        svc.register_job("nightly_prediction", nightly)
        svc.register_job("review_backfill", review)
        mgr = self._task_manager()
        dp = self._processor([date(2024, 6, 13), date(2024, 6, 14), date(2024, 6, 15)])
        with (
            patch("services.task_manager.ConfigHandler.get_max_concurrent_tasks", return_value=5),
            patch("data.data_processor.DataProcessor", return_value=dp),
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
            self._TaskObserver(mgr) as obs,
        ):
            mock_ch.get_setting.return_value = None
            mock_ch.is_auto_update_enabled.return_value = True
            mock_ch.is_concept_schedule_enabled.return_value = True

            # daily_update misfire：区间 [today+1, today] 为空 → 不提交（任务本应已成功）
            svc._on_job_missed(self._missed_event("daily_update"))
            await asyncio.gather(*list(svc._catchup_tasks))
            assert obs.seen("daily_sync_catchup") is False
            assert dp.trade_calendar.get_trade_dates.await_count == 0

            # 概念同步：独立幂等水位 → 仍提交并完成
            svc._on_job_missed(self._missed_event("concept_sync_daily_refresh"))
            await asyncio.gather(*list(svc._catchup_tasks))
            concept_task = await obs.wait_terminal("concept_sync")
            assert concept_task.status == TaskStatus.COMPLETED
            assert svc._last_concept_sync_date == self._TODAY

            # 回填/夜间预测：注册 job 入口均被真实调用（不等同于仅行情补偿）
            svc._on_job_missed(self._missed_event("review_backfill"))
            svc._on_job_missed(self._missed_event("nightly_prediction"))
            await asyncio.gather(*list(svc._catchup_tasks))
            review.assert_awaited_once_with(svc)
            nightly.assert_awaited_once_with(svc)

    # ---- e) 结果语义入口 ----
    @pytest.mark.asyncio
    @pytest.mark.parametrize("incomplete", [True, False])
    async def test_daily_update_result_maps_to_terminal_status(self, incomplete):
        """F03：入口提交 → 真实 runner——不完整 FAILED；合法成功 COMPLETED（不伪成功）。"""
        svc = self._svc()
        svc._persist_run_date_db = AsyncMock()
        mgr = self._task_manager()
        daily_result = (
            SyncResult(failed_critical_tables=["daily_quotes"])
            if incomplete
            else SyncResult(days_processed=1, rows_written=42)
        )
        dp = self._processor([date(2024, 6, 14)], daily_result=daily_result)
        with (
            patch("services.task_manager.ConfigHandler.get_max_concurrent_tasks", return_value=5),
            patch("data.data_processor.DataProcessor", return_value=dp),
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
            self._TaskObserver(mgr) as obs,
        ):
            mock_ch.get_setting.return_value = None
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            task = await obs.wait_terminal("daily_sync")

        assert task is not None
        if incomplete:
            assert task.status == TaskStatus.FAILED
            assert task.error == "task_incomplete"
            assert isinstance(task.description, Message)
            assert task.description.key == "sched_daily_incomplete"
            assert task.progress != 1.0  # 不得伪设完成进度
            assert svc._last_update_date is None  # 水位不推进
            svc._persist_run_date_db.assert_not_awaited()
        else:
            assert task.status == TaskStatus.COMPLETED
            assert task.progress == 1.0
            assert isinstance(task.description, Message)
            assert task.description.params == {"days": 1, "rows": 42}
            assert svc._last_update_date == self._TODAY
            svc._persist_run_date_db.assert_awaited_once_with(
                "sched_last_daily_update",
                "scheduler_last_daily_update",
                self._TODAY,
            )

    @pytest.mark.asyncio
    async def test_daily_update_cancelled_result_maps_to_cancelled_terminal(self):
        """D02/C14：日更结果整体标 cancelled 且正常返回 → 真实 runner 映射 CANCELLED 终态
        （既不 COMPLETED 也不 FAILED），不推进水位、不落盘。"""
        svc = self._svc()
        svc._persist_run_date_db = AsyncMock()
        mgr = self._task_manager()
        dp = self._processor([date(2024, 6, 14)], daily_result=SyncResult(status=SyncStatus.CANCELLED.value))
        with (
            patch("services.task_manager.ConfigHandler.get_max_concurrent_tasks", return_value=5),
            patch("data.data_processor.DataProcessor", return_value=dp),
            patch("utils.scheduler_service.ConfigHandler") as mock_ch,
            patch("utils.scheduler_service.get_now", return_value=self._NOW),
            self._TaskObserver(mgr) as obs,
        ):
            mock_ch.get_setting.return_value = None
            mock_ch.is_auto_update_enabled.return_value = True
            await svc._run_daily_update()
            task = await obs.wait_terminal("daily_sync")

        assert task.status == TaskStatus.CANCELLED
        assert isinstance(task.description, Message)
        assert task.description.key == "task_cancelled_desc"
        assert task.progress != 1.0  # 不得伪设完成进度
        assert svc._last_update_date is None  # 水位不推进
        svc._persist_run_date_db.assert_not_awaited()


class TestCatchupCancelWatermarkBoundary:
    """C14 负例（§6.4 业务定向包）：第一批已提交且合法 checkpoint 已推进后，第二批
    协作取消或真实取消异常时——已提交进度不回退、未完成部分不越洞推进完成水位、
    不标整轮成功（真实异常仍传播，R2 不吞没）。

    修复前缺陷：协作取消（update_progress 返回 False）与真实 CancelledError 均在
    批次循环内直接 raise，循环后的连续成功水位推进被跳过——已成功批次进度回退，
    下轮全量重做。
    """

    _D1 = date(2026, 1, 1)
    _D2 = date(2026, 1, 2)
    _D3 = date(2026, 1, 3)

    def _setup(self, monkeypatch: pytest.MonkeyPatch, *, update_progress, sync_behavior):
        """装配 _catchup_logic 的替身环境。

        Args:
            update_progress: callable(task_id, ratio, msg) -> bool（进度上报语义）。
            sync_behavior: callable(date) -> SyncResult | BaseException（可编程行为）。
        """
        svc = _make_svc()
        svc._mark_daily_update_done_db = AsyncMock()
        svc._record_catchup_failure = MagicMock()

        synced: list[date] = []
        mock_dp = MagicMock()

        async def _sync(trade_date=None, sync_result=None, **_kwargs):
            assert trade_date is not None
            synced.append(trade_date)
            result = sync_behavior(trade_date)
            if isinstance(result, BaseException):
                raise result
            return result

        mock_dp.sync_daily_market_snapshot = AsyncMock(side_effect=_sync)

        mock_tm = MagicMock()
        mock_tm.update_progress = MagicMock(side_effect=update_progress)
        monkeypatch.setattr("services.task_manager.TaskManager", lambda: mock_tm)
        monkeypatch.setattr("data.data_processor.DataProcessor", lambda: mock_dp)
        monkeypatch.setattr(
            "utils.scheduler_service.ConfigHandler.is_auto_update_enabled",
            staticmethod(lambda: True),
        )
        return svc, synced

    async def test_cooperative_cancel_advances_only_contiguous_watermark(self, monkeypatch):
        """协作取消：d1 成功、d2 进度上报被拒（任务已取消）→ CancelledError 传播，
        水位只推进到 d1（已提交进度不回退、不越洞到未完成批次）、不记补偿失败。"""
        accepted = {"n": 0}

        def _update_progress(_tid, _ratio, _msg):
            accepted["n"] += 1
            return accepted["n"] <= 1  # 仅 d1 的上报被接受，d2 起被拒（任务已取消）

        def _sync_behavior(_d):
            return SyncResult()  # 已尝试批次全部成功（is_complete=True）

        svc, synced = self._setup(monkeypatch, update_progress=_update_progress, sync_behavior=_sync_behavior)

        with pytest.raises(asyncio.CancelledError):
            await svc._catchup_logic("task-1", [self._D1, self._D2, self._D3])

        assert synced == [self._D1]  # d1 已提交；d2 协作取消后不再外发
        # 已提交批次水位收敛到连续成功末端 d1（不回退、不越洞）
        svc._mark_daily_update_done_db.assert_awaited_once_with(self._D1.strftime("%Y%m%d"))
        svc._record_catchup_failure.assert_not_called()  # 真实取消不记录补偿失败退避

    async def test_real_cancelled_error_propagates_and_keeps_contiguous_watermark(self, monkeypatch):
        """真实取消异常（R2）：d2 同步抛 CancelledError → 原样传播，水位只到 d1。"""

        def _sync_behavior(d):
            if d == self._D2:
                return asyncio.CancelledError("upstream cancelled")
            return SyncResult()

        svc, synced = self._setup(monkeypatch, update_progress=lambda *_a: True, sync_behavior=_sync_behavior)

        with pytest.raises(asyncio.CancelledError):
            await svc._catchup_logic("task-1", [self._D1, self._D2, self._D3])

        assert synced == [self._D1, self._D2]  # d2 已尝试（真实取消发生在同步内）
        svc._mark_daily_update_done_db.assert_awaited_once_with(self._D1.strftime("%Y%m%d"))
        svc._record_catchup_failure.assert_not_called()

    async def test_failure_path_watermark_not_across_failed_day_regression(self, monkeypatch):
        """不越洞回归：d2 同步失败（非取消）→ 水位停在 d1，任务映射 TaskIncompleteError。"""

        def _sync_behavior(d):
            if d == self._D2:
                return RuntimeError("api down")
            return SyncResult()

        svc, synced = self._setup(monkeypatch, update_progress=lambda *_a: True, sync_behavior=_sync_behavior)

        with pytest.raises(TaskIncompleteError) as exc_info:
            await svc._catchup_logic("task-1", [self._D1, self._D2, self._D3])

        # 强断言：未完成原因逐字入账（失败日 + 关键表清单），不伪成功
        assert exc_info.value.reason is not None
        assert "failed_days=['20260102']" in exc_info.value.reason
        assert "failed_critical_tables=[]" in exc_info.value.reason
        assert synced == [self._D1, self._D2, self._D3]  # 失败日不中断整批（逐日记账）
        svc._mark_daily_update_done_db.assert_awaited_once_with(self._D1.strftime("%Y%m%d"))
        # 失败退避照常记录，且原因与 TaskIncompleteError 一致（强断言参数内容）
        svc._record_catchup_failure.assert_called_once_with(reason=exc_info.value.reason)


class TestSchedulerShutdownAdmissionGate:
    """D03-001: 停机准入——停触发后取消并 drain misfire 补跑，拒绝迟到 callback。"""

    @staticmethod
    def _misfire_event(job_id: str = "daily_update") -> MagicMock:
        event = MagicMock()
        event.job_id = job_id
        event.scheduled_run_time = datetime(2024, 6, 15, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        return event

    @pytest.mark.asyncio
    async def test_stop_async_cancels_drains_and_rejects_late_misfire(self):
        """停触发后取消在途补跑并 drain；停机后到达的 misfire 不再投递。"""
        svc = _make_svc()
        svc.scheduler = MagicMock()
        svc.scheduler.timezone = ZoneInfo("Asia/Shanghai")
        svc.scheduler.running = True
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _blocked_catchup(**_kwargs):
            entered.set()
            await release.wait()

        svc._catch_up_missed_updates = AsyncMock(side_effect=_blocked_catchup)
        svc._on_job_missed(self._misfire_event())
        await entered.wait()
        assert len(svc._catchup_tasks) == 1

        await svc.stop_async(drain_timeout=1.0)

        assert svc._catchup_tasks == set(), "取消后必须 drain 至集合清空"
        svc.scheduler.shutdown.assert_called_once_with(wait=False)
        assert svc._accepting_misfire is False
        # 停机后到达的 misfire 回调不得再投递补跑
        svc._on_job_missed(self._misfire_event())
        assert svc._catchup_tasks == set()
        assert svc._catch_up_missed_updates.await_count == 1
        release.set()
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_stale_generation_callback_is_dropped(self):
        """重启语义：旧代际已创建、尚未启动的补跑协程被守卫拒绝且不执行。"""
        svc = _make_svc()
        svc._catch_up_missed_updates = AsyncMock()
        stale_coro = svc._catch_up_missed_updates(include_today=True, bypass_backoff=True)
        await svc._run_misfire_guarded(stale_coro, svc._run_generation - 1)
        svc._catch_up_missed_updates.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stop_during_calendar_wait_never_submits_business_task(self):
        """交易日历 await 阻塞期间停机：再释放不得调用业务 factory / 产生新活动任务 / 写库。

        复现路径：misfire 补跑在 ``get_trade_dates`` 上等待 → 停机取消并 drain →
        释放日历 Event。补跑任务不得越过取消继续 ``submit_task``，水位也不得被推进。
        """
        svc = _make_svc()
        svc.scheduler = MagicMock()
        svc.scheduler.timezone = ZoneInfo("Asia/Shanghai")
        svc.scheduler.running = True
        svc._last_update_date = "20240610"
        calendar_entered = asyncio.Event()
        calendar_release = asyncio.Event()

        async def _blocked_trade_dates(**_kwargs):
            calendar_entered.set()
            await calendar_release.wait()
            return [date(2024, 6, 11)]

        mock_dp = MagicMock()
        mock_dp.trade_calendar.get_trade_dates = AsyncMock(side_effect=_blocked_trade_dates)
        mock_tm = MagicMock()
        with (
            patch("utils.scheduler_service.ConfigHandler.is_auto_update_enabled", return_value=True),
            patch("data.data_processor.DataProcessor", return_value=mock_dp),
            patch("services.task_manager.TaskManager", return_value=mock_tm),
            patch("utils.scheduler_service.get_now", return_value=datetime(2024, 6, 15, 18, 0, 0)),
        ):
            svc._on_job_missed(self._misfire_event())
            await calendar_entered.wait()
            await svc.stop_async(drain_timeout=1.0)
            calendar_release.set()
            await asyncio.sleep(0.05)

        mock_tm.submit_task.assert_not_called()
        assert svc._catchup_tasks == set()
        assert svc._last_update_date == "20240610", "取消路径不得推进幂等水位"
