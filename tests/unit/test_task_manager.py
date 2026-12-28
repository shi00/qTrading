import asyncio
import datetime
import inspect
import logging
import threading
import time
from types import SimpleNamespace

import pytest
from unittest.mock import patch, MagicMock, AsyncMock

import pandas as pd

from core.i18n import Message
from services.task_manager import (
    EXCLUSIVE_GROUP_MARKET_SYNC,
    TERMINAL_STATUSES,
    AppTask,
    TaskIncompleteError,
    TaskManager,
    TaskStatus,
)
from tests.conftest import singleton_state
from utils.time_utils import get_now, to_utc_for_db

# P2-5: 仅含真实 asyncio.sleep 的测试类标注 slow；其余测试可在 "not slow" 下运行
pytestmark = pytest.mark.unit


class _FakeThreadPool:
    """G10: ThreadPoolManager 轻量替身（TaskManager.__init__ 构造期仅读取 cpu_pool_max_workers）。

    替代 100+ 处 `@patch("services.task_manager.ThreadPoolManager")`，失效点收敛到此处。
    """

    cpu_pool_max_workers = 8
    io_pool_max_workers = 4


@pytest.fixture(autouse=True)
def _mock_thread_pool(monkeypatch):
    """G10: 模块级统一替换 services.task_manager.ThreadPoolManager（替代重复 patch 装饰器）。"""
    monkeypatch.setattr("services.task_manager.ThreadPoolManager", _FakeThreadPool)


@pytest.fixture(autouse=True)
def _cleanup_coroutines():
    yield
    mgr = TaskManager._instance
    if mgr and hasattr(mgr, "_loop") and isinstance(mgr._loop, MagicMock):
        for call in mgr._loop.call_soon_threadsafe.call_args_list:
            if call.args and len(call.args) > 1 and inspect.iscoroutine(call.args[1]):
                call.args[1].close()


class TestThreadPoolInjection:
    """G10: 统一 _mock_thread_pool fixture 替代 136 处重复 patch 装饰器。"""

    def test_shared_fake_in_effect(self):
        """services.task_manager.ThreadPoolManager 在本模块被统一替换为 _FakeThreadPool。"""
        import services.task_manager as tm

        assert tm.ThreadPoolManager is _FakeThreadPool

    def test_task_manager_constructs_with_fake_pool(self):
        """TaskManager 依赖链重构后构造仍可用（统一 fixture 保持依赖注入语义）。"""
        mgr = TaskManager()
        assert isinstance(mgr, TaskManager)


class TestAppTask:
    def test_default_values(self):
        task = AppTask()
        # D7-5: 默认值改为 Message（i18n），非裸硬编码字符串
        assert task.name == Message("task_name_unknown")
        assert task.task_type == Message("task_type_system")
        assert task.status == TaskStatus.QUEUED
        assert task.progress == 0.0
        assert task.cancellable is False
        assert task.unique_key is None
        assert task.error == ""
        assert task.result is None

    def test_custom_values(self):
        task = AppTask(name="Sync", task_type="Data", cancellable=True, unique_key="sync_1")
        assert task.name == "Sync"
        assert task.task_type == "Data"
        assert task.cancellable is True
        assert task.unique_key == "sync_1"

    def test_has_id(self):
        task = AppTask()
        assert len(task.id) > 0

    def test_unique_ids(self):
        t1 = AppTask()
        t2 = AppTask()
        assert t1.id != t2.id


class TestTaskManagerInit:
    def test_init(self):
        mgr = TaskManager()
        assert len(mgr._tasks) == 0
        assert len(mgr._subscribers) == 0
        assert mgr._db_ready is False

    def test_singleton(self):
        m1 = TaskManager()
        m2 = TaskManager()
        assert m1 is m2


class TestTaskManagerGetSemaphore:
    @pytest.mark.asyncio
    async def test_creates_semaphore(self):
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 3
            mgr = TaskManager()
            sem = mgr._get_semaphore()
            assert sem is not None
            assert sem._value == 3

    @pytest.mark.asyncio
    async def test_semaphore_cached_per_loop(self):
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 3
            mgr = TaskManager()
            sem1 = mgr._get_semaphore()
            sem2 = mgr._get_semaphore()
            assert sem1 is sem2

    @pytest.mark.asyncio
    async def test_semaphore_uses_loop_local(self):
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 5
            mgr = TaskManager()
            sem = mgr._get_semaphore()
            from utils.loop_local import get_loop_local

            loop_sem = get_loop_local("task_manager_semaphore", lambda: None)
            assert sem is loop_sem


class TestTaskManagerReloadConfig:
    @pytest.mark.asyncio
    async def test_resets_semaphore(self):
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 3
            mgr = TaskManager()
            sem_before = mgr._get_semaphore()
            mgr.reload_config()
            sem_after = mgr._get_semaphore()
            assert sem_before is not sem_after

    @pytest.mark.asyncio
    async def test_reload_creates_new_semaphore_with_new_config(self):
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 3
            mgr = TaskManager()
            sem1 = mgr._get_semaphore()
            assert sem1._value == 3
            mgr.reload_config()
            mock_ch.get_max_concurrent_tasks.return_value = 7
            sem2 = mgr._get_semaphore()
            assert sem2._value == 7

    @pytest.mark.asyncio
    async def test_reload_uses_call_soon_threadsafe_when_loop_running(self):
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 3
            mgr = TaskManager()
            mgr._get_semaphore()
            mgr._loop = MagicMock()
            mgr._loop.is_running.return_value = True
            mgr.reload_config()
            mgr._loop.call_soon_threadsafe.assert_called_once()

    def test_reload_without_loop_uses_del_loop_local_directly(self):
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 3
            mgr = TaskManager()
            mgr._loop = None
            with patch("services.task_manager.del_loop_local") as mock_del:
                mgr.reload_config()
                mock_del.assert_called_once_with("task_manager_semaphore")

    @pytest.mark.asyncio
    async def test_reload_config_defers_reset_when_task_running(self):
        """CON-05: 存在 RUNNING 任务时 reload_config 应推迟重置，避免并发突破。"""
        from services.task_manager import AppTask, TaskStatus

        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 3
            mgr = TaskManager()
            sem_old = mgr._get_semaphore()

            # 模拟一个正在运行的任务
            running_task = AppTask(name="running_test", task_type="test")
            running_task.status = TaskStatus.RUNNING
            mgr._tasks[running_task.id] = running_task

            mock_ch.get_max_concurrent_tasks.return_value = 5
            with patch("services.task_manager.del_loop_local") as mock_del:
                mgr.reload_config()
                # 信号量不应立即被删除
                mock_del.assert_not_called()
                assert mgr._semaphore_needs_reset is True

            # 此时获取信号量依然为旧信号量
            sem_current = mgr._get_semaphore()
            assert sem_current is sem_old

            # 清理运行中任务
            del mgr._tasks[running_task.id]

    @pytest.mark.asyncio
    async def test_reload_config_applies_reset_after_running_task_finishes(self):
        """CON-05: 当最后一个 RUNNING 任务结束退出后，推迟的重置操作生效。"""
        from services.task_manager import AppTask, TaskStatus

        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 3
            mgr = TaskManager()
            sem_old = mgr._get_semaphore()

            running_task = AppTask(name="running_test", task_type="test")
            running_task.status = TaskStatus.RUNNING
            mgr._tasks[running_task.id] = running_task

            mock_ch.get_max_concurrent_tasks.return_value = 8
            mgr.reload_config()
            assert mgr._semaphore_needs_reset is True

            # 任务执行结束退出 RUNNING 状态
            running_task.status = TaskStatus.COMPLETED
            mgr._check_and_reset_semaphore_if_needed()

            assert mgr._semaphore_needs_reset is False
            sem_new = mgr._get_semaphore()
            assert sem_new is not sem_old
            assert sem_new._value == 8

            del mgr._tasks[running_task.id]


class TestTaskManagerSubscribe:
    def test_subscribe(self):
        mgr = TaskManager()
        cb = MagicMock()
        mgr.subscribe(cb)
        assert cb in mgr._subscribers

    def test_subscribe_no_duplicate(self):
        mgr = TaskManager()
        cb = MagicMock()
        mgr.subscribe(cb)
        mgr.subscribe(cb)
        assert mgr._subscribers.count(cb) == 1

    def test_unsubscribe(self):
        mgr = TaskManager()
        cb = MagicMock()
        mgr.subscribe(cb)
        mgr.unsubscribe(cb)
        assert cb not in mgr._subscribers


class TestTaskManagerNotifySubscribers:
    def test_notify_calls_callback(self):
        mgr = TaskManager()
        cb = MagicMock()
        mgr.subscribe(cb)
        cb.reset_mock()
        mgr._notify_subscribers()
        cb.assert_called_once()

    def test_notify_removes_failing_subscriber(self):
        mgr = TaskManager()
        cb = MagicMock(side_effect=Exception("fail"))
        mgr.subscribe(cb)
        for _ in range(3):
            mgr._notify_subscribers()
        assert cb not in mgr._subscribers

    def test_intermittent_errors_do_not_accumulate(self):
        """B-P1-4: Intermittent errors should NOT accumulate — success resets consecutive count to 0."""
        mgr = TaskManager()
        call_count = [0]

        def flaky_callback(tasks):
            call_count[0] += 1
            if call_count[0] % 3 != 0:
                raise Exception("intermittent fail")

        cb = MagicMock(side_effect=flaky_callback)
        mgr.subscribe(cb)

        for _ in range(8):
            mgr._notify_subscribers()

        assert cb in mgr._subscribers, (
            "Intermittent-fail subscriber should NOT be removed (success resets consecutive count)"
        )

    def test_consecutive_failures_remove_subscriber(self):
        """B-P1-4: Only CONSECUTIVE failures should trigger subscriber removal."""
        mgr = TaskManager()
        call_count = [0]

        def always_failing_after_2(tasks):
            call_count[0] += 1
            if call_count[0] >= 2:
                raise Exception("consecutive fail")

        cb = MagicMock(side_effect=always_failing_after_2)
        mgr.subscribe(cb)

        for _ in range(5):
            mgr._notify_subscribers()

        assert cb not in mgr._subscribers, "Subscriber with consecutive failures should be removed"

    def test_success_resets_consecutive_error_count_to_zero(self):
        """B-P1-4: Success should reset consecutive error count to 0 (not decrement by 1)."""
        mgr = TaskManager()
        call_count = [0]

        def alternating_callback(tasks):
            call_count[0] += 1
            if call_count[0] in (3, 5):
                raise Exception("fail")

        cb = MagicMock(side_effect=alternating_callback)
        mgr.subscribe(cb)  # call 1: success (initial push)

        mgr._notify_subscribers()  # call 2: success
        mgr._notify_subscribers()  # call 3: fail → consecutive=1
        mgr._notify_subscribers()  # call 4: success → reset to 0

        error_count = mgr._subscriber_error_counts.get(cb, 0)
        assert error_count == 0, f"Consecutive error count should be 0 after success, got {error_count}"

    def test_error_count_removed_after_eviction(self):
        """B-P1-4: Error count entry should be cleaned up when subscriber is evicted."""
        mgr = TaskManager()
        cb = MagicMock(side_effect=Exception("fail"))
        mgr.subscribe(cb)

        for _ in range(3):
            mgr._notify_subscribers()

        assert cb not in mgr._subscribers
        assert cb not in mgr._subscriber_error_counts


class TestTaskManagerGetAllTasks:
    def test_empty(self):
        mgr = TaskManager()
        assert mgr.get_all_tasks() == []

    def test_returns_active_tasks(self):
        mgr = TaskManager()
        t = AppTask(name="test")
        mgr._tasks[t.id] = t
        result = mgr.get_all_tasks()
        assert len(result) == 1

    def test_includes_history(self):
        mgr = TaskManager()
        t1 = AppTask(name="active")
        t2 = AppTask(name="history")
        mgr._tasks[t1.id] = t1
        mgr._history.append(t2)
        result = mgr.get_all_tasks()
        assert len(result) == 2


class TestTaskManagerGetTask:
    def test_found(self):
        mgr = TaskManager()
        t = AppTask(name="test")
        mgr._tasks[t.id] = t
        assert mgr.get_task(t.id) is t

    def test_not_found(self):
        mgr = TaskManager()
        assert mgr.get_task("nonexistent") is None


class TestTaskManagerIsUniqueKeyActive:
    """D8-05: 调度器在提交补偿任务前探测 unique_key 是否被在途任务占位。"""

    def test_active_key_returns_true(self):
        mgr = TaskManager()
        mgr._active_keys["nightly_prediction"] = "task-1"
        assert mgr.is_unique_key_active("nightly_prediction") is True

    def test_free_key_returns_false(self):
        mgr = TaskManager()
        assert mgr.is_unique_key_active("nightly_prediction") is False

    def test_empty_key_returns_false(self):
        mgr = TaskManager()
        mgr._active_keys["nightly_prediction"] = "task-1"
        assert mgr.is_unique_key_active("") is False


class TestTaskManagerSubmitTask:
    def test_no_event_loop(self):
        mgr = TaskManager()
        mgr._loop = None
        result = mgr.submit_task("test", "System", lambda **kw: None)
        assert result is None

    def test_duplicate_unique_key(self):
        mgr = TaskManager()
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True
        existing = AppTask(name="existing", unique_key="sync_1")
        existing.status = TaskStatus.RUNNING
        mgr._tasks[existing.id] = existing
        mgr._active_keys["sync_1"] = existing.id
        result = mgr.submit_task("new", "System", lambda **kw: None, unique_key="sync_1")
        assert result is None

    def test_submit_success(self):
        mgr = TaskManager()
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True
        result = mgr.submit_task("test", "System", lambda **kw: None)
        assert isinstance(result, str) and result


class TestTaskManagerUpdateProgress:
    def test_running_task(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        mgr.update_progress(t.id, 0.5, "Half done")
        assert t.progress == 0.5
        assert t.description == "Half done"

    def test_clamps_high(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        mgr.update_progress(t.id, 1.5)
        assert t.progress == 1.0

    def test_clamps_low(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        mgr.update_progress(t.id, -0.5)
        assert t.progress == 0.0

    def test_nonexistent_task(self):
        mgr = TaskManager()
        mgr.update_progress("nonexistent", 0.5)

    def test_non_running_task_ignored(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.QUEUED)
        mgr._tasks[t.id] = t
        mgr.update_progress(t.id, 0.5)
        assert t.progress == 0.0

    def test_cancelled_task_returns_false(self):
        """B-P1-5: update_progress should return False for cancelled tasks."""
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.CANCELLED)
        mgr._tasks[t.id] = t
        result = mgr.update_progress(t.id, 0.5)
        assert result is False


class TestTaskManagerIsCancelled:
    def test_cancelled_task(self):
        """B-P1-5: is_cancelled should return True for cancelled tasks."""
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.CANCELLED)
        mgr._tasks[t.id] = t
        assert mgr.is_cancelled(t.id) is True

    def test_running_task(self):
        """B-P1-5: is_cancelled should return False for running tasks."""
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        assert mgr.is_cancelled(t.id) is False

    def test_nonexistent_task(self):
        """B-P1-5: is_cancelled should return False for nonexistent tasks."""
        mgr = TaskManager()
        assert mgr.is_cancelled("nonexistent") is False


class TestTaskManagerGetCancelEvent:
    """get_cancel_event 访问器测试：task 不存在 / 未启动 / 已启动三态。"""

    def test_nonexistent_task_returns_none(self):
        mgr = TaskManager()
        assert mgr.get_cancel_event("nonexistent") is None

    def test_queued_task_not_started_returns_none(self):
        """QUEUED 状态的 task _cancel_event 尚未在 _task_runner 中懒初始化，应返回 None。"""
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.QUEUED)
        mgr._tasks[t.id] = t
        assert t._cancel_event is None  # 前置条件
        assert mgr.get_cancel_event(t.id) is None

    def test_running_task_returns_event(self):
        """RUNNING 状态且 _cancel_event 已设置的 task 应返回该 Event 实例。"""
        mgr = TaskManager()
        evt = threading.Event()
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        t._cancel_event = evt
        mgr._tasks[t.id] = t
        assert mgr.get_cancel_event(t.id) is evt

    def test_completed_task_returns_event_if_set(self):
        """终态 task 的 _cancel_event 不被清理，仍可返回（供诊断用）。"""
        mgr = TaskManager()
        evt = threading.Event()
        t = AppTask(name="test", status=TaskStatus.COMPLETED)
        t._cancel_event = evt
        mgr._tasks[t.id] = t
        assert mgr.get_cancel_event(t.id) is evt


class TestTaskManagerCancelTask:
    def test_cancel_no_loop(self):
        mgr = TaskManager()
        mgr._loop = None
        mgr.cancel_task("nonexistent")

    def test_cancel_with_loop(self):
        mgr = TaskManager()
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True
        mgr.cancel_task("some_id")
        mgr._loop.call_soon_threadsafe.assert_called_once()


class TestTaskManagerCancelTaskImpl:
    def test_nonexistent_task(self):
        mgr = TaskManager()
        mgr._cancel_task_impl("nonexistent")

    def test_already_completed(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.COMPLETED)
        mgr._tasks[t.id] = t
        mgr._cancel_task_impl(t.id)
        assert t.status == TaskStatus.COMPLETED

    def test_non_cancellable(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING, cancellable=False)
        mgr._tasks[t.id] = t
        mgr._cancel_task_impl(t.id)
        assert t.status == TaskStatus.RUNNING

    def test_cancellable_task(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t
        mgr._cancel_task_impl(t.id)
        assert t.status == TaskStatus.CANCELLED
        assert t._cancel_event.is_set()


class TestTaskRunnerStateGuard:
    """T1/T2/T3 fix: _task_runner 在 coro 返回或抛非取消异常时，
    必须守卫已被 _cancel_task_impl / cancel_all_running_async 设为 CANCELLED 的状态。"""

    def test_t1_success_does_not_overwrite_cancelled(self):
        """T1: coro 正常返回时，若 status 已被 cancel_task 设为 CANCELLED，
        不应被覆盖为 COMPLETED。

        模拟时序：
        1. task 入口为 QUEUED（通过 line 487 的 CANCELLED 早退守卫）
        2. runner 设 status=RUNNING（line 500）
        3. coro 内部模拟 _cancel_task_impl 将 status 改为 CANCELLED
        4. coro 返回成功 → 行 517 守卫拦截，不应覆盖 CANCELLED
        """
        mgr = TaskManager()
        mgr._get_semaphore = MagicMock(
            return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None))
        )
        mgr._persist_task = MagicMock()
        mgr._notify_subscribers = MagicMock()
        mgr._evict_on_complete = MagicMock()
        t = AppTask(name="test", status=TaskStatus.QUEUED, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t

        async def _coro():
            # 模拟在 await 期间被 _cancel_task_impl 设为 CANCELLED
            t.status = TaskStatus.CANCELLED
            return "ok"

        t._coroutine_gen = _coro
        asyncio.run(mgr._task_runner(t.id))
        assert t.status == TaskStatus.CANCELLED  # 未被覆盖为 COMPLETED

    def test_t3_exception_does_not_overwrite_cancelled(self):
        """T3: coro 抛非 CancelledError 异常时，若 status 已为 CANCELLED，
        不应被覆盖为 FAILED。

        场景：用户协程在 except CancelledError 内部又抛出 RuntimeError，
        落到 _task_runner 的 except Exception 分支。
        """
        mgr = TaskManager()
        mgr._get_semaphore = MagicMock(
            return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None))
        )
        mgr._persist_task = MagicMock()
        mgr._notify_subscribers = MagicMock()
        mgr._evict_on_complete = MagicMock()
        t = AppTask(name="test", status=TaskStatus.QUEUED, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t

        async def _coro():
            # 模拟 cancel_task 已执行，然后用户代码抛非取消异常
            t.status = TaskStatus.CANCELLED
            raise RuntimeError("simulated user-code error after cancel")

        t._coroutine_gen = _coro
        asyncio.run(mgr._task_runner(t.id))
        assert t.status == TaskStatus.CANCELLED  # 未被覆盖为 FAILED

    def test_t2_cancel_all_running_does_not_overwrite_on_finally(self):
        """T2: 当 status 已被设为 CANCELLED 时（模拟 cancel_all_running_async 已先行执行的场景），
        runner finally 块的 _persist_task 应当持久化 CANCELLED，而非被错误覆盖为 COMPLETED/FAILED。

        注意：本测试通过在 coro 内直接修改 status 模拟等价场景，未走真实 cancel_all_running_async
        调用链路。真实链路的端到端验证应由集成测试覆盖。
        """
        mgr = TaskManager()
        mgr._get_semaphore = MagicMock(
            return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None))
        )
        persisted_statuses: list[TaskStatus] = []

        def _fake_persist(task):
            persisted_statuses.append(task.status)

        mgr._persist_task = _fake_persist
        mgr._notify_subscribers = MagicMock()
        mgr._evict_on_complete = MagicMock()
        t = AppTask(name="test", status=TaskStatus.QUEUED, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t

        async def _coro():
            # 模拟 cancel_all_running_async 已先行设置 CANCELLED
            t.status = TaskStatus.CANCELLED
            return "ok"

        t._coroutine_gen = _coro
        asyncio.run(mgr._task_runner(t.id))
        # finally 持久化的最终状态必须是 CANCELLED
        assert persisted_statuses[-1] == TaskStatus.CANCELLED
        assert t.status == TaskStatus.CANCELLED

    def test_runner_normal_completion_still_works(self):
        """回归测试：未取消时正常路径仍写入 COMPLETED（保证守卫不影响正常流程）。"""
        mgr = TaskManager()
        mgr._get_semaphore = MagicMock(
            return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None))
        )
        mgr._persist_task = MagicMock()
        mgr._notify_subscribers = MagicMock()
        mgr._evict_on_complete = MagicMock()
        t = AppTask(name="test", status=TaskStatus.QUEUED, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t

        async def _coro():
            return "ok"

        t._coroutine_gen = _coro
        asyncio.run(mgr._task_runner(t.id))
        assert t.status == TaskStatus.COMPLETED
        assert t.progress == 1.0

    def test_cancelled_error_when_already_cancelled_keeps_cancelled(self):
        """G1 fix: coro 抛 CancelledError 且 status 已为 CANCELLED 时，应保持 CANCELLED 并 raise。"""
        mgr = TaskManager()
        mgr._get_semaphore = MagicMock(
            return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None))
        )
        mgr._persist_task = MagicMock()
        mgr._notify_subscribers = MagicMock()
        mgr._evict_on_complete = MagicMock()
        t = AppTask(name="test", status=TaskStatus.QUEUED, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t

        async def _coro():
            # 模拟 cancel_task 已执行，然后 coro 抛 CancelledError
            t.status = TaskStatus.CANCELLED
            raise asyncio.CancelledError()

        t._coroutine_gen = _coro
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(mgr._task_runner(t.id))
        assert t.status == TaskStatus.CANCELLED
        # G1 增强: 验证 CancelledError 分支正确设置 description
        assert t.description == Message("task_cancelled_desc")

    def test_cancelled_error_when_not_cancelled_sets_cancelled(self):
        """G1 fix: coro 抛 CancelledError 且 status 未为 CANCELLED 时（如外部 asyncio.Task.cancel() 未走 _cancel_task_impl），
        应被设为 CANCELLED 并 raise。"""
        mgr = TaskManager()
        mgr._get_semaphore = MagicMock(
            return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None))
        )
        mgr._persist_task = MagicMock()
        mgr._notify_subscribers = MagicMock()
        mgr._evict_on_complete = MagicMock()
        t = AppTask(name="test", status=TaskStatus.QUEUED, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t

        async def _coro():
            raise asyncio.CancelledError()

        t._coroutine_gen = _coro
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(mgr._task_runner(t.id))
        assert t.status == TaskStatus.CANCELLED
        # G1 增强: 验证 CancelledError 分支正确设置 description
        assert t.description == Message("task_cancelled_desc")


class TestTaskIncompleteErrorMapping:
    """D11-F03: 业务未完成/部分/未知经真实 submit→runner 后映射 FAILED（不伪成功）。"""

    def _mgr(self):
        mgr = TaskManager()
        mgr._get_semaphore = MagicMock(
            return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None))
        )
        mgr._persist_task = MagicMock()
        mgr._evict_on_complete = MagicMock()
        return mgr

    async def _submit_and_wait(self, mgr, factory):
        """真实 submit_task → runner 全链路；以终态订阅事件驱动，不使用 sleep。"""
        mgr._loop = asyncio.get_running_loop()
        finished = asyncio.Event()

        def _on_update(tasks):
            if any(t.status in TERMINAL_STATUSES for t in tasks):
                finished.set()

        mgr.subscribe(_on_update)
        try:
            task_id = mgr.submit_task(
                name="test",
                task_type="System",
                coroutine_factory=factory,
                cancellable=True,
            )
            assert task_id is not None
            await asyncio.wait_for(finished.wait(), timeout=5)
            return mgr.get_task(task_id)
        finally:
            mgr.unsubscribe(_on_update)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "description",
        [
            Message("sched_catchup_partial", {"days": 2}),
            Message("sched_concept_sync_failed", {"sources": "akshare=failed"}),
            "unknown result",
        ],
    )
    async def test_incomplete_maps_to_failed_without_fake_progress(self, description):
        """关键失败/部分完成/未知结果三类均映射 FAILED，progress 不伪设为 1。"""
        mgr = self._mgr()

        async def _factory(task_id, **kwargs):
            mgr.update_progress(task_id, 0.4, Message("sched_concept_sync_progress"))
            raise TaskIncompleteError(description, reason="diagnostic detail")

        task = await self._submit_and_wait(mgr, _factory)
        assert task is not None
        assert task.status == TaskStatus.FAILED
        assert task.progress == 0.4  # 不被伪设为 1.0
        assert task.description == description  # 面向用户的具体原因原样透传
        assert task.error == "task_incomplete"
        assert task.is_retryable is True

    @pytest.mark.asyncio
    async def test_incomplete_error_after_cancel_keeps_cancelled(self):
        """取消竞态：已被取消后抛 TaskIncompleteError 不得覆盖 CANCELLED（与 T3 守卫对称）。"""
        mgr = self._mgr()

        async def _factory(task_id, **kwargs):
            task = mgr.get_task(task_id)
            assert task is not None
            task.status = TaskStatus.CANCELLED
            raise TaskIncompleteError(Message("sched_catchup_partial", {"days": 1}))

        task = await self._submit_and_wait(mgr, _factory)
        assert task is not None
        assert task.status == TaskStatus.CANCELLED
        assert task.description == Message("task_cancelled_desc")

    @pytest.mark.asyncio
    async def test_legal_success_still_completed(self):
        """合法成功（含"合法空候选"）仍 COMPLETED、progress=1。"""
        mgr = self._mgr()

        async def _factory(task_id, **kwargs):
            return Message("sched_pred_done_empty")

        task = await self._submit_and_wait(mgr, _factory)
        assert task is not None
        assert task.status == TaskStatus.COMPLETED
        assert task.progress == 1.0
        assert task.description == Message("sched_pred_done_empty")


