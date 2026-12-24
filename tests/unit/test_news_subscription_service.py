"""NewsSubscriptionService 单元测试。

覆盖范围:
- 单例生命周期 (__new__ / __init__ / _reset_singleton / _atexit_cleanup)
- 监听器管理 (add_listener / remove_listener，含 alert 通道)
- 队列写入 (_safe_queue_put：正常 / 超时 / 队列满丢弃)
- 优雅停机 (stop_async / stop)
- 启动轮询 (start)
- 轮询循环 (_poll_loop：取消传播)
- 错误包装 (_safe_fetch_task：EngineDisposedError / 通用异常)
- AI 标签 (_generate_tags：AI 成功 / AI 失败回退规则)
- 情感打分 (_score_sentiment：label 映射三例 / 服务不可用 / NaN / 未知 label → None，R21)
- 处理队列 (_processing_loop：空内容 / 正常 / 取消 / EngineDisposed / 通用异常 / sentiment 落库贯通)
- 通知 (_notify_listeners：async/sync/0-2 参数 / 超时 / 连续失败移除)
- 抓取通知 (_fetch_and_notify：空新闻 / 初始同步 / 新条目 / 告警 / 水位线保护)
"""

import asyncio
import contextlib
import datetime
import functools
import hashlib
import logging
import pytest
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from services.news_subscription_service import (
    NewsSubscriptionService,
    NewsUpdateType,
    _build_analysis_metadata,
    _coerce_llm_sentiment,
)
from data.cache.cache_manager import CacheManager as RealCacheManager
from data.persistence.daos.base_dao import EngineDisposedError

pytestmark = pytest.mark.unit


@pytest.fixture
def svc():
    """返回一个初始化好的 NewsSubscriptionService 单例（依赖被 mock）。"""
    with (
        patch("services.news_subscription_service.CacheManager") as mock_cm,
        patch("services.news_subscription_service.AIService") as mock_ai,
    ):
        mock_cm.return_value = MagicMock()
        mock_ai.return_value = MagicMock()
        service = NewsSubscriptionService()
        yield service


# ---------------------------------------------------------------------------
# 单例生命周期
# ---------------------------------------------------------------------------


class TestSingletonLifecycle:
    def test_singleton_identity(self):
        with (
            patch("services.news_subscription_service.CacheManager"),
            patch("services.news_subscription_service.AIService"),
        ):
            s1 = NewsSubscriptionService()
            s2 = NewsSubscriptionService()
            assert s1 is s2

    def test_concurrent_init_runs_once(self):
        """CON-01: 并发首次访问时 __init__ 只执行一次初始化（double-checked locking）。

        旧模式"锁在 __new__、初始化在 __init__ 锁外"存在竞态：两线程同时首次访问时，
        后到线程在首个线程完成初始化前也看到 _initialized=False，导致 CacheManager/
        AIService 被重复构造。本测试用事件闩锁强制两线程交错进入初始化段，
        断言依赖构造恰好各一次。
        """
        import threading
        import time

        NewsSubscriptionService._reset_singleton()

        start = threading.Barrier(3)  # 2 workers + main，保证两线程同时开始构造
        entered = threading.Event()  # 首个线程已进入 CacheManager 构造
        release = threading.Event()  # 主线程放行首个线程
        gate_lock = threading.Lock()
        cm_count = {"n": 0}

        real_cm = MagicMock()
        real_ai = MagicMock()

        def slow_cm():
            with gate_lock:
                cm_count["n"] += 1
                if cm_count["n"] == 1:
                    entered.set()
                    release.wait()  # 首个线程在此停车，确保第二个线程也进入 __init__
            return real_cm

        instances = []
        errors = []

        def worker():
            try:
                start.wait()
                instances.append(NewsSubscriptionService())
            except Exception as e:  # pragma: no cover - 仅测试防御
                errors.append(e)

        with (
            patch("services.news_subscription_service.CacheManager", side_effect=slow_cm),
            patch("services.news_subscription_service.AIService", return_value=real_ai),
        ):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            start.wait()
            entered.wait()
            # 在首个线程完成初始化（_initialized=True）前，给第二个线程足够的调度窗口
            # 到达 _initialized 检查：DCL 下第二线程被锁阻塞（无副作用），旧模式下则进入
            # 初始化段使计数=2 → 断言失败，从而把回归捕获从概率性（~76%）提升到近乎确定。
            time.sleep(0.1)
            release.set()
            t1.join()
            t2.join()

        assert not errors, errors
        assert instances[0] is instances[1]
        assert cm_count["n"] == 1, "并发首次访问时 CacheManager 应只构造一次"

        NewsSubscriptionService._reset_singleton()

    def test_reset_singleton_clears_state(self):
        with (
            patch("services.news_subscription_service.CacheManager"),
            patch("services.news_subscription_service.AIService"),
        ):
            s = NewsSubscriptionService()
            s._listeners.add(lambda: None)
            s._alert_listeners.add(lambda: None)
            s._running = True
            NewsSubscriptionService._reset_singleton()
            assert NewsSubscriptionService._instance is None

    def test_atexit_cleanup_no_instance(self):
        """无实例时 _atexit_cleanup 应安全返回。"""
        NewsSubscriptionService._instance = None
        NewsSubscriptionService._atexit_cleanup()

    def test_atexit_cleanup_cancels_running_tasks(self):
        """有未完成 background task 时应调用 cancel。"""
        with (
            patch("services.news_subscription_service.CacheManager"),
            patch("services.news_subscription_service.AIService"),
        ):
            s = NewsSubscriptionService()
            mock_task = MagicMock()
            mock_task.done.return_value = False
            s._background_tasks = {mock_task}
            NewsSubscriptionService._atexit_cleanup()
            mock_task.cancel.assert_called_once()

    def test_atexit_cleanup_skips_done_tasks(self):
        """已完成 task 不应被 cancel。"""
        with (
            patch("services.news_subscription_service.CacheManager"),
            patch("services.news_subscription_service.AIService"),
        ):
            s = NewsSubscriptionService()
            mock_task = MagicMock()
            mock_task.done.return_value = True
            s._background_tasks = {mock_task}
            NewsSubscriptionService._atexit_cleanup()
            mock_task.cancel.assert_not_called()

    def test_atexit_cleanup_no_background_tasks_attr(self):
        """无 _background_tasks 属性时安全返回。"""
        with (
            patch("services.news_subscription_service.CacheManager"),
            patch("services.news_subscription_service.AIService"),
        ):
            s = NewsSubscriptionService()
            del s._background_tasks
            NewsSubscriptionService._atexit_cleanup()  # 不应抛异常


# ---------------------------------------------------------------------------
# 监听器管理
# ---------------------------------------------------------------------------


def _noop() -> None:
    """No-op callback for listener tests (avoids E731 lambda assignment)."""
    return None


class TestListenerManagement:
    def test_add_normal_listener(self, svc):
        cb = _noop
        svc.add_listener(cb, is_alert=False)
        assert cb in svc._listeners

    def test_add_alert_listener(self, svc):
        cb = _noop
        svc.add_listener(cb, is_alert=True)
        assert cb in svc._alert_listeners
        assert cb not in svc._listeners

    def test_add_none_listener_rejected(self, svc):
        """D07-07：callback=None 入口即拒绝。

        旧行为 ``set.add(None)`` 会让 _notify_listeners 每次通知都在
        ``inspect.signature(None)`` 处抛 TypeError，连续 3 次才被驱逐——期间每条
        新闻白付一次通知开销与错误日志。故不得进入任何监听器集合。
        """
        svc.add_listener(None, is_alert=False)
        svc.add_listener(None, is_alert=True)
        assert svc._listeners == set()
        assert svc._alert_listeners == set()

    def test_remove_normal_listener(self, svc):
        cb = _noop
        svc.add_listener(cb)
        svc.remove_listener(cb)
        assert cb not in svc._listeners

    def test_remove_alert_listener(self, svc):
        cb = _noop
        svc.add_listener(cb, is_alert=True)
        svc.remove_listener(cb, is_alert=True)
        assert cb not in svc._alert_listeners

    def test_remove_nonexistent_listener_no_error(self, svc):
        """移除不存在的 listener 不应抛 KeyError。"""
        svc.remove_listener(_noop)


# ---------------------------------------------------------------------------
# _safe_queue_put
# ---------------------------------------------------------------------------


class TestSafeQueuePut:
    @pytest.mark.asyncio
    async def test_put_when_queue_none(self, svc):
        """processing_queue 为 None 时安全返回。"""
        svc.processing_queue = None
        await svc._safe_queue_put({"content": "test"})

    @pytest.mark.asyncio
    async def test_put_success(self, svc):
        svc.processing_queue = asyncio.Queue(maxsize=10)
        item = {"content": "test"}
        await svc._safe_queue_put(item)
        assert svc.processing_queue.qsize() == 1

    @pytest.mark.asyncio
    async def test_put_timeout_drops_oldest(self, svc):
        """队列满时超时应丢弃最旧条目再写入。"""
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait({"old": True})

        async def fake_wait_for(coro, timeout):
            if hasattr(coro, "close"):
                coro.close()
            raise TimeoutError()

        with patch("services.news_subscription_service.asyncio.wait_for", side_effect=fake_wait_for):
            await svc._safe_queue_put({"new": True})

        assert svc.processing_queue.qsize() == 1
        item = svc.processing_queue.get_nowait()
        assert item == {"new": True}

    @pytest.mark.asyncio
    async def test_put_timeout_queue_still_full(self, svc):
        """丢弃后队列仍满（竞态）应跳过。"""
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait({"old": True})

        async def fake_wait_for(coro, timeout):
            if hasattr(coro, "close"):
                coro.close()
            raise TimeoutError()

        with (
            patch("services.news_subscription_service.asyncio.wait_for", side_effect=fake_wait_for),
            patch.object(svc.processing_queue, "full", return_value=True),
            patch.object(svc.processing_queue, "get_nowait", side_effect=asyncio.QueueEmpty),
        ):
            await svc._safe_queue_put({"new": True})

    @pytest.mark.asyncio
    async def test_put_timeout_drop_oldest_balances_unfinished_tasks(self, svc):
        """UIR-F21-001：drop-oldest 出队的旧条目必须补 task_done，否则 join 永挂。"""
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait({"old": True})

        async def fake_wait_for(coro, timeout):
            if hasattr(coro, "close"):
                coro.close()
            raise TimeoutError()

        with patch("services.news_subscription_service.asyncio.wait_for", side_effect=fake_wait_for):
            await svc._safe_queue_put({"new": True})

        queue = svc.processing_queue
        assert queue.qsize() == 1
        assert queue.get_nowait() == {"new": True}
        queue.task_done()
        # 若被丢弃的旧条目未 task_done，unfinished_tasks 会残留 1，join 超时失败。
        await asyncio.wait_for(queue.join(), timeout=0.2)


# ---------------------------------------------------------------------------
# start / stop
# ---------------------------------------------------------------------------


