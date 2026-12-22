"""D01-08：SchedulerService 停机幂等与「停机后紧接重启」安全（真实 ``AsyncIOScheduler``）。

根因：APScheduler 3.11 的 ``AsyncIOScheduler.shutdown(wait=False)`` 经
``call_soon_threadsafe`` 延后执行 ``_shutdown``，同步返回时 ``running`` 仍为 ``True``：

- 同一 tick 二次 ``stop()`` → 排队第二次 ``_shutdown`` → 回调内抛未捕获
  ``SchedulerNotRunningError``；
- 紧接 ``start()`` 因 ``running`` 仍为 ``True`` 提前返回 → 重启被排队 ``_shutdown`` 反杀。

本文件以**真实**调度器（非 mock）断言：停机落位后 ``running is False``、重复停机不抛错、
``stop()`` 紧接 ``start()`` 不被反杀，且全过程事件循环无未捕获异常。
"""

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import MagicMock

import pytest

from utils.scheduler_service import SchedulerService

pytestmark = pytest.mark.unit


async def _dummy_job(_svc: object) -> None:
    """满足 ``_REQUIRED_JOBS`` 装配校验的占位 job（本文件不验证业务调度内容）。"""
    return None


async def _loop_ticks(times: int = 3) -> None:
    """让出事件循环若干轮，等待 ``call_soon_threadsafe`` 排队的 ``_shutdown`` 落位。

    排入就绪队列的回调先于本协程的下一轮恢复执行，因此至少一轮即可落位；多轮用于
    容忍 date 触发器派发的 ``load_db_state`` 等一次性任务。
    """
    for _ in range(times):
        await asyncio.sleep(0)


@pytest.fixture
async def scheduler_service(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SchedulerService]:
    """真实 ``AsyncIOScheduler`` 的 ``SchedulerService``（仅配置读取用替身，调度器本身真实）。

    业务 job 只注册必需的 ``nightly_prediction``；``load_db_state`` 为启动即触发的 date
    任务，测试无 DB，预先标记已加载以避免多余异步任务。
    """
    mock_config = MagicMock()
    mock_config.get_setting.return_value = None
    mock_config.get_auto_update_time.return_value = "16:30"
    mock_config.is_auto_update_enabled.return_value = True
    mock_config.get_concept_schedule_time.return_value = "10:00"
    mock_config.is_concept_schedule_enabled.return_value = False
    mock_config.get_nightly_prediction_time.return_value = "20:30"
    monkeypatch.setattr("utils.scheduler_service.ConfigHandler", mock_config)

    service = SchedulerService()
    service.register_job("nightly_prediction", _dummy_job)
    service._db_state_loaded = True

    try:
        yield service
    finally:
        if service.scheduler.running:
            service.stop()
        await _loop_ticks()


@pytest.fixture
async def uncaught_loop_exceptions() -> AsyncIterator[list[BaseException | None]]:
    """收集事件循环未捕获异常（回调内抛出的 ``SchedulerNotRunningError`` 会进入此处）。"""
    collected: list[BaseException | None] = []
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: collected.append(ctx.get("exception")))
    try:
        yield collected
    finally:
        loop.set_exception_handler(previous_handler)


class TestSchedulerShutdownIdempotent:
    """D01-08：重复停机幂等 + 停机落位 + 重启不被排队 ``_shutdown`` 反杀。"""

    async def test_stop_then_stop_async_leaves_scheduler_not_running(
        self,
        scheduler_service: SchedulerService,
        uncaught_loop_exceptions: list[BaseException | None],
    ) -> None:
        """``stop()`` 紧接 ``stop_async()``：落位后 ``running is False``，无未捕获异常。"""
        service = scheduler_service
        service.start()
        assert service.scheduler.running is True

        service.stop()
        await service.stop_async()

        assert service.scheduler.running is False
        assert service._shutdown_pending is False
        assert uncaught_loop_exceptions == []

    async def test_consecutive_stop_calls_do_not_queue_second_shutdown(
        self,
        scheduler_service: SchedulerService,
        uncaught_loop_exceptions: list[BaseException | None],
    ) -> None:
        """连续 ``stop()``（落位前 + 落位后）不再排队第二次 ``_shutdown``，也不抛错。"""
        service = scheduler_service
        service.start()

        service.stop()
        service.stop()  # 落位前的第二次调用：幂等守卫必须拦截
        await _loop_ticks()
        assert service.scheduler.running is False

        service.stop()  # 已停机后的再次调用
        await service.stop_async()

        assert service.scheduler.running is False
        assert uncaught_loop_exceptions == []

    async def test_stop_async_after_shutdown_landed_is_idempotent(
        self,
        scheduler_service: SchedulerService,
        uncaught_loop_exceptions: list[BaseException | None],
    ) -> None:
        """``_shutdown`` 已落位后再走 ``stop_async`` 仍幂等（不重复 drain / 不抛错）。"""
        service = scheduler_service
        service.start()
        service.stop()
        await _loop_ticks()
        assert service.scheduler.running is False

        await service.stop_async()

        assert service.scheduler.running is False
        assert uncaught_loop_exceptions == []

    async def test_start_immediately_after_stop_is_not_killed_by_queued_shutdown(
        self,
        scheduler_service: SchedulerService,
        uncaught_loop_exceptions: list[BaseException | None],
    ) -> None:
        """``stop()`` 后同 tick ``start()``：换用新实例启动，不被排队 ``_shutdown`` 反杀。"""
        service = scheduler_service
        service.start()
        stopped_scheduler = service.scheduler
        assert stopped_scheduler.running is True

        service.stop()
        # 同步返回时 ``_shutdown`` 尚未落位（APScheduler 固有语义，正是缺陷触发窗口）。
        assert stopped_scheduler.running is True

        service.start()

        replacement = service.scheduler
        assert replacement is not stopped_scheduler, "落位未完成时必须换用新调度器实例重启"
        assert replacement.running is True
        assert replacement.get_job("daily_update") is not None, "新实例必须完成业务 job 调度"
        assert len(replacement._listeners) == 2, "新实例必须重新注册 misfire/error listener"

        await _loop_ticks()

        assert stopped_scheduler.running is False, "旧实例应由其排队 _shutdown 关停"
        assert service.scheduler.running is True, "新实例不得被旧实例的 _shutdown 反杀"
        assert uncaught_loop_exceptions == []

    async def test_start_after_shutdown_landed_reuses_instance_and_can_stop_again(
        self,
        scheduler_service: SchedulerService,
        uncaught_loop_exceptions: list[BaseException | None],
    ) -> None:
        """``_shutdown`` 已落位后 ``start()`` 复用原实例，且后续停机仍是真实停机。"""
        service = scheduler_service
        service.start()
        original = service.scheduler
        service.stop()
        await _loop_ticks()
        assert original.running is False

        service.start()

        assert service.scheduler is original
        assert service.scheduler.running is True
        assert service._shutdown_pending is False, "重新启动后不得残留 pending 标记"

        await service.stop_async()
        assert service.scheduler.running is False, "重启后停机不得退化为空操作"
        assert uncaught_loop_exceptions == []