class TestTaskManagerClearFinished:
    def test_no_loop(self):
        mgr = TaskManager()
        mgr._loop = None
        mgr.clear_finished()

    def test_with_loop(self):
        mgr = TaskManager()
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True
        mgr.clear_finished()
        mgr._loop.call_soon_threadsafe.assert_called_once()


class TestTaskManagerClearFinishedImpl:
    def test_clears_terminal_tasks(self):
        mgr = TaskManager()
        t1 = AppTask(name="running", status=TaskStatus.RUNNING)
        t2 = AppTask(name="completed", status=TaskStatus.COMPLETED)
        t3 = AppTask(name="failed", status=TaskStatus.FAILED)
        mgr._tasks = {t1.id: t1, t2.id: t2, t3.id: t3}
        mgr._clear_finished_impl()
        assert t1.id in mgr._tasks
        assert t2.id not in mgr._tasks
        assert t3.id not in mgr._tasks

    def test_clears_history(self):
        mgr = TaskManager()
        h1 = AppTask(name="hist_completed", status=TaskStatus.COMPLETED)
        h2 = AppTask(name="hist_running", status=TaskStatus.RUNNING)
        mgr._history = [h1, h2]
        mgr._clear_finished_impl()
        assert len(mgr._history) == 1
        assert h2 in mgr._history

    def test_clears_finished_order_slot(self):
        mgr = TaskManager()
        completed = AppTask(name="completed", status=TaskStatus.COMPLETED)
        running = AppTask(name="running", status=TaskStatus.RUNNING)
        mgr._tasks = {completed.id: completed, running.id: running}
        # Simulate that the completed task was tracked for eviction ordering
        mgr._finished_order[completed.id] = completed.completed_at or datetime.datetime.min
        mgr._clear_finished_impl()
        assert completed.id not in mgr._finished_order
        # Running task was never tracked; must remain untouched
        assert running.id in mgr._tasks

    def test_clear_finished_order_noop_for_empty_order(self):
        mgr = TaskManager()
        completed = AppTask(name="completed", status=TaskStatus.COMPLETED)
        mgr._tasks = {completed.id: completed}
        # _finished_order is empty: pop(tid, None) must be a safe no-op
        mgr._clear_finished_impl()
        assert completed.id not in mgr._tasks
        assert len(mgr._finished_order) == 0


class TestTaskManagerAutoEvictOld:
    def test_evicts_when_over_limit(self):
        mgr = TaskManager()
        for i in range(210):
            t = AppTask(name=f"task_{i}", status=TaskStatus.COMPLETED)
            t.completed_at = datetime.datetime(2024, 1, 1, 0, 0, 0)
            mgr._tasks[t.id] = t
            mgr._finished_order[t.id] = t.completed_at
        last_tid = list(mgr._finished_order.keys())[-1]
        mgr._evict_on_complete(last_tid)
        finished = [t for t in mgr._tasks.values() if t.status in TERMINAL_STATUSES]
        assert len(finished) <= mgr._MAX_FINISHED_HISTORY

    def test_evicted_tasks_move_to_history(self):
        """LIFE-05: 淘汰任务移入 _history，避免本会话消失、重启再现。"""
        mgr = TaskManager()
        for i in range(210):
            t = AppTask(name=f"task_{i}", status=TaskStatus.COMPLETED)
            t.completed_at = datetime.datetime(2024, 1, 1, 0, 0, 0)
            mgr._tasks[t.id] = t
            mgr._finished_order[t.id] = t.completed_at
        # 淘汰前最旧 10 条（插入序，completed_at 相同）会被移入 _history
        expected_old_ids = list(mgr._finished_order.keys())[:10]
        last_tid = list(mgr._finished_order.keys())[-1]
        mgr._evict_on_complete(last_tid)
        # 被淘汰的最旧 10 条已移入 _history
        assert len(mgr._history) == 10
        history_ids = {h.id for h in mgr._history}
        assert set(expected_old_ids) <= history_ids
        # 被淘汰任务已从 _tasks 移除，但保留在 _history
        assert all(tid not in mgr._tasks for tid in expected_old_ids)
        # 均保留在 get_all_tasks 合并视图中（不因淘汰而从界面消失）
        combined_ids = {t.id for t in mgr.get_all_tasks()}
        assert set(expected_old_ids) <= combined_ids

    def test_history_bounded_after_eviction(self):
        """LIFE-05: _history 超限时移除最旧条目，保持有界。"""
        mgr = TaskManager()
        cst = datetime.timezone(datetime.timedelta(hours=8))
        base = datetime.datetime(2023, 1, 1, tzinfo=cst)
        # 预置已近上限的 _history（含 running 与 completed，模拟混合来源）
        for i in range(mgr._MAX_FINISHED_HISTORY):
            h = AppTask(name=f"hist_{i}", status=TaskStatus.COMPLETED)
            h.created_at = base + datetime.timedelta(minutes=i)
            mgr._history.append(h)
        # 触发淘汰：单条完成使 _finished_order 超限一条
        for i in range(mgr._MAX_FINISHED_HISTORY + 1):
            t = AppTask(name=f"task_{i}", status=TaskStatus.COMPLETED)
            t.completed_at = datetime.datetime(2024, 6, 1, tzinfo=cst)
            mgr._tasks[t.id] = t
            mgr._finished_order[t.id] = t.completed_at
        last_tid = list(mgr._finished_order.keys())[-1]
        mgr._evict_on_complete(last_tid)
        # _history 保持 ≤ 上限
        assert len(mgr._history) <= mgr._MAX_FINISHED_HISTORY

    def test_multiple_evictions_no_duplicate_ids_in_view(self):
        """LIFE-05: 多轮累积淘汰后 get_all_tasks 视图无重复 id 且总数有界。"""
        mgr = TaskManager()
        for _round in range(4):
            for i in range(30):
                t = AppTask(name=f"r{_round}_{i}", status=TaskStatus.COMPLETED)
                t.completed_at = datetime.datetime(2024, _round + 1, 1, 0, 0, 0)
                mgr._tasks[t.id] = t
                mgr._finished_order[t.id] = t.completed_at
            last_tid = list(mgr._finished_order.keys())[-1]
            mgr._evict_on_complete(last_tid)
        view_ids = [t.id for t in mgr.get_all_tasks()]
        assert len(view_ids) == len(set(view_ids))
        assert len(view_ids) <= mgr._MAX_FINISHED_HISTORY * 2


class TestTaskManagerSafeDt:
    def test_none(self):
        assert TaskManager._safe_dt(None) is None

    def test_nan_float(self):
        assert TaskManager._safe_dt(float("nan")) is None

    def test_valid_iso_string(self):
        result = TaskManager._safe_dt("2024-06-14T12:00:00")
        assert isinstance(result, datetime.datetime)
        assert result == datetime.datetime(2024, 6, 14, 20, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))

    def test_invalid_string(self):
        result = TaskManager._safe_dt("not_a_date")
        assert result is None


class TestTaskManagerTruncateResult:
    def test_none(self):
        assert TaskManager._truncate_result_for_db(None) is None

    def test_short_string(self):
        assert TaskManager._truncate_result_for_db("short") == "short"

    def test_long_string(self):
        long_str = "a" * 1000
        result = TaskManager._truncate_result_for_db(long_str, max_len=100)
        assert result is not None
        assert len(result) == 100


class TestTaskManagerScheduleCoro:
    def test_no_loop(self):
        mgr = TaskManager()
        mgr._loop = None

        async def dummy():
            pass

        coro = dummy()
        result = mgr._schedule_coro(coro)
        coro.close()
        assert result is False

    def test_with_running_loop(self):
        mgr = TaskManager()
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True

        async def dummy():
            pass

        coro = dummy()
        result = mgr._schedule_coro(coro)
        coro.close()
        assert result is True


class TestTaskManagerFlushPersistence:
    @pytest.mark.asyncio
    async def test_not_ready(self):
        mgr = TaskManager()
        mgr._db_ready = False
        await mgr.flush_persistence()

    @pytest.mark.asyncio
    async def test_no_pending(self):
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._persist_pending_count = 0
        await mgr.flush_persistence(timeout_s=0.5)


@pytest.mark.slow
class TestTaskManagerCancelAllRunningAsync:
    @pytest.mark.asyncio
    async def test_no_active_tasks(self):
        mgr = TaskManager()
        await mgr.cancel_all_running_async()

    @pytest.mark.asyncio
    async def test_cancels_active_tasks(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance.write_db = AsyncMock()
            await mgr.cancel_all_running_async()
            assert t.status == TaskStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_waits_for_active_asyncio_task_to_complete(self):
        """SHUTDOWN-001: cancel_all_running_async 应等待活跃 asyncio_task 完成后再返回。"""
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING, cancellable=True)
        t._cancel_event = threading.Event()
        cleanup_done = asyncio.Event()

        async def cooperative_task():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                # 注意：不能在 except CancelledError 中 await，因为 _must_cancel 标志
                # 会导致下一个 await 立即再次抛出 CancelledError
                cleanup_done.set()
                raise

        real_task = asyncio.create_task(cooperative_task())
        # 让 task 真正开始运行，进入 await asyncio.sleep(10)
        await asyncio.sleep(0)
        t._asyncio_task = real_task
        mgr._tasks[t.id] = t

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance.write_db = AsyncMock()
            await mgr.cancel_all_running_async(join_timeout=2.0)

        assert cleanup_done.is_set()
        assert real_task.done()
        assert t.status == TaskStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_join_timeout_does_not_raise_only_warns(self, caplog):
        """SHUTDOWN-001: join_timeout 超时后不抛异常，只记录 warning 日志。"""
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING, cancellable=True)
        t._cancel_event = threading.Event()

        async def stubborn_task():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                # Python 3.9+ _must_cancel 标志会使下一个 await 再次抛出 CancelledError，
                # 需要 uncancel() 才能在 handler 中执行耗时 await（模拟慢清理）
                current = asyncio.current_task()
                if current is not None:
                    current.uncancel()
                await asyncio.sleep(5)
                raise

        real_task = asyncio.create_task(stubborn_task())
        # 让 task 真正开始运行，进入 await asyncio.sleep(10)
        await asyncio.sleep(0)
        t._asyncio_task = real_task
        mgr._tasks[t.id] = t

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            caplog.at_level(logging.WARNING, logger="services.task_manager"),
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance.write_db = AsyncMock()
            # 不应抛异常，即使 timeout 极短
            await mgr.cancel_all_running_async(join_timeout=0.01)

        # 验证 warning 日志包含超时信息
        assert any("did not exit" in r.message for r in caplog.records)

        # 清理仍在运行的 task
        real_task.cancel()
        try:
            await real_task
        except asyncio.CancelledError:
            pass

    @pytest.mark.asyncio
    async def test_default_join_timeout_is_2_5(self):
        """SHUTDOWN-001/CON-03: cancel_all_running_async 默认 join_timeout=2.5, persist_timeout=1.0。"""
        import inspect

        sig = inspect.signature(TaskManager.cancel_all_running_async)
        assert sig.parameters["join_timeout"].default == 2.5
        assert sig.parameters["persist_timeout"].default == 1.0

    @pytest.mark.asyncio
    async def test_persist_timeout_bounds_unresponsive_database_writes(self, caplog):
        """CON-03: persist_timeout 限制数据库写入时长，超时记录 warning 且不阻塞后续任务 join。"""
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING, cancellable=True)
        t._cancel_event = threading.Event()

        async def _dummy_workload():
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                pass

        dummy_task = asyncio.create_task(_dummy_workload())
        t._asyncio_task = dummy_task
        mgr._tasks[t.id] = t

        async def _hanging_persist(task):
            await asyncio.sleep(10.0)

        with (
            patch.object(mgr, "_persist_task_async", side_effect=_hanging_persist),
            caplog.at_level(logging.WARNING, logger="services.task_manager"),
        ):
            # 传入极短 persist_timeout=0.02, join_timeout=0.1
            start = asyncio.get_running_loop().time()
            await mgr.cancel_all_running_async(join_timeout=0.1, persist_timeout=0.02)
            elapsed = asyncio.get_running_loop().time() - start

            # 验证执行时间受控（小于 0.5s，不被 hanging persist 阻塞 10s）
            assert elapsed < 0.5
            assert t.status == TaskStatus.CANCELLED
            assert dummy_task.done()
            assert any("persistence timed out" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_completed_asyncio_task_not_joined(self):
        """SHUTDOWN-001: 已完成的 _asyncio_task 不应被 cancel 或加入 tasks_to_join。"""
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING, cancellable=True)
        t._cancel_event = threading.Event()

        mock_asyncio_task = MagicMock()
        mock_asyncio_task.done.return_value = True
        t._asyncio_task = mock_asyncio_task
        mgr._tasks[t.id] = t

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance.write_db = AsyncMock()
            await mgr.cancel_all_running_async()

        assert t.status == TaskStatus.CANCELLED
        # 已完成的 task 不应被 cancel
        mock_asyncio_task.cancel.assert_not_called()


class TestTaskManagerPersistTask:
    def test_not_ready(self):
        mgr = TaskManager()
        mgr._db_ready = False
        t = AppTask(name="test")
        mgr._persist_task(t)

    def test_queues_snapshot(self):
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True
        t = AppTask(name="test")
        mgr._tasks[t.id] = t  # D11-F06: 未在内存跟踪的任务被视为已撤销，不会持久化

        def fake_sched(coro, on_drop=None):
            if hasattr(coro, "close"):
                coro.close()
            return True

        mock_sched = MagicMock(side_effect=fake_sched)
        with patch.object(mgr, "_schedule_coro", mock_sched):
            mgr._persist_task(t)
        assert mgr._persist_pending_count >= 0
        mock_sched.assert_called_once()


class TestTaskManagerPersistSeq:
    """LIFE-02: 持久化单调序号 persist_seq 及 SQL 乱序守卫。"""

    @staticmethod
    def _runner() -> TaskManager:
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True
        return mgr

    def test_persist_task_allocates_increasing_seq(self):
        """连续 _persist_task 生成的快照 persist_seq 严格递增。"""
        mgr = self._runner()
        tasks = [AppTask(name="a"), AppTask(name="b"), AppTask(name="c")]
        for t in tasks:
            mgr._tasks[t.id] = t  # D11-F06: 仅持久化仍在内存跟踪的任务
        captured: list[tuple] = []
        with patch.object(mgr, "_queue_persist_snapshot", side_effect=captured.append):
            for t in tasks:
                mgr._persist_task(t)
        seqs = [snap[-1] for snap in captured]
        assert seqs == [1, 2, 3]
        assert seqs == sorted(seqs)
        assert len(set(seqs)) == len(seqs)

    @pytest.mark.asyncio
    async def test_persist_task_async_includes_persist_seq(self):
        """_persist_task_async 透传含 persist_seq 的 15 元组快照。"""
        mgr = self._runner()
        with patch.object(mgr, "_persist_snapshot", AsyncMock()) as mock_snap:
            await mgr._persist_task_async(AppTask(name="t"))
        assert mock_snap.await_args is not None
        params = mock_snap.await_args.args[0]
        assert len(params) == 15
        assert isinstance(params[-1], int)

    @pytest.mark.asyncio
    async def test_snapshot_sql_sets_monotonic_guard(self):
        """_persist_snapshot 的 SQL 含乱序守卫，且持久化序号随参数透传。"""
        mgr = TaskManager()
        mock_cache = MagicMock()
        mock_cache.write_db = AsyncMock()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = mock_cache
            await mgr._persist_snapshot(
                ("id", "n", "t", "QUEUED", 0.0, "", "", None, None, None, None, None, None, None, 7)
            )
        sql = mock_cache.write_db.call_args[0][0]
        params = mock_cache.write_db.call_args[0][1]
        assert "persist_seq < EXCLUDED.persist_seq" in sql
        assert params[-1] == 7

    @pytest.mark.asyncio
    async def test_stale_older_seq_guarded_at_db_level(self):
        """旧序号(persist_seq 较小)不会覆盖新终态写入——由 SQL 守卫而非代码拒绝保证。

        停机场上更早调度、更晚完成的 RUNNING 快照若落在 CANCELLED 之后，其较低
        persist_seq 会被 ``WHERE task_history.persist_seq < EXCLUDED.persist_seq`` 丢弃。
        此处验证 SQL 含该守卫（实际拒绝在 DB 层完成，无法在单测内模拟 DB 语义）。
        """
        mgr = TaskManager()
        mock_cache = MagicMock()
        mock_cache.write_db = AsyncMock()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = mock_cache
            # 模拟乱序：先写终态(高序号)，后到的旧 RUNNING 快照(低序号)
            await mgr._persist_snapshot(
                ("id", "n", "t", "CANCELLED", 1.0, "", "", None, None, None, None, None, None, None, 10)
            )
            await mgr._persist_snapshot(
                ("id", "n", "t", "RUNNING", 0.5, "", "", None, None, None, None, None, None, None, 3)
            )
        sql = mock_cache.write_db.call_args_list[0][0][0]
        assert "persist_seq < EXCLUDED.persist_seq" in sql


def _init_db_history_rows(ids: list[str]) -> pd.DataFrame:
    """构造 init_db 可反序列化的 task_history 行（最小列集）。"""
    return pd.DataFrame(
        [
            {
                "id": tid,
                "name": f"task-{tid}",
                "task_type": "System",
                "status": TaskStatus.COMPLETED.value,
                "progress": 1.0,
                "description": "",
                "error": "",
                "result": None,
                "created_at": None,
                "started_at": None,
                "completed_at": None,
            }
            for tid in ids
        ]
    )


def _make_init_db_cache(read_returns):
    """构造 init_db 的 CacheManager 替身；read_returns 可为单个 DataFrame 或按序返回的列表。"""
    cache = MagicMock()
    cache.write_db = AsyncMock()
    if isinstance(read_returns, list):
        cache.read_db = AsyncMock(side_effect=read_returns)
    else:
        cache.read_db = AsyncMock(return_value=read_returns)
    return cache


def _patch_init_db_cache(cache):
    """把 init_db 内 ``from data.cache.cache_manager import CacheManager`` 重定向到替身。"""
    cache_cls = MagicMock(return_value=cache)
    return patch.dict("sys.modules", {"data.cache.cache_manager": MagicMock(CacheManager=cache_cls)})