class TestStartStop:
    @pytest.mark.asyncio
    async def test_start_creates_tasks(self, svc):
        await svc.start()
        assert svc._running is True
        assert svc.processing_queue is not None
        await svc.stop_async()

    @pytest.mark.asyncio
    async def test_start_idempotent(self, svc):
        svc._running = True
        await svc.start()
        # 不应重复创建 processing_task
        assert svc._processing_task is None

    @pytest.mark.asyncio
    async def test_stop_async_clears_state(self, svc):
        await svc.start()
        await svc.stop_async()
        assert svc._running is False
        assert svc._last_news_time is None
        assert svc._last_news_content is None

    @pytest.mark.asyncio
    async def test_stop_async_stops_poll_task(self, svc):
        """stop_async 必须取消轮询协程。

        旧实现仅置 _running=False，_poll_loop 在 sleep 结束后才复查——若随后
        start()，旧协程会看到 _running 重新为 True 而复活，与新会话形成双轮询。
        """
        await svc.start()
        poll_task = svc._poll_task
        assert poll_task is not None

        await svc.stop_async(drain_timeout=0.5)

        assert svc._poll_task is None
        assert poll_task.done()

    @pytest.mark.asyncio
    async def test_stop_async_drain_timeout(self, svc, caplog):
        """processing_queue.join 超时时应记录 warning 而非崩溃。"""
        import logging

        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        # 放入一个永远不会 task_done 的 item
        svc.processing_queue.put_nowait({"content": "stuck"})

        with caplog.at_level(logging.WARNING, logger="services.news_subscription_service"):
            await svc.stop_async(drain_timeout=0.1)
        assert any("drain timeout" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_stop_async_with_running_fetch_task(self, svc):
        """有活跃 fetch task 时应取消并等待。"""
        svc._running = True

        async def slow_fetch():
            await asyncio.sleep(10)

        svc._current_fetch_task = asyncio.create_task(slow_fetch())
        await svc.stop_async(drain_timeout=0.5)
        assert svc._current_fetch_task is None

    @pytest.mark.asyncio
    async def test_stop_async_with_running_processing_task(self, svc):
        """有活跃 processing task 时应取消并等待。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)

        async def slow_loop():
            await asyncio.sleep(10)

        svc._processing_task = asyncio.create_task(slow_loop())
        await svc.stop_async(drain_timeout=0.5)
        assert svc._processing_task is None

    @pytest.mark.asyncio
    async def test_stop_async_drains_backlog_with_live_consumer(self, svc):
        """UIR-F21-001：停止时 consumer 必须先排空积压再退出，join 不得悬挂。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=10)
        queue = svc.processing_queue
        for i in range(3):
            queue.put_nowait({"content": f"news-{i}", "time": "2024-01-01"})

        async def slow_generate_tags(content, ai_result=None):
            await asyncio.sleep(0.1)
            return "tag"

        with (
            patch.object(svc, "_classify_news_safe", AsyncMock(return_value=None)),
            patch.object(svc, "_generate_tags", slow_generate_tags),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
        ):
            svc._processing_task = asyncio.create_task(svc._processing_loop())
            # 让 consumer 进入处理中（或至少已启动）后再停止，确保停止时仍有积压。
            await asyncio.sleep(0.03)
            await asyncio.wait_for(svc.stop_async(drain_timeout=2.0), timeout=1.5)

        assert queue.qsize() == 0
        await asyncio.wait_for(queue.join(), timeout=0.2)
        assert svc._processing_task is None

    @pytest.mark.asyncio
    async def test_stop_async_repeated_is_idempotent(self, svc):
        """重复 stop_async 应幂等返回，不抛异常且状态保持已清理。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=2)
        queue = svc.processing_queue
        queue.put_nowait({"content": ""})
        svc._processing_task = asyncio.create_task(svc._processing_loop())
        await asyncio.sleep(0.05)

        await svc.stop_async(drain_timeout=1.0)
        await svc.stop_async(drain_timeout=1.0)

        assert queue.qsize() == 0
        assert svc.processing_queue is None
        assert svc._processing_task is None

    @pytest.mark.asyncio
    async def test_stop_async_external_cancel_propagates(self, svc):
        """R2: stop_async 被外部取消时 CancelledError 必须传播。"""
        svc._running = True
        # 用 stuck 队列让 stop_async 阻塞在 processing_queue.join()
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait({"content": "stuck"})

        async def _do_stop():
            await svc.stop_async(drain_timeout=5.0)

        task = asyncio.create_task(_do_stop())
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_stop_cancels_poll_task_in_sync_section(self, svc):
        """D07-07：stop() 同步段必须立即取消 poll 任务，不得只交给延迟清理。

        ``_poll_loop`` 仅在 sleep 结束后复查 ``_running``；若 stop() 后紧接
        start()（``_running`` 复原），旧 poll 协程会复活并与新会话并发轮询
        （重复抓取/重复入队/重复 AI 计费）。此处把延迟清理替换为 no-op，确保
        取消只能来自同步段。
        """
        await svc.start()
        poll_task = svc._poll_task
        processing_task = svc._processing_task
        assert poll_task is not None and not poll_task.done()

        with patch.object(svc, "_finalize_stop", AsyncMock()):
            svc.stop()
            # 同步段（尚未让出事件循环）已发出取消请求
            assert poll_task.cancelling() > 0
            await asyncio.sleep(0.05)

        assert poll_task.cancelled()
        assert svc._poll_task is None

        # 延迟清理已置 no-op，processing 协程由用例自行回收
        assert processing_task is not None
        processing_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await processing_task

    def test_stop_not_running(self, svc):
        svc._running = False
        svc.stop()

    @pytest.mark.asyncio
    async def test_stop_with_running_loop(self, svc):
        """有运行中 loop 时 stop 应调度 stop_async。"""
        svc._running = True
        svc.stop()
        # 让 scheduled task 有机会执行
        await asyncio.sleep(0.1)
        assert svc._running is False

    @pytest.mark.asyncio
    async def test_stop_no_running_loop(self, svc):
        """无运行中 loop 时 stop 应走 except RuntimeError 分支。"""
        svc._running = True
        svc._processing_task = MagicMock()
        svc._processing_task.done.return_value = False

        with patch("services.news_subscription_service.asyncio.get_running_loop", side_effect=RuntimeError):
            svc.stop()

        assert svc._processing_task is None
        assert svc._last_news_time is None

    # ------------------------------------------------------------------
    # D06-04/R11: stop()/stop_async() 解绑 loop-local 队列
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_stop_then_start_uses_new_queue(self, svc):
        """stop() 快照后必须解绑 loop-local 队列，stop() → start() 不得复用同一队列。

        复用同一队列会让旧 `_finalize_stop` 与新 `_processing_loop` 并发消费，
        造成重复消费/消息丢失。
        """
        await svc.start()
        old_queue = svc.processing_queue
        assert isinstance(old_queue, asyncio.Queue)

        svc.stop()
        await asyncio.sleep(0)

        await svc.start()
        new_queue = svc.processing_queue
        assert isinstance(new_queue, asyncio.Queue)
        assert new_queue is not old_queue
        await svc.stop_async(drain_timeout=0.2)

    @pytest.mark.asyncio
    async def test_stop_async_then_start_uses_new_queue(self, svc):
        """stop_async() 清理末尾必须解绑 loop-local 队列，重启获得全新队列。"""
        await svc.start()
        old_queue = svc.processing_queue
        assert isinstance(old_queue, asyncio.Queue)

        await svc.stop_async(drain_timeout=0.2)
        assert svc.processing_queue is None

        await svc.start()
        new_queue = svc.processing_queue
        assert isinstance(new_queue, asyncio.Queue)
        assert new_queue is not old_queue
        await svc.stop_async(drain_timeout=0.2)

    @pytest.mark.asyncio
    async def test_stop_async_drain_timeout_then_restart_not_blocked(self, svc):
        """drain 超时残留未完成条目后重启：新会话不得继承旧队列的 unfinished_tasks。"""
        svc._running = True
        svc._queue_active = True
        old_queue = svc.processing_queue
        assert isinstance(old_queue, asyncio.Queue)
        old_queue.put_nowait({"content": "stuck"})

        # 无 consumer，join 超时，旧队列残留 unfinished_tasks=1
        await svc.stop_async(drain_timeout=0.05)
        assert old_queue.qsize() == 1

        await svc.start()
        new_queue = svc.processing_queue
        assert isinstance(new_queue, asyncio.Queue)
        assert new_queue is not old_queue
        assert new_queue.qsize() == 0

        # 若继承脏队列，第二次 stop_async 的 join 会等到超时
        await asyncio.wait_for(svc.stop_async(drain_timeout=0.2), timeout=1.0)


# ---------------------------------------------------------------------------
# _poll_loop / _safe_fetch_task
# ---------------------------------------------------------------------------


class TestPollLoop:
    @pytest.mark.asyncio
    async def test_poll_loop_cancelled(self, svc):
        """R2: _poll_loop 被取消时 CancelledError 必须传播。

        CI 稳定性根因修复：每轮轮询会 create_task(_safe_fetch_task()) →
        _fetch_and_notify → NewsFetcher.get_latest_global_news 真实出网。旧用例仅
        打桩轮询间隔，真实出网失败把 news_fetcher 模块级 _CLS_CONSECUTIVE_FAILURES
        与 _S7X24_CONSECUTIVE_FAILURES 各留在 2，随机顺序/并行下命中熔断 OPEN，
        污染其它 NewsFetcher 用例（0 != 2 / 3 != 0）。本用例只验证取消语义，
        故把 _fetch_and_notify 替换为 AsyncMock：不触网、不遗留类级熔断状态。
        """
        fetch_mock = AsyncMock()
        with (
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=0.01),
            patch.object(svc, "_fetch_and_notify", fetch_mock),
        ):
            svc._running = True
            task = asyncio.create_task(svc._poll_loop())
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert fetch_mock.await_count >= 1  # 确认轮询确实跑过 tick（而非空转退出）

    @pytest.mark.asyncio
    async def test_poll_loop_not_running_returns(self, svc):
        """_running=False 时 _poll_loop 应立即返回。"""
        svc._running = False
        await svc._poll_loop()

    @pytest.mark.asyncio
    async def test_poll_loop_skips_tick_while_fetch_in_flight(self, svc):
        """上一次 fetch 未完成时不得并发创建新 fetch（防重复抓取/重复 AI 计费）。"""
        started = asyncio.Event()
        release = asyncio.Event()
        calls = {"n": 0}

        async def slow_fetch():
            calls["n"] += 1
            started.set()
            await release.wait()

        svc._safe_fetch_task = slow_fetch
        svc._running = True

        with patch("services.news_subscription_service.ConfigHandler.get_config", return_value=0.02):
            poll_task = asyncio.create_task(svc._poll_loop())
            await asyncio.wait_for(started.wait(), timeout=1.0)
            # 多个轮询周期后首个 fetch 仍阻塞，不应创建第二个 fetch 任务。
            await asyncio.sleep(0.15)
            assert calls["n"] == 1

            release.set()
            await asyncio.sleep(0.05)
            svc._running = False
            poll_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await poll_task


class TestSafeFetchTask:
    @pytest.mark.asyncio
    async def test_not_running_returns(self, svc):
        svc._running = False
        await svc._safe_fetch_task()

    @pytest.mark.asyncio
    async def test_engine_disposed_stops_service(self, svc):
        """EngineDisposedError 应设置 _running=False 停止服务。"""
        svc._running = True
        with patch.object(svc, "_fetch_and_notify", side_effect=EngineDisposedError()):
            await svc._safe_fetch_task()
        assert svc._running is False

    @pytest.mark.asyncio
    async def test_general_exception_does_not_stop(self, svc):
        """通用异常应被捕获但不停止服务。"""
        svc._running = True
        with patch.object(svc, "_fetch_and_notify", side_effect=RuntimeError("boom")):
            await svc._safe_fetch_task()
        assert svc._running is True


# ---------------------------------------------------------------------------
# _generate_tags
# ---------------------------------------------------------------------------


class TestGenerateTags:
    @pytest.mark.asyncio
    async def test_ai_success(self, svc):
        svc.ai_client.classify_news = AsyncMock(
            return_value={
                "emoji": "🚀",
                "category": "行业产业-科技板块",
                "category_L1": "industry",
                "category_L2": "tech",
            }
        )
        tag = await svc._generate_tags("some content")
        # D5-07：持久化语言无关分类码，不落本地化展示文本
        assert tag == "🚀|industry.tech"

    @pytest.mark.asyncio
    async def test_failure_dict_falls_back_to_rules(self, svc):
        """D5-07：分类失败字典（category=unknown + error）按真值判真会落伪标签，必须规则回退。"""
        svc.ai_client.classify_news = AsyncMock(
            return_value={"category": "unknown", "sentiment": "neutral", "error": "all providers failed"}
        )
        tag = await svc._generate_tags("央行发布新政策")
        assert tag == "🏛️|rule:finance.macro_policy"

    @pytest.mark.asyncio
    async def test_ai_returns_none_falls_back_to_rules(self, svc):
        svc.ai_client.classify_news = AsyncMock(return_value=None)
        tag = await svc._generate_tags("央行发布新政策")
        assert tag == "🏛️|rule:finance.macro_policy"

    @pytest.mark.asyncio
    async def test_ai_exception_falls_back_to_rules(self, svc):
        svc.ai_client.classify_news = AsyncMock(side_effect=RuntimeError("AI down"))
        tag = await svc._generate_tags("美联储加息")
        assert tag == "🌍|rule:macro_economy.intl_macro"

    @pytest.mark.asyncio
    async def test_no_keyword_match_returns_empty(self, svc):
        svc.ai_client.classify_news = AsyncMock(side_effect=RuntimeError("AI down"))
        tag = await svc._generate_tags("普通新闻无关键词")
        assert tag == ""

    @pytest.mark.asyncio
    async def test_macro_keyword(self, svc):
        svc.ai_client.classify_news = AsyncMock(side_effect=RuntimeError("AI down"))
        tag = await svc._generate_tags("GDP增长超预期")
        assert tag == "📈|rule:macro_economy.macro_data"

    @pytest.mark.asyncio
    async def test_strips_content(self, svc):
        """content 应被 strip() 后传给 AI。"""
        svc.ai_client.classify_news = AsyncMock(
            return_value={"emoji": "📊", "category": "行业产业", "category_L1": "industry", "category_L2": ""}
        )
        await svc._generate_tags("  spaced content  ")
        svc.ai_client.classify_news.assert_called_once_with("spaced content")

    @pytest.mark.asyncio
    async def test_ai_exception_logs_classify_error_code(self, svc, caplog):
        """M9: AI 失败日志应含 classify_error 的结构化 code 字段。"""
        svc.ai_client.classify_news = AsyncMock(side_effect=RuntimeError("connection timeout"))
        with caplog.at_level(logging.WARNING, logger="services.news_subscription_service"):
            await svc._generate_tags("普通新闻无关键词")
        assert any("code=timeout" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_explicit_none_skips_ai_call(self, svc):
        """S4（s4_plan §2.2）：显式 ai_result=None =「已调用无结果」→ 不再内部调用，规则回退。"""
        svc.ai_client.classify_news = AsyncMock(return_value={"emoji": "🚀", "category": "行业产业"})
        tag = await svc._generate_tags("央行发布新政策", ai_result=None)
        svc.ai_client.classify_news.assert_not_called()
        assert tag == "🏛️|rule:finance.macro_policy"

    @pytest.mark.asyncio
    async def test_unset_fetches_result_once(self, svc):
        """S4：不传 ai_result（哨兵）→ 内部单次调用 classify_news（尚未调用语义保留）。"""
        svc.ai_client.classify_news = AsyncMock(
            return_value={
                "emoji": "🚀",
                "category": "行业产业-科技板块",
                "category_L1": "industry",
                "category_L2": "tech",
            }
        )
        tag = await svc._generate_tags("some content")
        svc.ai_client.classify_news.assert_called_once_with("some content")
        assert tag == "🚀|industry.tech"


# ---------------------------------------------------------------------------
# _coerce_llm_sentiment (N3-6)
# ---------------------------------------------------------------------------


class TestCoerceLlmSentiment:
    """LLM sentiment 白名单过滤：严格大小写 + 失败标记拒绝（提案 §9.3 / Q7）。"""

    def test_valid_codes_pass_through(self):
        assert _coerce_llm_sentiment({"sentiment": "Positive"}) == "Positive"
        assert _coerce_llm_sentiment({"sentiment": "Neutral"}) == "Neutral"
        assert _coerce_llm_sentiment({"sentiment": "Negative"}) == "Negative"

    def test_lowercase_neutral_rejected(self):
        """classify_news 全供应商失败输出小写 "neutral" —— 存量伪装路径不得沿用。"""
        assert _coerce_llm_sentiment({"category": "unknown", "sentiment": "neutral", "error": "x"}) is None

    def test_error_key_rejected(self):
        assert _coerce_llm_sentiment({"sentiment": "Positive", "error": "x"}) is None

    def test_category_unknown_rejected(self):
        assert _coerce_llm_sentiment({"category": "unknown", "sentiment": "Positive"}) is None

    def test_none_and_empty_rejected(self):
        assert _coerce_llm_sentiment(None) is None
        assert _coerce_llm_sentiment({}) is None

    def test_unknown_label_rejected(self):
        assert _coerce_llm_sentiment({"sentiment": "看涨"}) is None
        assert _coerce_llm_sentiment({"sentiment": "positive"}) is None

    def test_missing_sentiment_key_rejected(self):
        assert _coerce_llm_sentiment({"emoji": "🚀", "category": "Tech"}) is None


# ---------------------------------------------------------------------------
# _score_sentiment (N3-5)
# ---------------------------------------------------------------------------


class TestScoreSentiment:
    """打分器 label → 入库 code 映射与 R21 缺失语义。"""

    @staticmethod
    @contextmanager
    def _patched_scorer(results):
        """patch 单例 get_instance + score_texts 返回固定 results。"""
        with patch("services.news_subscription_service.NewsSentimentScorer") as mock_cls:
            mock_cls.get_instance = AsyncMock(return_value=MagicMock(score_texts=AsyncMock(return_value=results)))
            yield

    @pytest.mark.asyncio
    async def test_bullish_maps_positive(self, svc):
        with self._patched_scorer([{"label": "利好", "confidence": 0.9, "score": 0.8}]):
            assert await svc._score_sentiment("央行降准") == "Positive"

    @pytest.mark.asyncio
    async def test_neutral_maps_neutral(self, svc):
        with self._patched_scorer([{"label": "中性", "confidence": 0.6, "score": 0.0}]):
            assert await svc._score_sentiment("常规消息") == "Neutral"

    @pytest.mark.asyncio
    async def test_bearish_maps_negative(self, svc):
        with self._patched_scorer([{"label": "利空", "confidence": 0.85, "score": -0.7}]):
            assert await svc._score_sentiment("立案调查") == "Negative"

    @pytest.mark.asyncio
    async def test_service_unavailable_returns_none(self, svc):
        """R21：打分服务整体不可用（未启用/加载失败等）→ None，不回填中性。"""
        with self._patched_scorer(None):
            assert await svc._score_sentiment("内容") is None

    @pytest.mark.asyncio
    async def test_nan_entry_returns_none(self, svc):
        """R21：条目非有限（NaN/Inf）→ None，不回填中性。"""
        with self._patched_scorer([None]):
            assert await svc._score_sentiment("内容") is None

    @pytest.mark.asyncio
    async def test_empty_results_returns_none(self, svc):
        with self._patched_scorer([]):
            assert await svc._score_sentiment("内容") is None

    @pytest.mark.asyncio
    async def test_unknown_label_returns_none(self, svc):
        """契约外 label 按缺失处理（None），不伪装为 Neutral 合法值。"""
        with self._patched_scorer([{"label": "无法判断", "confidence": 0.5, "score": 0.0}]):
            assert await svc._score_sentiment("内容") is None

    # --- N3-6: 服务不可用 → LLM 降级回退（提案 §9.2）---

    @pytest.mark.asyncio
    async def test_service_unavailable_falls_back_to_llm(self, svc):
        """打分服务整体不可用 → 回退 llm_fallback（经白名单过滤后的 LLM sentiment）。"""
        with self._patched_scorer(None):
            assert await svc._score_sentiment("内容", llm_fallback="Positive") == "Positive"

    @pytest.mark.asyncio
    async def test_service_unavailable_no_fallback_returns_none(self, svc):
        """无 LLM 结果（fallback=None）→ 维持 N3-5 语义缺失即 None。"""
        with self._patched_scorer(None):
            assert await svc._score_sentiment("内容", llm_fallback=None) is None

    @pytest.mark.asyncio
    async def test_nan_entry_ignores_fallback(self, svc):
        """模型可用但条目 NaN → 不回退（输出无效 ≠ 服务不可用，R21）。"""
        with self._patched_scorer([None]):
            assert await svc._score_sentiment("内容", llm_fallback="Positive") is None

    @pytest.mark.asyncio
    async def test_unknown_label_ignores_fallback(self, svc):
        """模型可用但 label 未知 → 不回退。"""
        with self._patched_scorer([{"label": "无法判断", "confidence": 0.5, "score": 0.0}]):
            assert await svc._score_sentiment("内容", llm_fallback="Positive") is None

    @pytest.mark.asyncio
    async def test_scored_result_wins_over_fallback(self, svc):
        """打分成功时优先打分结果，fallback 不生效。"""
        with self._patched_scorer([{"label": "利空", "confidence": 0.8, "score": -0.5}]):
            assert await svc._score_sentiment("内容", llm_fallback="Positive") == "Negative"


# ---------------------------------------------------------------------------
# _score_sentiment_result (N5-2：完整落库载荷)
# ---------------------------------------------------------------------------


class TestScoreSentimentResult:
    """打分 → 完整载荷（sentiment + score/conf/model 三数值列）的降级语义。"""

    @staticmethod
    @contextmanager
    def _patched_scorer(results, model_tag=None):
        with patch("services.news_subscription_service.NewsSentimentScorer") as mock_cls:
            mock_cls.get_instance = AsyncMock(
                return_value=MagicMock(score_texts=AsyncMock(return_value=results), model_tag=model_tag)
            )
            yield

    @pytest.mark.asyncio
    async def test_full_payload_on_success(self, svc):
        with self._patched_scorer(
            [{"label": "利好", "confidence": 0.9, "score": 0.8}],
            model_tag="finbert2-news-q8_0",
        ):
            payload = await svc._score_sentiment_result("央行降准")
        assert payload == {
            "sentiment": "Positive",
            "sentiment_score": 0.8,
            "sentiment_conf": 0.9,
            "sentiment_model": "finbert2-news-q8_0",
        }

    @pytest.mark.asyncio
    async def test_unavailable_falls_back_llm_only(self, svc):
        """服务整体不可用 → sentiment 取 LLM 白名单结果，三数值列 None（R21 不填 0）。"""
        with self._patched_scorer(None):
            payload = await svc._score_sentiment_result("内容", llm_fallback="Positive")
        assert payload == {
            "sentiment": "Positive",
            "sentiment_score": None,
            "sentiment_conf": None,
            "sentiment_model": None,
        }

    @pytest.mark.asyncio
    async def test_invalid_entry_all_none(self, svc):
        """条目 NaN → 四键全 None（不回退，R21）。"""
        with self._patched_scorer([None]):
            payload = await svc._score_sentiment_result("内容", llm_fallback="Positive")
        assert payload == {
            "sentiment": None,
            "sentiment_score": None,
            "sentiment_conf": None,
            "sentiment_model": None,
        }

    @pytest.mark.asyncio
    async def test_unknown_label_keeps_numeric_outputs(self, svc):
        """label 未知 → sentiment None；score/conf 为有效数值输出仍保留（语义独立）。"""
        with self._patched_scorer([{"label": "无法判断", "confidence": 0.5, "score": 0.1}]):
            payload = await svc._score_sentiment_result("内容")
        assert payload["sentiment"] is None
        assert payload["sentiment_score"] == 0.1
        assert payload["sentiment_conf"] == 0.5

    @pytest.mark.asyncio
    async def test_model_tag_none_when_unloaded(self, svc):
        """打分器未加载模型 → sentiment_model None（R21 缺失不伪装）。"""
        with self._patched_scorer([{"label": "中性", "confidence": 0.6, "score": 0.0}], model_tag=None):
            payload = await svc._score_sentiment_result("常规消息")
        assert payload["sentiment_model"] is None

    @pytest.mark.asyncio
    async def test_score_sentiment_reads_payload_sentiment(self, svc):
        """_score_sentiment（N3-5 契约）= 载荷的 sentiment 键。"""
        with self._patched_scorer([{"label": "利空", "confidence": 0.8, "score": -0.5}]):
            assert await svc._score_sentiment("立案调查") == "Negative"


# ---------------------------------------------------------------------------
# _processing_loop
# ---------------------------------------------------------------------------


class TestProcessingLoop:
    @pytest.mark.asyncio
    async def test_empty_content_skipped(self, svc):
        """content 为空时应 task_done 并 continue。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait({"content": ""})

        with patch.object(svc, "_generate_tags", AsyncMock(return_value="tag")):
            task = asyncio.create_task(svc._processing_loop())
            await asyncio.sleep(0.1)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        assert svc.processing_queue.qsize() == 0

    @pytest.mark.asyncio
    async def test_normal_item_processed(self, svc):
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        item = {"content": "test news", "time": "2024-01-01"}
        svc.processing_queue.put_nowait(item.copy())

        with (
            patch.object(svc, "_generate_tags", AsyncMock(return_value="tag")),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
        ):
            task = asyncio.create_task(svc._processing_loop())
            await asyncio.sleep(0.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        assert svc.processing_queue.qsize() == 0

    @staticmethod
    async def _run_one_item(svc, item, sentiment, payload=None):
        """处理单条 item（真实 normalize 链），返回 save_market_news 收到的 dict。

        svc fixture 已把 CacheManager 整类 patch 为 MagicMock，
        此处用 side_effect 接回真实静态方法以验证 sentiment 与 N5-2 三打分列透传。
        """
        if payload is None:
            payload = {
                "sentiment": sentiment,
                "sentiment_score": None,
                "sentiment_conf": None,
                "sentiment_model": None,
            }
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait(item)
        with (
            patch.object(svc, "_generate_tags", AsyncMock(return_value="tag")),
            patch.object(svc, "_score_sentiment_result", AsyncMock(return_value=payload)),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=RealCacheManager.normalize_news_item,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()) as mock_save,
            patch.object(svc, "_notify_listeners", AsyncMock()),
        ):
            task = asyncio.create_task(svc._processing_loop())
            await asyncio.sleep(0.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return mock_save.call_args[0][0]

    @pytest.mark.asyncio
    async def test_sentiment_unavailable_persists_none(self, svc):
        """R21：打分服务不可用（None）→ 落库 sentiment=None，不伪装为中性。"""
        saved = await self._run_one_item(svc, {"content": "央行发布新政策", "time": "2024-01-01"}, None)
        assert saved["sentiment"] is None
        assert saved["tags"] == "tag"

    @pytest.mark.asyncio
    async def test_analysis_writeback_preserves_item_source(self, svc):
        """NI-F02：分析回写路径沿用原 item 的 source，不覆盖为 CLS。"""
        saved = await self._run_one_item(
            svc,
            {"content": "新浪快讯", "time": "2024-01-01 10:00:00", "source": "sina_7x24"},
            None,
        )
        assert saved["source"] == "sina_7x24"

    @pytest.mark.asyncio
    async def test_sentiment_scored_persists_code(self, svc):
        """N3-5 全链：打分利好 → normalize 透传 → 落库 sentiment="Positive"。"""
        saved = await self._run_one_item(svc, {"content": "紫金矿业发现金矿", "time": "2024-01-01"}, "Positive")
        assert saved["sentiment"] == "Positive"

    @pytest.mark.asyncio
    async def test_scored_payload_persists_full(self, svc):
        """N5-2 全链：完整载荷（sentiment + 三打分列）→ normalize 透传 → 落库。"""
        saved = await self._run_one_item(
            svc,
            {"content": "紫金矿业发现金矿", "time": "2024-01-01"},
            "Positive",
            payload={
                "sentiment": "Positive",
                "sentiment_score": 0.8,
                "sentiment_conf": 0.9,
                "sentiment_model": "finbert2-news-q8_0",
            },
        )
        assert saved["sentiment"] == "Positive"
        assert saved["sentiment_score"] == 0.8
        assert saved["sentiment_conf"] == 0.9
        assert saved["sentiment_model"] == "finbert2-news-q8_0"

    @staticmethod
    async def _run_one_item_capture_notify(svc, item, payload):
        """处理单条 item（真实 normalize 链），返回 (save 载荷, notify mock)。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait(item)
        notify = AsyncMock()
        with (
            patch.object(svc, "_generate_tags", AsyncMock(return_value="AI_macro")),
            patch.object(svc, "_score_sentiment_result", AsyncMock(return_value=payload)),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=RealCacheManager.normalize_news_item,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()) as mock_save,
            patch.object(svc, "_notify_listeners", notify),
        ):
            task = asyncio.create_task(svc._processing_loop())
            await asyncio.sleep(0.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return mock_save.call_args[0][0], notify

    @pytest.mark.asyncio
    async def test_tag_update_payload_carries_identity_sentiment_and_tags(self, svc):
        """UIR-F04-002：成功落库后的 TAG_UPDATE 携带稳定身份 + 规范化情绪/标签。"""
        saved, notify = await self._run_one_item_capture_notify(
            svc,
            {"content": "紫金矿业发现金矿", "time": "2024-01-01 10:00:00"},
            {
                "sentiment": "Positive",
                "sentiment_score": 0.8,
                "sentiment_conf": 0.9,
                "sentiment_model": "finbert2-news-q8_0",
            },
        )
        notify.assert_awaited_once()
        assert notify.await_args is not None
        kwargs = notify.await_args.kwargs
        assert kwargs["update_type"] == NewsUpdateType.TAG_UPDATE
        data = kwargs["data"]
        assert data["content"] == saved["content"] == "紫金矿业发现金矿"
        # 身份 = (content, publish_time)，与 DB 唯一键 (content_hash, publish_time) 等价；
        # publish_time 为 normalize 后的 UTC tz-naive 字符串（UIR-F04-005 口径）。
        assert data["publish_time"] == str(saved["publish_time"]) == "2024-01-01 02:00:00"
        assert data["tags"] == "AI_macro"
        assert data["sentiment"] == "Positive"

    @pytest.mark.asyncio
    async def test_tag_update_payload_keeps_missing_sentiment_none(self, svc):
        """R21：本次分析无有效情绪 → payload sentiment=None（不伪装为中性）。"""
        _, notify = await self._run_one_item_capture_notify(
            svc,
            {"content": "普通新闻", "time": "2024-01-01 10:00:00"},
            {"sentiment": None, "sentiment_score": None, "sentiment_conf": None, "sentiment_model": None},
        )
        assert notify.await_args is not None
        assert notify.await_args.kwargs["data"]["sentiment"] is None

    @pytest.mark.asyncio
    async def test_save_failure_does_not_emit_tag_update(self, svc):
        """DB 落库失败 → 不得发送成功更新事件（旧情绪组保持）。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait({"content": "test news", "time": "2024-01-01 10:00:00"})
        notify = AsyncMock()

        async def failing_save(*_args, **_kwargs):
            raise RuntimeError("db unavailable")

        with (
            patch.object(svc, "_generate_tags", AsyncMock(return_value="tag")),
            patch.object(
                svc,
                "_score_sentiment_result",
                AsyncMock(
                    return_value={
                        "sentiment": "Positive",
                        "sentiment_score": None,
                        "sentiment_conf": None,
                        "sentiment_model": None,
                    }
                ),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=RealCacheManager.normalize_news_item,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", failing_save),
            patch.object(svc, "_notify_listeners", notify),
        ):
            task = asyncio.create_task(svc._processing_loop())
            await asyncio.sleep(0.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unscored_path_persists_none_columns(self, svc):
        """N5-2/R21：未打分路径三数值列为 None，不伪装（R21 不填 0）。"""
        saved = await self._run_one_item(svc, {"content": "普通新闻", "time": "2024-01-01"}, None)
        assert saved["sentiment_score"] is None
        assert saved["sentiment_conf"] is None
        assert saved["sentiment_model"] is None

    @pytest.mark.asyncio
    async def test_fetched_cst_string_persists_utc_tz_naive(self, svc):
        """UIR-F04-005：生产链 CST 10:00 字符串 → normalize → 落库绑定 02:00 UTC tz-naive。"""
        saved = await self._run_one_item(svc, {"content": "盘面快讯", "time": "2026-10-12 10:00:00"}, None)
        assert saved["publish_time"] == datetime.datetime(2026, 10, 12, 2, 0, 0)
        assert saved["publish_time"].tzinfo is None

    @staticmethod
    async def _run_one_item_llm_fallback(svc, item, scorer_results, classify_result):
        """N3-6 全链：真实 _generate_tags/_score_sentiment（scorer/classify mock），返回落库 dict。

        与 _run_one_item 区别：不 mock 服务方法本身，验证单次 classify_news 共用 +
        白名单过滤 + 降级回退贯通。scorer_results=None 模拟打分服务整体不可用。
        """
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait(item)
        svc.ai_client.classify_news = AsyncMock(return_value=classify_result)
        with (
            patch("services.news_subscription_service.NewsSentimentScorer") as mock_scorer_cls,
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=RealCacheManager.normalize_news_item,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()) as mock_save,
            patch.object(svc, "_notify_listeners", AsyncMock()),
        ):
            mock_scorer_cls.get_instance = AsyncMock(
                return_value=MagicMock(score_texts=AsyncMock(return_value=scorer_results))
            )
            task = asyncio.create_task(svc._processing_loop())
            await asyncio.sleep(0.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return mock_save.call_args[0][0], svc.ai_client.classify_news

    @pytest.mark.asyncio
    async def test_llm_fallback_flows_when_scorer_unavailable(self, svc):
        """N3-6 全链：打分服务不可用 + LLM 判利好 → 落库 sentiment="Positive"；单次 classify。"""
        saved, classify = await self._run_one_item_llm_fallback(
            svc,
            {"content": "紫金矿业发现金矿", "time": "2024-01-01"},
            None,
            {"emoji": "🚀", "category": "Tech", "sentiment": "Positive"},
        )
        assert saved["sentiment"] == "Positive"
        classify.assert_called_once_with("紫金矿业发现金矿")  # N3-6: 单次 classify_news 且入参为原始 content

    @pytest.mark.asyncio
    async def test_llm_lowercase_neutral_never_persists(self, svc):
        """Q7 全链：classify 全供应商失败（小写 neutral + error）→ 落库 None 不伪装。"""
        saved, _ = await self._run_one_item_llm_fallback(
            svc,
            {"content": "紫金矿业发现金矿", "time": "2024-01-01"},
            None,
            {"category": "unknown", "sentiment": "neutral", "error": "all providers failed"},
        )
        assert saved["sentiment"] is None

    @pytest.mark.asyncio
    async def test_both_unavailable_no_keyword_guess(self, svc):
        """R21 负向：打分与 LLM 均不可用 → 落库 None（不做关键词猜测、不回填中性）。"""
        saved, _ = await self._run_one_item_llm_fallback(
            svc,
            {"content": "普通新闻无关键词", "time": "2024-01-01"},
            None,
            None,
        )
        assert saved["sentiment"] is None

    @pytest.mark.asyncio
    async def test_engine_disposed_breaks_loop(self, svc):
        """EngineDisposedError 应 break 循环。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait({"content": "test"})

        with (
            patch.object(svc, "_generate_tags", AsyncMock(side_effect=EngineDisposedError())),
        ):
            await svc._processing_loop()
        assert svc._running is True  # EngineDisposed 只 break，不改 _running

    @pytest.mark.asyncio
    async def test_general_exception_continues_loop(self, svc):
        """通用异常应被捕获，循环继续。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait({"content": "test"})

        call_count = 0

        async def mock_gen_tags(content, ai_result=None):
            nonlocal call_count
            call_count += 1
            raise RuntimeError("processing error")

        with patch.object(svc, "_generate_tags", mock_gen_tags):
            task = asyncio.create_task(svc._processing_loop())
            await asyncio.sleep(0.2)
            svc._running = False
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        assert call_count >= 1

    @pytest.mark.asyncio
    async def test_engine_disposed_releases_item(self, svc):
        """UIR-F21-001：EngineDisposed break 路径也必须 task_done，队列 join 可完成。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        queue = svc.processing_queue
        queue.put_nowait({"content": "test"})

        with (
            patch.object(svc, "_classify_news_safe", AsyncMock(return_value=None)),
            patch.object(svc, "_generate_tags", AsyncMock(side_effect=EngineDisposedError())),
        ):
            await asyncio.wait_for(svc._processing_loop(), timeout=1.0)

        await asyncio.wait_for(queue.join(), timeout=0.2)

    @pytest.mark.asyncio
    async def test_general_exception_releases_item(self, svc):
        """UIR-F21-001：可恢复异常路径也必须 task_done，队列 join 可完成。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        queue = svc.processing_queue
        queue.put_nowait({"content": "test"})

        with (
            patch.object(svc, "_classify_news_safe", AsyncMock(return_value=None)),
            patch.object(svc, "_generate_tags", AsyncMock(side_effect=RuntimeError("boom"))),
        ):
            task = asyncio.create_task(svc._processing_loop())
            await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        await asyncio.wait_for(queue.join(), timeout=0.2)

    @pytest.mark.asyncio
    async def test_system_error_releases_item(self, svc):
        """UIR-F21-001：system 级异常上抛前也必须 task_done（不得残留未完成计数）。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        queue = svc.processing_queue
        queue.put_nowait({"content": "test"})

        save_market_news = AsyncMock()
        with (
            patch.object(svc, "_classify_news_safe", AsyncMock(return_value=None)),
            patch.object(svc, "_generate_tags", AsyncMock(side_effect=MemoryError("oom"))),
            patch.object(svc.cache.market_dao, "save_market_news", save_market_news),
        ):
            with pytest.raises(MemoryError, match="oom"):
                await asyncio.wait_for(svc._processing_loop(), timeout=1.0)

        save_market_news.assert_not_called()
        await asyncio.wait_for(queue.join(), timeout=0.2)

    @pytest.mark.asyncio
    async def test_cancelled_propagates(self, svc):
        """R2: CancelledError 在 _processing_loop 中必须传播。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)

        task = asyncio.create_task(svc._processing_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_content_hash_md5_marks_usedforsecurity_false(self, svc):
        """DAT-07: item 无 content_hash 时，md5 摘要必须带 usedforsecurity=False（防回退，消除弱哈希告警噪声）。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait({"content": "test news"})

        processed = asyncio.Event()
        md5_mock = MagicMock()
        md5_mock.hexdigest.return_value = "a" * 12

        async def fake_generate_tags(content, ai_result=None):
            processed.set()
            return "tag"

        with (
            patch("services.news_subscription_service.hashlib.md5", return_value=md5_mock) as md5_spy,
            patch.object(svc, "_generate_tags", fake_generate_tags),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
        ):
            task = asyncio.create_task(svc._processing_loop())
            await asyncio.wait_for(processed.wait(), timeout=2)
            svc._running = False
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        md5_spy.assert_any_call(b"test news", usedforsecurity=False)


# ---------------------------------------------------------------------------
# S4 统一场景链接线（s4_plan §2.2：新链一次统一请求直取结果 / 旧链逐字节保留）
# ---------------------------------------------------------------------------


class TestScenarioChainWiring:
    """订阅服务新链接线：classify_news 返回含 execution_metadata → 新链；否则旧链。

    订阅服务层判定键为 execution_metadata（NewsClassifier 构造的程序状态），
    不真走 Executor——分派/校验/计量由 NewsClassifier 层测试承载（批次 1）。
    """

    # 新链 bundled 成功形态（NewsClassifier._classify_bundled 输出契约）
    BUNDLED_OK = {
        "category_L1": "macro_policy",
        "category_L2": "",
        "category": "政策",
        "emoji": "🏛️",
        "sentiment": "Positive",
        "sentiment_status": "success",
        "sentiment_source": "bundled",
        "execution_metadata": {
            "invocation_id": "inv-ok",
            "route_revision": 1,
            "connection_id": "conn-1",
            "connection_revision": 3,
            "actual_model": "gpt-x",
            "usage_status": "reported",
        },
    }
    # 新链全失败形态（_scenario_failure_result 契约）
    BUNDLED_FAILED = {
        "category": "unknown",
        "sentiment": None,
        "sentiment_status": "unavailable",
        "sentiment_source": "bundled",
        "error": "all candidates failed",
        "execution_metadata": {
            "invocation_id": "inv-fail",
            "route_revision": 1,
            "connection_id": None,
            "connection_revision": None,
            "actual_model": None,
            "usage_status": "unavailable",
        },
    }

    @staticmethod
    async def _run_with_classify(svc, item, classify_result):
        """单条 item 走真实 _processing_loop，返回 (save 载荷, classify mock, scorer mock)。"""
        svc._running = True
        svc.processing_queue = asyncio.Queue(maxsize=1)
        svc.processing_queue.put_nowait(item)
        svc.ai_client.classify_news = AsyncMock(return_value=classify_result)
        with (
            patch.object(
                svc,
                "_score_sentiment_result",
                AsyncMock(
                    return_value={
                        "sentiment": "Negative",
                        "sentiment_score": 0.1,
                        "sentiment_conf": 0.2,
                        "sentiment_model": "finbert2-news-q8_0",
                    }
                ),
            ) as mock_score,
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=RealCacheManager.normalize_news_item,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()) as mock_save,
            patch.object(svc, "_notify_listeners", AsyncMock()),
        ):
            task = asyncio.create_task(svc._processing_loop())
            await asyncio.sleep(0.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return mock_save.call_args[0][0], svc.ai_client.classify_news, mock_score

    @pytest.mark.asyncio
    async def test_new_chain_direct_take_single_request(self, svc):
        """新链：sentiment 直取统一结果 + 三数值列 None（不再打分）+ metadata 完整；scorer 零调用。"""
        saved, classify, mock_score = await self._run_with_classify(
            svc,
            {"content": "央行发布新政策", "time": "2024-01-01"},
            dict(self.BUNDLED_OK),
        )
        classify.assert_called_once_with("央行发布新政策")  # 一次统一请求
        mock_score.assert_not_awaited()  # 执行器之后不再打分（NewsSentimentScorer 直调移除）
        assert saved["sentiment"] == "Positive"
        assert saved["sentiment_score"] is None
        assert saved["sentiment_conf"] is None
        assert saved["sentiment_model"] is None
        assert saved["category_l1"] == "macro_policy"
        assert saved["category_l2"] is None  # 空串归一化为缺失（COALESCE 不清空既有分类）
        am = saved["analysis_metadata"]
        assert am["sentiment_applied"] is True
        assert am["sentiment_status"] == "success"
        assert am["sentiment_source"] == "bundled"
        assert am["invocation_id"] == "inv-ok"
        assert am["route_revision"] == 1
        assert am["connection_id"] == "conn-1"
        assert am["connection_revision"] == 3
        assert am["actual_model"] == "gpt-x"
        assert am["usage_status"] == "reported"
        assert am["topic_status"] == "succeeded"
        assert am["schema_version"] == 1
        assert am["analyzed_at"]
        assert "error" not in am

    @pytest.mark.asyncio
    async def test_new_chain_gguf_numbers_passthrough(self, svc):
        """F24 断裂 4：GGUF dedicated 成功链数值三列透传落库，不再无条件清空。

        ai_result 携带编码器真实数值与产物身份（NewsClassifier 校验器产出），
        订阅层原样透传 → normalize → save 载荷；analysis_metadata 数值状态与
        DAO sentiment_applied=True 原子分支语义保持一致。
        """
        saved, classify, mock_score = await self._run_with_classify(
            svc,
            {"content": "央行发布新政策", "time": "2024-01-01"},
            {
                "category_L1": "macro_policy",
                "category_L2": "",
                "category": "政策",
                "emoji": "🏛️",
                "sentiment": "Positive",
                "sentiment_score": 0.6,
                "sentiment_conf": 0.7,
                "sentiment_model": "finbert2-base",
                "sentiment_status": "success",
                "sentiment_source": "dedicated:gguf",
                "execution_metadata": {
                    "invocation_id": "inv-gguf",
                    "route_revision": 2,
                    "connection_id": "conn-9",
                    "connection_revision": 1,
                    "actual_model": "finbert2-base",
                    "usage_status": "reported",
                },
            },
        )
        classify.assert_called_once_with("央行发布新政策")
        mock_score.assert_not_awaited()  # 执行器之后不再打分（数值来自编码器校验器）
        assert saved["sentiment"] == "Positive"
        assert saved["sentiment_score"] == 0.6
        assert saved["sentiment_conf"] == 0.7
        assert saved["sentiment_model"] == "finbert2-base"
        am = saved["analysis_metadata"]
        assert am["sentiment_applied"] is True
        assert am["sentiment_status"] == "success"
        assert am["sentiment_source"] == "dedicated:gguf"
        assert am["connection_id"] == "conn-9"
        assert am["actual_model"] == "finbert2-base"

    @pytest.mark.asyncio
    async def test_new_chain_gguf_partial_numbers_kept(self, svc):
        """F24：GGUF partial 链有效条目数值照常落库，状态透传不伪装 success（R21）。"""
        saved, _, mock_score = await self._run_with_classify(
            svc,
            {"content": "震荡整理", "time": "2024-01-01"},
            {
                "category": "unknown",
                "sentiment": "Neutral",
                "sentiment_score": None,
                "sentiment_conf": None,
                "sentiment_model": "finbert2-base",
                "sentiment_status": "partial",
                "sentiment_source": "dedicated:gguf",
                "execution_metadata": {
                    "invocation_id": "inv-gguf-partial",
                    "route_revision": 2,
                    "connection_id": "conn-9",
                    "connection_revision": 1,
                    "actual_model": "finbert2-base",
                    "usage_status": "reported",
                },
            },
        )
        mock_score.assert_not_awaited()
        assert saved["sentiment"] == "Neutral"
        assert saved["sentiment_score"] is None
        assert saved["sentiment_conf"] is None
        assert saved["sentiment_model"] == "finbert2-base"
        am = saved["analysis_metadata"]
        assert am["sentiment_applied"] is True
        assert am["sentiment_status"] == "partial"

    @pytest.mark.asyncio
    async def test_new_chain_failure_group_kept_via_dao_branch(self, svc):
        """新链全失败：sentiment_applied=False（旧成功组由 DAO 条件分支保留）+ error 通道。"""
        saved, _, mock_score = await self._run_with_classify(
            svc,
            {"content": "普通新闻", "time": "2024-01-01"},
            dict(self.BUNDLED_FAILED),
        )
        mock_score.assert_not_awaited()
        assert saved["sentiment"] is None  # R21：缺失不伪装
        assert saved["sentiment_score"] is None
        assert saved["sentiment_conf"] is None
        assert saved["sentiment_model"] is None
        am = saved["analysis_metadata"]
        assert am["sentiment_applied"] is False
        assert am["sentiment_status"] == "unavailable"
        assert am["topic_status"] == "failed"
        assert am["error"] == "all candidates failed"
        assert "category_l1" not in saved or saved["category_l1"] is None

    @pytest.mark.asyncio
    async def test_new_chain_topic_ok_sentiment_missing(self, svc):
        """新链主题成功但情绪缺失：applied=False（不覆盖旧成功组），topic_status=succeeded。"""
        result = dict(self.BUNDLED_OK)
        result["sentiment"] = None
        result["sentiment_status"] = "unavailable"
        saved, _, _ = await self._run_with_classify(
            svc,
            {"content": "普通新闻", "time": "2024-01-01"},
            result,
        )
        am = saved["analysis_metadata"]
        assert am["sentiment_applied"] is False
        assert am["sentiment_status"] == "unavailable"
        assert am["topic_status"] == "succeeded"
        assert saved["sentiment"] is None

    @pytest.mark.asyncio
    async def test_legacy_chain_rescores_and_no_metadata(self, svc):
        """旧链（pending 逐字节保留）：scorer 照常打分、载荷无 analysis_metadata（DAO 旧 SQL 分支）。"""
        legacy = {"emoji": "🚀", "category": "Tech", "sentiment": "Positive"}
        saved, _, mock_score = await self._run_with_classify(
            svc,
            {"content": "紫金矿业发现金矿", "time": "2024-01-01"},
            legacy,
        )
        mock_score.assert_awaited_once_with("紫金矿业发现金矿", llm_fallback="Positive")
        assert saved["sentiment"] == "Negative"  # scorer 载荷透传（mock 返回值）
        assert "analysis_metadata" not in saved
        assert "category_l1" not in saved
        assert "category_l2" not in saved

    @pytest.mark.asyncio
    async def test_legacy_chain_classify_none_still_rescores(self, svc):
        """旧链 classify 异常降级（None）：照常打分、无 metadata（行为冻结）。"""
        saved, _, mock_score = await self._run_with_classify(
            svc,
            {"content": "普通新闻", "time": "2024-01-01"},
            None,
        )
        mock_score.assert_awaited_once_with("普通新闻", llm_fallback=None)
        assert "analysis_metadata" not in saved

    @pytest.mark.asyncio
    async def test_dedicated_gguf_success_direct_take(self, svc):
        """dedicated:gguf 情绪成功：同样直取（source 进 metadata），三数值列 None。"""
        result = dict(self.BUNDLED_OK)
        result["sentiment"] = "Negative"
        result["sentiment_source"] = "dedicated:gguf"
        result["category_L1"] = "company_ops"
        result["category_L2"] = "earnings"
        saved, _, _ = await self._run_with_classify(
            svc,
            {"content": "某公司业绩暴雷", "time": "2024-01-01"},
            result,
        )
        assert saved["sentiment"] == "Negative"
        assert saved["category_l1"] == "company_ops"
        assert saved["category_l2"] == "earnings"
        am = saved["analysis_metadata"]
        assert am["sentiment_applied"] is True
        assert am["sentiment_source"] == "dedicated:gguf"


class TestAnalysisMetadataBuilder:
    """_build_analysis_metadata 纯函数契约（s4_plan §2.3：程序状态，不存 prompt/完整响应）。"""

    EXEC_META = {
        "invocation_id": "inv-1",
        "route_revision": 2,
        "connection_id": "conn-9",
        "connection_revision": 5,
        "actual_model": "m-1",
        "usage_status": "reported",
    }

    def test_content_hash_matches_dao_calculation(self):
        """输入摘要与 save_market_news 旧链 content_hash 同口径（sha256 全文 hex）。"""
        content = "某条新闻全文"
        am = _build_analysis_metadata(content, {"sentiment": None}, dict(self.EXEC_META))
        assert am["content_hash"] == hashlib.sha256(content.encode("utf-8")).hexdigest()
        assert am["content_length"] == len(content)

    def test_success_fields(self):
        am = _build_analysis_metadata(
            "内容",
            {
                "sentiment": "Positive",
                "sentiment_status": "success",
                "sentiment_source": "bundled",
            },
            dict(self.EXEC_META),
        )
        assert am["sentiment_applied"] is True
        assert am["topic_status"] == "succeeded"
        assert am["schema_version"] == 1
        assert am["invocation_id"] == "inv-1"
        assert "error" not in am

    def test_failure_fields_and_error_channel(self):
        am = _build_analysis_metadata(
            "内容",
            {"category": "unknown", "sentiment": None, "error": "boom"},
            dict(self.EXEC_META),
        )
        assert am["sentiment_applied"] is False
        assert am["topic_status"] == "failed"
        assert am["error"] == "boom"

    def test_no_prompt_or_response_stored(self):
        """R9/§2.3 边界：metadata 只含程序状态摘要，不存 prompt/完整响应。"""
        am = _build_analysis_metadata("内容", {"sentiment": None}, dict(self.EXEC_META))
        for key in ("prompt", "response", "raw_output", "system_prompt"):
            assert key not in am


# ---------------------------------------------------------------------------
# _notify_listeners
# ---------------------------------------------------------------------------


class TestNotifyListeners:
    @pytest.mark.asyncio
    async def test_no_listeners_returns(self, svc):
        await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data={})

    @pytest.mark.asyncio
    async def test_async_listener_no_params(self, svc):
        called = asyncio.Event()

        async def listener():
            called.set()

        svc._listeners.add(listener)
        await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data=None)
        assert called.is_set()

    @pytest.mark.asyncio
    async def test_async_listener_one_param(self, svc):
        received = []

        async def listener(update_type):
            received.append(update_type)

        svc._listeners.add(listener)
        await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data=None)
        assert received == [NewsUpdateType.NEW_ITEM]

    @pytest.mark.asyncio
    async def test_async_listener_two_params(self, svc):
        received = []

        async def listener(update_type, data):
            received.append((update_type, data))

        svc._listeners.add(listener)
        await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data={"key": "val"})
        assert received == [(NewsUpdateType.NEW_ITEM, {"key": "val"})]

    @pytest.mark.asyncio
    async def test_async_listener_awaited_on_event_loop_not_io_thread(self, svc):
        """async 监听必须在事件循环线程被 await，禁止经 ThreadPoolManager 分发到 IO 线程。

        R16 跨线程修复: 若 async 监听被误经 run_async 分发, 变更 Flet observable 状态会在
        IO 线程执行, 触发跨线程 asyncio TypeError。本断言锁定服务端对 async 监听走 await 分支。
        """
        called_on_loop_thread = asyncio.Event()

        async def listener(update_type, data):
            # 记录是否在事件循环线程执行 (asyncio.Event.set 要求运行中的事件循环)
            called_on_loop_thread.set()

        svc._listeners.add(listener)
        with patch("services.news_subscription_service.ThreadPoolManager") as mock_tpm:
            await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data={"key": "val"})
        assert called_on_loop_thread.is_set(), "async 监听应在事件循环线程被 await"
        assert mock_tpm.mock_calls == [], "async 监听不应经 ThreadPoolManager 分发到 IO 线程"

    @pytest.mark.asyncio
    async def test_sync_listener_two_params(self, svc):
        """同步 listener 应通过 ThreadPoolManager.run_async 提交执行。"""
        called_with = []

        def listener(update_type, data):
            called_with.append((update_type, data))

        svc._listeners.add(listener)
        with patch("services.news_subscription_service.ThreadPoolManager") as mock_tpm:
            mock_tpm.return_value.run_async = AsyncMock(return_value=None)
            await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data={"key": "val"})
        # 验证 run_async 被调用且传入了 listener 和参数
        mock_tpm.return_value.run_async.assert_called_once()
        call_args = mock_tpm.return_value.run_async.call_args
        assert call_args.args[1] is listener  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_listener_timeout_logs_warning(self, svc, caplog):
        """超时的 listener 应记录 warning。"""
        import logging

        async def slow_listener():
            await asyncio.sleep(10)

        svc._listeners.add(slow_listener)
        with caplog.at_level(logging.WARNING, logger="services.news_subscription_service"):
            await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data=None)
        assert any("timed out" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_listener_timeout_counted_and_evicted_after_three(self, svc):
        """D07-07：超时计入连续失败，3 次后从两路监听器集合驱逐并复位计数。

        旧行为只记 warning 不计数：慢监听器永久驻留，每次通知都要等满 5s 超时。
        """

        async def slow_listener():
            await asyncio.sleep(10)

        svc._listeners.add(slow_listener)
        svc._alert_listeners.add(slow_listener)

        def _timeout_wait_for(coro, *args, **kwargs):
            if hasattr(coro, "close"):
                coro.close()
            raise TimeoutError()

        with patch("services.news_subscription_service.asyncio.wait_for", side_effect=_timeout_wait_for):
            await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data=None)
            await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data=None)
            # 未达阈值：仍驻留，计数累计
            assert slow_listener in svc._listeners
            assert svc._listener_errors.get(slow_listener) == 2
            await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data=None)

        assert slow_listener not in svc._listeners
        assert slow_listener not in svc._alert_listeners
        assert slow_listener not in svc._listener_errors

    @pytest.mark.asyncio
    async def test_listener_error_count_tracks(self, svc):
        """连续失败 3 次应移除 listener。"""
        counter = 0

        async def failing_listener():
            nonlocal counter
            counter += 1
            raise RuntimeError("fail")

        svc._listeners.add(failing_listener)
        for _ in range(3):
            await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data=None)
        assert failing_listener not in svc._listeners

    @pytest.mark.asyncio
    async def test_listener_error_resets_on_success(self, svc):
        """成功后错误计数应重置。"""
        call_count = 0

        async def flaky_listener():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("fail")

        svc._listeners.add(flaky_listener)
        await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data=None)  # fail
        await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data=None)  # success
        assert svc._listener_errors.get(flaky_listener, 0) == 0

    @pytest.mark.asyncio
    async def test_partial_wrapped_async_listener(self, svc):
        """partial 包装的 async listener 应被正确 await。"""
        received = []

        async def listener(update_type, data):
            received.append((update_type, data))

        partial_listener = functools.partial(listener)
        svc._listeners.add(partial_listener)
        await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data={"key": "val"})
        assert received == [(NewsUpdateType.NEW_ITEM, {"key": "val"})]

    @pytest.mark.asyncio
    async def test_partial_wrapped_sync_listener_thread_pool(self, svc):
        """partial 包装的 sync listener 应走线程池，返回 None 不再抛 TypeError。"""

        def listener(update_type, data):
            return None

        partial_listener = functools.partial(listener)
        svc._listeners.add(partial_listener)
        with patch("services.news_subscription_service.ThreadPoolManager") as mock_tpm:
            mock_tpm.return_value.run_async = AsyncMock(return_value=None)
            # 不应抛 TypeError
            await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data={"key": "val"})
        mock_tpm.return_value.run_async.assert_called_once()

    @pytest.mark.asyncio
    async def test_mislabeled_async_listener_skipped_no_typeerror(self, svc, caplog):
        """sync listener 被误标 is_async=True 时，返回非 awaitable 应记录并跳过，不抛 TypeError 也不重跑。"""
        import logging

        calls = []

        class _SyncListener:
            is_async = True

            def __init__(self, sink):
                self.sink = sink

            def __call__(self, update_type, data):
                self.sink.append((update_type, data))
                return None

        listener = _SyncListener(calls)
        svc._listeners.add(listener)
        with caplog.at_level(logging.ERROR, logger="services.news_subscription_service"):
            await svc._notify_listeners(update_type=NewsUpdateType.NEW_ITEM, data={"key": "val"})
        # 只在 async 分支被调用一次，未重跑
        assert calls == [(NewsUpdateType.NEW_ITEM, {"key": "val"})]
        assert any("non-awaitable" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# _fetch_and_notify
# ---------------------------------------------------------------------------


class TestFetchAndNotify:
    @pytest.mark.asyncio
    async def test_empty_news_list_returns(self, svc):
        """NewsFetcher 返回空列表时应直接返回。"""
        with patch(
            "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
            AsyncMock(return_value=[]),
        ):
            await svc._fetch_and_notify()
        assert svc._last_news_time is None

    @pytest.mark.asyncio
    async def test_initial_sync_saves_and_notifies(self, svc):
        """初始同步应保存新闻、入队、通知 INIT。"""
        svc._last_news_time = None
        # news_list[0] 为最新（API 返回最新在前）
        news_items = [
            {"content": "news2", "time": "2024-01-01T11:00:00"},
            {"content": "news1", "time": "2024-01-01T10:00:00"},
        ]

        svc.processing_queue = asyncio.Queue(maxsize=10)
        notify_called = asyncio.Event()

        async def mock_notify(*args, **kwargs):
            notify_called.set()

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", mock_notify),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
        ):
            await svc._fetch_and_notify()

        assert notify_called.is_set()
        assert svc._last_news_time == "2024-01-01T11:00:00"

    @pytest.mark.asyncio
    async def test_initial_sync_dedup_by_hash(self, svc):
        """相同 content+time 的新闻不应重复保存。"""
        svc._last_news_time = None
        news_items = [
            {"content": "dup", "time": "2024-01-01T10:00:00"},
            {"content": "dup", "time": "2024-01-01T10:00:00"},
        ]

        svc.processing_queue = asyncio.Queue(maxsize=10)
        save_count = 0

        async def mock_save(*args, **kwargs):
            nonlocal save_count
            save_count += 1

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
        ):
            await svc._fetch_and_notify()
        assert save_count == 1  # 去重后只保存一次

    @pytest.mark.asyncio
    async def test_initial_sync_water_level_protection(self, svc):
        """初始同步水位线不应倒退。"""
        svc._last_news_time = None
        # news_list[0] 为最新
        news_items = [
            {"content": "new", "time": "2024-01-01T10:00:00"},
            {"content": "old", "time": "2024-01-01T09:00:00"},
        ]

        svc.processing_queue = asyncio.Queue(maxsize=10)

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
        ):
            await svc._fetch_and_notify()
        # latest_item = news_items[0]，其 time 不应倒退（若 new_time > last_time 才更新）
        assert svc._last_news_time == "2024-01-01T10:00:00"

    @pytest.mark.asyncio
    async def test_new_items_found_notifies(self, svc):
        """非初始同步发现新条目应通知 NEW_ITEM。"""
        svc._last_news_time = "2024-01-01T09:00:00"
        svc._last_news_content = "old"
        news_items = [
            {"content": "fresh news", "time": "2024-01-01T10:00:00"},
        ]

        svc.processing_queue = asyncio.Queue(maxsize=10)
        notify_args = []

        async def mock_notify(update_type=None, data=None, **kwargs):
            notify_args.append((update_type, data))

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", mock_notify),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        assert any(ut == NewsUpdateType.NEW_ITEM for ut, _ in notify_args)

    @pytest.mark.asyncio
    async def test_alert_listener_called(self, svc):
        """enable_news_alerts=True 时应调用 alert listener。"""
        svc._last_news_time = "2024-01-01T09:00:00"
        svc._last_news_content = "old"
        news_items = [{"content": "alert news", "time": "2024-01-01T10:00:00"}]
        svc.processing_queue = asyncio.Queue(maxsize=10)

        alert_called = asyncio.Event()

        async def alert_listener(msg):
            alert_called.set()

        svc._alert_listeners.add(alert_listener)

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()
        assert alert_called.is_set()

    @pytest.mark.asyncio
    async def test_alert_async_listener_awaited_on_event_loop_not_io_thread(self, svc):
        """async alert 监听必须在事件循环线程被 await，禁止经 ThreadPoolManager 分发到 IO 线程。

        R16 跨线程修复 (on_news_alert): startup_views.on_news_alert 注册为 is_alert=True 的
        async 监听, 在 _fetch_and_notify 的 alert 分发循环中被 await。若被误经 run_async 分发,
        变更 Flet observable 状态会在 IO 线程执行, 触发跨线程 asyncio TypeError。本断言锁定
        alert 分发路径对 async 监听走 await 分支且不触碰 ThreadPoolManager。
        """
        svc._last_news_time = "2024-01-01T09:00:00"
        svc._last_news_content = "old"
        news_items = [{"content": "async alert", "time": "2024-01-01T10:00:00"}]
        svc.processing_queue = asyncio.Queue(maxsize=10)

        called_on_loop_thread = asyncio.Event()

        async def alert_listener(msg):
            # 记录是否在事件循环线程执行 (asyncio.Event.set 要求运行中的事件循环)
            called_on_loop_thread.set()

        svc._alert_listeners.add(alert_listener)

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
            patch("services.news_subscription_service.ThreadPoolManager") as mock_tpm,
        ):
            await svc._fetch_and_notify()
        assert called_on_loop_thread.is_set(), "async alert 监听应在事件循环线程被 await"
        assert mock_tpm.mock_calls == [], "async alert 监听不应经 ThreadPoolManager 分发到 IO 线程"

    @pytest.mark.asyncio
    async def test_alert_disabled(self, svc):
        """enable_news_alerts=False 时不应调用 alert listener。"""
        svc._last_news_time = "2024-01-01T09:00:00"
        svc._last_news_content = "old"
        news_items = [{"content": "no alert", "time": "2024-01-01T10:00:00"}]
        svc.processing_queue = asyncio.Queue(maxsize=10)

        alert_called = []

        async def alert_listener(msg):
            alert_called.append(msg)

        svc._alert_listeners.add(alert_listener)

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=False),
        ):
            await svc._fetch_and_notify()
        assert len(alert_called) == 0

    @pytest.mark.asyncio
    async def test_sync_alert_listener(self, svc):
        """同步 alert listener 应通过 ThreadPoolManager 调用。"""
        svc._last_news_time = "2024-01-01T09:00:00"
        svc._last_news_content = "old"
        news_items = [{"content": "sync alert", "time": "2024-01-01T10:00:00"}]
        svc.processing_queue = asyncio.Queue(maxsize=10)

        def sync_alert(msg):
            pass

        svc._alert_listeners.add(sync_alert)

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
            patch("services.news_subscription_service.ThreadPoolManager") as mock_tpm,
        ):
            mock_tpm.return_value.run_async = AsyncMock(return_value=None)
            await svc._fetch_and_notify()
        mock_tpm.return_value.run_async.assert_called()

    @pytest.mark.asyncio
    async def test_alert_listener_timeout(self, svc, caplog):
        """alert listener 超时应记录 warning。"""
        import logging

        svc._last_news_time = "2024-01-01T09:00:00"
        svc._last_news_content = "old"
        news_items = [{"content": "slow alert", "time": "2024-01-01T10:00:00"}]
        svc.processing_queue = asyncio.Queue(maxsize=10)

        async def slow_alert(msg):
            await asyncio.sleep(10)

        svc._alert_listeners.add(slow_alert)

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
            caplog.at_level(logging.WARNING, logger="services.news_subscription_service"),
        ):
            await svc._fetch_and_notify()
        assert any("timed out" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_alert_listener_error(self, svc, caplog):
        """alert listener 抛异常应记录 error 但不崩溃。"""
        import logging

        svc._last_news_time = "2024-01-01T09:00:00"
        svc._last_news_content = "old"
        news_items = [{"content": "err alert", "time": "2024-01-01T10:00:00"}]
        svc.processing_queue = asyncio.Queue(maxsize=10)

        async def err_alert(msg):
            raise RuntimeError("alert fail")

        svc._alert_listeners.add(err_alert)

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
            caplog.at_level(logging.ERROR, logger="services.news_subscription_service"),
        ):
            await svc._fetch_and_notify()
        assert any("Alert listener error" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_engine_disposed_stops_service(self, svc):
        """EngineDisposedError 应设置 _running=False。"""
        svc._running = True
        with patch(
            "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
            AsyncMock(side_effect=EngineDisposedError()),
        ):
            await svc._fetch_and_notify()
        assert svc._running is False

    @pytest.mark.asyncio
    async def test_general_exception_logged(self, svc, caplog):
        """通用异常应记录 warning。"""
        import logging

        svc._running = True
        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(side_effect=RuntimeError("fetch fail")),
            ),
            caplog.at_level(logging.WARNING, logger="services.news_subscription_service"),
        ):
            await svc._fetch_and_notify()
        assert any("Poll failed" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_no_new_items_no_notify(self, svc):
        """无新条目（时间 <= 水位线）时不应通知 NEW_ITEM。"""
        svc._last_news_time = "2024-01-01T10:00:00"
        svc._last_news_content = "old"
        news_items = [{"content": "old news", "time": "2024-01-01T09:00:00"}]
        svc.processing_queue = asyncio.Queue(maxsize=10)

        notify_calls = []

        async def mock_notify(*args, **kwargs):
            notify_calls.append(kwargs.get("update_type"))

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", mock_notify),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
        ):
            await svc._fetch_and_notify()
        assert NewsUpdateType.NEW_ITEM not in notify_calls

    @pytest.mark.asyncio
    async def test_seen_hashes_lru_eviction(self, svc):
        """_seen_hashes 超过 _MAX_SEEN 时应淘汰最旧。"""
        svc._last_news_time = None
        # 预填充至上限
        for i in range(svc._MAX_SEEN):
            svc._seen_hashes[f"hash_{i}"] = None
        assert len(svc._seen_hashes) == svc._MAX_SEEN

        news_items = [{"content": "new", "time": "2024-01-01T10:00:00"}]
        svc.processing_queue = asyncio.Queue(maxsize=10)

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", return_value={}),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
        ):
            await svc._fetch_and_notify()
        assert len(svc._seen_hashes) <= svc._MAX_SEEN


class TestFetchAndNotifyBatchWindow:
    """UIR-F04-001：稳定轮询消费水位之后的完整有界窗口，不丢批量/同秒消息。"""

    WATERMARK_T0 = "2024-01-01 09:00:00"

    @staticmethod
    def _normalize(item, default_source=None):
        return dict(item)

    @pytest.mark.asyncio
    async def test_regular_poll_saves_every_item_after_watermark(self, svc):
        """Given t0 水位与 A@t1/B@t2，常规 poll 应保存并排队两条，水位推进到 t2。"""
        svc._last_news_time = self.WATERMARK_T0
        svc._last_news_content = "old"
        news_items = [
            {"content": "B", "time": "2024-01-01 11:00:00"},
            {"content": "A", "time": "2024-01-01 10:00:00"},
        ]
        svc.processing_queue = asyncio.Queue(maxsize=10)
        fetch_mock = AsyncMock(return_value=news_items)
        saved: list[str] = []
        queued: list[str] = []
        notify_args: list[tuple] = []

        async def mock_save(item, wait=False):
            saved.append(item.get("content", ""))

        async def mock_put(item):
            queued.append(item.get("content", ""))

        async def mock_notify(update_type=None, data=None, **kwargs):
            notify_args.append((update_type, data))

        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", fetch_mock),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", mock_notify),
            patch.object(svc, "_safe_queue_put", mock_put),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        fetch_call = fetch_mock.await_args
        assert fetch_call is not None
        assert fetch_call.kwargs["limit"] >= 2
        assert saved == ["A", "B"]
        assert queued == ["A", "B"]
        assert svc._last_news_time == "2024-01-01 11:00:00"
        new_item_calls = [(ut, data) for ut, data in notify_args if ut == NewsUpdateType.NEW_ITEM]
        assert len(new_item_calls) == 1
        assert [item["content"] for item in new_item_calls[0][1]] == ["A", "B"]

    @pytest.mark.asyncio
    async def test_second_poll_does_not_reprocess_or_renotify(self, svc):
        """再次 poll 同一窗口不得重复保存/入队/NEW_ITEM。"""
        svc._last_news_time = self.WATERMARK_T0
        news_items = [
            {"content": "B", "time": "2024-01-01 11:00:00"},
            {"content": "A", "time": "2024-01-01 10:00:00"},
        ]
        svc.processing_queue = asyncio.Queue(maxsize=10)
        fetch_mock = AsyncMock(return_value=news_items)
        saved: list[str] = []
        queued: list[str] = []
        notify_args: list[tuple] = []

        async def mock_save(item, wait=False):
            saved.append(item.get("content", ""))

        async def mock_put(item):
            queued.append(item.get("content", ""))

        async def mock_notify(update_type=None, data=None, **kwargs):
            notify_args.append((update_type, data))

        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", fetch_mock),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", mock_notify),
            patch.object(svc, "_safe_queue_put", mock_put),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()
            saved.clear()
            queued.clear()
            notify_args.clear()
            await svc._fetch_and_notify()

        assert saved == []
        assert queued == []
        assert not any(ut == NewsUpdateType.NEW_ITEM for ut, _ in notify_args)
        assert svc._last_news_time == "2024-01-01 11:00:00"

    @pytest.mark.asyncio
    async def test_save_failure_does_not_advance_watermark_or_poison_dedup(self, svc):
        """A 保存失败时水位不得越过 A；A 不得被标记为已见，下一次 poll 可重试。"""
        svc._last_news_time = self.WATERMARK_T0
        news_items = [
            {"content": "B", "time": "2024-01-01 11:00:00"},
            {"content": "A", "time": "2024-01-01 10:00:00"},
        ]
        svc.processing_queue = asyncio.Queue(maxsize=10)
        failing = {"A"}
        saved: list[str] = []
        queued: list[str] = []

        async def mock_save(item, wait=False):
            content = item.get("content", "")
            if content in failing:
                raise RuntimeError("db unavailable")
            saved.append(content)

        async def mock_put(item):
            queued.append(item.get("content", ""))

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", mock_put),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()
            assert svc._last_news_time == self.WATERMARK_T0
            assert saved == []
            assert queued == []

            failing.clear()
            await svc._fetch_and_notify()

        assert saved == ["A", "B"]
        assert queued == ["A", "B"]
        assert svc._last_news_time == "2024-01-01 11:00:00"

    @pytest.mark.asyncio
    async def test_same_second_items_are_not_dropped(self, svc):
        """同秒多条：首次 poll 全部保存；水位同秒的新条目在下一次 poll 仍能入库。"""
        svc._last_news_time = self.WATERMARK_T0
        first_batch = [
            {"content": "B", "time": "2024-01-01 10:00:00"},
            {"content": "A", "time": "2024-01-01 10:00:00"},
        ]
        second_batch = [
            {"content": "C", "time": "2024-01-01 10:00:00"},
            {"content": "B", "time": "2024-01-01 10:00:00"},
            {"content": "A", "time": "2024-01-01 10:00:00"},
        ]
        svc.processing_queue = asyncio.Queue(maxsize=10)
        fetch_mock = AsyncMock(return_value=first_batch)
        saved: list[str] = []
        queued: list[str] = []

        async def mock_save(item, wait=False):
            saved.append(item.get("content", ""))

        async def mock_put(item):
            queued.append(item.get("content", ""))

        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", fetch_mock),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", mock_put),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()
            assert saved == ["A", "B"]
            assert svc._last_news_time == "2024-01-01 10:00:00"

            saved.clear()
            queued.clear()
            fetch_mock.return_value = second_batch
            await svc._fetch_and_notify()

        assert saved == ["C"]
        assert queued == ["C"]
        assert svc._last_news_time == "2024-01-01 10:00:00"

    @pytest.mark.asyncio
    async def test_saturated_window_without_backfill_link_keeps_watermark(self, svc, caplog):
        """D5-02：补拉无法衔接（上游重复返回同一窗口）→ 水位不越过缺口 + 暴露截断状态。"""
        import logging

        svc._last_news_time = self.WATERMARK_T0
        news_items = [{"content": f"n{i}", "time": f"2024-01-01 10:{i:02d}:00"} for i in range(20, 0, -1)]
        svc.processing_queue = asyncio.Queue(maxsize=30)
        fetch_mock = AsyncMock(return_value=news_items)
        saved: list[str] = []

        async def mock_save(item, wait=False):
            saved.append(item.get("content", ""))

        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", fetch_mock),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
            caplog.at_level(logging.WARNING, logger="services.news_subscription_service"),
        ):
            await svc._fetch_and_notify()

        fetch_call = fetch_mock.await_args
        assert fetch_call is not None
        assert fetch_call.kwargs["limit"] == len(news_items)
        assert fetch_call.kwargs["page"] == 2  # 已尝试向历史方向补拉
        assert len(saved) == len(news_items)
        # 缺口未补上：水位保持旧值，不得跳过缺口（R22）
        assert svc._last_news_time == self.WATERMARK_T0
        status = svc.get_news_window_status()
        assert status["window_truncated"] is True
        assert status["oldest_covered"] == "2024-01-01 10:01:00"
        assert status["missing_before"] == self.WATERMARK_T0
        gap_logs = [r.message for r in caplog.records if "gap" in r.message.lower()]
        assert len(gap_logs) == 1
        assert "backfill" in gap_logs[0].lower()

    @pytest.mark.asyncio
    async def test_saturated_window_with_overlap_does_not_warn_gap(self, svc, caplog):
        """窗口打满但最旧项已覆盖旧水位（连续窗口）时不得误报 gap。"""
        import logging

        svc._last_news_time = "2024-01-01 10:01:00"
        news_items = [{"content": f"n{i}", "time": f"2024-01-01 10:{i:02d}:00"} for i in range(20, 0, -1)]
        svc.processing_queue = asyncio.Queue(maxsize=30)

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
            caplog.at_level(logging.WARNING, logger="services.news_subscription_service"),
        ):
            await svc._fetch_and_notify()

        assert not any("gap" in r.message.lower() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_cancelled_error_from_save_propagates(self, svc):
        """保存期间 CancelledError 必须向上传播（R2），且水位不推进。"""
        svc._last_news_time = self.WATERMARK_T0
        news_items = [{"content": "A", "time": "2024-01-01 10:00:00"}]
        svc.processing_queue = asyncio.Queue(maxsize=10)

        async def mock_save(item, wait=False):
            raise asyncio.CancelledError()

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            with pytest.raises(asyncio.CancelledError):
                await svc._fetch_and_notify()

        assert svc._last_news_time == self.WATERMARK_T0


class TestFetchAndNotifyBackfill:
    """D5-02：窗口打满时向历史方向分页补拉；未衔接不得推进水位并暴露截断缺口（R21/R22）。"""

    WATERMARK_T0 = "2024-01-01 09:00:00"

    @staticmethod
    def _normalize(item, default_source=None):
        return dict(item)

    @staticmethod
    def _page_one() -> list[dict]:
        """20 条（窗口打满）且最旧 10:01 晚于水位 09:00 → 存在缺口。"""
        return [{"content": f"n{i}", "time": f"2024-01-01 10:{i:02d}:00"} for i in range(20, 0, -1)]

    @pytest.mark.asyncio
    async def test_backfill_links_to_watermark_and_advances(self, svc):
        """补拉页覆盖到旧水位 → 缺口区间消息入库，水位推进到最新。"""
        svc._last_news_time = self.WATERMARK_T0
        svc._last_news_content = "old"
        page_one = self._page_one()
        page_two = [
            {"content": "bridge", "time": "2024-01-01 10:00:50"},
            {"content": "gap-fill", "time": self.WATERMARK_T0},  # 与水位同秒：应放行
            {"content": "old-skip", "time": "2024-01-01 08:59:00"},  # 水位之前：跳过
        ]
        calls: list[int] = []
        saved: list[str] = []
        notify_args: list[tuple] = []

        async def fetch(limit=None, as_of=None, page=1):
            calls.append(page)
            return {1: page_one, 2: page_two}.get(page, [])

        async def mock_save(item, wait=False):
            saved.append(item.get("content", ""))

        async def mock_notify(update_type=None, data=None, **kwargs):
            notify_args.append((update_type, data))

        svc.processing_queue = asyncio.Queue(maxsize=50)
        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", side_effect=fetch),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", mock_notify),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        assert calls == [1, 2]  # 第 2 页已衔接，不再继续补拉
        assert saved[0] == "gap-fill"
        assert saved[1] == "bridge"
        assert len(saved) == 22
        assert svc._last_news_time == "2024-01-01 10:20:00"
        status = svc.get_news_window_status()
        assert status["window_truncated"] is False
        assert status["oldest_covered"] is None
        assert status["missing_before"] is None
        # 首次确认连续（None → False）必须广播一次：消费方靠该事件区分「未知」与
        # 「已确认完整覆盖」（R21），否则 UI 永远停留在未知而无法给出正常态。
        coverage_events = [data for ut, data in notify_args if ut == NewsUpdateType.WINDOW_COVERAGE]
        assert len(coverage_events) == 1
        assert coverage_events[0]["window_truncated"] is False

    @pytest.mark.asyncio
    async def test_backfill_failure_keeps_watermark_and_marks_truncated(self, svc):
        """补拉页异常 → 不推进水位，暴露截断缺口边界（R21）。"""
        svc._last_news_time = self.WATERMARK_T0
        page_one = self._page_one()
        calls: list[int] = []
        saved: list[str] = []
        notify_args: list[tuple] = []

        async def fetch(limit=None, as_of=None, page=1):
            calls.append(page)
            if page == 1:
                return page_one
            raise RuntimeError("sina 7x24 down")

        async def mock_save(item, wait=False):
            saved.append(item.get("content", ""))

        async def mock_notify(update_type=None, data=None, **kwargs):
            notify_args.append((update_type, data))

        svc.processing_queue = asyncio.Queue(maxsize=50)
        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", side_effect=fetch),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", mock_notify),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        assert calls == [1, 2]
        assert len(saved) == 20
        assert svc._last_news_time == self.WATERMARK_T0
        status = svc.get_news_window_status()
        assert status["window_truncated"] is True
        assert status["oldest_covered"] == "2024-01-01 10:01:00"
        assert status["missing_before"] == self.WATERMARK_T0
        coverage_events = [data for ut, data in notify_args if ut == NewsUpdateType.WINDOW_COVERAGE]
        assert len(coverage_events) == 1
        assert coverage_events[0]["window_truncated"] is True

    @pytest.mark.asyncio
    async def test_backfill_pages_are_bounded(self, svc):
        """补拉受最大页数约束（防雪崩）；未衔接时停止并维持旧水位。"""
        from services.news_subscription_service import _NEWS_BACKFILL_MAX_PAGES

        svc._last_news_time = self.WATERMARK_T0
        page_one = [{"content": f"m{i}", "time": f"2024-01-01 11:{i:02d}:00"} for i in range(20, 0, -1)]
        older_pages = {
            2: [{"content": "p2", "time": "2024-01-01 10:30:00"}],
            3: [{"content": "p3", "time": "2024-01-01 10:20:00"}],
            4: [{"content": "p4", "time": "2024-01-01 10:10:00"}],
        }
        calls: list[int] = []
        saved: list[str] = []

        async def fetch(limit=None, as_of=None, page=1):
            calls.append(page)
            if page == 1:
                return page_one
            return older_pages.get(page, [])

        async def mock_save(item, wait=False):
            saved.append(item.get("content", ""))

        svc.processing_queue = asyncio.Queue(maxsize=50)
        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", side_effect=fetch),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        assert calls == [1] + [p for p in range(2, _NEWS_BACKFILL_MAX_PAGES + 2)]
        assert len(saved) == 23
        assert svc._last_news_time == self.WATERMARK_T0
        assert svc.get_news_window_status()["window_truncated"] is True

    @pytest.mark.asyncio
    async def test_backfill_cancelled_error_propagates(self, svc):
        """补拉期间 CancelledError 必须向上传播（R2），水位不推进。"""
        svc._last_news_time = self.WATERMARK_T0
        page_one = self._page_one()

        async def fetch(limit=None, as_of=None, page=1):
            if page == 1:
                return page_one
            raise asyncio.CancelledError()

        svc.processing_queue = asyncio.Queue(maxsize=50)
        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", side_effect=fetch),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            with pytest.raises(asyncio.CancelledError):
                await svc._fetch_and_notify()

        assert svc._last_news_time == self.WATERMARK_T0

    @pytest.mark.asyncio
    async def test_same_second_boundary_is_not_a_gap(self, svc):
        """本批最旧条目与水位同秒 → 已覆盖，不触发补拉，正常推进水位。"""
        svc._last_news_time = "2024-01-01 10:01:00"
        page_one = self._page_one()
        calls: list[int] = []

        async def fetch(limit=None, as_of=None, page=1):
            calls.append(page)
            return page_one

        svc.processing_queue = asyncio.Queue(maxsize=50)
        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", side_effect=fetch),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        assert calls == [1]
        assert svc._last_news_time == "2024-01-01 10:20:00"
        assert svc.get_news_window_status()["window_truncated"] is False

    @pytest.mark.asyncio
    async def test_recovered_window_clears_truncated_state(self, svc):
        """后续轮询窗口恢复连续时，截断状态必须清除（不得残留已知不可信标记）。"""
        svc._last_news_time = self.WATERMARK_T0
        svc._news_window_truncated = True
        svc._news_window_oldest_covered = "2024-01-01 10:01:00"
        svc._news_window_missing_before = self.WATERMARK_T0
        # 窗口最旧条目回到旧水位（09:00）→ 窗口恢复连续
        page_one = [{"content": f"r{i}", "time": f"2024-01-01 09:{i:02d}:00"} for i in range(19, -1, -1)]
        notify_args: list[tuple] = []

        async def fetch(limit=None, as_of=None, page=1):
            return page_one

        async def mock_notify(update_type=None, data=None, **kwargs):
            notify_args.append((update_type, data))

        svc.processing_queue = asyncio.Queue(maxsize=50)
        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", side_effect=fetch),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc, "_notify_listeners", mock_notify),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        status = svc.get_news_window_status()
        assert status["window_truncated"] is False
        coverage_events = [data for ut, data in notify_args if ut == NewsUpdateType.WINDOW_COVERAGE]
        assert len(coverage_events) == 1
        assert coverage_events[0]["window_truncated"] is False


class TestIncrementalSourcePreservation:
    """NI-F02：增量首写保留原 item 的 source，仅缺失时默认 CLS。"""

    WATERMARK_T0 = "2024-01-01 09:00:00"

    @pytest.mark.asyncio
    async def test_first_write_keeps_sina_source_without_consumer(self, svc):
        """假 queue 不消费时，首次 save_market_news 的 source 已是 sina_7x24。"""
        svc._last_news_time = self.WATERMARK_T0
        item = {"content": "新浪快讯", "time": "2024-01-01 10:00:00", "source": "sina_7x24", "source_id": "zhibo-1"}
        svc.processing_queue = asyncio.Queue(maxsize=10)
        save_mock = AsyncMock()

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=[item]),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=RealCacheManager.normalize_news_item,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", save_mock),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        assert save_mock.await_args is not None
        saved = save_mock.await_args.args[0]
        assert saved["source"] == "sina_7x24"
        # 无消费者：条目仍留在队列中，证明首写不依赖 AI 回写补偿。
        assert svc.processing_queue.qsize() == 1

    @pytest.mark.asyncio
    async def test_missing_source_defaults_to_cls(self, svc):
        """item 无 source（CLS 主源）时首写仍为 CLS。"""
        svc._last_news_time = self.WATERMARK_T0
        svc.processing_queue = asyncio.Queue(maxsize=10)
        save_mock = AsyncMock()

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=[{"content": "主源快讯", "time": "2024-01-01 10:00:00"}]),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=RealCacheManager.normalize_news_item,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", save_mock),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        save_calls = save_mock.await_args_list
        assert len(save_calls) == 1
        saved = save_calls[0].args[0]
        assert saved["source"] == "CLS"
        assert saved["content"] == "主源快讯"
        assert saved["tags"] == ""
        assert saved["publish_time"] == datetime.datetime(2024, 1, 1, 2, 0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw_source", [123, None])
    async def test_non_string_source_defaults_to_cls(self, svc, raw_source):
        """item 的 source 为非字符串（数字/None）时，增量首写仍回退 CLS。"""
        svc._last_news_time = self.WATERMARK_T0
        svc.processing_queue = asyncio.Queue(maxsize=10)
        save_mock = AsyncMock()

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(
                    return_value=[
                        {
                            "content": "非字符串来源快讯",
                            "time": "2024-01-01 10:00:00",
                            "source": raw_source,
                        }
                    ]
                ),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=RealCacheManager.normalize_news_item,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", save_mock),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        save_calls = save_mock.await_args_list
        assert len(save_calls) == 1
        saved = save_calls[0].args[0]
        assert saved["source"] == "CLS"
        assert saved["content"] == "非字符串来源快讯"
        assert saved["tags"] == ""
        assert saved["publish_time"] == datetime.datetime(2024, 1, 1, 2, 0)

    @pytest.mark.asyncio
    async def test_initial_sync_keeps_source_and_defaults_cls(self, svc):
        """初始同步路径同样透传 source；缺失时默认 CLS。"""
        svc._last_news_time = None
        news_items = [
            {"content": "新浪快讯", "time": "2024-01-01 11:00:00", "source": "sina_7x24"},
            {"content": "主源快讯", "time": "2024-01-01 10:00:00"},
        ]
        svc.processing_queue = asyncio.Queue(maxsize=10)
        saved_sources: list[str] = []

        async def mock_save(payload, wait=False):
            saved_sources.append(payload["source"])

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=RealCacheManager.normalize_news_item,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", AsyncMock()),
        ):
            await svc._fetch_and_notify()

        assert saved_sources == ["CLS", "sina_7x24"]

    @pytest.mark.asyncio
    async def test_queue_overflow_first_write_keeps_source(self, svc):
        """队列满触发 drop-oldest 时，已完成的首次落库来源不变。"""
        svc._last_news_time = self.WATERMARK_T0
        queue = asyncio.Queue(maxsize=1)
        queue.put_nowait({"content": "旧条目", "time": "2024-01-01 09:30:00"})
        svc.processing_queue = queue
        item = {"content": "新浪快讯", "time": "2024-01-01 10:00:00", "source": "sina_7x24"}
        save_mock = AsyncMock()

        async def fake_wait_for(coro, timeout):
            if hasattr(coro, "close"):
                coro.close()
            raise TimeoutError()

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=[item]),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=RealCacheManager.normalize_news_item,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", save_mock),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
            patch("services.news_subscription_service.asyncio.wait_for", side_effect=fake_wait_for),
        ):
            await svc._fetch_and_notify()

        assert save_mock.await_args is not None
        assert save_mock.await_args.args[0]["source"] == "sina_7x24"
        assert queue.qsize() == 1
        queued = queue.get_nowait()
        assert queued["source"] == "sina_7x24"
        queue.task_done()
        assert svc._last_news_time == "2024-01-01 10:00:00"


class TestMissingPublishTimeExclusion:
    """NI-F01：缺失/非法发布时间条目不得生成事件身份、落库、入队或告警。"""

    @staticmethod
    def _normalize(item, default_source=None):
        return dict(item)

    @pytest.mark.asyncio
    async def test_two_rounds_same_item_missing_time_no_identity_or_side_effects(self, svc, caplog):
        """同 ID/正文跨两轮缺失时间：不得首写、排队、分类入队或告警，水位不推进。"""
        bad_item = {"content": "同一快讯", "source_id": "zhibo-1", "source": "sina_7x24"}
        svc.processing_queue = asyncio.Queue(maxsize=10)
        alerts: list[str] = []
        svc.add_listener(alerts.append, is_alert=True)
        save_mock = AsyncMock()
        normalize_mock = MagicMock()
        notify_mock = AsyncMock()
        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=[bad_item]),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", normalize_mock),
            patch.object(svc.cache.market_dao, "save_market_news", save_mock),
            patch.object(svc, "_notify_listeners", notify_mock),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
            caplog.at_level(logging.WARNING, logger="services.news_subscription_service"),
        ):
            await svc._fetch_and_notify()
            await svc._fetch_and_notify()

        assert save_mock.await_count == 0
        assert normalize_mock.call_count == 0
        assert notify_mock.await_count == 0
        assert svc.processing_queue.qsize() == 0
        assert alerts == []
        assert dict(svc._seen_hashes) == {}
        assert svc._last_news_time is None
        time_warnings = [r for r in caplog.records if "missing or invalid publish time" in r.getMessage()]
        assert len(time_warnings) >= 2

    @pytest.mark.asyncio
    async def test_invalid_time_string_excluded(self, svc, caplog):
        """非法时间字符串同样排除，不得作为有效覆盖。"""
        svc._last_news_time = "2024-01-01 09:00:00"
        svc.processing_queue = asyncio.Queue(maxsize=10)
        save_mock = AsyncMock()
        notify_mock = AsyncMock()
        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=[{"content": "非法时间", "time": "not-a-time"}]),
            ),
            patch("services.news_subscription_service.CacheManager.normalize_news_item", MagicMock()),
            patch.object(svc.cache.market_dao, "save_market_news", save_mock),
            patch.object(svc, "_notify_listeners", notify_mock),
            patch.object(svc, "_safe_queue_put", AsyncMock()),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
            caplog.at_level(logging.WARNING, logger="services.news_subscription_service"),
        ):
            await svc._fetch_and_notify()

        assert save_mock.await_count == 0
        assert notify_mock.await_count == 0
        assert svc.processing_queue.qsize() == 0
        assert svc._last_news_time == "2024-01-01 09:00:00"
        assert any("missing or invalid publish time" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_same_content_different_dates_still_kept(self, svc):
        """正常时间源：同文不同日期（及不同 source_id）仍保留为两个独立条目。"""
        svc._last_news_time = "2024-01-01 09:00:00"
        news_items = [
            {"content": "同文", "time": "2024-01-02 10:00:00", "source_id": "sina-2"},
            {"content": "同文", "time": "2024-01-01 10:00:00", "source_id": "sina-1"},
        ]
        svc.processing_queue = asyncio.Queue(maxsize=10)
        saved: list[str] = []
        queued: list[str] = []

        async def mock_save(item, wait=False):
            saved.append(item.get("content", ""))

        async def mock_put(item):
            queued.append(item.get("content", ""))

        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", AsyncMock()),
            patch.object(svc, "_safe_queue_put", mock_put),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

        assert saved == ["同文", "同文"]
        assert queued == ["同文", "同文"]
        assert svc._last_news_time == "2024-01-02 10:00:00"


class TestProcessingQueueLoopLocal:
    """CON-07: processing_queue property resolves dynamically to current loop."""

    def test_queue_is_none_before_start(self):
        svc = NewsSubscriptionService()
        assert svc.processing_queue is None

    @pytest.mark.asyncio
    async def test_queue_resolves_dynamically_to_current_loop(self):
        svc = NewsSubscriptionService()
        svc._queue_active = True
        q1 = svc.processing_queue
        assert isinstance(q1, asyncio.Queue)
        # Same loop gets identical instance
        assert svc.processing_queue is q1

        # Across a different loop in another thread, it gets a separate loop-local instance
        def _in_other_thread():
            other_loop = asyncio.new_event_loop()
            try:
                asyncio.set_event_loop(other_loop)

                async def _get_queue():
                    return svc.processing_queue

                return other_loop.run_until_complete(_get_queue())
            finally:
                other_loop.close()
                asyncio.set_event_loop(None)

        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            q2 = executor.submit(_in_other_thread).result()

        assert isinstance(q2, asyncio.Queue)
        assert q1 is not q2

    def test_queue_setter_override_and_clear(self):
        svc = NewsSubscriptionService()
        mock_q = MagicMock()
        svc.processing_queue = mock_q
        assert svc.processing_queue is mock_q
        svc.processing_queue = None
        assert svc.processing_queue is None


# ---------------------------------------------------------------------------
# M14-F1: _poll_loop 轮询间隔归一化
# ---------------------------------------------------------------------------


class TestPollIntervalNormalization:
    """M14-F1: _poll_loop 对失真 news_poll_interval 配置的归一化。

    写侧 KV 直写（save_config）绕过 AppConfig(app_prefs) 的 ge=10 下界钳制，
    0/负数会使 asyncio.sleep 立即返回形成紧密轮询（外部 API 请求风暴 + CPU
    空转），非数值则抛 TypeError 使轮询协程静默死亡（fire-and-forget 无重启）。
    消费侧统一回退默认 60s。
    """

    @staticmethod
    def _make_hooks(svc, raw_values):
        """构造驱动 _poll_loop 两轮的 fake 配置/sleep，返回 (slept, hooks)。"""
        slept: list[float] = []
        real_sleep = asyncio.sleep
        raw_iter = iter(raw_values)

        def fake_get_config(key, default=None):
            assert key == "news_poll_interval"
            return next(raw_iter, default)

        async def fake_sleep(seconds):
            slept.append(seconds)
            svc._running = False  # 第一轮 sleep 后置停，驱动循环退出
            await real_sleep(0)  # 让 create_task 的 fetch 任务得到调度

        return slept, fake_get_config, fake_sleep

    @pytest.mark.asyncio
    async def test_zero_interval_falls_back_to_default(self, svc):
        """poll_interval=0（紧密循环风险）应回退默认 60s。"""
        slept, fake_get_config, fake_sleep = self._make_hooks(svc, [0])
        with (
            patch("services.news_subscription_service.ConfigHandler.get_config", side_effect=fake_get_config),
            patch("services.news_subscription_service.asyncio.sleep", side_effect=fake_sleep),
            patch.object(svc, "_fetch_and_notify", AsyncMock()),
        ):
            svc._running = True
            await svc._poll_loop()
        assert len(slept) == 1
        assert slept[0] == 60.0

    @pytest.mark.asyncio
    async def test_negative_interval_falls_back_to_default(self, svc):
        """poll_interval 为负数应回退默认 60s。"""
        slept, fake_get_config, fake_sleep = self._make_hooks(svc, [-5])
        with (
            patch("services.news_subscription_service.ConfigHandler.get_config", side_effect=fake_get_config),
            patch("services.news_subscription_service.asyncio.sleep", side_effect=fake_sleep),
            patch.object(svc, "_fetch_and_notify", AsyncMock()),
        ):
            svc._running = True
            await svc._poll_loop()
        assert len(slept) == 1
        assert slept[0] == 60.0

    @pytest.mark.asyncio
    async def test_non_numeric_interval_falls_back_to_default(self, svc):
        """poll_interval 非数值（KV 直写脏数据）应回退默认 60s 而非抛 TypeError。"""
        slept, fake_get_config, fake_sleep = self._make_hooks(svc, ["abc"])
        with (
            patch("services.news_subscription_service.ConfigHandler.get_config", side_effect=fake_get_config),
            patch("services.news_subscription_service.asyncio.sleep", side_effect=fake_sleep),
            patch.object(svc, "_fetch_and_notify", AsyncMock()),
        ):
            svc._running = True
            await svc._poll_loop()
        assert len(slept) == 1
        assert slept[0] == 60.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw_interval", [10**400, -(10**400)])
    async def test_overflowing_int_interval_falls_back_to_default(self, svc, raw_interval):
        """超出 float 范围的超大整数（KV 直写脏数据）应回退默认 60s。

        M27-07 残余：``10**400`` 超出 float 可表示范围，``float()`` 抛
        OverflowError，旧捕获面 (TypeError, ValueError) 漏接，_poll_loop 协程
        异常终止而 _running 仍为 True，轮询静默停滞。
        """
        slept, fake_get_config, fake_sleep = self._make_hooks(svc, [raw_interval])
        with (
            patch("services.news_subscription_service.ConfigHandler.get_config", side_effect=fake_get_config),
            patch("services.news_subscription_service.asyncio.sleep", side_effect=fake_sleep),
            patch.object(svc, "_fetch_and_notify", AsyncMock()),
        ):
            svc._running = True
            await svc._poll_loop()
        assert len(slept) == 1
        assert slept[0] == 60.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw_interval",
        ["nan", "NaN", float("nan"), "inf", "Inf", float("inf"), "1e309", "-inf", float("-inf"), None],
    )
    async def test_non_finite_interval_falls_back_to_default(self, svc, raw_interval):
        """NaN/±Inf/None（KV 直写脏数据）不得送入 asyncio.sleep：一律回退默认 60s。

        M27-07：float("nan")/float("inf") 能成功转换且 `<= 0` 为 False，
        旧判据会把 NaN/Inf 原样交给 asyncio.sleep——NaN 的计时器堆比较失序、Inf 的
        唤醒时刻永不到达，轮询静默停滞（_running 仍为 True，无告警）。
        """
        slept, fake_get_config, fake_sleep = self._make_hooks(svc, [raw_interval])
        with (
            patch("services.news_subscription_service.ConfigHandler.get_config", side_effect=fake_get_config),
            patch("services.news_subscription_service.asyncio.sleep", side_effect=fake_sleep),
            patch.object(svc, "_fetch_and_notify", AsyncMock()),
        ):
            svc._running = True
            await svc._poll_loop()
        assert len(slept) == 1
        assert slept[0] == 60.0

    @pytest.mark.asyncio
    async def test_valid_numeric_interval_passthrough(self, svc):
        """正常数值配置应原样生效（int 30 → sleep 30.0），不受归一化影响。"""
        slept, fake_get_config, fake_sleep = self._make_hooks(svc, [30])
        with (
            patch("services.news_subscription_service.ConfigHandler.get_config", side_effect=fake_get_config),
            patch("services.news_subscription_service.asyncio.sleep", side_effect=fake_sleep),
            patch.object(svc, "_fetch_and_notify", AsyncMock()),
        ):
            svc._running = True
            await svc._poll_loop()
        assert len(slept) == 1
        assert slept[0] == 30.0


# ---------------------------------------------------------------------------
# UIR-F04-005: CST 源时刻 → UTC 落库 → 情绪窗口/交易日归属
# ---------------------------------------------------------------------------


class TestNewsPublishTimeTradeDayChain:
    """真实 normalize 链 + assign_trade_day：CST 源时刻不得发生 8 小时偏移。"""

    @staticmethod
    def _stored(cst_str: str) -> datetime.datetime:
        normalized = RealCacheManager.normalize_news_item({"content": "x", "time": cst_str})
        publish_time = normalized["publish_time"]
        assert isinstance(publish_time, datetime.datetime)
        return publish_time

    def test_cst_1400_visible_at_same_day_query_and_assigned_same_day(self):
        """Given 源站 2026-10-12 14:00 CST；When 当日 14:00 CST 查询；Then 可见且归当日。"""
        from services.news_sentiment_index_service import assign_trade_day
        from utils.time_utils import CST_TZ, from_utc_to_cst, to_utc_for_db

        stored = self._stored("2026-10-12 14:00:00")
        query_upper_cst = datetime.datetime(2026, 10, 12, 14, 0)
        query_upper_utc = to_utc_for_db(query_upper_cst)
        assert query_upper_utc is not None
        assert stored <= query_upper_utc
        assert from_utc_to_cst(stored) == query_upper_cst.replace(tzinfo=CST_TZ)
        trade_days = [datetime.date(2026, 10, 9), datetime.date(2026, 10, 12), datetime.date(2026, 10, 13)]
        assert assign_trade_day(stored, trade_days) == datetime.date(2026, 10, 12)

    def test_cst_1500_assigned_next_trade_day(self):
        """Given 15:00 CST；When 归属交易日；Then 归次一交易日（不因 UTC 偏移误归当日）。"""
        from services.news_sentiment_index_service import assign_trade_day

        stored = self._stored("2026-10-12 15:00:00")
        trade_days = [datetime.date(2026, 10, 12), datetime.date(2026, 10, 13)]
        assert assign_trade_day(stored, trade_days) == datetime.date(2026, 10, 13)

    def test_cst_weekend_assigned_next_trade_day(self):
        """Given 周六 2026-10-17 10:00 CST；When 归属交易日；Then 归下周一 2026-10-19。"""
        from services.news_sentiment_index_service import assign_trade_day

        stored = self._stored("2026-10-17 10:00:00")
        trade_days = [datetime.date(2026, 10, 16), datetime.date(2026, 10, 19)]
        assert assign_trade_day(stored, trade_days) == datetime.date(2026, 10, 19)

    def test_cst_0030_stored_previous_utc_date_but_assigned_same_cst_day(self):
        """Given 2026-10-12 00:30 CST；Then 落库 2026-10-11 16:30 UTC-naive，但归属仍是 10-12。"""
        from services.news_sentiment_index_service import assign_trade_day
        from utils.time_utils import CST_TZ, from_utc_to_cst

        stored = self._stored("2026-10-12 00:30:00")
        assert stored == datetime.datetime(2026, 10, 11, 16, 30, 0)
        assert from_utc_to_cst(stored) == datetime.datetime(2026, 10, 12, 0, 30, tzinfo=CST_TZ)
        trade_days = [datetime.date(2026, 10, 9), datetime.date(2026, 10, 12)]
        assert assign_trade_day(stored, trade_days) == datetime.date(2026, 10, 12)


class TestNewItemCarriesPersistedNewsId:
    """N07：NEW_ITEM 必须携带落库后的准确 DB id（原卡才能建研究草稿）。"""

    WATERMARK_T0 = "2024-01-01 09:00:00"

    @staticmethod
    def _normalize(item, default_source=None):
        return {**item, "publish_time": item.get("publish_time", item.get("time"))}

    async def _run(self, svc, news_items, id_mock):
        notify_args: list[tuple] = []
        queued: list[dict] = []

        async def mock_notify(update_type=None, data=None, **kwargs):
            notify_args.append((update_type, data))

        async def mock_put(item):
            queued.append(item)

        svc._last_news_time = self.WATERMARK_T0
        svc.processing_queue = asyncio.Queue(maxsize=10)
        with (
            patch(
                "data.external.news_fetcher.NewsFetcher.get_latest_global_news",
                AsyncMock(return_value=news_items),
            ),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", AsyncMock()),
            patch.object(svc.cache.market_dao, "get_market_news_id", id_mock),
            patch.object(svc, "_notify_listeners", mock_notify),
            patch.object(svc, "_safe_queue_put", mock_put),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()
        new_item_calls = [data for ut, data in notify_args if ut == NewsUpdateType.NEW_ITEM]
        return new_item_calls, queued

    @pytest.mark.asyncio
    async def test_new_item_event_carries_db_id(self, svc):
        """落库成功且身份可查 → 事件条目携带准确 id；入队项不被事件身份污染。"""
        new_item_calls, queued = await self._run(
            svc,
            [{"content": "fresh", "time": "2024-01-01 10:00:00"}],
            AsyncMock(return_value=101),
        )
        assert len(new_item_calls) == 1
        assert [item["id"] for item in new_item_calls[0]] == [101]
        assert [item["content"] for item in new_item_calls[0]] == ["fresh"]
        assert all("id" not in item for item in queued)

    @pytest.mark.asyncio
    async def test_lookup_miss_leaves_identity_unverified(self, svc):
        """身份未核（无匹配）→ 事件不带 id，卡片保持禁用（不伪造身份）。"""
        new_item_calls, _ = await self._run(
            svc,
            [{"content": "fresh", "time": "2024-01-01 10:00:00"}],
            AsyncMock(return_value=None),
        )
        assert len(new_item_calls) == 1
        assert "id" not in new_item_calls[0][0]

    @pytest.mark.asyncio
    async def test_lookup_error_degrades_without_breaking_notify(self, svc):
        """回查异常 → 降级为身份未核，NEW_ITEM 仍正常下发（不阻断实时插入）。"""
        new_item_calls, _ = await self._run(
            svc,
            [{"content": "fresh", "time": "2024-01-01 10:00:00"}],
            AsyncMock(side_effect=RuntimeError("db down")),
        )
        assert len(new_item_calls) == 1
        assert "id" not in new_item_calls[0][0]

    @pytest.mark.asyncio
    async def test_same_content_different_time_ids_not_crossed(self, svc):
        """同文异时两条：各自携带各自 DB id，不串用。"""
        new_item_calls, _ = await self._run(
            svc,
            [
                {"content": "same", "time": "2024-01-01 10:05:00"},
                {"content": "same", "time": "2024-01-01 10:00:00"},
            ],
            AsyncMock(side_effect=[11, 12]),
        )
        assert len(new_item_calls) == 1
        pairs = [(item["time"], item.get("id")) for item in new_item_calls[0]]
        assert pairs == [("2024-01-01 10:00:00", 11), ("2024-01-01 10:05:00", 12)]


class TestWatermarkGapDeadlock:
    """D07-01：缺口补拉永久死锁 / 脏时间条目掩盖缺口 / 跨源去重 / 初始同步 max 水位。"""

    WATERMARK_T0 = "2024-01-01 09:00:00"

    @staticmethod
    def _normalize(item, default_source=None):
        return dict(item)

    @staticmethod
    def _full_window() -> list[dict]:
        """20 条（窗口打满，降序 10:20→10:01），最旧 10:01 晚于水位 09:00 → 存在缺口。"""
        return [{"content": f"n{i}", "time": f"2024-01-01 10:{i:02d}:00"} for i in range(20, 0, -1)]

    async def _poll(
        self,
        svc,
        fetch,
        *,
        saved: list[str],
        coverage_events: list[dict],
        queued: list[str] | None = None,
    ) -> None:
        """执行一轮 ``_fetch_and_notify`` 并汇总落库 / 入队 / 覆盖事件。"""

        async def mock_save(item, wait=False):
            saved.append(item.get("content", ""))

        async def mock_put(item):
            if queued is not None:
                queued.append(item.get("content", ""))

        async def mock_notify(update_type=None, data=None, **kwargs):
            if update_type == NewsUpdateType.WINDOW_COVERAGE and isinstance(data, dict):
                coverage_events.append(data)

        svc.processing_queue = asyncio.Queue(maxsize=200)
        with (
            patch("data.external.news_fetcher.NewsFetcher.get_latest_global_news", side_effect=fetch),
            patch(
                "services.news_subscription_service.CacheManager.normalize_news_item",
                side_effect=self._normalize,
            ),
            patch.object(svc.cache.market_dao, "save_market_news", mock_save),
            patch.object(svc, "_notify_listeners", mock_notify),
            patch.object(svc, "_safe_queue_put", mock_put),
            patch("services.news_subscription_service.ConfigHandler.get_config", return_value=True),
        ):
            await svc._fetch_and_notify()

    @pytest.mark.asyncio
    async def test_unlinked_gap_force_advances_after_bounded_retries(self, svc):
        """连续多轮补拉仍无法衔接 → 先登记不可恢复缺口（R21），再推进水位解除死锁（R22）。"""
        from services.news_subscription_service import _NEWS_GAP_FORCE_ADVANCE_POLLS

        svc._last_news_time = self.WATERMARK_T0
        page_one = self._full_window()
        calls: list[int] = []

        async def fetch(limit=None, as_of=None, page=1):
            calls.append(page)
            return page_one if page == 1 else []

        saved: list[str] = []
        coverage_events: list[dict] = []

        # 前 N-1 轮保持 D5-02 既有语义：缺口未补上不推进水位，并暴露截断状态。
        for _ in range(_NEWS_GAP_FORCE_ADVANCE_POLLS - 1):
            await self._poll(svc, fetch, saved=saved, coverage_events=coverage_events)
            status = svc.get_news_window_status()
            assert svc._last_news_time == self.WATERMARK_T0
            assert status["window_truncated"] is True
            assert status["oldest_covered"] == "2024-01-01 10:01:00"
            assert status["unrecoverable_gaps"] == []

        await self._poll(svc, fetch, saved=saved, coverage_events=coverage_events)

        status = svc.get_news_window_status()
        # 死锁解除：水位越过不可恢复缺口，单调推进到本批最新条目。
        assert svc._last_news_time == "2024-01-01 10:20:00"
        assert status["window_truncated"] is False
        assert svc._unlinked_gap_polls == 0
        # R21：缺口区间不得因水位推进而丢失，且随覆盖事件下发给下游。
        gaps = status["unrecoverable_gaps"]
        assert len(gaps) == 1
        assert gaps[0]["missing_before"] == self.WATERMARK_T0
        assert gaps[0]["oldest_covered"] == "2024-01-01 10:01:00"
        assert gaps[0]["detected_at"]
        assert coverage_events[-1]["window_truncated"] is False
        assert coverage_events[-1]["unrecoverable_gaps"] == gaps

        # 死锁解除后不再固定发起补拉：同一批（无更新）数据只有首屏一次请求。
        calls.clear()
        saved.clear()
        await self._poll(svc, fetch, saved=saved, coverage_events=coverage_events)
        assert calls == [1]
        assert saved == []
        assert svc._last_news_time == "2024-01-01 10:20:00"

    @pytest.mark.asyncio
    async def test_dirty_time_item_does_not_mask_gap(self, svc):
        """首屏 1 条脏时间被剔除后过滤后长度 19 < limit，仍须识别为疑似缺口并补拉。"""
        svc._last_news_time = self.WATERMARK_T0
        page_one = [*self._full_window()[:-1], {"content": "dirty", "time": "not-a-time"}]
        calls: list[int] = []

        async def fetch(limit=None, as_of=None, page=1):
            calls.append(page)
            return page_one if page == 1 else []

        saved: list[str] = []
        coverage_events: list[dict] = []
        await self._poll(svc, fetch, saved=saved, coverage_events=coverage_events)

        status = svc.get_news_window_status()
        assert calls == [1, 2]  # 旧实现用过滤后长度判窗口连续性，不会补拉
        assert "dirty" not in saved  # 脏时间条目仍不落库（NI-F01）
        assert svc._last_news_time == self.WATERMARK_T0
        assert status["window_truncated"] is True
        assert status["oldest_covered"] == "2024-01-01 10:02:00"
        assert status["missing_before"] == self.WATERMARK_T0

    @pytest.mark.asyncio
    async def test_cross_source_backfill_duplicate_content_dropped(self, svc, caplog):
        """补拉页（另一源）与首屏同文异时 → 按同一事件丢弃，不重复落库/入队。"""
        svc._last_news_time = self.WATERMARK_T0
        page_one = self._full_window()

        async def fetch(limit=None, as_of=None, page=1):
            if page == 1:
                return page_one
            return [{"content": "n20", "time": "2024-01-01 10:00:30", "source": "sina_7x24"}]

        saved: list[str] = []
        queued: list[str] = []
        coverage_events: list[dict] = []
        with caplog.at_level(logging.WARNING, logger="services.news_subscription_service"):
            await self._poll(svc, fetch, saved=saved, coverage_events=coverage_events, queued=queued)

        assert saved.count("n20") == 1
        assert queued.count("n20") == 1
        assert len(saved) == len(page_one)
        assert any("cross-source duplicate" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_initial_sync_watermark_uses_max_time(self, svc):
        """初始同步水位取 max(time)，不依赖上游降序返回的 news_list[0]。"""
        news_list = [
            {"content": "old", "time": "2024-01-01 09:30:00"},
            {"content": "new", "time": "2024-01-01 10:00:00"},
            {"content": "mid", "time": "2024-01-01 09:45:00"},
        ]

        async def fetch(limit=None, as_of=None, page=1):
            return news_list

        saved: list[str] = []
        coverage_events: list[dict] = []
        await self._poll(svc, fetch, saved=saved, coverage_events=coverage_events)

        assert svc._last_news_time == "2024-01-01 10:00:00"
        assert svc._last_news_content == "new"
        assert sorted(saved) == ["mid", "new", "old"]

    def test_unrecoverable_gap_records_are_bounded(self, svc):
        """不可恢复缺口记录仅保留最近 N 条（暴露给下游但不无界增长）。"""
        from services.news_subscription_service import _NEWS_UNRECOVERABLE_GAP_KEEP

        for i in range(_NEWS_UNRECOVERABLE_GAP_KEEP + 2):
            svc._record_unrecoverable_gap(missing_before=f"w{i}", oldest_covered=f"c{i}")

        gaps = svc.get_news_window_status()["unrecoverable_gaps"]
        assert len(gaps) == _NEWS_UNRECOVERABLE_GAP_KEEP
        assert gaps[-1]["missing_before"] == f"w{_NEWS_UNRECOVERABLE_GAP_KEEP + 1}"
