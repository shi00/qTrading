"""Tests for SchedulerService singleton management."""

import datetime
import typing
from unittest.mock import MagicMock

import pandas as pd
import pytest

from core.i18n import I18n
from services.scheduled_jobs.nightly_prediction import build_nightly_prediction_job

pytestmark = pytest.mark.integration


class TestSchedulerServiceSingleton:
    """Tests for SchedulerService singleton pattern and reset behavior.

    P2-2 fix: 直接构造真实 SchedulerService，调用生产 _reset_singleton()，
    而非测试内重新定义的 MockSchedulerService。
    """

    def _make_real_instance(self):
        """创建真实 SchedulerService 实例（绕过 __init__ 避免创建 AsyncIOScheduler）。"""
        from utils.scheduler_service import SchedulerService

        SchedulerService._reset_singleton()
        instance = SchedulerService.__new__(SchedulerService)
        SchedulerService._instance = instance
        SchedulerService._initialized = True
        return SchedulerService, instance

    def test_scheduler_has_reset_singleton(self):
        """Test that SchedulerService has _reset_singleton method."""
        from utils.scheduler_service import SchedulerService

        assert hasattr(SchedulerService, "_reset_singleton")
        assert hasattr(SchedulerService, "_lock")

    def test_scheduler_singleton_reset_clears_instance(self):
        """Test that _reset_singleton clears the singleton instance."""
        SchedulerService, instance = self._make_real_instance()

        SchedulerService._reset_singleton()
        assert SchedulerService._instance is None
        assert SchedulerService._initialized is False

    @pytest.mark.asyncio
    async def test_scheduler_singleton_reset_shuts_down_running_scheduler(self):
        """Test that _reset_singleton properly shuts down running scheduler to prevent ghost threads."""
        SchedulerService, instance = self._make_real_instance()

        mock_scheduler = MagicMock()
        mock_scheduler.running = True
        instance.scheduler = mock_scheduler

        SchedulerService._reset_singleton()

        mock_scheduler.shutdown.assert_called_once_with(wait=False)
        assert SchedulerService._instance is None
        assert SchedulerService._initialized is False

    @pytest.mark.asyncio
    async def test_scheduler_singleton_reset_handles_non_running_scheduler(self):
        """Test that _reset_singleton handles non-running scheduler gracefully."""
        SchedulerService, instance = self._make_real_instance()

        mock_scheduler = MagicMock()
        mock_scheduler.running = False
        instance.scheduler = mock_scheduler

        SchedulerService._reset_singleton()

        mock_scheduler.shutdown.assert_not_called()
        assert SchedulerService._instance is None
        assert SchedulerService._initialized is False

    @pytest.mark.asyncio
    async def test_scheduler_singleton_reset_handles_shutdown_exception(self):
        """Test that _reset_singleton handles shutdown exceptions gracefully."""
        SchedulerService, instance = self._make_real_instance()

        mock_scheduler = MagicMock()
        mock_scheduler.running = True
        mock_scheduler.shutdown.side_effect = RuntimeError("Shutdown failed")
        instance.scheduler = mock_scheduler

        SchedulerService._reset_singleton()

        assert SchedulerService._instance is None
        assert SchedulerService._initialized is False

    @pytest.fixture(autouse=True)
    def _cleanup_singleton(self):
        """确保每个测试后重置 SchedulerService 单例。"""
        yield
        from utils.scheduler_service import SchedulerService

        SchedulerService._reset_singleton()