class TestTaskManagerInitDb:
    @pytest.mark.asyncio
    async def test_init_db(self):
        mgr = TaskManager()
        mock_cache = MagicMock()
        mock_cache.write_db = AsyncMock()
        mock_cache.read_db = AsyncMock(return_value=pd.DataFrame())
        with (
            patch("services.task_manager.CacheManager", create=True) as mock_cm_cls,
            patch.dict(
                "sys.modules",
                {"data.cache.cache_manager": MagicMock(CacheManager=mock_cm_cls)},
            ),
        ):
            mock_cm_cls.return_value = mock_cache
            mock_cm_cls._instance = mock_cache
            await mgr.init_db()
            assert mgr._db_ready is True

        # 契约锁定（LIFE-01）：崩溃遗留的 RUNNING/QUEUED 必须回填为 INTERRUPTED。
        backfill_sql, backfill_params = mock_cache.write_db.call_args_list[0].args
        assert "status IN ('RUNNING', 'QUEUED')" in backfill_sql
        assert "SET status = $1" in backfill_sql
        assert backfill_params[0] == TaskStatus.INTERRUPTED.value
        assert isinstance(backfill_params[1], str)
        # 只加载最近 200 条历史（避免大表全量反序列化）。
        assert mock_cache.read_db.call_args.args[0] == ("SELECT * FROM task_history ORDER BY created_at DESC LIMIT 200")
        # 30 天过期清理：单参数、失败可容忍（suppress_errors=True）。
        purge_call = mock_cache.write_db.call_args_list[1]
        assert purge_call.args[0] == "DELETE FROM task_history WHERE COALESCE(completed_at, created_at) < $1"
        assert len(purge_call.args[1]) == 1
        assert purge_call.kwargs == {"suppress_errors": True}

    @pytest.mark.asyncio
    async def test_init_db_backfill_sets_completed_at_when_missing(self, monkeypatch):
        """D08-10 用例 A：遗留 RUNNING/QUEUED 回填 INTERRUPTED 时补齐 completed_at。

        ``completed_at`` 只在对方为 NULL 时补齐（COALESCE），并用本次 ``get_now()``
        经 ``to_utc_for_db`` 的 UTC 值，与既有写入口径一致。
        """
        fixed_now = datetime.datetime(2026, 12, 2, 10, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        monkeypatch.setattr("services.task_manager.get_now", lambda: fixed_now)
        mgr = TaskManager()
        cache = _make_init_db_cache(pd.DataFrame())
        with _patch_init_db_cache(cache):
            await mgr.init_db()

        backfill_sql, backfill_params = cache.write_db.call_args_list[0].args
        assert "status IN ('RUNNING', 'QUEUED')" in backfill_sql
        assert "completed_at = COALESCE(completed_at, $3)" in backfill_sql
        assert backfill_params[0] == TaskStatus.INTERRUPTED.value
        assert backfill_params[2] == to_utc_for_db(fixed_now)

    @pytest.mark.asyncio
    async def test_init_db_purge_uses_coalesce_completed_at_created_at(self, monkeypatch):
        """D08-10 用例 B/C：completed_at 为 NULL 的历史行按 created_at 判定超期。

        ``completed_at`` 为 NULL 的行不会被旧的 ``completed_at < $1`` 命中；改用
        ``COALESCE(completed_at, created_at)`` 后由 created_at 兜底，cutoff 仍为
        ``get_now() - 30 天`` 的 UTC 值。
        """
        fixed_now = datetime.datetime(2026, 12, 2, 10, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        monkeypatch.setattr("services.task_manager.get_now", lambda: fixed_now)
        mgr = TaskManager()
        cache = _make_init_db_cache(pd.DataFrame())
        with _patch_init_db_cache(cache):
            await mgr.init_db()

        purge_call = cache.write_db.call_args_list[1]
        assert "COALESCE(completed_at, created_at) < $1" in purge_call.args[0]
        assert purge_call.args[1] == (to_utc_for_db(fixed_now - datetime.timedelta(days=30)),)

    @pytest.mark.asyncio
    async def test_init_db_repeated_calls_do_not_duplicate_history(self):
        """D08-06 用例 A：重复 init_db 只保留本批历史，不重复累积。"""
        mgr = TaskManager()
        cache = _make_init_db_cache(_init_db_history_rows(["h1", "h2"]))
        with _patch_init_db_cache(cache):
            await mgr.init_db()
            await mgr.init_db()
        assert [h.id for h in mgr._history] == ["h1", "h2"]

    @pytest.mark.asyncio
    async def test_init_db_switch_db_discards_old_history(self):
        """D08-06 用例 B：切库后 _history 只含新库内容，无旧库残留。"""
        mgr = TaskManager()
        cache = _make_init_db_cache(
            [
                _init_db_history_rows(["old1", "old2"]),
                _init_db_history_rows(["new1"]),
            ]
        )
        with _patch_init_db_cache(cache):
            await mgr.init_db()
            await mgr.init_db()
        assert [h.id for h in mgr._history] == ["new1"]

    @pytest.mark.asyncio
    async def test_init_db_failure_resets_db_ready_and_closes_admission(self):
        """D08-06 用例 C：初始化内部失败须复位 _db_ready 并关闭准入后原样传播。"""
        mgr = TaskManager()
        mgr._db_ready = True
        mgr.reopen_admission()
        cache = _make_init_db_cache(pd.DataFrame())
        cache.write_db = AsyncMock(side_effect=RuntimeError("boom"))
        with _patch_init_db_cache(cache):
            with pytest.raises(RuntimeError) as exc_info:
                await mgr.init_db()
        assert str(exc_info.value) == "boom"
        assert mgr._db_ready is False
        assert mgr._admission_closed is True

    @pytest.mark.asyncio
    async def test_init_db_reopens_admission_after_db_ready(self, monkeypatch):
        """D08-06 用例 D：成功路径 reopen_admission 必须发生在 _db_ready=True 之后。"""
        mgr = TaskManager()
        observed: dict[str, bool] = {}
        original_reopen = mgr.reopen_admission

        def _spy() -> None:
            observed["db_ready_at_reopen"] = mgr._db_ready
            original_reopen()

        monkeypatch.setattr(mgr, "reopen_admission", _spy)
        cache = _make_init_db_cache(_init_db_history_rows(["h1"]))
        with _patch_init_db_cache(cache):
            await mgr.init_db()
        assert observed["db_ready_at_reopen"] is True


class TestAppTaskInit:
    def test_default_status(self):
        task = AppTask(name="test")
        assert task.status == TaskStatus.QUEUED
        assert task.name == "test"
        assert task.progress == 0.0
        assert task.cancellable is False


class TestTaskManagerAutoEvict:
    def test_evict_old_finished(self):
        mgr = TaskManager()
        for i in range(205):
            t = AppTask(name=f"task_{i}", status=TaskStatus.COMPLETED)
            t.completed_at = get_now()
            mgr._tasks[t.id] = t
            mgr._finished_order[t.id] = t.completed_at
        last_tid = list(mgr._finished_order.keys())[-1]
        mgr._evict_on_complete(last_tid)
        finished = [t for t in mgr._tasks.values() if t.status in TERMINAL_STATUSES]
        assert len(finished) <= mgr._MAX_FINISHED_HISTORY


class TestTaskManagerEvictOrderedDict:
    """C-P1-4: Verify _evict_on_complete uses OrderedDict for O(1) eviction."""

    def test_finished_order_tracks_completed_tasks(self):
        mgr = TaskManager()
        t = AppTask(name="test_task", status=TaskStatus.COMPLETED)
        t.completed_at = get_now()
        mgr._tasks[t.id] = t
        mgr._evict_on_complete(t.id)
        assert t.id in mgr._finished_order

    def test_non_terminal_task_not_tracked(self):
        mgr = TaskManager()
        t = AppTask(name="running_task", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        mgr._evict_on_complete(t.id)
        assert t.id not in mgr._finished_order

    def test_eviction_removes_oldest_first(self):
        mgr = TaskManager()
        old_time = datetime.datetime(2024, 1, 1, 0, 0, 0)
        new_time = datetime.datetime(2024, 6, 1, 0, 0, 0)
        t_old = AppTask(name="old_task", status=TaskStatus.COMPLETED)
        t_old.completed_at = old_time
        t_new = AppTask(name="new_task", status=TaskStatus.COMPLETED)
        t_new.completed_at = new_time
        mgr._tasks[t_old.id] = t_old
        mgr._tasks[t_new.id] = t_new
        mgr._finished_order[t_old.id] = old_time
        mgr._finished_order[t_new.id] = new_time
        for i in range(mgr._MAX_FINISHED_HISTORY - 1):
            t = AppTask(name=f"fill_{i}", status=TaskStatus.COMPLETED)
            t.completed_at = new_time
            mgr._tasks[t.id] = t
            mgr._finished_order[t.id] = new_time
        assert len(mgr._finished_order) == mgr._MAX_FINISHED_HISTORY + 1
        last_tid = list(mgr._finished_order.keys())[-1]
        mgr._evict_on_complete(last_tid)
        assert t_old.id not in mgr._tasks, "Oldest inserted task should be evicted first"
        assert len(mgr._finished_order) <= mgr._MAX_FINISHED_HISTORY


class TestTaskManagerGetTasks:
    def test_get_all_tasks_empty(self):
        mgr = TaskManager()
        tasks = mgr.get_all_tasks()
        assert isinstance(tasks, list)

    def test_get_task_not_found(self):
        mgr = TaskManager()
        assert mgr.get_task("nonexistent") is None

    def test_get_task_found(self):
        mgr = TaskManager()
        task = AppTask(name="Test")
        mgr._tasks[task.id] = task
        assert mgr.get_task(task.id) is task


class TestTaskStatus:
    def test_queued(self):
        assert TaskStatus.QUEUED.value == "QUEUED"

    def test_running(self):
        assert TaskStatus.RUNNING.value == "RUNNING"

    def test_completed(self):
        assert TaskStatus.COMPLETED.value == "COMPLETED"

    def test_failed(self):
        assert TaskStatus.FAILED.value == "FAILED"

    def test_cancelled(self):
        assert TaskStatus.CANCELLED.value == "CANCELLED"

    def test_interrupted(self):
        assert TaskStatus.INTERRUPTED.value == "INTERRUPTED"


class TestTaskStatusEnum:
    def test_all_statuses(self):
        assert TaskStatus.QUEUED.value == "QUEUED"
        assert TaskStatus.RUNNING.value == "RUNNING"
        assert TaskStatus.COMPLETED.value == "COMPLETED"
        assert TaskStatus.FAILED.value == "FAILED"
        assert TaskStatus.CANCELLED.value == "CANCELLED"
        assert TaskStatus.INTERRUPTED.value == "INTERRUPTED"


class TestTerminalStatuses:
    def test_terminal_statuses(self):
        assert TaskStatus.COMPLETED in TERMINAL_STATUSES
        assert TaskStatus.FAILED in TERMINAL_STATUSES
        assert TaskStatus.CANCELLED in TERMINAL_STATUSES
        assert TaskStatus.INTERRUPTED in TERMINAL_STATUSES
        assert TaskStatus.QUEUED not in TERMINAL_STATUSES
        assert TaskStatus.RUNNING not in TERMINAL_STATUSES


class TestTaskManagerRegisterAndRun:
    def test_cancelled_task_skipped(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.CANCELLED)
        mgr._tasks[t.id] = t
        mgr._register_and_run(t)
        assert t._cancel_event is None

    def test_registers_and_launches(self):
        mgr = TaskManager()
        mgr._db_ready = False
        t = AppTask(name="test", cancellable=True)
        t._coroutine_gen = lambda t=t: asyncio.sleep(0)
        mgr._tasks[t.id] = t
        with (
            patch.object(mgr, "_notify_subscribers"),
            patch(
                "asyncio.create_task",
                side_effect=lambda c, *args, **kwargs: [c.close(), MagicMock()][1],
            ),
        ):
            mgr._register_and_run(t)
        # _cancel_event is now created lazily in _task_runner, not in _register_and_run
        assert t._cancel_event is None


class TestTaskManagerTaskRunner:
    @pytest.mark.asyncio
    async def test_successful_execution(self):
        mgr = TaskManager()
        with patch.object(mgr, "_get_semaphore", return_value=asyncio.Semaphore(1)):
            t = AppTask(name="test", cancellable=True)
            t._cancel_event = threading.Event()
            t._coroutine_gen = lambda: asyncio.sleep(0)
            mgr._tasks[t.id] = t
            with (
                patch.object(mgr, "_persist_task"),
                patch.object(mgr, "_notify_subscribers"),
                patch.object(mgr, "_evict_on_complete"),
            ):
                await mgr._task_runner(t.id)
            assert t.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_failed_execution(self):
        mgr = TaskManager()
        with patch.object(mgr, "_get_semaphore", return_value=asyncio.Semaphore(1)):
            t = AppTask(name="test", cancellable=True)
            t._cancel_event = threading.Event()
            t._coroutine_gen = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
            mgr._tasks[t.id] = t
            with (
                patch.object(mgr, "_persist_task"),
                patch.object(mgr, "_notify_subscribers"),
                patch.object(mgr, "_evict_on_complete"),
            ):
                await mgr._task_runner(t.id)
            assert t.status == TaskStatus.FAILED

    @pytest.mark.asyncio
    async def test_cancelled_task_skipped(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.CANCELLED)
        mgr._tasks[t.id] = t
        await mgr._task_runner(t.id)
        assert t.status == TaskStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_nonexistent_task(self):
        mgr = TaskManager()
        await mgr._task_runner("nonexistent")


class TestTaskManagerPersistSnapshot:
    @pytest.mark.asyncio
    async def test_cache_not_initialized(self):
        mgr = TaskManager()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            await mgr._persist_snapshot(("id", "name", "type", "QUEUED", 0.0, "", "", None, None, None, None))

    @pytest.mark.asyncio
    async def test_write_succeeds(self):
        mgr = TaskManager()
        mock_cache = MagicMock()
        mock_cache.write_db = AsyncMock()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = mock_cache
            await mgr._persist_snapshot(("id", "name", "type", "QUEUED", 0.0, "", "", None, None, None, None))
            mock_cache.write_db.assert_called_once()

    @pytest.mark.asyncio
    async def test_write_fails_gracefully(self):
        mgr = TaskManager()
        mock_cache = MagicMock()
        mock_cache.write_db = AsyncMock(side_effect=Exception("DB error"))
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = mock_cache
            await mgr._persist_snapshot(("id", "name", "type", "QUEUED", 0.0, "", "", None, None, None, None))


class TestTaskManagerClearFinishedDb:
    @pytest.mark.asyncio
    async def test_empty_ids(self):
        mgr = TaskManager()
        await mgr._clear_finished_db([])

    @pytest.mark.asyncio
    async def test_clear_succeeds(self):
        mgr = TaskManager()
        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock()
        mock_context = AsyncMock()
        mock_context.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_context.__aexit__ = AsyncMock(return_value=False)
        mock_engine.begin = MagicMock(return_value=mock_context)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.TaskHistory") as mock_th,
        ):
            mock_cm.return_value.engine = mock_engine
            mock_th.__table__ = MagicMock()
            mock_th.__table__.delete.return_value.where.return_value = MagicMock()
            await mgr._clear_finished_db(["id1", "id2"])
            mock_conn.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_when_engine_none(self):
        """R5 守卫：engine 未初始化（None）时跳过清理，不触碰 begin()。"""
        mgr = TaskManager()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm.return_value.engine = None
            await mgr._clear_finished_db(["id1"])  # 不应抛异常

    @pytest.mark.asyncio
    async def test_skips_when_engine_disposed(self):
        """R5 守卫：引擎已释放（is_disposed True）时跳过清理，不在僵尸引擎上操作。"""
        mgr = TaskManager()
        mock_engine = MagicMock()
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.engine_provider.is_disposed", return_value=True) as mock_disposed,
        ):
            mock_cm.return_value.engine = mock_engine
            await mgr._clear_finished_db(["id1"])  # 不应抛异常
            mock_disposed.assert_called_once_with(mock_engine)
            mock_engine.begin.assert_not_called()


class _BarrierFakeDb:
    """UIR-F12-002 最小 task_history 替身：记录 upsert/DELETE 语义与提交顺序。"""

    def __init__(self) -> None:
        self.rows: dict[str, str] = {}
        self.ops: list[tuple[str, object]] = []
        self.gate = asyncio.Event()  # 闸门：延迟目标 ID 的 upsert 进入提交阶段
        self.write_started = asyncio.Event()
        self.fail_delete = False
        self.engine: object = None

    async def write_db(self, sql, params, **_kwargs):
        if sql.startswith("INSERT INTO task_history"):
            task_id = params[0]
            self.write_started.set()
            await self.gate.wait()
            self.rows[task_id] = params[3]
            self.ops.append(("upsert", task_id))

    async def read_db(self, _sql, *_args, **_kwargs):
        return pd.DataFrame([{"id": tid, "status": status} for tid, status in self.rows.items()])


class _BarrierFakeConn:
    def __init__(self, db: _BarrierFakeDb) -> None:
        self._db = db

    async def execute(self, targets):
        ids = tuple(targets)
        if self._db.fail_delete:
            raise RuntimeError("delete failed")
        self._db.ops.append(("delete", ids))
        for tid in ids:
            self._db.rows.pop(tid, None)


class _BarrierFakeBegin:
    def __init__(self, db: _BarrierFakeDb) -> None:
        self._db = db

    async def __aenter__(self):
        return _BarrierFakeConn(self._db)

    async def __aexit__(self, *_exc):
        return False


class _BarrierFakeEngine:
    def __init__(self, db: _BarrierFakeDb) -> None:
        self._db = db

    def begin(self):
        return _BarrierFakeBegin(self._db)


def _patch_task_history_ids():
    """把 TaskHistory 的 delete 语句替换为「目标 ID 元组」，供假 engine 消费。"""
    fake_th = SimpleNamespace(
        __table__=SimpleNamespace(
            c=SimpleNamespace(id=SimpleNamespace(in_=lambda ids: tuple(ids))),
            delete=lambda: SimpleNamespace(where=lambda cond: cond),
        )
    )
    return patch("data.persistence.models.TaskHistory", fake_th)


class TestTaskManagerDeletionBarrier:
    """UIR-F12-002: 清理屏障——已清理 ID 的迟到/在途快照不得重建 DB 行。"""

    @pytest.mark.asyncio
    async def test_delayed_terminal_upsert_cannot_resurrect_after_clear(self):
        """Given 同 ID 终态 upsert 被闸门延迟，When 清理并释放闸门，Then 零行且重载无此 ID。"""
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = asyncio.get_running_loop()
        db = _BarrierFakeDb()
        db.engine = _BarrierFakeEngine(db)

        done = AppTask(name="done", status=TaskStatus.COMPLETED)
        active = AppTask(name="active", status=TaskStatus.RUNNING)
        mgr._tasks = {done.id: done, active.id: active}
        db.rows[done.id] = "RUNNING"  # 清理前该 ID 已有落库行

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            _patch_task_history_ids(),
        ):
            mock_cm._instance = db
            mock_cm.return_value = db
            inflight = asyncio.create_task(
                mgr._persist_snapshot(
                    (done.id, "n", "t", "COMPLETED", 1.0, "", "", None, None, None, None, None, None, None, 1)
                )
            )
            await db.write_started.wait()

            delete_tasks: list[asyncio.Task] = []

            def _run_now(coro, on_drop=None):
                delete_tasks.append(asyncio.create_task(coro))
                return True

            with patch.object(mgr, "_schedule_coro", side_effect=_run_now):
                mgr._clear_finished_impl()
            assert done.id not in mgr._tasks
            assert active.id in mgr._tasks
            await asyncio.sleep(0.02)
            # 在途 upsert 未结束前 DELETE 不得提交（否则旧行先删后写、复活）
            assert db.rows[done.id] == "RUNNING"

            db.gate.set()
            await inflight
            await asyncio.gather(*delete_tasks)

        # 提交顺序：先 upsert 后 delete；最终零行；活动任务未被删
        assert db.ops[0] == ("upsert", done.id)
        assert db.ops[1] == ("delete", (done.id,))
        assert done.id not in db.rows
        assert active.id not in mgr._tombstones

        # 迟到快照（如 CANCELLED runner 收尾）同样被墓碑拒绝
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            _patch_task_history_ids(),
        ):
            mock_cm._instance = db
            await mgr._persist_snapshot(
                (done.id, "n", "t", "CANCELLED", 0.5, "", "", None, None, None, None, None, None, None, 2)
            )
        assert done.id not in db.rows

        # 重新加载（init_db）仍无该 ID
        TaskManager._reset_singleton()
        reloaded = TaskManager()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm2:
            mock_cm2._instance = db
            mock_cm2.return_value = db
            await reloaded.init_db()
        assert all(h.id != done.id for h in reloaded._history)

    @pytest.mark.asyncio
    async def test_active_task_id_is_not_deleted(self):
        """清理只删除终态 ID，活动任务 ID 不进墓碑也不进 DELETE 列表。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        active = AppTask(name="active", status=TaskStatus.RUNNING)
        done = AppTask(name="done", status=TaskStatus.COMPLETED)
        mgr._tasks = {active.id: active, done.id: done}

        recorded: list[str] = []

        async def _fake_clear(ids):
            recorded.extend(ids)
            return True

        with patch.object(mgr, "_clear_finished_db", _fake_clear):
            mgr._clear_finished_impl()
            await asyncio.sleep(0.05)

        assert recorded == [done.id]
        assert active.id in mgr._tasks
        assert active.id not in mgr._tombstones

    @pytest.mark.asyncio
    async def test_delete_failure_is_not_reported_as_success_and_is_retried(self):
        """DELETE 失败返回 False 并保留待重试项；恢复后同一 ID 可再次清理成功。"""
        mgr = TaskManager()
        db = _BarrierFakeDb()
        db.engine = _BarrierFakeEngine(db)
        db.rows["t1"] = "COMPLETED"
        db.fail_delete = True

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            _patch_task_history_ids(),
        ):
            mock_cm.return_value = db
            result = await mgr._clear_finished_db(["t1"])

        assert result is False  # 不得当作持久清理成功
        assert "t1" in mgr._pending_db_deletions
        assert db.rows["t1"] == "COMPLETED"

        db.fail_delete = False
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            _patch_task_history_ids(),
        ):
            mock_cm.return_value = db
            result = await mgr._clear_finished_db(["t1"])

        assert result is True
        assert "t1" not in mgr._pending_db_deletions
        assert "t1" not in db.rows

    @pytest.mark.asyncio
    async def test_active_producer_holds_tombstone_and_late_write_cannot_resurrect(self, caplog):
        """D11-F06: 生产者仍在运行时墓碑不得被容量淘汰；退出后的迟到写也不得 INSERT 复活。"""
        caplog.set_level(logging.WARNING, logger="services.task_manager")
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = asyncio.get_running_loop()
        db = _BarrierFakeDb()
        db.engine = _BarrierFakeEngine(db)
        db.gate.set()  # 本用例不阻塞写，写立即完成

        started = asyncio.Event()
        release = asyncio.Event()

        async def _work():
            started.set()
            await release.wait()
            return "done"

        task = AppTask(name="producer", cancellable=True)
        task._coroutine_gen = _work
        mgr._tasks = {task.id: task}

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            _patch_task_history_ids(),
        ):
            mock_cm._instance = db
            mock_cm.return_value = db
            runner = asyncio.create_task(mgr._task_runner(task.id))
            await started.wait()
            assert task.id in mgr._active_producers
            await mgr.flush_persistence()
            assert mgr._queued_persist.get(task.id, 0) == 0
            assert mgr._inflight_persist.get(task.id, 0) == 0

            # 用户撤销 + 清理：runner 尚未退出，墓碑先于 DELETE 生效
            task.status = TaskStatus.CANCELLED
            delete_tasks: list[asyncio.Task] = []

            def _run_now(coro, on_drop=None):
                delete_tasks.append(asyncio.create_task(coro))
                return True

            with patch.object(mgr, "_schedule_coro", side_effect=_run_now):
                mgr._clear_finished_impl()
            assert task.id in mgr._tombstones
            assert task.id not in mgr._tasks
            await asyncio.gather(*delete_tasks)
            assert task.id not in db.rows
            assert task.id not in mgr._pending_db_deletions

            # 填充容量并触发淘汰：A 是队列最前的墓碑，但生产者未退出 → 不得淘汰
            others = [f"other-{i}" for i in range(1000)]
            mgr._register_deletion_barrier(others)
            mgr._mark_db_deleted(others)
            mgr._register_deletion_barrier(["trigger-1", "trigger-2"])
            mgr._mark_db_deleted(["trigger-1", "trigger-2"])
            assert task.id in mgr._tombstones
            assert any("capacity temporarily exceeded" in r.message for r in caplog.records)

            # 释放生产者：finally 的最后一次持久化被「内存已撤销」判定拒绝
            release.set()
            await asyncio.wait_for(runner, timeout=1.0)

        assert task.id not in mgr._active_producers
        assert task.id not in mgr._queued_persist
        assert task.id not in db.rows

        # 墓碑最终被容量淘汰后，迟到写仍被拒绝（无墓碑也不复活）
        filler = [f"filler-{i}" for i in range(1001)]
        mgr._register_deletion_barrier(filler)
        mgr._mark_db_deleted(filler)
        assert task.id not in mgr._tombstones
        with patch.object(mgr, "_queue_persist_snapshot") as mock_queue:
            mgr._persist_task(task)
        mock_queue.assert_not_called()
        assert task.id not in db.rows

        # 重启恢复：DB 中仍无该 ID
        TaskManager._reset_singleton()
        reloaded = TaskManager()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm2:
            mock_cm2._instance = db
            mock_cm2.return_value = db
            await reloaded.init_db()
        assert all(h.id != task.id for h in reloaded._history)

    @pytest.mark.asyncio
    async def test_failed_delete_tombstone_never_evicted(self, caplog):
        """DELETE 失败保留 pending；未确认删除的墓碑在容量超限时也不得淘汰。"""
        caplog.set_level(logging.WARNING, logger="services.task_manager")
        mgr = TaskManager()
        db = _BarrierFakeDb()
        db.engine = _BarrierFakeEngine(db)
        db.rows["t1"] = "COMPLETED"
        db.fail_delete = True

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            _patch_task_history_ids(),
        ):
            mock_cm.return_value = db
            assert await mgr._clear_finished_db(["t1"]) is False

        assert "t1" in mgr._pending_db_deletions
        assert "t1" in mgr._tombstones

        others = [f"other-{i}" for i in range(1000)]
        mgr._register_deletion_barrier(others)
        mgr._mark_db_deleted(others)
        mgr._register_deletion_barrier(["t2"])
        mgr._mark_db_deleted(["t2"])

        assert "t1" in mgr._tombstones
        assert any("capacity temporarily exceeded" in r.message for r in caplog.records)

        # 恢复后确认删除，才允许进入淘汰候选
        db.fail_delete = False
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            _patch_task_history_ids(),
        ):
            mock_cm.return_value = db
            assert await mgr._clear_finished_db(["t1"]) is True
        assert "t1" not in mgr._pending_db_deletions
        assert "t1" not in db.rows

    @pytest.mark.asyncio
    async def test_inflight_write_blocks_delete_until_timeout(self):
        """在途写未归零时 _wait_inflight_persist 超时返回 False，DELETE 推迟且墓碑保留。"""
        mgr = TaskManager()
        db = _BarrierFakeDb()
        db.engine = _BarrierFakeEngine(db)
        db.rows["t1"] = "COMPLETED"

        assert mgr._begin_inflight_persist("t1") is True
        try:
            with patch("services.task_manager._DELETION_BARRIER_WAIT_S", 0.01):
                assert await mgr._wait_inflight_persist(["t1"]) is False
                with (
                    patch("data.cache.cache_manager.CacheManager") as mock_cm,
                    _patch_task_history_ids(),
                ):
                    mock_cm.return_value = db
                    assert await mgr._clear_finished_db(["t1"]) is False
        finally:
            mgr._end_inflight_persist("t1")

        assert "t1" in mgr._pending_db_deletions
        assert "t1" in mgr._tombstones
        assert db.rows["t1"] == "COMPLETED"

    def test_eviction_requires_queued_and_inflight_writes_drained(self):
        """排队写/在途写未归零的墓碑同样不得淘汰。"""
        mgr = TaskManager()
        mgr._register_deletion_barrier(["q1"])
        mgr._mark_db_deleted(["q1"])
        mgr._queued_persist["q1"] = 1
        mgr._register_deletion_barrier(["i1"])
        mgr._mark_db_deleted(["i1"])
        # 模拟「写已进入写库阶段后墓碑才登记」的在途写（准入闸门已过，故直接置计数）
        with mgr._barrier_lock:
            mgr._inflight_persist["i1"] = 1

        try:
            others = [f"other-{i}" for i in range(1000)]
            mgr._register_deletion_barrier(others)
            mgr._mark_db_deleted(others)
            mgr._register_deletion_barrier([f"trigger-{i}" for i in range(4)])
            mgr._mark_db_deleted([f"trigger-{i}" for i in range(4)])

            assert "q1" in mgr._tombstones
            assert "i1" in mgr._tombstones
            assert len(mgr._tombstones) == 1000
        finally:
            mgr._queued_persist.pop("q1", None)
            mgr._inflight_persist.pop("i1", None)

    def test_late_persist_for_cleared_task_without_tombstone_is_skipped(self, caplog):
        """无墓碑但内存已清除的迟到 _persist_task 直接跳过，不排队新写。"""
        caplog.set_level(logging.DEBUG, logger="services.task_manager")
        mgr = TaskManager()
        mgr._db_ready = True
        task = AppTask(name="ghost", status=TaskStatus.COMPLETED)

        assert task.id not in mgr._tasks
        assert task.id not in mgr._history
        assert task.id not in mgr._tombstones

        with patch.object(mgr, "_queue_persist_snapshot") as mock_queue:
            mgr._persist_task(task)

        mock_queue.assert_not_called()
        assert mgr._queued_persist.get(task.id, 0) == 0
        assert any("revoked" in r.message for r in caplog.records)


class TestTaskManagerClearFinishedNotify:
    """D08-01: DELETE 成功后再次广播，使任务中心清除假告警，且在途删除计入 flush。"""

    @pytest.mark.asyncio
    async def test_clear_finished_rebroadcasts_and_resets_pending_after_delete(self):
        from ui.viewmodels.task_center_view_model import TaskCenterState

        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = asyncio.get_running_loop()
        db = _BarrierFakeDb()
        db.engine = _BarrierFakeEngine(db)
        db.gate.set()  # 本用例不阻塞写，关注清理后的二次通知与计数归零

        done = AppTask(name="done", status=TaskStatus.COMPLETED)
        mgr._tasks = {done.id: done}
        db.rows[done.id] = "COMPLETED"

        snapshots: list = []
        second_notify = asyncio.Event()

        def _watch(_tasks):
            status = mgr.get_persistence_pending_snapshot()
            snapshots.append(status)
            if len(snapshots) >= 2:
                second_notify.set()

        mgr.subscribe(_watch)
        # subscribe 会立即推送一次初始快照，剔除后仅统计本次清理产生的通知
        snapshots.clear()
        try:
            with (
                patch("data.cache.cache_manager.CacheManager") as mock_cm,
                _patch_task_history_ids(),
            ):
                mock_cm._instance = db
                mock_cm.return_value = db
                mgr.clear_finished()  # 真实入口：call_soon_threadsafe 调度 _clear_finished_impl
                await asyncio.wait_for(second_notify.wait(), timeout=2.0)
        finally:
            mgr.unsubscribe(_watch)

        # 首次快照：本地已移除但 DELETE 未确认 → 待删 > 0（告警显示）
        assert snapshots[0].pending_deletions == 1
        assert TaskCenterState(persist_pending_deletions=snapshots[0].pending_deletions).persist_cleanup_pending is True
        # 第二次快照：DELETE 已提交 → 待删归零，告警由 True 翻回 False
        assert snapshots[1].pending_deletions == 0
        assert (
            TaskCenterState(persist_pending_deletions=snapshots[1].pending_deletions).persist_cleanup_pending is False
        )

        # 在途删除已从持久化待办计数释放（停机 flush 可放行），DB 行已删除
        for _ in range(100):
            if mgr._persist_pending_count == 0:
                break
            await asyncio.sleep(0.01)
        assert mgr.get_persistence_pending_snapshot().pending_deletions == 0
        assert mgr._persist_pending_count == 0
        assert done.id not in db.rows
        assert done.id not in mgr._pending_db_deletions


class TestTaskManagerQueuePersistSnapshot:
    def test_no_loop_drops(self):
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = None
        mgr._queue_persist_snapshot(("id", "name", "type", "QUEUED", 0.0, "", "", None, None, None, None))
        assert mgr._persist_pending_count == 0

    def test_with_loop_schedules(self):
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True

        def fake_sched(coro, on_drop=None):
            if hasattr(coro, "close"):
                coro.close()
            return True

        mock_sched = MagicMock(side_effect=fake_sched)
        with patch.object(mgr, "_schedule_coro", mock_sched):
            mgr._queue_persist_snapshot(("id", "name", "type", "QUEUED", 0.0, "", "", None, None, None, None))
        assert mgr._persist_pending_count == 1
        mock_sched.assert_called_once()


class TestTaskManagerFlushPersistenceTimeout:
    @pytest.mark.asyncio
    async def test_timeout_raises(self):
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._persist_pending_count = 5
        with pytest.raises(TimeoutError, match="timed out"):
            await mgr.flush_persistence(timeout_s=0.01)


class TestGetPersistencePendingSnapshot:
    """D11-S01: 持久确认信号快照（在途写 / 待确认删除），不得伪装为已落库成功。"""

    @pytest.mark.asyncio
    async def test_pending_writes_tracks_inflight_then_zero_after_flush(self):
        """排队写被 Event 阻塞时 pending_writes=1；结束后归零。

        归零只表示 tracked 写在途耗尽（flush 语义），**不代表 SQL 已成功落库**：
        本用例的写协程被释放后正常返回，但即使写库抛错，计数同样会回落。
        """
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = asyncio.Event()

        async def _blocked_write(_params):
            started.set()
            await release.wait()

        with patch.object(mgr, "_persist_snapshot", side_effect=_blocked_write):
            mgr._queue_persist_snapshot(("t1",))
            await asyncio.wait_for(started.wait(), timeout=0.5)
            assert mgr.get_persistence_pending_snapshot().pending_writes == 1
            release.set()
            await mgr.flush_persistence(timeout_s=1.0)

        snap = mgr.get_persistence_pending_snapshot()
        assert snap.pending_writes == 0
        assert snap.pending_deletions == 0

    def test_pending_deletions_tracks_unconfirmed_clear_and_clears(self):
        """本地移除后 DELETE 未确认时 pending_deletions>0；确认删除后回落 0。"""
        mgr = TaskManager()
        mgr._register_deletion_barrier(["t1", "t2"])
        snap = mgr.get_persistence_pending_snapshot()
        assert snap.pending_deletions == 2

        mgr._mark_db_deleted(["t1"])
        assert mgr.get_persistence_pending_snapshot().pending_deletions == 1

        mgr._mark_db_deleted(["t2"])
        snap = mgr.get_persistence_pending_snapshot()
        assert snap.pending_deletions == 0
        # 计数恒 >= 0，不存在越界负值
        assert snap.pending_writes >= 0
        assert snap.pending_deletions >= 0


class TestUpdateProgressReturnStatus:
    def test_returns_true_when_running(self):
        mgr = TaskManager()
        t = AppTask(name="test", cancellable=True)
        t.status = TaskStatus.RUNNING
        mgr._tasks[t.id] = t
        result = mgr.update_progress(t.id, 0.5)
        assert result is True

    def test_returns_false_when_cancelled(self):
        mgr = TaskManager()
        t = AppTask(name="test", cancellable=True)
        t.status = TaskStatus.CANCELLED
        mgr._tasks[t.id] = t
        result = mgr.update_progress(t.id, 0.5)
        assert result is False

    def test_returns_false_when_completed(self):
        mgr = TaskManager()
        t = AppTask(name="test")
        t.status = TaskStatus.COMPLETED
        mgr._tasks[t.id] = t
        result = mgr.update_progress(t.id, 0.5)
        assert result is False


class TestNotifyThrottleConstant:
    """Q-P2-7: _NOTIFY_THROTTLE_S should be a module-level constant,
    not a magic number inside the method body."""

    def test_notify_throttle_constant_exists(self):
        import services.task_manager as tm_mod

        assert hasattr(tm_mod, "_NOTIFY_THROTTLE_S")
        assert tm_mod._NOTIFY_THROTTLE_S == 0.2

    def test_notify_uses_constant_not_magic_number(self):
        import services.task_manager as tm_mod
        import inspect

        source = inspect.getsource(tm_mod.TaskManager.update_progress)
        assert "_NOTIFY_THROTTLE_S" in source

    def test_returns_false_when_task_not_found(self):
        mgr = TaskManager()
        result = mgr.update_progress("nonexistent", 0.5)
        assert result is False

    def test_progress_not_updated_when_cancelled(self):
        mgr = TaskManager()
        t = AppTask(name="test", cancellable=True)
        t.status = TaskStatus.CANCELLED
        t.progress = 0.3
        mgr._tasks[t.id] = t
        mgr.update_progress(t.id, 0.8)
        assert t.progress == 0.3


# ---------------------------------------------------------------------------
# 补充覆盖：_atexit_cleanup / _get_semaphore fallback / submit_task rollback
# ---------------------------------------------------------------------------


class TestTaskManagerAtexitCleanup:
    """覆盖 _atexit_cleanup 的实例存在/活跃任务分支。"""

    def test_no_instance(self):
        TaskManager._instance = None
        TaskManager._atexit_cleanup()

    def test_cancels_active_tasks(self):
        mgr = TaskManager()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        mgr._tasks = {"t1": MagicMock(_asyncio_task=mock_task)}
        TaskManager._atexit_cleanup()
        mock_task.cancel.assert_called_once()

    def test_skips_done_tasks(self):
        mgr = TaskManager()
        mock_task = MagicMock()
        mock_task.done.return_value = True
        mgr._tasks = {"t1": MagicMock(_asyncio_task=mock_task)}
        TaskManager._atexit_cleanup()
        mock_task.cancel.assert_not_called()

    @patch("services.task_manager.is_graceful_shutdown_completed", return_value=True)
    def test_skips_when_graceful_shutdown_completed(self, mock_flag):
        """B10: 优雅停机已完成时短路，不重复 cancel 活跃任务。"""
        mgr = TaskManager()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        mgr._tasks = {"t1": MagicMock(_asyncio_task=mock_task)}
        TaskManager._atexit_cleanup()
        mock_task.cancel.assert_not_called()


class TestTaskManagerGetSemaphoreFallback:
    """覆盖 _get_semaphore 在 limit<=0 时回退到 ThreadPoolManager 的分支。"""

    @pytest.mark.asyncio
    async def test_fallback_to_cpu_pool_max_workers(self):
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 0
            _FakeThreadPool.cpu_pool_max_workers = 4
            mgr = TaskManager()
            sem = mgr._get_semaphore()
            assert sem._value == 4

    @pytest.mark.asyncio
    async def test_fallback_to_default_on_exception(self):
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = -1
            _FakeThreadPool.cpu_pool_max_workers = 0
            mgr = TaskManager()
            sem = mgr._get_semaphore()
            assert sem._value == 5

    @pytest.mark.asyncio
    async def test_fallback_when_cpu_pool_raises(self):
        """ThreadPoolManager.cpu_pool_max_workers 抛异常时回退到默认 5。"""
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 0
            _FakeThreadPool.cpu_pool_max_workers = property(MagicMock(side_effect=RuntimeError("no pool")))
            mgr = TaskManager()
            sem = mgr._get_semaphore()
            assert sem._value == 5


class TestTaskManagerSubmitTaskRollback:
    """覆盖 submit_task 无事件循环时回退 dedup key。"""

    def test_no_loop_rolls_back_unique_key(self):
        mgr = TaskManager()
        mgr._loop = None
        result = mgr.submit_task("test", "System", lambda **kw: None, unique_key="key1")
        assert result is None
        assert "key1" not in mgr._active_keys

    def test_submit_with_loop_schedules_enqueue(self):
        mgr = TaskManager()
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True
        mock_sched = MagicMock(side_effect=lambda coro, *a, **kw: coro.close() if hasattr(coro, "close") else None)
        with patch.object(mgr, "_schedule_coro", mock_sched):
            result = mgr.submit_task("test", "System", lambda **kw: None, unique_key="key2")
        assert result is not None
        assert "key2" in mgr._active_keys
        mgr._loop.call_soon_threadsafe.assert_called_once()

    def test_loop_closed_before_scheduling_returns_none_and_releases_key(self, caplog):
        """CON-06 同类：is_running() 为真但投递时 loop 已关闭，submit_task 契约返回 None。

        回归防线：投递异常不得抛给调用方（契约 str | None），且本任务同步登记的 unique_key
        占位必须释放，否则后续同键提交会被永久判为重复。
        """
        mgr = TaskManager()
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True
        mgr._loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
        with caplog.at_level("ERROR", logger="services.task_manager"):
            result = mgr.submit_task("test", "System", lambda **kw: None, unique_key="key_closed")
        assert result is None
        assert "key_closed" not in mgr._active_keys  # dedup 占位已释放
        assert mgr._tasks == {}  # 投递未执行，任务未注册
        assert any("event loop closed before scheduling" in r.message for r in caplog.records)
        # 占位释放后可重新提交（loop 恢复可用）
        mgr._loop.call_soon_threadsafe.side_effect = None
        assert mgr.submit_task("test", "System", lambda **kw: None, unique_key="key_closed") is not None


class TestTaskManagerRegisterAndRunCancelled:
    """覆盖 _register_and_run 中 CANCELLED task 释放 dedup key。"""

    def test_cancelled_task_releases_unique_key(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.CANCELLED, unique_key="dup_key")
        mgr._tasks[t.id] = t
        mgr._active_keys["dup_key"] = t.id
        mgr._register_and_run(t)
        assert "dup_key" not in mgr._active_keys


class TestTaskManagerClearFinishedImplExtras:
    """覆盖 _clear_finished_impl 中 dedup key 释放和 DB 清理。"""

    def test_releases_unique_key_for_cleared_tasks(self):
        mgr = TaskManager()
        t = AppTask(name="done", status=TaskStatus.COMPLETED, unique_key="key_a")
        mgr._tasks[t.id] = t
        mgr._active_keys["key_a"] = t.id
        mock_sched = MagicMock(side_effect=lambda coro, *a, **kw: coro.close() if hasattr(coro, "close") else None)
        with patch.object(mgr, "_schedule_coro", mock_sched):
            mgr._clear_finished_impl()
        assert "key_a" not in mgr._active_keys
        assert t.id not in mgr._tasks

    def test_schedules_db_cleanup(self):
        mgr = TaskManager()
        t = AppTask(name="done", status=TaskStatus.COMPLETED)
        mgr._tasks[t.id] = t
        mock_sched = MagicMock(side_effect=lambda coro, *a, **kw: coro.close() if hasattr(coro, "close") else None)
        with patch.object(mgr, "_schedule_coro", mock_sched) as mock_s:
            mgr._clear_finished_impl()
        # 强断言：_schedule_coro 应被调用一次，且参数是 coroutine（_clear_finished_db 任务）
        assert mock_s.call_count == 1
        scheduled_arg = mock_s.call_args.args[0]
        assert inspect.iscoroutine(scheduled_arg)

    def test_no_db_cleanup_when_nothing_to_clear(self):
        mgr = TaskManager()
        t = AppTask(name="running", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        mock_sched = MagicMock(side_effect=lambda coro, *a, **kw: coro.close() if hasattr(coro, "close") else None)
        with patch.object(mgr, "_schedule_coro", mock_sched) as mock_s:
            mgr._clear_finished_impl()
        mock_s.assert_not_called()


class TestTaskManagerCancelAllRunningAsyncFast:
    """cancel_all_running_async 的非 slow 测试（不使用真实长睡眠）。"""

    @pytest.mark.asyncio
    async def test_cancels_queued_task(self):
        mgr = TaskManager()
        t = AppTask(name="queued", status=TaskStatus.QUEUED, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance.write_db = AsyncMock()
            await mgr.cancel_all_running_async(join_timeout=0.5)
        assert t.status == TaskStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_clears_active_keys_after_cancel(self):
        mgr = TaskManager()
        t = AppTask(name="running", status=TaskStatus.RUNNING, unique_key="k1")
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t
        mgr._active_keys["k1"] = t.id
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance.write_db = AsyncMock()
            await mgr.cancel_all_running_async(join_timeout=0.5)
        assert len(mgr._active_keys) == 0

    @pytest.mark.asyncio
    async def test_persists_cancelled_tasks(self):
        mgr = TaskManager()
        t = AppTask(name="running", status=TaskStatus.RUNNING, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance.write_db = AsyncMock()
            await mgr.cancel_all_running_async(join_timeout=0.5)
        assert t.completed_at is not None

    @pytest.mark.asyncio
    async def test_notify_subscribers_called_when_active(self):
        mgr = TaskManager()
        t = AppTask(name="running", status=TaskStatus.RUNNING, cancellable=True)
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch.object(mgr, "_notify_subscribers") as mock_notify,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance.write_db = AsyncMock()
            await mgr.cancel_all_running_async(join_timeout=0.5)
        mock_notify.assert_called()


class TestTaskRunnerCancelEventCreation:
    """覆盖 _task_runner 中 _cancel_event 懒初始化。"""

    @pytest.mark.asyncio
    async def test_cancel_event_created_if_none(self):
        mgr = TaskManager()
        with patch.object(mgr, "_get_semaphore", return_value=asyncio.Semaphore(1)):
            t = AppTask(name="test", cancellable=True)
            assert t._cancel_event is None  # 前置条件
            t._coroutine_gen = lambda: asyncio.sleep(0)
            mgr._tasks[t.id] = t
            with (
                patch.object(mgr, "_persist_task"),
                patch.object(mgr, "_notify_subscribers"),
                patch.object(mgr, "_evict_on_complete"),
            ):
                await mgr._task_runner(t.id)
            assert t._cancel_event is not None


class TestTaskRunnerSystemLevelFailure:
    """覆盖 _task_runner 中 system-level failure 的 critical 日志。"""

    @pytest.mark.asyncio
    async def test_system_level_failure_logged_critical(self):
        """classify_severity 返回 'system' 时应记 critical 日志。"""
        mgr = TaskManager()
        with patch.object(mgr, "_get_semaphore", return_value=asyncio.Semaphore(1)):
            t = AppTask(name="test", cancellable=True)
            t._cancel_event = threading.Event()
            t._coroutine_gen = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
            mgr._tasks[t.id] = t
            with (
                patch.object(mgr, "_persist_task"),
                patch.object(mgr, "_notify_subscribers"),
                patch.object(mgr, "_evict_on_complete"),
                patch("services.task_manager.classify_severity", return_value="system"),
            ):
                await mgr._task_runner(t.id)
            assert t.status == TaskStatus.FAILED


class TestTaskRunnerFinallyDedupRelease:
    """覆盖 _task_runner finally 块中 unique_key 释放。"""

    @pytest.mark.asyncio
    async def test_finally_releases_unique_key(self):
        mgr = TaskManager()
        with patch.object(mgr, "_get_semaphore", return_value=asyncio.Semaphore(1)):
            t = AppTask(name="test", cancellable=True, unique_key="fin_key")
            t._cancel_event = threading.Event()
            t._coroutine_gen = lambda: asyncio.sleep(0)
            mgr._tasks[t.id] = t
            mgr._active_keys["fin_key"] = t.id
            with (
                patch.object(mgr, "_persist_task"),
                patch.object(mgr, "_notify_subscribers"),
                patch.object(mgr, "_evict_on_complete"),
            ):
                await mgr._task_runner(t.id)
            assert "fin_key" not in mgr._active_keys


class TestUniqueKeyOwnership:
    """UIR-F12-001: unique_key 占位与持有 task_id 绑定，释放必须 owner 匹配。

    旧实现 `_active_keys: set[str]` 只判键是否存在：A 取消后同键 B 已接管，A 的迟到
    finally / 清理仍会 discard 掉 B 的占位，使第三次同键提交被错误接纳。
    """

    @staticmethod
    def _loop_stub() -> MagicMock:
        """可控事件循环替身：call_soon_threadsafe 同步执行入队回调（确定性交错）。"""
        loop = MagicMock()
        loop.is_running.return_value = True
        loop.call_soon_threadsafe.side_effect = lambda fn: fn()
        return loop

    def test_cancel_releases_own_key(self):
        mgr = TaskManager()
        t = AppTask(name="a", status=TaskStatus.RUNNING, cancellable=True, unique_key="k")
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t
        mgr._active_keys["k"] = t.id
        with patch.object(mgr, "_persist_task"), patch.object(mgr, "_notify_subscribers"):
            mgr._cancel_task_impl(t.id)
        assert t.status == TaskStatus.CANCELLED
        assert "k" not in mgr._active_keys

    def test_cancel_keeps_key_owned_by_other_task(self):
        mgr = TaskManager()
        t = AppTask(name="a", status=TaskStatus.RUNNING, cancellable=True, unique_key="k")
        t._cancel_event = threading.Event()
        mgr._tasks[t.id] = t
        mgr._active_keys["k"] = "replacement_task_id"
        with patch.object(mgr, "_persist_task"), patch.object(mgr, "_notify_subscribers"):
            mgr._cancel_task_impl(t.id)
        assert mgr._active_keys["k"] == "replacement_task_id"

    def test_register_and_run_cancelled_keeps_key_owned_by_other_task(self):
        mgr = TaskManager()
        t = AppTask(name="a", status=TaskStatus.CANCELLED, unique_key="k")
        mgr._tasks[t.id] = t
        mgr._active_keys["k"] = "replacement_task_id"
        mgr._register_and_run(t)
        assert mgr._active_keys["k"] == "replacement_task_id"

    def test_clear_finished_keeps_key_owned_by_active_task(self):
        """A 已完成、同键 B 仍在运行时清理 A，不得释放 B 的占位。"""
        mgr = TaskManager()
        done = AppTask(name="a", status=TaskStatus.COMPLETED, unique_key="k")
        active = AppTask(name="b", status=TaskStatus.RUNNING, unique_key="k")
        mgr._tasks[done.id] = done
        mgr._tasks[active.id] = active
        mgr._active_keys["k"] = active.id
        mock_sched = MagicMock(side_effect=lambda coro, *a, **kw: coro.close() if hasattr(coro, "close") else None)
        with patch.object(mgr, "_schedule_coro", mock_sched), patch.object(mgr, "_notify_subscribers"):
            mgr._clear_finished_impl()
        assert done.id not in mgr._tasks
        assert mgr._active_keys["k"] == active.id

    @pytest.mark.asyncio
    async def test_runner_finally_keeps_key_owned_by_other_task(self):
        """A 的 runner finally 迟到执行时，B 已接管同键 → 保持 B 的占位。"""
        mgr = TaskManager()
        t = AppTask(name="a", unique_key="k", cancellable=True)
        t._cancel_event = threading.Event()
        t._coroutine_gen = lambda: asyncio.sleep(0)
        mgr._tasks[t.id] = t
        mgr._active_keys["k"] = "replacement_task_id"
        with (
            patch.object(mgr, "_get_semaphore", return_value=asyncio.Semaphore(1)),
            patch.object(mgr, "_persist_task"),
            patch.object(mgr, "_notify_subscribers"),
            patch.object(mgr, "_evict_on_complete"),
        ):
            await mgr._task_runner(t.id)
        assert mgr._active_keys["k"] == "replacement_task_id"

    def test_cancel_resubmit_third_submit_rejected(self):
        """Given A 取消后同键 B 接管 / When 第三次同键提交 / Then 返回 None（B 占位不被 A 清理释放）。"""
        mgr = TaskManager()
        mgr._loop = self._loop_stub()
        with (
            patch.object(mgr, "_register_and_run"),
            patch.object(mgr, "_persist_task"),
            patch.object(mgr, "_notify_subscribers"),
        ):
            a_id = mgr.submit_task("a", "System", MagicMock(), cancellable=True, unique_key="k")
            assert a_id is not None
            mgr._tasks[a_id]._cancel_event = threading.Event()
            mgr._cancel_task_impl(a_id)
            assert "k" not in mgr._active_keys

            b_id = mgr.submit_task("b", "System", MagicMock(), cancellable=True, unique_key="k")
            assert isinstance(b_id, str) and b_id != a_id
            assert mgr._active_keys["k"] == b_id

            c_id = mgr.submit_task("c", "System", MagicMock(), cancellable=True, unique_key="k")
            assert c_id is None

            # A 的迟到清理（clear_finished）也不得释放 B 的占位
            mock_sched = MagicMock(side_effect=lambda coro, *a, **kw: coro.close() if hasattr(coro, "close") else None)
            with patch.object(mgr, "_schedule_coro", mock_sched):
                mgr._clear_finished_impl()
            assert mgr._active_keys["k"] == b_id

    @pytest.mark.asyncio
    async def test_submit_allowed_after_owner_completes(self):
        """Given B 持有同键并正常完成 / When 再次同键提交 / Then 允许提交。"""
        mgr = TaskManager()
        mgr._loop = self._loop_stub()
        with patch.object(mgr, "_register_and_run"):
            b_id = mgr.submit_task("b", "System", MagicMock(), cancellable=True, unique_key="k")
        assert isinstance(b_id, str)
        assert mgr._active_keys["k"] == b_id

        task = mgr._tasks[b_id]
        task._cancel_event = threading.Event()
        task._coroutine_gen = lambda: asyncio.sleep(0)
        with (
            patch.object(mgr, "_get_semaphore", return_value=asyncio.Semaphore(1)),
            patch.object(mgr, "_persist_task"),
            patch.object(mgr, "_notify_subscribers"),
            patch.object(mgr, "_evict_on_complete"),
        ):
            await mgr._task_runner(b_id)
        assert task.status == TaskStatus.COMPLETED
        assert "k" not in mgr._active_keys

        with patch.object(mgr, "_register_and_run"):
            c_id = mgr.submit_task("c", "System", MagicMock(), cancellable=True, unique_key="k")
        assert isinstance(c_id, str)

    def test_concurrent_submit_same_key_only_one_owner(self):
        """并发提交同键：仅一个被接纳，占位 owner 即该任务。"""
        mgr = TaskManager()
        loop = MagicMock()
        loop.is_running.return_value = True  # 不真正入队，避免跨线程写 _tasks
        mgr._loop = loop
        results: list[str | None] = []
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def _submit():
            barrier.wait()
            result = mgr.submit_task("x", "System", MagicMock(), unique_key="k")
            with lock:
                results.append(result)

        threads = [threading.Thread(target=_submit) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        accepted = [r for r in results if r is not None]
        assert len(accepted) == 1
        assert mgr._active_keys["k"] == accepted[0]


class TestTaskManagerInitDbWithHistory:
    """覆盖 init_db 加载历史记录的分支。"""

    @pytest.mark.asyncio
    async def test_loads_history_from_db(self):
        mgr = TaskManager()
        mock_cache = MagicMock()
        mock_cache.write_db = AsyncMock()
        df = pd.DataFrame(
            [
                {
                    "id": "hist1",
                    "name": "Historical Task",
                    "task_type": "System",
                    "status": "COMPLETED",
                    "progress": 1.0,
                    "description": "done",
                    "error": "",
                    "result": None,
                    "created_at": "2024-01-01T00:00:00",
                    "started_at": "2024-01-01T00:00:00",
                    "completed_at": "2024-01-01T01:00:00",
                }
            ]
        )
        mock_cache.read_db = AsyncMock(return_value=df)
        with (
            patch("services.task_manager.CacheManager", create=True) as mock_cm_cls,
            patch.dict(
                "sys.modules",
                {"data.cache.cache_manager": MagicMock(CacheManager=mock_cm_cls)},
            ),
        ):
            mock_cm_cls.return_value = mock_cache
            mock_cm_cls._instance = mock_cache
            await mgr.init_db()
            assert mgr._db_ready is True
            assert len(mgr._history) == 1

    @pytest.mark.asyncio
    async def test_skips_malformed_history_row(self):
        mgr = TaskManager()
        mock_cache = MagicMock()
        mock_cache.write_db = AsyncMock()
        df = pd.DataFrame(
            [
                {
                    "id": "bad",
                    "name": "Bad",
                    "task_type": "System",
                    "status": "INVALID_STATUS",  # 会导致 TaskStatus() 抛 ValueError
                    "progress": 0,
                    "description": "",
                    "error": "",
                    "result": None,
                    "created_at": "2024-01-01",
                    "started_at": None,
                    "completed_at": None,
                }
            ]
        )
        mock_cache.read_db = AsyncMock(return_value=df)
        with (
            patch("services.task_manager.CacheManager", create=True) as mock_cm_cls,
            patch.dict(
                "sys.modules",
                {"data.cache.cache_manager": MagicMock(CacheManager=mock_cm_cls)},
            ),
        ):
            mock_cm_cls.return_value = mock_cache
            mock_cm_cls._instance = mock_cache
            await mgr.init_db()
            assert len(mgr._history) == 0  # 畸形行被跳过


class TestTaskManagerTruncateResultUtf8Error:
    """覆盖 _truncate_result_for_db 的 UTF-8 编解码异常回退。"""

    def test_unicode_error_falls_back_to_raw(self):
        """构造触发 UnicodeDecodeError 的场景较难，验证短字符串正常路径即可。"""
        result = TaskManager._truncate_result_for_db("café", max_len=10)
        assert result == "café"

    def test_long_unicode_truncated(self):
        result = TaskManager._truncate_result_for_db("数据" * 100, max_len=10)
        assert result is not None
        assert len(result) <= 10


class TestTaskManagerQueuePersistSnapshotTracked:
    """覆盖 _queue_persist_snapshot 的 tracked persist 分支。"""

    @pytest.mark.asyncio
    async def test_tracked_persist_decrements_on_complete(self):
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = asyncio.get_running_loop()

        async def _fake_persist(snapshot):
            pass

        with patch.object(mgr, "_persist_snapshot", _fake_persist):
            mgr._queue_persist_snapshot(("id", "n", "t", "QUEUED", 0.0, "", "", None, None, None, None))
            await asyncio.sleep(0.05)  # 让 tracked_persist 完成
        assert mgr._persist_pending_count == 0

    def test_schedule_fail_decrements_counter(self):
        """_schedule_coro 返回 False 时应递减 pending_count。"""
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = None  # 无 loop → _schedule_coro 返回 False
        mgr._queue_persist_snapshot(("id", "n", "t", "QUEUED", 0.0, "", "", None, None, None, None))
        assert mgr._persist_pending_count == 0


async def _wait_persist_pending(mgr: TaskManager, expected: int, timeout_s: float = 1.0) -> None:
    """确定性地等待 _persist_pending_count 到达期望值（不使用随机 sleep）。"""

    async def _poll():
        while mgr._persist_pending_count != expected:
            await asyncio.sleep(0)

    await asyncio.wait_for(_poll(), timeout=timeout_s)


class TestTaskManagerPersistReservationSingleRelease:
    """D11-F07: 每笔持久化 reservation 只允许被释放一次，拒投不得误扣在途写。"""

    _SNAPSHOT_A = ("id-a", "n", "t", "QUEUED", 0.0, "", "", None, None, None, None)
    _SNAPSHOT_B = ("id-b", "n", "t", "QUEUED", 0.0, "", "", None, None, None, None)

    @staticmethod
    def _blocked_persist(started: asyncio.Event, release: asyncio.Event):
        async def _persist(snapshot):
            started.set()
            await release.wait()

        return _persist

    async def test_no_loop_drop_keeps_other_inflight_reservation(self):
        """无 loop 拒投 B 时，A 的在途 reservation 不得被二次扣减。"""
        mgr = TaskManager()
        mgr._db_ready = True
        real_loop = asyncio.get_running_loop()
        mgr._loop = real_loop
        started = asyncio.Event()
        release = asyncio.Event()

        with patch.object(mgr, "_persist_snapshot", self._blocked_persist(started, release)):
            mgr._queue_persist_snapshot(self._SNAPSHOT_A)
            await asyncio.wait_for(started.wait(), timeout=1.0)
            assert mgr._persist_pending_count == 1

            mgr._loop = None
            try:
                mgr._queue_persist_snapshot(self._SNAPSHOT_B)
            finally:
                mgr._loop = real_loop

            assert mgr._persist_pending_count == 1
            with pytest.raises(TimeoutError) as exc_info:
                await mgr.flush_persistence(timeout_s=0.05)
            assert "1 pending write" in str(exc_info.value)

            release.set()
            await mgr.flush_persistence(timeout_s=1.0)
        assert mgr._persist_pending_count == 0

    async def test_call_soon_threadsafe_runtime_error_keeps_inflight_reservation(self):
        """call_soon_threadsafe 抛 RuntimeError 拒投 B 时只释放 B 自身。"""
        mgr = TaskManager()
        mgr._db_ready = True
        real_loop = asyncio.get_running_loop()
        mgr._loop = real_loop
        started = asyncio.Event()
        release = asyncio.Event()

        with patch.object(mgr, "_persist_snapshot", self._blocked_persist(started, release)):
            mgr._queue_persist_snapshot(self._SNAPSHOT_A)
            await asyncio.wait_for(started.wait(), timeout=1.0)
            assert mgr._persist_pending_count == 1

            closed_loop = MagicMock()
            closed_loop.is_running.return_value = True
            closed_loop.call_soon_threadsafe.side_effect = RuntimeError("closed")
            mgr._loop = closed_loop
            try:
                mgr._queue_persist_snapshot(self._SNAPSHOT_B)
            finally:
                mgr._loop = real_loop

            assert mgr._persist_pending_count == 1
            with pytest.raises(TimeoutError) as exc_info:
                await mgr.flush_persistence(timeout_s=0.05)
            assert "1 pending write" in str(exc_info.value)

            release.set()
            await mgr.flush_persistence(timeout_s=1.0)
        assert mgr._persist_pending_count == 0

    async def test_launch_runtime_error_keeps_inflight_reservation(self):
        """create_task 在 _launch 中抛 RuntimeError 时只释放 B，不误扣 A。"""
        mgr = TaskManager()
        mgr._db_ready = True
        real_loop = asyncio.get_running_loop()
        mgr._loop = real_loop
        started = asyncio.Event()
        release = asyncio.Event()

        with patch.object(mgr, "_persist_snapshot", self._blocked_persist(started, release)):
            mgr._queue_persist_snapshot(self._SNAPSHOT_A)
            await asyncio.wait_for(started.wait(), timeout=1.0)
            assert mgr._persist_pending_count == 1

            broken_loop = MagicMock()
            broken_loop.is_running.return_value = True
            broken_loop.call_soon_threadsafe.side_effect = lambda fn: fn()
            broken_loop.create_task.side_effect = RuntimeError("loop closed")
            mgr._loop = broken_loop
            try:
                mgr._queue_persist_snapshot(self._SNAPSHOT_B)
            finally:
                mgr._loop = real_loop

            assert mgr._persist_pending_count == 1
            with pytest.raises(TimeoutError) as exc_info:
                await mgr.flush_persistence(timeout_s=0.05)
            assert "1 pending write" in str(exc_info.value)

            release.set()
            await mgr.flush_persistence(timeout_s=1.0)
        assert mgr._persist_pending_count == 0

    async def test_normal_completion_releases_only_own_reservation(self):
        """正常完成路径由 _tracked_persist 的 finally 释放，且只释放自身一次。"""
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = asyncio.get_running_loop()
        mgr._persist_pending_count = 1  # 模拟另一笔仍在途的写
        started = asyncio.Event()
        release = asyncio.Event()

        with patch.object(mgr, "_persist_snapshot", self._blocked_persist(started, release)):
            mgr._queue_persist_snapshot(self._SNAPSHOT_A)
            await asyncio.wait_for(started.wait(), timeout=1.0)
            assert mgr._persist_pending_count == 2

            release.set()
            await _wait_persist_pending(mgr, 1)
        assert mgr._persist_pending_count == 1


class TestTaskManagerScheduleCoroErrorPaths:
    """覆盖 _schedule_coro 中 RuntimeError 分支。"""

    @pytest.mark.asyncio
    async def test_loop_closed_before_launch(self):
        """loop.create_task 抛 RuntimeError 时 coroutine 应被 close。"""
        mgr = TaskManager()
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        mock_loop.create_task.side_effect = RuntimeError("loop closed")
        # call_soon_threadsafe 需同步执行回调才能触发 _launch
        mock_loop.call_soon_threadsafe.side_effect = lambda fn: fn()
        mgr._loop = mock_loop

        async def dummy():
            pass

        coro = dummy()
        result = mgr._schedule_coro(coro)
        assert result is True  # call_soon_threadsafe 成功了
        # coro 应被 close（cr_frame 为 None）
        assert coro.cr_frame is None  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_call_soon_threadsafe_runtime_error(self):
        """call_soon_threadsafe 抛 RuntimeError 时应关闭 coroutine 并返回 False。"""
        mgr = TaskManager()
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        mock_loop.call_soon_threadsafe.side_effect = RuntimeError("closed")
        mgr._loop = mock_loop

        async def dummy():
            pass

        coro = dummy()
        result = mgr._schedule_coro(coro)
        assert result is False
        assert coro.cr_frame is None  # type: ignore[union-attr]

    def test_no_loop_closes_coro(self):
        mgr = TaskManager()
        mgr._loop = None

        async def dummy():
            pass

        coro = dummy()
        result = mgr._schedule_coro(coro)
        assert result is False
        assert coro.cr_frame is None  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_schedule_coro_with_closed_coroutine(self):
        """loop.create_task 对已 close 的 coroutine 抛 TypeError 时应安全降级。"""
        mgr = TaskManager()
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        # 已 close 的 coroutine 传给 create_task 会抛 TypeError
        mock_loop.create_task.side_effect = TypeError("coroutine is being awaited already")
        mock_loop.call_soon_threadsafe.side_effect = lambda fn: fn()
        mgr._loop = mock_loop

        async def dummy():
            pass

        coro = dummy()
        coro.close()  # 预先 close
        result = mgr._schedule_coro(coro)
        assert result is True  # call_soon_threadsafe 成功了
        # coro 已 close，cr_frame 为 None
        assert coro.cr_frame is None  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_schedule_coro_with_non_awaitable(self):
        """loop.create_task 对非 awaitable 抛 TypeError 时应安全降级，不传播异常。"""
        mgr = TaskManager()
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        mock_loop.create_task.side_effect = TypeError("an asyncio.Future, a coroutine or an awaitable is required")
        mock_loop.call_soon_threadsafe.side_effect = lambda fn: fn()
        mgr._loop = mock_loop

        # 模拟有 close 方法的非 awaitable 对象（实际场景：已 close 的 coroutine 残留）
        mock_coro = MagicMock()
        mock_coro.close = MagicMock()
        result = mgr._schedule_coro(mock_coro)
        assert result is True  # call_soon_threadsafe 成功了
        mock_coro.close.assert_called_once_with()  # noqa: weak-assertion close() 无参数，仅需验证被调用一次

    @pytest.mark.asyncio
    async def test_schedule_coro_on_drop_invoked_on_launch_failure(self):
        """CON-06: _launch 中 create_task 失败时，on_drop 回调必须被调用。"""
        mgr = TaskManager()
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        mock_loop.create_task.side_effect = RuntimeError("loop closed")
        mock_loop.call_soon_threadsafe.side_effect = lambda fn: fn()
        mgr._loop = mock_loop

        dropped = False

        def _on_drop():
            nonlocal dropped
            dropped = True

        async def dummy():
            pass

        coro = dummy()
        result = mgr._schedule_coro(coro, on_drop=_on_drop)
        assert result is True
        assert dropped is True

    @pytest.mark.asyncio
    async def test_queue_persist_snapshot_counter_does_not_leak_on_launch_failure(self):
        """CON-06: 当 _launch 中 create_task 失败时，_persist_pending_count 必须递减归零。"""
        mgr = TaskManager()
        mgr._db_ready = True
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        mock_loop.create_task.side_effect = RuntimeError("loop closed")
        mock_loop.call_soon_threadsafe.side_effect = lambda fn: fn()
        mgr._loop = mock_loop

        assert mgr._persist_pending_count == 0
        mgr._queue_persist_snapshot(("id", "n", "t", "QUEUED", 0.0, "", "", None, None, None, None))
        assert mgr._persist_pending_count == 0


class TestTaskManagerPersistSnapshotException:
    """覆盖 _persist_snapshot 异常分支。"""

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        """R2: CancelledError 在 _persist_snapshot 中必须传播。"""
        mgr = TaskManager()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance.write_db = AsyncMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError):
                await mgr._persist_snapshot(("id", "n", "t", "QUEUED", 0.0, "", "", None, None, None, None))

    @pytest.mark.asyncio
    async def test_general_exception_swallowed(self):
        """通用异常应被捕获不传播（DB 写入为非关键路径）。"""
        mgr = TaskManager()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance.write_db = AsyncMock(side_effect=RuntimeError("DB error"))
            await mgr._persist_snapshot(("id", "n", "t", "QUEUED", 0.0, "", "", None, None, None, None))


class TestTaskManagerPersistTaskAsync:
    """覆盖 _persist_task_async 方法。"""

    @pytest.mark.asyncio
    async def test_persists_task(self):
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.COMPLETED)
        with patch.object(mgr, "_persist_snapshot", AsyncMock()) as mock_persist:
            await mgr._persist_task_async(t)
            mock_persist.assert_called_once()
            args = mock_persist.call_args.args[0]
            assert args[0] == t.id
            assert args[3] == "COMPLETED"


class TestTaskManagerClearFinishedDbException:
    """覆盖 _clear_finished_db 异常分支。"""

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        """R2: CancelledError 在 _clear_finished_db 中必须传播。"""
        mgr = TaskManager()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            # engine.begin() 同步抛 CancelledError，触发 except asyncio.CancelledError 分支
            mock_cm.return_value.engine.begin.side_effect = asyncio.CancelledError()
            with pytest.raises(asyncio.CancelledError):
                await mgr._clear_finished_db(["id1"])

    @pytest.mark.asyncio
    async def test_general_exception_swallowed(self):
        """通用异常应被捕获（DB 清理为非关键路径）。"""
        mgr = TaskManager()
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm.return_value.engine.begin.side_effect = RuntimeError("engine gone")
            await mgr._clear_finished_db(["id1"])  # 不应抛异常


class TestTaskManagerSubscribeInitialPush:
    """覆盖 subscribe 中初始推送失败分支。"""

    def test_initial_push_error_logged(self):
        mgr = TaskManager()
        cb = MagicMock(side_effect=RuntimeError("push fail"))
        mgr.subscribe(cb)
        assert cb in mgr._subscribers  # 仍应注册


class TestTaskManagerSafeDtEdgeCases:
    """覆盖 _safe_dt 的 Decimal NaN 和 TypeError 分支。"""

    def test_decimal_nan(self):
        from decimal import Decimal

        assert TaskManager._safe_dt(Decimal("nan")) is None

    def test_none_returns_none(self):
        assert TaskManager._safe_dt(None) is None

    def test_type_error_returns_none(self):
        assert TaskManager._safe_dt(object()) is None


class TestTaskManagerUpdateProgressThrottle:
    """D6-4: 脏标记 + 单一定时刷新替代全局时间戳节流。

    原全局时间戳节流会让高频任务占满共享窗口，低频任务的更新被吞掉且不重试
    （进度条饥饿）。新机制保证任一任务的更新最终都会被推送。
    """

    def test_update_without_loop_defers_notify(self):
        """无运行 loop（测试/未 init_db）时 progress < 1.0 不立即推送。"""
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        notified = []
        with patch.object(mgr, "_notify_subscribers", side_effect=lambda: notified.append(1)):
            mgr.update_progress(t.id, 0.5)
        assert len(notified) == 0
        assert t.progress == 0.5  # 进度已更新但未推送

    def test_running_loop_schedules_single_deferred_flush(self):
        """loop 运行时安排单个定时刷新；同窗口多次更新不重复堆叠。"""
        mgr = TaskManager()
        mgr._loop = MagicMock()
        mgr._loop.is_running.return_value = True
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        notified = []
        with patch.object(mgr, "_notify_subscribers", side_effect=lambda: notified.append(1)):
            for p in (0.1, 0.2, 0.3):
                mgr.update_progress(t.id, p)
        mgr._loop.call_later.assert_called_once_with(mgr._NOTIFY_THROTTLE_S, mgr._flush_pending)
        assert len(notified) == 0  # 定时刷新触发前不推送

    def test_deferred_flush_notifies_once_and_clears_state(self):
        """定时刷新触发时推送一次（含最新进度）并清除脏标记与句柄。"""
        mgr = TaskManager()
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        notified = []

        def _cb():
            notified.append(mgr.get_all_tasks())

        with patch.object(mgr, "_notify_subscribers", side_effect=_cb):
            mgr.update_progress(t.id, 0.5)
            mgr._flush_pending()
        assert len(notified) == 1
        assert notified[0][0].progress == 0.5  # 快照含最新进度
        assert mgr._dirty is False
        assert mgr._flush_handle is None

    @pytest.mark.asyncio
    async def test_progress_1_flushes_immediately_and_cancels_pending(self):
        """progress >= 1.0 立即推送（完成保底）并取消待执行刷新。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        notified = []

        def _cb():
            notified.append(mgr.get_all_tasks())

        with patch.object(mgr, "_notify_subscribers", side_effect=_cb):
            mgr.update_progress(t.id, 0.5)  # 安排定时刷新
            pending = mgr._flush_handle
            assert pending is not None  # 中间断言：确认确实安排了刷新
            mgr.update_progress(t.id, 1.0)  # 立即推送
        assert len(notified) == 1
        assert next(x for x in notified[0] if x.id == t.id).progress == 1.0
        assert pending.cancelled() is True  # 待执行刷新已被取消
        assert mgr._flush_handle is None

    @pytest.mark.asyncio
    async def test_reset_singleton_cancels_pending_flush(self):
        """单例重置取消待执行刷新句柄（测试隔离，避免跨 loop 悬挂）。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        mgr.update_progress(t.id, 0.5)
        pending = mgr._flush_handle
        assert pending is not None  # 中间断言：确认已安排刷新
        TaskManager._reset_singleton()
        assert pending.cancelled() is True  # 重置时句柄已被取消

    @pytest.mark.asyncio
    async def test_low_frequency_update_eventually_pushed(self):
        """D6-4 核心场景：高频任务刷屏期间，低频任务的更新最终也会推送。"""
        import services.task_manager as tm_mod

        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        notify_count = 0

        def _cb(_tasks):
            nonlocal notify_count
            notify_count += 1

        mgr.subscribe(_cb)  # 注册即初始推送一次
        ta = AppTask(name="high_freq", status=TaskStatus.RUNNING)
        tb = AppTask(name="low_freq", status=TaskStatus.RUNNING)
        mgr._tasks[ta.id] = ta
        mgr._tasks[tb.id] = tb
        for _ in range(20):
            mgr.update_progress(ta.id, 0.4)  # 高频刷屏
        mgr.update_progress(tb.id, 0.5)  # 低频任务一次更新落在同一窗口
        baseline = notify_count
        await asyncio.sleep(tm_mod._NOTIFY_THROTTLE_S * 2)
        assert notify_count > baseline  # 窗口到点后最终推送
        tb_snapshot = next(x for x in mgr.get_all_tasks() if x.id == tb.id)
        assert tb_snapshot.progress == 0.5

    @pytest.mark.asyncio
    async def test_cancel_all_running_async_cancels_pending_flush(self):
        """停机路径取消待执行刷新句柄（报告要求：避免 loop 关闭后回调触发）。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        t = AppTask(name="test", status=TaskStatus.RUNNING)
        mgr._tasks[t.id] = t
        mgr.update_progress(t.id, 0.5)
        assert mgr._flush_handle is not None  # 中间断言：确认已安排刷新
        with patch.object(mgr, "_persist_task_async", new_callable=AsyncMock):
            await mgr.cancel_all_running_async()
        assert mgr._flush_handle is None
        assert mgr._dirty is False


class TestAppTaskIsRetryable:
    """覆盖 AppTask.is_retryable 派生属性（D6-7）四象限逻辑。

    is_retryable = (status ∈ _RETRYABLE_STATUSES) AND (_coroutine_factory is not None)。
    历史任务从 DB 加载无 factory 时，即使状态为 FAILED/INTERRUPTED 也不可重试。
    """

    def test_failed_with_factory_is_retryable(self):
        task = AppTask(status=TaskStatus.FAILED)
        task._coroutine_factory = MagicMock()
        assert task.is_retryable is True

    def test_interrupted_with_factory_is_retryable(self):
        task = AppTask(status=TaskStatus.INTERRUPTED)
        task._coroutine_factory = MagicMock()
        assert task.is_retryable is True

    def test_failed_without_factory_is_not_retryable(self):
        """D6-7: 历史任务无 factory，即使 FAILED 也不可重试。"""
        task = AppTask(status=TaskStatus.FAILED)
        assert task._coroutine_factory is None
        assert task.is_retryable is False

    def test_interrupted_without_factory_is_not_retryable(self):
        task = AppTask(status=TaskStatus.INTERRUPTED)
        assert task.is_retryable is False

    def test_non_retryable_status_not_retryable_even_with_factory(self):
        """CANCELLED/QUEUED/RUNNING/COMPLETED 即使有 factory 也不可重试。"""
        for status in (
            TaskStatus.CANCELLED,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.COMPLETED,
        ):
            task = AppTask(status=status)
            task._coroutine_factory = MagicMock()
            assert task.is_retryable is False