@pytest.mark.asyncio
async def test_daily_update_logic_handles_dataframe_result_without_bool_error(
    monkeypatch,
):
    """_daily_update_logic should not evaluate DataFrame in boolean context."""
    import services.task_manager as tm_mod
    import utils.scheduler_service as sched_mod

    sched_mod.SchedulerService._reset_singleton()
    service = sched_mod.SchedulerService()
    service._last_update_date = None

    fake_now = datetime.datetime(2026, 4, 23, 16, 30, 0)
    monkeypatch.setattr(sched_mod, "get_now", lambda: fake_now)
    monkeypatch.setattr(sched_mod.ConfigHandler, "is_auto_update_enabled", staticmethod(lambda: True))

    class _FakeTradeCalendar:
        async def is_trading_day(self, _today):
            return True

    class _FakeProcessor:
        def __init__(self):
            self.trade_calendar = _FakeTradeCalendar()

        async def run_daily_update(self, progress_callback=None):
            if progress_callback:
                progress_callback(1, 2, "half")
                progress_callback(2, 2, "done")
            return pd.DataFrame([{"ts_code": "000001.SZ"}, {"ts_code": "000002.SZ"}])

    monkeypatch.setattr("data.data_processor.DataProcessor", _FakeProcessor)

    holder: dict[str, typing.Any] = {"factory": None}

    class _FakeTaskManager:
        def update_progress(self, *_args, **_kwargs):
            return None

        def submit_task(self, **kwargs):
            holder["factory"] = kwargs.get("coroutine_factory")

    monkeypatch.setattr(tm_mod, "TaskManager", _FakeTaskManager)

    await service._run_daily_update()
    factory = holder["factory"]
    # D11-F03: DataFrame fallback 无 is_complete → 结果无法判定，映射 FAILED 而非伪成功，
    # 同时证明实现未对 DataFrame 求布尔值（否则抛 ValueError 而非 TaskIncompleteError）。
    with pytest.raises(tm_mod.TaskIncompleteError) as exc_info:
        await factory("task-id")
    assert exc_info.value.reason == "is_complete=False; failed_critical_tables=[]"


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_identity", [None, "stock_batch_" + "c" * 32])
async def test_nightly_prediction_passes_trade_date_to_save_results(monkeypatch, batch_identity):
    """夜间预测任务应将 context.trade_date 透传到 save_results。

    F34/AC23：AI 批次已预存身份（``stock_batch_<32 hex>``，44 字符）时原样复用为
    run_id（与账本费用链同源）；无身份时回退 16 字符唯一 id。
    """
    import utils.scheduler_service as sched_mod

    sched_mod.SchedulerService._reset_singleton()
    service = sched_mod.SchedulerService()
    service._last_pred_date = None
    # D7-3/MINOR-01: 夜间预测以「当日同步完整成功」为前置条件（_last_update_date == today_str），
    # 与下方 fake_now 同源，否则 job 被前置检查跳过、任务不会提交。
    service._last_update_date = "20260423"

    fake_now = datetime.datetime(2026, 4, 23, 20, 30, 0)
    monkeypatch.setattr(sched_mod, "get_now", lambda: fake_now)
    # _run_nightly_prediction 位于 services.scheduled_jobs.nightly_prediction，使用该模块自身
    # import 的 get_now；仅 patch sched_mod.get_now 不生效（today_str 会退化为真实日期）。
    monkeypatch.setattr("services.scheduled_jobs.nightly_prediction.get_now", lambda: fake_now)
    monkeypatch.setattr(sched_mod.ConfigHandler, "is_auto_update_enabled", staticmethod(lambda: True))
    monkeypatch.setattr(
        I18n,
        "get",
        staticmethod(lambda key, **kwargs: f"{key}:{kwargs.get('count', kwargs.get('date', ''))}"),
    )

    holder: dict[str, typing.Any] = {"factory": None, "saved": None, "unique_key": None}

    class _FakeTradeCalendar:
        async def is_trading_day(self, _today):
            return True

    class _FakeProcessor:
        def __init__(self):
            self.trade_calendar = _FakeTradeCalendar()

        async def init_data(self):
            return None

        async def prepare_market_data(self):
            return None

        async def get_strategy_data(self):
            return {
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20260423"]}),
                "trade_date": "20260423",
            }

    class _FakeReviewManager:
        async def save_results(
            self,
            strategy_name,
            result_df,
            trade_date=None,
            run_id=None,
            params_snapshot=None,
            exec_warnings=None,
        ):
            holder["saved"] = (strategy_name, trade_date, run_id, result_df.copy())
            # D4-C1: save_results 返回实际写入条数；测试 stub 模拟 1 条写入。
            return len(result_df)

    class _FakeTaskManager:
        def is_unique_key_active(self, _unique_key):
            return False

        def update_progress(self, *_args, **_kwargs):
            return None

        def submit_task(self, **kwargs):
            holder["factory"] = kwargs.get("coroutine_factory")
            holder["unique_key"] = kwargs.get("unique_key")

    class _FakeStrategy:
        async def filter(self, context):
            assert context["trade_date"] == "20260423"
            if batch_identity is not None:
                context["_ai_operation_id"] = batch_identity
            return pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"]})

    monkeypatch.setattr("services.scheduled_jobs.nightly_prediction.DataProcessor", _FakeProcessor)
    monkeypatch.setattr("services.scheduled_jobs.nightly_prediction.ReviewManager", _FakeReviewManager)
    monkeypatch.setattr("services.scheduled_jobs.nightly_prediction.TaskManager", _FakeTaskManager)

    async def _ai_runner(context):
        strategy = _FakeStrategy()
        return await strategy.filter(context)

    # review01-A2-1: 夜间预测业务编排已下沉；经 register_job 注入 runner（依赖倒置）
    service.register_job("nightly_prediction", build_nightly_prediction_job(_ai_runner))
    await service._run_nightly_prediction()
    assert holder["factory"] is not None
    assert holder["unique_key"] == "nightly_prediction", "nightly_prediction should have unique_key for deduplication"

    msg = await holder["factory"]("task-id")
    assert msg == "sched_pred_done_found:1"
    assert holder["saved"] is not None
    assert holder["saved"][0] == "strategy_ai_nightly_name"
    assert holder["saved"][1] == "20260423"
    assert holder["saved"][2] is not None, "save_results should receive a non-None run_id"
    if batch_identity is None:
        assert len(holder["saved"][2]) == 16, f"fallback run_id should be 16 chars, got {len(holder['saved'][2])}"
    else:
        assert holder["saved"][2] == batch_identity, "batch identity must pass through unchanged"