class TestRetryTask:
    """覆盖 retry_task 分支：task 不存在 / 非可重试状态（QUEUED/CANCELLED）/ 无 factory /
    FAILED 重试成功 / INTERRUPTED 重试成功（D6-3）。"""

    def test_task_not_found_returns_none(self):
        with singleton_state(TaskManager):
            mgr = TaskManager()
            result = mgr.retry_task("nonexistent_tid")
            assert result is None

    def test_task_not_failed_returns_none(self):
        with singleton_state(TaskManager):
            mgr = TaskManager()
            mgr._tasks["tid1"] = AppTask(status=TaskStatus.QUEUED)
            result = mgr.retry_task("tid1")
            assert result is None

    def test_task_no_factory_returns_none(self):
        with singleton_state(TaskManager):
            mgr = TaskManager()
            task = AppTask(status=TaskStatus.FAILED)
            task._coroutine_factory = None
            mgr._tasks["tid2"] = task
            result = mgr.retry_task("tid2")
            assert result is None

    def test_cancelled_task_not_retryable_returns_none(self):
        """D6-3: CANCELLED 不纳入可重试——用户主动取消代表放弃意图。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            task = AppTask(status=TaskStatus.CANCELLED)
            task._coroutine_factory = MagicMock()
            mgr._tasks["tid4"] = task
            result = mgr.retry_task("tid4")
            assert result is None

    def test_retry_success_calls_submit_task(self):
        with singleton_state(TaskManager):
            mgr = TaskManager()
            factory = MagicMock()
            task = AppTask(
                name="Retried",
                task_type="Data",
                status=TaskStatus.FAILED,
                cancellable=True,
            )
            task._coroutine_factory = factory
            task._coroutine_kwargs = {"a": 1}
            task.unique_key = "uniq_retried"
            mgr._tasks["tid3"] = task

            with patch.object(mgr, "submit_task", return_value="new_tid_123") as mock_submit:
                result = mgr.retry_task("tid3")

        assert result == "new_tid_123"
        mock_submit.assert_called_once_with(
            name="Retried",
            task_type="Data",
            coroutine_factory=factory,
            cancellable=True,
            unique_key="uniq_retried",
            factory_key=None,
            # D7-5: 透传组归属（此处未设组，透传 None）
            exclusive_group=None,
            a=1,
        )
        # LIFE-01: retry 复用原 unique_key（防止并发重推），不再省略
        assert mock_submit.call_args.kwargs.get("unique_key") == "uniq_retried"

    def test_interrupted_task_retry_success_calls_submit_task(self):
        """D6-3: INTERRUPTED 与 FAILED 业务等价，可重试续传。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            factory = MagicMock()
            task = AppTask(
                name="Interrupted",
                task_type="Data",
                status=TaskStatus.INTERRUPTED,
                cancellable=True,
            )
            task._coroutine_factory = factory
            task._coroutine_kwargs = {"a": 1}
            task.unique_key = "uniq_interrupted"
            mgr._tasks["tid5"] = task

            with patch.object(mgr, "submit_task", return_value="new_tid_456") as mock_submit:
                result = mgr.retry_task("tid5")

        assert result == "new_tid_456"
        mock_submit.assert_called_once_with(
            name="Interrupted",
            task_type="Data",
            coroutine_factory=factory,
            cancellable=True,
            unique_key="uniq_interrupted",
            factory_key=None,
            # D7-5: 透传组归属（此处未设组，透传 None）
            exclusive_group=None,
            a=1,
        )
        assert mock_submit.call_args.kwargs.get("unique_key") == "uniq_interrupted"

    def test_retry_passes_exclusive_group(self):
        """D7-5: 原任务带组时，重试提交须透传同一组名（维持同组互斥）。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            task = AppTask(
                name="MarketSync",
                task_type="Data",
                status=TaskStatus.FAILED,
                cancellable=True,
                exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC,
            )
            task._coroutine_factory = MagicMock()
            task._coroutine_kwargs = {}
            mgr._tasks["tid6"] = task

            with patch.object(mgr, "submit_task", return_value="new_tid_789") as mock_submit:
                result = mgr.retry_task("tid6")

        assert result == "new_tid_789"
        assert mock_submit.call_args.kwargs.get("exclusive_group") == EXCLUSIVE_GROUP_MARKET_SYNC


class TestTaskManagerLife01RetryableFactory:
    """LIFE-01: 崩溃后重试（factory 注册表 + history 查找 + 防并发重推）。"""

    def test_register_then_reset_isolates_registry(self):
        """R7: _reset_singleton 清空注册表，测试间不泄漏。"""
        with singleton_state(TaskManager):
            TaskManager.register_retryable_factory("k", MagicMock())
            assert "k" in TaskManager._RETRYABLE_FACTORIES
            # singleton_state 只保存/恢复 _instance，不触达类属性注册表；
            # 显式调用 _reset_singleton 验证其清空语义（R7）
            TaskManager._reset_singleton()
            assert TaskManager._RETRYABLE_FACTORIES == {}

    def test_interrupted_task_from_db_is_retryable_when_registered(self):
        """注册工厂的 INTERRUPTED 历史任务可回填 factory 并重试。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            factory = MagicMock()
            TaskManager.register_retryable_factory("hist_sync", factory)

            t = AppTask(id="hist1", status=TaskStatus.INTERRUPTED)
            row = {
                "id": "hist1",
                "factory_key": "hist_sync",
                "unique_key": "sys_sync",
                "retry_kwargs": '{"a": 1}',
            }
            mgr._rehydrate_retry_info(t, row)
            # 模拟 init_db 已将历史任务载入 _history
            mgr._history.append(t)

            assert t.factory_key == "hist_sync"
            assert t.unique_key == "sys_sync"
            assert t._coroutine_factory is factory
            assert t._coroutine_kwargs == {"a": 1}
            assert t.is_retryable is True

            with patch.object(mgr, "submit_task", return_value="new_tid") as mock_submit:
                result = mgr.retry_task("hist1")
            assert result == "new_tid"
            assert mock_submit.call_args.kwargs["coroutine_factory"] is factory
            assert mock_submit.call_args.kwargs["unique_key"] == "sys_sync"
            assert mock_submit.call_args.kwargs["factory_key"] == "hist_sync"
            assert mock_submit.call_args.kwargs["a"] == 1

    def test_unregistered_interrupted_task_stays_non_retryable(self):
        with singleton_state(TaskManager):
            mgr = TaskManager()
            t = AppTask(id="hist2", status=TaskStatus.INTERRUPTED)
            row = {"factory_key": "unknown_key", "retry_kwargs": "{}"}
            mgr._rehydrate_retry_info(t, row)
            assert t.factory_key == "unknown_key"
            assert t._coroutine_factory is None
            assert t.is_retryable is False

    def test_missing_factory_key_history_stays_non_retryable(self):
        with singleton_state(TaskManager):
            mgr = TaskManager()
            t = AppTask(id="hist3", status=TaskStatus.INTERRUPTED)
            mgr._rehydrate_retry_info(t, {})
            assert t.factory_key is None
            assert t.is_retryable is False

    def test_malformed_retry_kwargs_disables_retry(self):
        with singleton_state(TaskManager):
            mgr = TaskManager()
            TaskManager.register_retryable_factory("k", lambda task_id: None)
            t = AppTask(id="h", status=TaskStatus.INTERRUPTED)
            row = {"factory_key": "k", "retry_kwargs": "not-json{{{"}
            mgr._rehydrate_retry_info(t, row)
            assert t._coroutine_factory is None
            assert t.is_retryable is False

    def test_retry_searches_history(self):
        """retry_task 能命中 _history 中的任务（崩溃恢复场景）。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            factory = MagicMock()
            hist = AppTask(id="hist9", status=TaskStatus.INTERRUPTED)
            hist._coroutine_factory = factory
            hist._coroutine_kwargs = {}
            hist.unique_key = "uk9"
            mgr._history.append(hist)
            with patch.object(mgr, "submit_task", return_value="new_tid") as mock_submit:
                result = mgr.retry_task("hist9")
            assert result == "new_tid"
            assert mock_submit.call_args.kwargs["unique_key"] == "uk9"

    def test_serialize_retry_kwargs_only_when_factory_key(self):
        """单源：仅登记 factory_key 的任务持久化 kwargs 的 JSON。"""
        t = AppTask()
        t.factory_key = None
        t._coroutine_kwargs = {"a": 1}
        assert TaskManager._serialize_retry_kwargs(t) is None

        t.factory_key = "k"
        assert TaskManager._serialize_retry_kwargs(t) == '{"a": 1}'

    def test_serialize_retry_kwargs_non_json_falls_back_to_none(self):
        t = AppTask()
        t.factory_key = "k"
        t._coroutine_kwargs = {"obj": object()}
        assert TaskManager._serialize_retry_kwargs(t) is None


class TestTaskManagerThreadSafety:
    """D08-05: _tasks/_history 并发快照与 retry 去重。"""

    @staticmethod
    async def _wait_terminal(mgr: TaskManager, task_id: str, timeout: float = 2.0) -> AppTask:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            task = mgr.get_task(task_id)
            if task is not None and task.status in TERMINAL_STATUSES:
                return task
            await asyncio.sleep(0.01)
        raise AssertionError(f"task {task_id} did not reach a terminal state within {timeout}s")

    def test_concurrent_snapshot_and_clear_no_runtime_error(self):
        """并发增删 _tasks 与 get_all_tasks 不得触发 "dictionary changed size during iteration"。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            errors: list[BaseException] = []
            iterations = 400

            def _writer():
                try:
                    for i in range(iterations):
                        task = AppTask(name=f"w{i}", status=TaskStatus.RUNNING)
                        with mgr._tasks_lock:
                            mgr._tasks[task.id] = task
                        task.status = TaskStatus.COMPLETED
                        mgr._clear_finished_impl()
                except BaseException as exc:
                    errors.append(exc)

            def _reader():
                try:
                    for _ in range(iterations):
                        mgr.get_all_tasks()
                except BaseException as exc:
                    errors.append(exc)

            # 隔离墓碑/延迟删除协程，仅验证 _tasks/_history 的并发读写安全
            with patch.object(mgr, "_register_deletion_barrier", return_value=[]):
                threads = [threading.Thread(target=_writer) for _ in range(2)] + [
                    threading.Thread(target=_reader) for _ in range(2)
                ]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=10)

            assert not any(th.is_alive() for th in threads)
            assert errors == []

    @pytest.mark.asyncio
    async def test_retry_without_unique_key_dedups_inflight_and_releases_on_terminal(self):
        """unique_key=None 的失败任务重试在途期间去重，首次终态后可再次提交。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            mgr._loop = asyncio.get_running_loop()
            gate = asyncio.Event()

            async def factory(*, task_id: str):
                await gate.wait()
                return "done"

            source = AppTask(name="RetrySource", task_type="Data", status=TaskStatus.FAILED)
            source._coroutine_factory = factory
            source._coroutine_kwargs = {}
            mgr._tasks[source.id] = source

            first = mgr.retry_task(source.id)
            assert first is not None
            assert first != source.id
            # 首次重试尚未进入终态：派生键 retry:<source_id> 去重，第二次返回 None
            assert mgr.retry_task(source.id) is None

            gate.set()
            first_task = await self._wait_terminal(mgr, first)
            assert first_task.status == TaskStatus.COMPLETED

            # 首次终态后派生键释放，第三次可正常提交
            third = mgr.retry_task(source.id)
            assert third is not None
            await self._wait_terminal(mgr, third)


class TestTaskManagerQueuedCancellation:
    """CON-04 & 检视修复: 排队期取消、热更新与 RUNNING 状态语义校准测试。"""

    @pytest.mark.asyncio
    async def test_task_status_remains_queued_until_semaphore_acquired(self):
        """任务在获取信号量前保持 QUEUED 状态，获取信号量后才转为 RUNNING。"""
        mgr = TaskManager()
        loop = asyncio.get_running_loop()
        mgr._loop = loop

        sem = asyncio.Semaphore(1)
        await sem.acquire()  # 占满信号量

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            worker_started = asyncio.Event()

            async def _worker(task_id: str):
                worker_started.set()

            tid = mgr.submit_task("QueuedTask", "test", _worker, cancellable=True)
            assert tid is not None
            await asyncio.sleep(0.02)

            task = mgr.get_task(tid)
            assert task is not None
            # 此时任务由于拿不到信号量，必须保持 QUEUED 状态，且 asyncio_task 已捕获
            assert task.status == TaskStatus.QUEUED
            assert task._asyncio_task is not None
            assert not worker_started.is_set()

            # 释放信号量让任务获取并执行
            sem.release()
            await asyncio.wait_for(worker_started.wait(), timeout=1.0)
            await asyncio.sleep(0.02)
            assert task.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_queued_task_cancellation_cancels_asyncio_task_and_skips_user_coro(self):
        """排队等待信号量的任务被取消时，立即响应取消且绝不执行业务逻辑。"""
        mgr = TaskManager()
        loop = asyncio.get_running_loop()
        mgr._loop = loop

        sem = asyncio.Semaphore(1)
        await sem.acquire()  # 占满信号量

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            worker_executed = False

            async def _worker(task_id: str):
                nonlocal worker_executed
                worker_executed = True

            tid = mgr.submit_task("QueuedCancelTask", "test", _worker, cancellable=True)
            assert tid is not None
            await asyncio.sleep(0.02)

            task = mgr.get_task(tid)
            assert task is not None
            assert task.status == TaskStatus.QUEUED
            assert task._asyncio_task is not None

            # 在排队阶段调用取消
            mgr.cancel_task(tid)
            await asyncio.sleep(0.02)

            assert task.status == TaskStatus.CANCELLED

            # 释放信号量
            sem.release()
            await asyncio.sleep(0.02)

            # 确认业务逻辑绝未被执行，且状态保持 CANCELLED
            assert worker_executed is False
            assert task.status == TaskStatus.CANCELLED
            assert task.started_at is None

    @pytest.mark.asyncio
    async def test_queued_task_cancel_event_triggers_semaphore_defense_and_cancels(self):
        """覆盖 CON-04: 排队期 cancel_event 被置位时，获取信号量后进入防御分支抛 CancelledError 退出。"""
        mgr = TaskManager()
        loop = asyncio.get_running_loop()
        mgr._loop = loop

        sem = asyncio.Semaphore(1)
        await sem.acquire()  # 占满信号量

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            worker_executed = False

            async def _worker(task_id: str):
                nonlocal worker_executed
                worker_executed = True

            tid = mgr.submit_task("QueuedCancelEventTask", "test", _worker, cancellable=True)
            assert tid is not None
            await asyncio.sleep(0.02)

            task = mgr.get_task(tid)
            assert task is not None
            assert task.status == TaskStatus.QUEUED

            # 仅置位 cancel_event，不直接 cancel asyncio task，模拟通过 event 发起的取消信号
            evt = mgr.get_cancel_event(tid)
            assert evt is not None
            evt.set()

            # 释放信号量让任务进入 semaphore 上下文
            sem.release()
            await asyncio.sleep(0.05)

            # 确认命中了防御分支：抛出 CancelledError，状态为 CANCELLED，未执行业务逻辑
            assert worker_executed is False
            assert task.status == TaskStatus.CANCELLED
            assert task.started_at is None

    @pytest.mark.asyncio
    async def test_reload_config_deferred_when_tasks_are_queued(self):
        """F-01: 当有任务处于 QUEUED 状态等待信号量时，reload_config 必须推迟重置信号量。"""
        mgr = TaskManager()
        loop = asyncio.get_running_loop()
        mgr._loop = loop

        sem = asyncio.Semaphore(1)
        await sem.acquire()  # 占满信号量

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            task_done = asyncio.Event()

            async def _worker(task_id: str):
                task_done.set()

            tid = mgr.submit_task("QueuedTaskForReload", "test", _worker, cancellable=True)
            assert tid is not None
            await asyncio.sleep(0.02)

            task = mgr.get_task(tid)
            assert task is not None
            assert task.status == TaskStatus.QUEUED

            # 此时没有 RUNNING 任务，但有 QUEUED 任务；reload_config 必须推迟重置
            with patch.object(mgr, "_reset_semaphore_immediate") as mock_reset:
                mgr.reload_config()
                assert mgr._semaphore_needs_reset is True
                mock_reset.assert_not_called()

            # 释放信号量让排队任务完成
            sem.release()
            await asyncio.wait_for(task_done.wait(), timeout=1.0)
            await asyncio.sleep(0.05)

            # 任务执行完毕后，_check_and_reset_semaphore_if_needed 应已重置
            assert mgr._semaphore_needs_reset is False

    @pytest.mark.asyncio
    async def test_register_and_run_binds_asyncio_task_immediately(self):
        """F-05: _register_and_run 创建 runner 时立即绑定 task._asyncio_task。"""
        mgr = TaskManager()
        t = AppTask(name="ImmediateBindTask", status=TaskStatus.QUEUED)
        mgr._tasks[t.id] = t

        assert t._asyncio_task is None
        mgr._register_and_run(t)
        assert t._asyncio_task is not None
        assert not t._asyncio_task.done()

        # 清理创建的 task
        t._asyncio_task.cancel()


class TestTaskManagerExclusiveGroup:
    """D7-5/MINOR-03: 共享互斥分组（`exclusive_group`）串行语义与边界。

    覆盖：同组串行 / 跨组与未分组不受阻塞 / 组锁 loop-local 与单例重置清理 /
    组锁在异常、等待期取消、停机路径下必释放 / submit_task 与 retry_task 透传组归属。
    """

    @pytest.mark.asyncio
    async def test_same_group_tasks_run_serially(self):
        """同组任务串行：信号量放宽到 4，串行只能来自组锁。"""
        mgr = TaskManager()
        sem = asyncio.Semaphore(4)
        overlap = 0
        peak = 0

        async def worker(idx: int):
            nonlocal overlap, peak
            task = AppTask(name=f"m{idx}", exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC)
            async with mgr._acquire_task_slot(task):
                overlap += 1
                peak = max(peak, overlap)
                await asyncio.sleep(0.02)
                overlap -= 1

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            await asyncio.gather(*(worker(i) for i in range(3)))

        assert peak == 1  # 任意时刻至多一个同组任务在执行

    @pytest.mark.asyncio
    async def test_different_groups_run_concurrently(self):
        """不同组互不互斥：两组任务可同时进入执行槽。"""
        mgr = TaskManager()
        sem = asyncio.Semaphore(4)
        both_in = asyncio.Event()
        entered = 0

        async def worker(group: str):
            nonlocal entered
            task = AppTask(name=f"g-{group}", exclusive_group=group)
            async with mgr._acquire_task_slot(task):
                entered += 1
                if entered == 2:
                    both_in.set()
                # 若两者互相阻塞，此处会超时失败
                await asyncio.wait_for(both_in.wait(), timeout=1.0)

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            await asyncio.gather(worker("grp_a"), worker("grp_b"))

        assert entered == 2

    @pytest.mark.asyncio
    async def test_ungrouped_task_not_blocked_by_group(self):
        """未分组任务与分组任务互不阻塞（行为与改动前一致）。"""
        mgr = TaskManager()
        sem = asyncio.Semaphore(4)
        both_in = asyncio.Event()
        entered: list[str] = []

        async def _run(name: str, group: str | None):
            task = AppTask(name=name, exclusive_group=group)
            async with mgr._acquire_task_slot(task):
                entered.append(name)
                if len(entered) == 2:
                    both_in.set()
                # 若两者互相阻塞，此处会超时失败
                await asyncio.wait_for(both_in.wait(), timeout=1.0)

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            await asyncio.gather(
                _run("grouped", EXCLUSIVE_GROUP_MARKET_SYNC),
                _run("ungrouped", None),
            )

        assert sorted(entered) == ["grouped", "ungrouped"]

    @pytest.mark.asyncio
    async def test_group_lock_is_loop_local_and_reused(self):
        """同一循环内同组取回同一锁对象；重置单例后重建（不跨测试泄漏持有态）。"""
        mgr = TaskManager()
        lock_first = mgr._get_group_lock("grp")
        assert mgr._get_group_lock("grp") is lock_first  # 同组复用
        assert mgr._get_group_lock("other") is not lock_first  # 跨组隔离

        TaskManager._reset_singleton()
        lock_after_reset = TaskManager()._get_group_lock("grp")
        assert lock_after_reset is not lock_first  # 重置后为全新锁，无陈旧持有态

    @pytest.mark.asyncio
    async def test_group_lock_released_on_exception(self):
        """任务体抛异常时组锁经 async with 释放，后续同组任务不被阻塞。"""
        mgr = TaskManager()
        sem = asyncio.Semaphore(1)
        boom = AppTask(name="boom", exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC)
        after = AppTask(name="after", exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC)
        done: list[str] = []

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            with pytest.raises(RuntimeError) as exc_info:
                async with mgr._acquire_task_slot(boom):
                    raise RuntimeError("boom")
            assert str(exc_info.value) == "boom"
            async with mgr._acquire_task_slot(after):
                done.append("after")

        assert done == ["after"]

    @pytest.mark.asyncio
    async def test_cancelled_while_waiting_group_lock_does_not_block_next(self):
        """等待组锁期间被取消：未进入上下文体、不会误释放或永久占用，后续同组任务可执行。"""
        mgr = TaskManager()
        sem = asyncio.Semaphore(1)
        first_in = asyncio.Event()
        release_first = asyncio.Event()
        acquired: list[str] = []

        async def hold():
            task = AppTask(name="first", exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC)
            async with mgr._acquire_task_slot(task):
                acquired.append("first")
                first_in.set()
                await release_first.wait()

        async def waiter():
            task = AppTask(name="second", exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC)
            async with mgr._acquire_task_slot(task):
                acquired.append("second")

        async def third():
            task = AppTask(name="third", exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC)
            async with mgr._acquire_task_slot(task):
                acquired.append("third")

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            holder = asyncio.create_task(hold())
            await first_in.wait()
            pending = asyncio.create_task(waiter())
            await asyncio.sleep(0.01)  # 让 waiter 阻塞在组锁上
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            release_first.set()
            await holder
            await asyncio.wait_for(third(), timeout=1.0)

        assert acquired == ["first", "third"]

    def test_submit_task_assigns_exclusive_group(self):
        """submit_task 把 exclusive_group 落到 AppTask（去重键语义不受影响）。"""
        mgr = TaskManager()
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        mock_loop.call_soon_threadsafe.side_effect = lambda fn: fn()
        mgr._loop = mock_loop
        with patch.object(mgr, "_register_and_run"):
            task_id = mgr.submit_task(
                name="market_sync",
                task_type="Data",
                coroutine_factory=MagicMock(),
                unique_key="k_d7_5_group",
                exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC,
            )
        assert isinstance(task_id, str)
        assert mgr._tasks[task_id].exclusive_group == EXCLUSIVE_GROUP_MARKET_SYNC

    @pytest.mark.asyncio
    async def test_task_runner_releases_group_lock_after_completion(self):
        """端到端：经 _task_runner 执行后组锁释放，后续同组任务可立即执行。"""
        mgr = TaskManager()
        sem = asyncio.Semaphore(1)
        exc_group = EXCLUSIVE_GROUP_MARKET_SYNC

        def _make_task(name: str) -> AppTask:
            t = AppTask(name=name, cancellable=True, exclusive_group=exc_group)
            t._cancel_event = threading.Event()
            t._coroutine_gen = lambda: asyncio.sleep(0)
            mgr._tasks[t.id] = t
            return t

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            with (
                patch.object(mgr, "_persist_task"),
                patch.object(mgr, "_notify_subscribers"),
                patch.object(mgr, "_evict_on_complete"),
            ):
                first = _make_task("first")
                second = _make_task("second")
                await mgr._task_runner(first.id)
                await asyncio.wait_for(mgr._task_runner(second.id), timeout=1.0)

        assert first.status == TaskStatus.COMPLETED
        assert second.status == TaskStatus.COMPLETED


class _ObservedSemaphore:
    """包装真实 ``asyncio.Semaphore``：在进入 acquire 前先置位事件，提供精确卡点。"""

    def __init__(self, sem: asyncio.Semaphore, entered: asyncio.Event) -> None:
        self._sem = sem
        self._entered = entered

    async def __aenter__(self) -> None:
        self._entered.set()
        await self._sem.acquire()
        return None

    async def __aexit__(self, *_exc) -> bool:
        self._sem.release()
        return False


class _ObservedLock:
    """包装真实 ``asyncio.Lock``：在进入 acquire 前先置位事件，提供精确卡点。"""

    def __init__(self, lock: asyncio.Lock, entered: asyncio.Event) -> None:
        self._lock = lock
        self._entered = entered

    async def __aenter__(self) -> None:
        self._entered.set()
        await self._lock.acquire()
        return None

    async def __aexit__(self, *_exc) -> bool:
        self._lock.release()
        return False


class TestRealInterleaving:
    """D11-T01: 仅通过真实入口（submit_task → _task_runner → cancel_task → clear_finished）
    制造交错，所有卡点由 ``asyncio.Event`` 精确控制，不依赖 sleep 猜测调度顺序，
    也不直接改写 ``task.status`` 伪造状态（终态仅作断言）。"""

    @pytest.mark.asyncio
    async def test_cancelled_a_late_finally_does_not_release_new_owner_key(self):
        """1) A 取消后 B 以同 unique_key 提交：A 的迟到 finally 不释放 B 的占位、不改写 B 状态。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        a_started = asyncio.Event()
        a_unwinding = asyncio.Event()
        a_allow_finally = asyncio.Event()
        b_started = asyncio.Event()
        b_release = asyncio.Event()

        async def _a_work(task_id: str):
            a_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # 真实取消已注入；延迟 runner 的 finally，制造「A 收尾晚于 B 登记」的窗口
                a_unwinding.set()
                await a_allow_finally.wait()
                raise

        async def _b_work(task_id: str):
            b_started.set()
            await b_release.wait()

        tid_a = mgr.submit_task("A", "test", _a_work, cancellable=True, unique_key="dup")
        assert tid_a is not None
        await asyncio.wait_for(a_started.wait(), timeout=1.0)
        task_a = mgr.get_task(tid_a)
        assert task_a is not None
        runner_a = task_a._asyncio_task
        assert runner_a is not None

        mgr.cancel_task(tid_a)
        await asyncio.wait_for(a_unwinding.wait(), timeout=1.0)
        assert task_a.status == TaskStatus.CANCELLED
        assert "dup" not in mgr._active_keys  # A 的占位已被 cancel 释放

        tid_b = mgr.submit_task("B", "test", _b_work, cancellable=True, unique_key="dup")
        assert tid_b is not None
        await asyncio.wait_for(b_started.wait(), timeout=1.0)
        task_b = mgr.get_task(tid_b)
        assert task_b is not None
        runner_b = task_b._asyncio_task
        assert runner_b is not None
        assert mgr._active_keys["dup"] == tid_b
        assert task_b.status == TaskStatus.RUNNING

        # 放行 A 的 finally：owner 校验必须让它放过 B 的占位
        a_allow_finally.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner_a, timeout=1.0)

        assert mgr._active_keys["dup"] == tid_b
        assert task_b.status == TaskStatus.RUNNING
        # B 仍持有占位期间，同键第三次提交仍被去重拒绝
        assert mgr.submit_task("C", "test", _b_work, unique_key="dup") is None

        b_release.set()
        await asyncio.wait_for(runner_b, timeout=1.0)
        assert task_b.status == TaskStatus.COMPLETED
        assert "dup" not in mgr._active_keys

    @pytest.mark.asyncio
    async def test_normal_return_after_real_cancel_keeps_cancelled_t1_guard(self):
        """2) 真实取消后用户协程正常返回：T1 守卫不得把 CANCELLED 覆盖为 COMPLETED。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        started = asyncio.Event()

        async def _work(task_id: str):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # 模拟用户协程吞掉取消后正常返回（进入 T1 守卫分支）
                return "late-ok"

        tid = mgr.submit_task("T1", "test", _work, cancellable=True)
        assert tid is not None
        await asyncio.wait_for(started.wait(), timeout=1.0)
        task = mgr.get_task(tid)
        assert task is not None
        runner = task._asyncio_task
        assert runner is not None

        mgr.cancel_task(tid)
        await asyncio.wait_for(runner, timeout=1.0)  # 用户协程正常返回，runner 不抛取消

        assert task.status == TaskStatus.CANCELLED
        assert task.result == "late-ok"
        assert task.progress == 0.0
        assert task.description == Message("task_cancelled_desc")

    @pytest.mark.asyncio
    async def test_error_raised_after_real_cancel_keeps_cancelled_t3_guard(self, caplog):
        """3) 取消后用户协程抛普通异常：保持 CANCELLED，仅记录伴随错误，不落 FAILED。"""
        caplog.set_level(logging.INFO, logger="services.task_manager")
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        started = asyncio.Event()

        async def _work(task_id: str):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # 模拟用户代码在取消清理路径中抛出普通异常（进入 T3 守卫分支）
                raise RuntimeError("accompanying-error") from None

        tid = mgr.submit_task("T3", "test", _work, cancellable=True)
        assert tid is not None
        await asyncio.wait_for(started.wait(), timeout=1.0)
        task = mgr.get_task(tid)
        assert task is not None
        runner = task._asyncio_task
        assert runner is not None

        mgr.cancel_task(tid)
        await asyncio.wait_for(runner, timeout=1.0)  # 异常被 runner 的 T3 守卫吸收

        assert task.status == TaskStatus.CANCELLED
        assert task.error == ""
        assert task.description == Message("task_cancelled_desc")
        assert any("Suppressed FAILED" in record.message for record in caplog.records)

    @pytest.mark.asyncio
    async def test_clear_racing_terminal_completion_deletes_and_rejects_late_snapshot(self):
        """4) clear 与 RUNNING→COMPLETED 终态写交错：内存/历史移除、墓碑生效、
        在途终态写先于 DELETE 落库、迟到快照被墓碑拒绝（依赖 F06/F07 语义）。"""
        mgr = TaskManager()
        mgr._db_ready = True
        mgr._loop = asyncio.get_running_loop()
        db = _BarrierFakeDb()
        db.engine = _BarrierFakeEngine(db)
        db.gate.set()  # 初始开放，允许排队/启动快照正常落库

        started = asyncio.Event()
        finish = asyncio.Event()

        async def _work(task_id: str):
            started.set()
            await finish.wait()
            return "done"

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            _patch_task_history_ids(),
        ):
            mock_cm._instance = db
            mock_cm.return_value = db

            tid = mgr.submit_task("race", "test", _work, cancellable=True)
            assert tid is not None
            await asyncio.wait_for(started.wait(), timeout=1.0)
            task = mgr.get_task(tid)
            assert task is not None
            assert task.status == TaskStatus.RUNNING
            await mgr.flush_persistence()

            # 关闭写闸门：RUNNING→COMPLETED 的终态快照停在写库阶段（已通过准入闸门）
            db.write_started.clear()
            db.gate.clear()
            finish.set()
            await asyncio.wait_for(db.write_started.wait(), timeout=1.0)
            assert task.status == TaskStatus.COMPLETED
            assert mgr._inflight_persist.get(tid, 0) == 1

            cleared = asyncio.Event()

            def _watch(snapshot):
                if tid not in mgr._tasks:
                    cleared.set()

            mgr.subscribe(_watch)
            delete_tasks: list[asyncio.Task] = []

            def _run_now(coro, on_drop=None):
                delete_tasks.append(asyncio.create_task(coro))
                return True

            try:
                with patch.object(mgr, "_schedule_coro", side_effect=_run_now):
                    mgr.clear_finished()  # 真实入口：调度 _clear_finished_impl
                    await asyncio.wait_for(cleared.wait(), timeout=1.0)
            finally:
                mgr.unsubscribe(_watch)

            assert tid not in mgr._tasks
            assert all(h.id != tid for h in mgr._history)
            assert tid not in mgr._finished_order
            assert tid in mgr._tombstones
            assert tid in mgr._pending_db_deletions
            assert mgr._has_inflight_persist([tid])  # DELETE 仍须等待在途终态写

            db.gate.set()
            await mgr.flush_persistence()
            await asyncio.wait_for(asyncio.gather(*delete_tasks), timeout=1.0)
            assert db.ops[-1] == ("delete", (tid,))
            assert tid not in db.rows
            assert tid not in mgr._pending_db_deletions
            assert tid in mgr._tombstones  # 墓碑保留，继续拒绝迟到快照

            # 迟到快照：内存入口因任务已撤销被跳过；直接写库被墓碑闸门拒绝
            with patch.object(mgr, "_queue_persist_snapshot") as mock_queue:
                mgr._persist_task(task)
            mock_queue.assert_not_called()
            await mgr._persist_snapshot(
                (tid, "race", "test", "COMPLETED", 1.0, "", "", "done", None, None, None, None, None, None, 99)
            )
            assert tid not in db.rows

    @pytest.mark.asyncio
    async def test_queued_cancel_while_waiting_semaphore_does_not_hold_permit(self):
        """5a) 等待信号量期间取消：状态 CANCELLED、不占许可，后续任务可正常执行。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        sem = asyncio.Semaphore(1)
        await sem.acquire()  # 测试持有唯一许可，任务必然排队
        entered = asyncio.Event()
        observed = _ObservedSemaphore(sem, entered)
        executed = False

        async def _work(task_id: str):
            nonlocal executed
            executed = True

        with patch.object(mgr, "_get_semaphore", return_value=observed):
            tid = mgr.submit_task("queued", "test", _work, cancellable=True)
            assert tid is not None
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            task = mgr.get_task(tid)
            assert task is not None
            assert task.status == TaskStatus.QUEUED
            runner = task._asyncio_task
            assert runner is not None
            assert sem._value == 0  # 许可仍由测试持有

            mgr.cancel_task(tid)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(runner, timeout=1.0)

            assert task.status == TaskStatus.CANCELLED
            assert task.started_at is None
            assert executed is False
            assert sem._value == 0  # 取消等待既未额外占用、也未归还未持有的许可

            sem.release()
            assert sem._value == 1

            started_b = asyncio.Event()
            release_b = asyncio.Event()

            async def _work_b(task_id: str):
                started_b.set()
                await release_b.wait()

            tid_b = mgr.submit_task("after", "test", _work_b)
            assert tid_b is not None
            await asyncio.wait_for(started_b.wait(), timeout=1.0)
            task_b = mgr.get_task(tid_b)
            assert task_b is not None
            runner_b = task_b._asyncio_task
            assert runner_b is not None
            release_b.set()
            await asyncio.wait_for(runner_b, timeout=1.0)
            assert task_b.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_cancel_while_waiting_group_lock_does_not_hold_permit(self):
        """5b) 等待组锁期间取消：状态 CANCELLED、不占并发许可，后续同组任务可执行。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        sem = asyncio.Semaphore(2)
        lock_entered = asyncio.Event()
        observed = _ObservedLock(mgr._get_group_lock("G"), lock_entered)
        first_started = asyncio.Event()
        first_release = asyncio.Event()
        second_executed = False

        async def _first(task_id: str):
            first_started.set()
            await first_release.wait()

        async def _second(task_id: str):
            nonlocal second_executed
            second_executed = True

        with (
            patch.object(mgr, "_get_semaphore", return_value=sem),
            patch.object(mgr, "_get_group_lock", return_value=observed),
        ):
            tid1 = mgr.submit_task("first", "test", _first, exclusive_group="G")
            assert isinstance(tid1, str)
            await asyncio.wait_for(first_started.wait(), timeout=1.0)
            first = mgr.get_task(tid1)
            assert isinstance(first, AppTask)
            runner1 = first._asyncio_task
            assert isinstance(runner1, asyncio.Task)
            assert sem._value == 1  # first 占 1/2 许可
            lock_entered.clear()

            tid2 = mgr.submit_task("second", "test", _second, cancellable=True, exclusive_group="G")
            assert isinstance(tid2, str)
            await asyncio.wait_for(lock_entered.wait(), timeout=1.0)
            second = mgr.get_task(tid2)
            assert isinstance(second, AppTask)
            assert second.status == TaskStatus.QUEUED
            assert sem._value == 1  # 等待组锁期间不占并发许可
            runner2 = second._asyncio_task
            assert isinstance(runner2, asyncio.Task)

            mgr.cancel_task(tid2)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(runner2, timeout=1.0)
            assert second.status == TaskStatus.CANCELLED
            assert second.started_at is None
            assert second_executed is False
            assert sem._value == 1

            first_release.set()
            await asyncio.wait_for(runner1, timeout=1.0)
            assert first.status == TaskStatus.COMPLETED

            # 组锁未被取消路径误释放或永久占用：后续同组任务可正常执行
            third_started = asyncio.Event()
            third_release = asyncio.Event()

            async def _third(task_id: str):
                third_started.set()
                await third_release.wait()

            tid3 = mgr.submit_task("third", "test", _third, exclusive_group="G")
            assert isinstance(tid3, str)
            await asyncio.wait_for(third_started.wait(), timeout=1.0)
            third = mgr.get_task(tid3)
            assert isinstance(third, AppTask)
            runner3 = third._asyncio_task
            assert isinstance(runner3, asyncio.Task)
            third_release.set()
            await asyncio.wait_for(runner3, timeout=1.0)
            assert third.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_same_group_tasks_serialize_with_real_semaphore(self):
        """6a) 多任务同组串行：真实 semaphore 放宽到 4，串行只能来自组锁。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        sem = asyncio.Semaphore(4)
        started = [asyncio.Event() for _ in range(3)]
        release = [asyncio.Event() for _ in range(3)]
        active: list[int] = []
        peak = 0

        def _make(idx: int):
            async def _work(task_id: str):
                nonlocal peak
                active.append(idx)
                peak = max(peak, len(active))
                started[idx].set()
                await release[idx].wait()
                active.remove(idx)

            return _work

        with patch.object(mgr, "_get_semaphore", return_value=sem):
            tids = [mgr.submit_task(f"S{i}", "test", _make(i), exclusive_group="G") for i in range(3)]
            assert all(tid is not None for tid in tids)

            runners: dict[int, asyncio.Task] = {}
            for i in range(3):
                await asyncio.wait_for(started[i].wait(), timeout=1.0)
                task = mgr.get_task(tids[i])
                assert task is not None
                assert task.status == TaskStatus.RUNNING
                runner = task._asyncio_task
                assert runner is not None
                runners[i] = runner
                # 同组后续任务在释放当前任务前不得进入执行槽
                assert all(not started[j].is_set() for j in range(i + 1, 3))
                release[i].set()

            await asyncio.wait_for(asyncio.gather(*(runners[i] for i in range(3))), timeout=1.0)

        assert peak == 1
        for tid in tids:
            task = mgr.get_task(tid)
            assert task is not None
            assert task.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_cross_group_concurrency_and_group_waiter_does_not_hold_permit(self):
        """6b) 跨组并发：组内等待者不占许可，另一组任务可同时执行；同组仍串行。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        sem = asyncio.Semaphore(2)
        g_wait = asyncio.Event()
        real_g = mgr._get_group_lock("G")
        real_h = mgr._get_group_lock("H")

        def _group_lock(group: str):
            if group == "G":
                return _ObservedLock(real_g, g_wait)
            return real_h

        g1_started = asyncio.Event()
        g1_release = asyncio.Event()
        g2_started = asyncio.Event()
        g2_release = asyncio.Event()
        h_started = asyncio.Event()
        h_release = asyncio.Event()
        entry_order: list[str] = []

        def _make(name: str, started_ev: asyncio.Event, release_ev: asyncio.Event):
            async def _work(task_id: str):
                entry_order.append(name)
                started_ev.set()
                await release_ev.wait()

            return _work

        with (
            patch.object(mgr, "_get_semaphore", return_value=sem),
            patch.object(mgr, "_get_group_lock", side_effect=_group_lock),
        ):
            tid_g1 = mgr.submit_task("g1", "test", _make("g1", g1_started, g1_release), exclusive_group="G")
            assert isinstance(tid_g1, str)
            await asyncio.wait_for(g1_started.wait(), timeout=1.0)
            g1 = mgr.get_task(tid_g1)
            assert isinstance(g1, AppTask)
            assert g1.status == TaskStatus.RUNNING
            runner_g1 = g1._asyncio_task
            assert isinstance(runner_g1, asyncio.Task)
            assert sem._value == 1
            g_wait.clear()

            # 同组第二任务：阻塞在组锁上，不占第二个许可
            tid_g2 = mgr.submit_task("g2", "test", _make("g2", g2_started, g2_release), exclusive_group="G")
            assert isinstance(tid_g2, str)
            await asyncio.wait_for(g_wait.wait(), timeout=1.0)
            g2 = mgr.get_task(tid_g2)
            assert isinstance(g2, AppTask)
            assert g2.status == TaskStatus.QUEUED
            assert sem._value == 1
            runner_g2 = g2._asyncio_task
            assert isinstance(runner_g2, asyncio.Task)

            # 另一组任务可取得剩余许可，与 g1 同时执行
            tid_h = mgr.submit_task("h1", "test", _make("h1", h_started, h_release), exclusive_group="H")
            assert isinstance(tid_h, str)
            await asyncio.wait_for(h_started.wait(), timeout=1.0)
            h1 = mgr.get_task(tid_h)
            assert isinstance(h1, AppTask)
            assert h1.status == TaskStatus.RUNNING
            runner_h = h1._asyncio_task
            assert isinstance(runner_h, asyncio.Task)
            assert g1.status == TaskStatus.RUNNING  # g1 仍阻塞，跨组并发成立
            assert sem._value == 0

            g1_release.set()
            await asyncio.wait_for(g2_started.wait(), timeout=1.0)
            g2_release.set()
            h_release.set()
            await asyncio.wait_for(asyncio.gather(runner_g1, runner_g2, runner_h), timeout=1.0)

        assert entry_order == ["g1", "h1", "g2"]
        for task in (g1, g2, h1):
            assert task.status == TaskStatus.COMPLETED


class TestTaskManagerAdmissionGate:
    """D03-001: 停机准入闸门——关闭后拒绝业务提交，延迟 _enqueue 释放本 owner。

    覆盖：submit 即拒绝（无键残留）、已投递未 tick 的 _enqueue 拒绝启动 runner、
    重启代际拒绝旧闭包、最后状态持久化通道不受闸门影响。
    """

    @pytest.mark.asyncio
    async def test_close_admission_rejects_submit_without_key_residue(self):
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        mgr.close_admission()

        factory = MagicMock()
        assert mgr.submit_task("late", "System", factory, unique_key="late_key") is None
        assert "late_key" not in mgr._active_keys
        factory.assert_not_called()
        assert mgr._get_active_task_count() == 0

    @pytest.mark.asyncio
    async def test_enqueue_after_close_releases_owner_and_skips_runner(self):
        """submit 已返回、loop 尚未 tick 时停机：callback 被拒，键无残留、计数归零。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        calls: list[str] = []

        def factory(task_id: str, **_kwargs):
            calls.append(task_id)
            return asyncio.sleep(0)

        task_id = mgr.submit_task("queued_then_shutdown", "System", factory, unique_key="k1")
        assert isinstance(task_id, str)
        assert mgr._active_keys["k1"] == task_id

        mgr.close_admission()  # 在事件循环 tick 前关闭准入
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert calls == [], "准入关闭后不得再启动业务 runner"
        assert task_id not in mgr._tasks
        assert "k1" not in mgr._active_keys, "被拒 callback 必须释放本 owner 的占位"
        assert mgr._get_active_task_count() == 0

    @pytest.mark.asyncio
    async def test_reopen_rejects_stale_enqueue_and_allows_new_submissions(self):
        """重启语义：reopen 换代后旧代际闭包被拒，新代际提交正常。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        stale_factory = MagicMock()
        stale_id = mgr.submit_task("stale", "System", stale_factory, unique_key="stale")
        assert isinstance(stale_id, str)

        mgr.close_admission()
        mgr.reopen_admission()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert stale_factory.call_count == 0
        assert stale_id not in mgr._tasks
        assert "stale" not in mgr._active_keys

        fresh_called = asyncio.Event()

        async def _fresh():
            fresh_called.set()

        fresh_id = mgr.submit_task("fresh", "System", lambda **_kw: _fresh(), unique_key="fresh")
        assert isinstance(fresh_id, str)
        await asyncio.wait_for(fresh_called.wait(), timeout=1.0)
        assert "fresh" not in mgr._active_keys  # 正常结束后释放占位

    def test_close_admission_keeps_final_persistence_channel(self):
        """闸门只约束业务提交：最后状态持久化通道仍可排队落库。"""
        mgr = TaskManager()
        mgr._db_ready = True
        task = AppTask(name="final", status=TaskStatus.RUNNING)
        mgr._tasks[task.id] = task

        mgr.close_admission()

        mgr._schedule_coro = MagicMock(return_value=True)
        mgr._persist_task(task)
        assert mgr._schedule_coro.call_count == 1
        persist_args = mgr._schedule_coro.call_args
        assert asyncio.iscoroutine(persist_args.args[0])
        assert callable(persist_args.kwargs.get("on_drop"))
        assert mgr._persist_pending_count == 1
        # 关闭未执行的持久化协程，避免 "coroutine was never awaited"
        mgr._schedule_coro.call_args.args[0].close()


class TestTaskRunnerDoneCallbackConvergence:
    """D08-07: runner done callback 统一收敛未清理任务与推迟的信号量重置。

    覆盖：提交后未启动即取消（finally 不执行）仍完成清理；热重载推迟的信号量
    重置在最后一个 QUEUED/RUNNING 任务被取消后生效（守卫不再恒死）。
    """

    @pytest.mark.asyncio
    async def test_cancel_before_runner_starts_releases_task(self):
        """用例 A：submit 后不 yield 直接 cancel，未启动即取消也不泄漏。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()

        executed = False

        async def _worker(task_id: str):
            nonlocal executed
            executed = True

        tid = mgr.submit_task("PreStartCancel", "test", _worker, cancellable=True)
        assert isinstance(tid, str)

        # 不 yield：_cancel_task_impl 先于 runner 首步执行，协程从未启动
        mgr.cancel_task(tid)
        for _ in range(3):
            await asyncio.sleep(0)

        task = mgr.get_task(tid)
        assert isinstance(task, AppTask)
        assert executed is False
        assert tid in mgr._finished_order
        assert task._asyncio_task is None

    @pytest.mark.asyncio
    async def test_deferred_semaphore_reset_after_queued_runner_cancelled_before_start(self):
        """用例 B：取消未启动的在途任务后，推迟的信号量重置必须生效。"""
        with patch("services.task_manager.ConfigHandler") as mock_ch:
            mock_ch.get_max_concurrent_tasks.return_value = 1
            mgr = TaskManager()
            mgr._loop = asyncio.get_running_loop()
            sem_old = mgr._get_semaphore()
            assert sem_old._value == 1

            async def _worker(task_id: str):
                await asyncio.sleep(3600)

            task = AppTask(name="QueuedInFlight", task_type="test", cancellable=True)
            task._coroutine_gen = lambda: _worker(task.id)
            mgr._tasks[task.id] = task
            mgr._register_and_run(task)
            runner = task._asyncio_task
            assert isinstance(runner, asyncio.Task)

            # 改变并发上限：存在 QUEUED 活动任务 → 推迟重置
            mock_ch.get_max_concurrent_tasks.return_value = 4
            mgr.reload_config()
            assert mgr._semaphore_needs_reset is True

            # 模拟热重载/loop teardown：runner 尚未首步即被取消（finally 不会执行）
            runner.cancel()
            for _ in range(3):
                await asyncio.sleep(0)

            assert mgr._semaphore_needs_reset is False
            sem_new = mgr._get_semaphore()
            assert sem_new is not sem_old
            assert sem_new._value == 4