@pytest.mark.asyncio
async def test_nightly_prediction_raises_when_trade_date_missing(monkeypatch):
    """夜间预测任务在缺少 context.trade_date 时应拒绝保存。"""
    import utils.scheduler_service as sched_mod

    sched_mod.SchedulerService._reset_singleton()
    service = sched_mod.SchedulerService()
    service._last_pred_date = None
    # D7-3/MINOR-01: 夜间预测以「当日同步完整成功」为前置条件（_last_update_date == today_str），
    # 与下方 fake_now 同源，否则 job 被前置检查跳过、任务不会提交。
    service._last_update_date = "20260423"

    fake_now = datetime.datetime(2026, 4, 23, 20, 30, 0)
    monkeypatch.setattr(sched_mod, "get_now", lambda: fake_now)
    # _run_nightly_prediction 位于 services.scheduled_jobs.nightly_prediction，使用该模块自身
    # import 的 get_now；仅 patch sched_mod.get_now 不生效（today_str 会退化为真实日期）。
    monkeypatch.setattr("services.scheduled_jobs.nightly_prediction.get_now", lambda: fake_now)
    monkeypatch.setattr(sched_mod.ConfigHandler, "is_auto_update_enabled", staticmethod(lambda: True))
    monkeypatch.setattr(
        I18n,
        "get",
        staticmethod(lambda key, **kwargs: f"{key}:{kwargs.get('count', kwargs.get('date', ''))}"),
    )

    holder: dict[str, typing.Any] = {
        "factory": None,
        "save_called": False,
        "unique_key": None,
    }

    class _FakeTradeCalendar:
        async def is_trading_day(self, _today):
            return True

    class _FakeProcessor:
        def __init__(self):
            self.trade_calendar = _FakeTradeCalendar()

        async def init_data(self):
            return None

        async def prepare_market_data(self):
            return None

        async def get_strategy_data(self):
            return {"screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]})}

    class _FakeReviewManager:
        async def save_results(
            self,
            strategy_name,
            result_df,
            trade_date=None,
            run_id=None,
            params_snapshot=None,
            exec_warnings=None,
        ):
            holder["save_called"] = True

    class _FakeTaskManager:
        def is_unique_key_active(self, _unique_key):
            return False

        def update_progress(self, *_args, **_kwargs):
            return None

        def submit_task(self, **kwargs):
            holder["factory"] = kwargs.get("coroutine_factory")
            holder["unique_key"] = kwargs.get("unique_key")

    class _FakeStrategy:
        async def filter(self, context):
            return pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"]})

    monkeypatch.setattr("services.scheduled_jobs.nightly_prediction.DataProcessor", _FakeProcessor)
    monkeypatch.setattr("services.scheduled_jobs.nightly_prediction.ReviewManager", _FakeReviewManager)
    monkeypatch.setattr("services.scheduled_jobs.nightly_prediction.TaskManager", _FakeTaskManager)

    async def _ai_runner(context):
        strategy = _FakeStrategy()
        return await strategy.filter(context)

    # review01-A2-1: 夜间预测业务编排已下沉；经 register_job 注入 runner（依赖倒置）
    service.register_job("nightly_prediction", build_nightly_prediction_job(_ai_runner))
    await service._run_nightly_prediction()
    assert holder["factory"] is not None
    assert holder["unique_key"] == "nightly_prediction", "nightly_prediction should have unique_key for deduplication"

    with pytest.raises(RuntimeError, match="missing trade_date"):
        await holder["factory"]("task-id")
    assert holder["save_called"] is False


@pytest.mark.asyncio
async def test_catch_up_skips_without_consuming_mark_when_instance_in_flight(monkeypatch):
    """D8-05: 同名任务在途时，看门狗跳过补偿且不消耗当日补偿标记。"""
    import services.scheduled_jobs.nightly_prediction as np_mod
    import utils.scheduler_service as sched_mod

    sched_mod.SchedulerService._reset_singleton()
    service = sched_mod.SchedulerService()
    service._last_update_date = "20260423"
    service._last_pred_date = None
    service._nightly_catchup_triggered_date = None

    fake_now = datetime.datetime(2026, 4, 23, 21, 0, 0)
    monkeypatch.setattr(sched_mod, "get_now", lambda: fake_now)
    monkeypatch.setattr(sched_mod.ConfigHandler, "is_auto_update_enabled", staticmethod(lambda: True))

    submitted: list[dict[str, typing.Any]] = []

    class _InFlightTaskManager:
        def is_unique_key_active(self, unique_key):
            return unique_key == "nightly_prediction"

        def update_progress(self, *_args, **_kwargs):
            return None

        def submit_task(self, **kwargs):
            submitted.append(kwargs)
            return "task-id"

    monkeypatch.setattr(np_mod, "TaskManager", _InFlightTaskManager)

    async def _runner(_context):
        raise AssertionError("paid runner must not run when the same task is in flight")

    service.register_job("nightly_prediction", build_nightly_prediction_job(_runner))
    await service._catch_up_nightly_prediction()

    assert submitted == [], "in-flight instance must not be submitted again"
    assert service._nightly_catchup_triggered_date is None, "in-flight skip must not consume the daily catch-up mark"


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted_task_id, should_mark", [("task-id", True), (None, False)])
async def test_catch_up_marks_only_after_task_accepted(monkeypatch, accepted_task_id, should_mark):
    """D8-05: 补偿机会仅在 TaskManager 正式接纳（返回非 None task_id）后置位。"""
    import services.scheduled_jobs.nightly_prediction as np_mod
    import utils.scheduler_service as sched_mod

    sched_mod.SchedulerService._reset_singleton()
    service = sched_mod.SchedulerService()
    service._last_update_date = "20260423"
    service._last_pred_date = None
    service._nightly_catchup_triggered_date = None

    fake_now = datetime.datetime(2026, 4, 23, 21, 0, 0)
    monkeypatch.setattr(sched_mod, "get_now", lambda: fake_now)
    # job 模块使用自身 import 的 get_now，需同步 patch 以免 today_str 退化为真实日期。
    monkeypatch.setattr("services.scheduled_jobs.nightly_prediction.get_now", lambda: fake_now)
    monkeypatch.setattr(sched_mod.ConfigHandler, "is_auto_update_enabled", staticmethod(lambda: True))

    class _FakeTradeCalendar:
        async def is_trading_day(self, _today):
            return True

    class _FakeProcessor:
        def __init__(self):
            self.trade_calendar = _FakeTradeCalendar()

    class _FakeTaskManager:
        def is_unique_key_active(self, _unique_key):
            return False

        def update_progress(self, *_args, **_kwargs):
            return None

        def submit_task(self, **_kwargs):
            return accepted_task_id

    monkeypatch.setattr(np_mod, "TaskManager", _FakeTaskManager)
    monkeypatch.setattr(np_mod, "DataProcessor", _FakeProcessor)

    async def _runner(_context):
        raise AssertionError("compensation coroutine must not run in this test")

    service.register_job("nightly_prediction", build_nightly_prediction_job(_runner))
    await service._catch_up_nightly_prediction()

    expected = "20260423" if should_mark else None
    assert service._nightly_catchup_triggered_date == expected


def test_scheduler_loads_persisted_idempotency_dates(monkeypatch):
    """重建调度器时应从配置恢复最近执行日期。"""
    import utils.scheduler_service as sched_mod

    sched_mod.SchedulerService._reset_singleton()

    values = {
        "scheduler_last_daily_update": "20260428",
        "scheduler_last_nightly_prediction": "20260427",
    }
    monkeypatch.setattr(
        sched_mod.ConfigHandler,
        "get_setting",
        staticmethod(lambda key, default=None: values.get(key, default)),
    )

    service = sched_mod.SchedulerService()

    assert service._last_update_date == "20260428"
    assert service._last_pred_date == "20260427"


def test_scheduler_marks_run_dates_and_persists(monkeypatch):
    """任务完成后应同时更新内存态和持久化配置。"""
    import utils.scheduler_service as sched_mod

    sched_mod.SchedulerService._reset_singleton()
    saved = []
    monkeypatch.setattr(
        sched_mod.ConfigHandler,
        "get_setting",
        staticmethod(lambda key, default=None: default),
    )
    monkeypatch.setattr(
        sched_mod.ConfigHandler,
        "save_config",
        staticmethod(lambda payload: saved.append(payload) or True),
    )

    service = sched_mod.SchedulerService()
    # REVIEW-06 TO-05: config-only 标记方法（_mark_*_done）已随 C-P1-6 迁移移除（DB 为真相源），
    # 此处直接用保留的 _persist_run_date 表达 config 持久化语义。
    service._last_update_date = "20260428"
    service._persist_run_date("scheduler_last_daily_update", "20260428")
    service._last_pred_date = "20260428"
    service._persist_run_date("scheduler_last_nightly_prediction", "20260428")

    assert service._last_update_date == "20260428"
    assert service._last_pred_date == "20260428"
    assert {"scheduler_last_daily_update": "20260428"} in saved
    assert {"scheduler_last_nightly_prediction": "20260428"} in saved