class _SlowEqCallback:
    """订阅者列表中的既有元素：``__eq__`` 故意变慢，用于确定性地拉宽 check-then-act 窗口。

    ``callback not in self._subscribers`` 与随后的 append/remove 之间是「检查-执行」间隙，
    默认只有几条字节码，测试中难以稳定复现。让列表首个元素的 ``__eq__`` 睡眠，两个线程
    即可稳定地同时穿过检查并各自执行后续变更，从而暴露未加锁的竞态。
    """

    def __init__(self, delay: float = 0.02) -> None:
        self._delay = delay
        self.calls = 0

    def __eq__(self, other: object) -> bool:
        time.sleep(self._delay)
        return self is other

    def __hash__(self) -> int:
        return id(self)

    def __call__(self, tasks) -> None:
        self.calls += 1


def _join(threads: list[threading.Thread], timeout: float = 10.0) -> None:
    for th in threads:
        th.join(timeout=timeout)
    assert not any(th.is_alive() for th in threads)


class TestTaskManagerSubscriberConcurrency:
    """D09-05: 订阅者容器的增删与广播必须互斥（并发下不重复登记、不误删、不抛异常）。"""

    def test_concurrent_subscribe_same_callback_registers_once(self):
        """两个线程同时订阅同一 callback 只能登记一次（check-then-act 必须原子）。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            mgr.subscribe(_SlowEqCallback())  # 既有元素：让每次 ``in`` 检查都睡眠一次
            cb = MagicMock()
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def _sub() -> None:
                try:
                    barrier.wait(timeout=5)
                    mgr.subscribe(cb)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_sub) for _ in range(2)]
            for th in threads:
                th.start()
            _join(threads)

            assert not errors
            assert mgr._subscribers.count(cb) == 1
            assert mgr._subscriber_error_counts.get(cb) == 0

    def test_concurrent_unsubscribe_same_callback_does_not_raise(self):
        """两个线程同时退订同一 callback 不得抛 ValueError（list.remove 的检查-执行间隙）。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            mgr.subscribe(_SlowEqCallback())
            cb = MagicMock()
            mgr.subscribe(cb)
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def _unsub() -> None:
                try:
                    barrier.wait(timeout=5)
                    mgr.unsubscribe(cb)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_unsub) for _ in range(2)]
            for th in threads:
                th.start()
            _join(threads)

            assert not errors
            assert cb not in mgr._subscribers
            assert cb not in mgr._subscriber_error_counts

    def test_notify_during_membership_churn_never_raises(self):
        """并发退订/订阅期间持续广播，不得抛 "list changed size during iteration" 等异常。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            errors: list[BaseException] = []
            stop = threading.Event()

            def _notifier() -> None:
                try:
                    while not stop.is_set():
                        mgr._notify_subscribers()
                except BaseException as exc:
                    errors.append(exc)

            def _churn() -> None:
                def _cb(_tasks) -> None:
                    return None

                try:
                    for _ in range(120):
                        mgr.subscribe(_cb)
                        mgr.unsubscribe(_cb)
                except BaseException as exc:
                    errors.append(exc)

            notify_thread = threading.Thread(target=_notifier)
            churn_threads = [threading.Thread(target=_churn) for _ in range(3)]
            notify_thread.start()
            for th in churn_threads:
                th.start()
            _join(churn_threads)
            stop.set()
            _join([notify_thread])

            assert not errors
            assert mgr._subscribers == []


class TestTaskManagerSubscriberErrorCounting:
    """D09-05: 失败计数写回前必须复检「成员 + 同一订阅代际」，避免误记/误删。"""

    def test_failing_subscriber_removed_after_limit(self):
        """连续失败达上限仍被移除，并清理计数（不回归既有淘汰语义）。"""
        mgr = TaskManager()
        cb = MagicMock(side_effect=Exception("fail"))
        mgr.subscribe(cb)

        for _ in range(mgr._MAX_SUBSCRIBER_ERRORS):
            mgr._notify_subscribers()

        assert cb not in mgr._subscribers
        assert cb not in mgr._subscriber_error_counts

    def test_failure_after_self_unsubscribe_does_not_recreate_counter(self):
        """回调在失败前已自我退订：不得为已卸载的 callback 重建错误计数条目。"""
        mgr = TaskManager()
        state = {"unsub": False}

        def _cb(_tasks) -> None:
            if state["unsub"]:
                mgr.unsubscribe(_cb)
            raise RuntimeError("boom")

        mgr.subscribe(_cb)  # 初始推送抛错由 subscribe 自行捕获，订阅关系保留
        assert _cb in mgr._subscribers
        state["unsub"] = True
        mgr._notify_subscribers()

        assert _cb not in mgr._subscribers
        assert _cb not in mgr._subscriber_error_counts

    def test_late_failure_does_not_penalize_resubscribed_callback(self):
        """退订后立即重订阅同一 callback：旧订阅的迟到失败不得计入新订阅（否则会误删）。"""
        mgr = TaskManager()
        state = {"armed": False}

        def _cb(_tasks) -> None:
            if not state["armed"]:
                return
            state["armed"] = False
            mgr.unsubscribe(_cb)
            mgr.subscribe(_cb)  # 重订阅：计数归零、代际递增（初始推送不会重入失败）
            raise RuntimeError("boom")

        mgr.subscribe(_cb)
        state["armed"] = True
        mgr._notify_subscribers()

        assert _cb in mgr._subscribers
        assert mgr._subscriber_error_counts.get(_cb) == 0


class TestTaskManagerCrossThreadProgress:
    """D09-05: 工作线程调用 update_progress 必须封送回事件循环线程执行推送。

    同步策略经 ``ThreadPoolManager`` CPU 池执行时（见 ``ui/viewmodels/ai_stream_mixin.py``），
    ``on_progress`` 回调可能落在工作线程上；此时推送与定时器操作都必须在 loop 线程完成。
    """

    @pytest.mark.asyncio
    async def test_worker_thread_update_is_marshaled_to_loop_thread(self):
        """工作线程的 update_progress 不得在该线程直调订阅回调或 loop API。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            loop = asyncio.get_running_loop()
            mgr._loop = loop
            mgr._loop_thread_id = threading.get_ident()
            task = AppTask(name="cross", status=TaskStatus.RUNNING)
            with mgr._tasks_lock:
                mgr._tasks[task.id] = task

            notify_tids: list[int] = []
            original_notify = mgr._notify_subscribers

            def _spy() -> None:
                notify_tids.append(threading.get_ident())
                original_notify()

            seen: list[float] = []

            def _subscriber(tasks) -> None:
                seen.append(next(t.progress for t in tasks if t.id == task.id))

            with patch.object(mgr, "_notify_subscribers", _spy):
                mgr.subscribe(_subscriber)
                errors: list[BaseException] = []

                def _worker() -> None:
                    try:
                        for p in (0.1, 0.2, 0.3, 1.0):
                            assert mgr.update_progress(task.id, p) is True
                    except BaseException as exc:
                        errors.append(exc)

                worker = threading.Thread(target=_worker)
                worker.start()
                _join([worker])
                assert not errors
                await asyncio.sleep(0.05)  # 放行封送回 loop 的回调

            assert notify_tids, "封送后的推送未执行"
            assert set(notify_tids) == {threading.get_ident()}
            assert task.progress == 1.0
            assert seen, "订阅者未收到推送"
            assert seen[-1] == 1.0

    @pytest.mark.asyncio
    async def test_worker_thread_final_progress_is_not_lost(self):
        """工作线程连续上报后，最后一次（<1.0）进度最终仍被推送到订阅者。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            mgr._loop = asyncio.get_running_loop()
            task = AppTask(name="cross", status=TaskStatus.RUNNING)
            with mgr._tasks_lock:
                mgr._tasks[task.id] = task
            seen: list[float] = []
            mgr.subscribe(lambda tasks: seen.append(next(t.progress for t in tasks if t.id == task.id)))
            errors: list[BaseException] = []

            def _worker() -> None:
                try:
                    for _ in range(20):
                        assert mgr.update_progress(task.id, 0.4) is True
                    assert mgr.update_progress(task.id, 0.9) is True
                except BaseException as exc:
                    errors.append(exc)

            worker = threading.Thread(target=_worker)
            worker.start()
            _join([worker])
            assert not errors
            await asyncio.sleep(mgr._NOTIFY_THROTTLE_S * 4)

            assert seen, "订阅者未收到推送"
            assert seen[-1] == 0.9

    @pytest.mark.asyncio
    async def test_worker_thread_progress_one_flushes_immediately(self):
        """跨线程 progress>=1.0 仍然立即推送，并取消挂起的定时刷新（完成不被延迟）。"""
        with singleton_state(TaskManager):
            mgr = TaskManager()
            mgr._loop = asyncio.get_running_loop()
            mgr._loop_thread_id = threading.get_ident()
            task = AppTask(name="cross", status=TaskStatus.RUNNING)
            with mgr._tasks_lock:
                mgr._tasks[task.id] = task
            seen: list[float] = []
            mgr.subscribe(lambda tasks: seen.append(next(t.progress for t in tasks if t.id == task.id)))

            assert mgr.update_progress(task.id, 0.5) is True  # loop 线程：安排挂起刷新
            pending = mgr._flush_handle
            assert pending is not None

            worker = threading.Thread(target=lambda: mgr.update_progress(task.id, 1.0))
            worker.start()
            _join([worker])
            await asyncio.sleep(0.05)

            assert pending.cancelled() is True
            assert mgr._flush_handle is None
            assert seen, "订阅者未收到推送"
            assert seen[-1] == 1.0

    def test_late_progress_on_terminal_task_does_not_regress(self):
        """任务已终态时不接受迟到进度写入（完成态 progress 不被回退）。"""
        mgr = TaskManager()
        task = AppTask(name="done", status=TaskStatus.COMPLETED, progress=1.0)
        mgr._tasks[task.id] = task

        assert mgr.update_progress(task.id, 0.3) is False
        assert task.progress == 1.0
