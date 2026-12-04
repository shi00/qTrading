import asyncio
import inspect
import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor

import pytest
from unittest.mock import AsyncMock, patch, MagicMock

from utils.thread_pool import ThreadPoolManager, TaskType, get_thread_pool_manager

pytestmark = pytest.mark.unit


class TestThreadPoolManagerInit:
    @patch("utils.thread_pool.ConfigHandler")
    def test_init(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        assert tpm._initialized is True


class TestThreadPoolManagerRunAsync:
    @pytest.mark.asyncio
    @patch("utils.thread_pool.ConfigHandler")
    async def test_run_async_io(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        result = await tpm.run_async(TaskType.IO, lambda: 42)
        assert result == 42

    @pytest.mark.asyncio
    @patch("utils.thread_pool.ConfigHandler")
    async def test_run_async_cpu(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        result = await tpm.run_async(TaskType.CPU, lambda: 99)
        assert result == 99


class TestThreadPoolManagerReloadConfig:
    @patch("utils.thread_pool.ConfigHandler")
    def test_reload_config(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        mock_ch.get_max_io_workers.return_value = 8
        mock_ch.get_max_cpu_workers.return_value = 4
        tpm.reload_config()
        assert isinstance(tpm._io_pool, ThreadPoolExecutor)
        assert isinstance(tpm._cpu_pool, ThreadPoolExecutor)

    @patch("utils.thread_pool.ConfigHandler")
    def test_reload_config_after_shutdown_noop(self, mock_ch):
        """CON-05: 停机后 reload_config 幂等，不重建线程池（防泄漏）。

        旧代码无 _shutdown_event 检查：shutdown() 后 reload_config() 会重建两个
        ThreadPoolExecutor，但 io_pool/cpu_pool property 因 _shutdown_event.is_set()
        抛 RuntimeError → 新池永远拿不到、永远不被 shutdown() → 纯泄漏。
        """
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        tpm.shutdown(wait=False)
        tpm.reload_config()
        assert tpm._shutdown_event.is_set()
        assert tpm._io_pool is None
        assert tpm._cpu_pool is None

    @patch("utils.thread_pool.ConfigHandler")
    def test_reload_config_pools_accessible(self, mock_ch):
        """CON-05: 热重载后 io_pool/cpu_pool property 可访问，且反映新配置。"""
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        mock_ch.get_max_io_workers.return_value = 8
        mock_ch.get_max_cpu_workers.return_value = 4
        tpm.reload_config()
        assert isinstance(tpm.io_pool, ThreadPoolExecutor)
        assert isinstance(tpm.cpu_pool, ThreadPoolExecutor)
        assert tpm.io_pool_max_workers == 8
        assert tpm.cpu_pool_max_workers == 4

    @patch("utils.thread_pool.ConfigHandler")
    def test_reload_config_inflight_task_completes(self, mock_ch):
        """CON-05 行为守护：reload_config 不中断/孤立运行中任务。

        旧代码（wait=False）下运行中任务同样自然完成——本测试守护的是
        「reload 不孤立在途任务」不变量，防止未来把 cancel_futures 语义扩展到
        运行中任务、或把旧池 shutdown 内联同步执行（join 自身 worker 死锁）。

        确定性同步：任务体内先 started.set() 再 release.wait()，主线程
        started.wait() 后才 reload，保证任务已进入运行态而非仍在排队
        （排队任务会被 cancel_futures=True 取消，会误触发本测试）。
        """
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()

        started = threading.Event()
        release = threading.Event()

        def blocking_task():
            started.set()
            release.wait(timeout=10)
            return "inflight-done"

        future = tpm.submit(TaskType.IO, blocking_task)
        assert started.wait(timeout=10), "任务未在旧池启动"
        try:
            mock_ch.get_max_io_workers.return_value = 8
            mock_ch.get_max_cpu_workers.return_value = 4
            tpm.reload_config()  # 热重载不应中断在途任务
            release.set()
            assert future.result(timeout=10) == "inflight-done"
        finally:
            release.set()  # 防异常路径任务挂起

    @patch("utils.thread_pool.ConfigHandler")
    def test_reload_config_shutdown_during_creation_noop(self, mock_ch):
        """CON-05: 创建新池过程中并发停机（TOCTOU 防御分支）——释放新池并早退。

        编排：仅对 reload 创建的新池生效——第二次构造（CPU 池）完成后置位
        _shutdown_event，命中 reload_config 内「swap 前二次检查」分支，
        断言新建 io/cpu 池被释放（_shutdown=True）、旧池未被 swap。
        """
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()

        original_init = ThreadPoolExecutor.__init__
        created_pools: list[ThreadPoolExecutor] = []
        counter = {"n": 0}

        def patched_init(self, *args, **kwargs):
            original_init(self, *args, **kwargs)
            created_pools.append(self)
            counter["n"] += 1
            if counter["n"] == 2:
                tpm._shutdown_event.set()

        with patch.object(ThreadPoolExecutor, "__init__", patched_init):
            tpm.reload_config()

        assert tpm._shutdown_event.is_set()
        assert len(created_pools) == 2
        assert all(pool._shutdown for pool in created_pools), "新建池应被释放，避免泄漏"
        # 未执行 swap：旧池保留原引用
        assert tpm._io_pool is not None
        assert tpm._cpu_pool is not None


class TestThreadPoolManagerShutdown:
    @patch("utils.thread_pool.ConfigHandler")
    def test_shutdown(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        tpm.shutdown(wait=False)
        assert tpm._io_pool is None or tpm._io_pool._shutdown


class TestGetThreadPoolManager:
    def test_returns_instance(self):
        mgr = get_thread_pool_manager()
        assert isinstance(mgr, ThreadPoolManager)

    def test_returns_same_instance(self):
        mgr1 = get_thread_pool_manager()
        mgr2 = get_thread_pool_manager()
        assert mgr1 is mgr2


class TestThreadPoolManagerPools:
    def test_io_pool_exists(self):
        mgr = ThreadPoolManager()
        assert isinstance(mgr._io_pool, ThreadPoolExecutor)

    def test_cpu_pool_exists(self):
        mgr = ThreadPoolManager()
        assert isinstance(mgr._cpu_pool, ThreadPoolExecutor)

    def test_get_executor_io(self):
        mgr = ThreadPoolManager()
        executor = mgr.get_executor(TaskType.IO)
        assert executor is mgr._io_pool

    def test_get_executor_cpu(self):
        mgr = ThreadPoolManager()
        executor = mgr.get_executor(TaskType.CPU)
        assert executor is mgr._cpu_pool

    def test_io_pool_property_recovery(self):
        mgr = ThreadPoolManager()
        mgr._io_pool = None
        pool = mgr.io_pool
        assert isinstance(pool, ThreadPoolExecutor)

    def test_cpu_pool_property_recovery(self):
        mgr = ThreadPoolManager()
        mgr._cpu_pool = None
        pool = mgr.cpu_pool
        assert isinstance(pool, ThreadPoolExecutor)


class TestThreadPoolManagerSingleton:
    def test_singleton_creation(self):
        mgr1 = ThreadPoolManager()
        mgr2 = ThreadPoolManager()
        assert mgr1 is mgr2

    def test_reset_singleton(self):
        mgr1 = ThreadPoolManager()
        ThreadPoolManager._reset_singleton()
        mgr2 = ThreadPoolManager()
        assert mgr1 is not mgr2


class TestThreadPoolManagerConcurrentInit:
    """CON-01: 并发首次访问时 _init_pools 只执行一次（double-checked locking）。

    旧模式"锁在 __new__、初始化在 __init__ 锁外"存在竞态：两线程同时首次访问时，
    后到线程在首个线程完成初始化前也看到 _initialized=False，重复创建线程池（前一个泄漏）。
    本测试用事件闩锁强制两线程交错进入初始化段，断言 _init_pools 恰好执行一次。
    """

    def test_concurrent_init_inits_pools_once(self):
        ThreadPoolManager._reset_singleton()

        start = threading.Barrier(3)  # 2 workers + main，保证两线程同时开始构造
        entered = threading.Event()  # 首个线程已进入初始化段
        release = threading.Event()  # 主线程放行首个线程
        gate_lock = threading.Lock()
        init_count = {"n": 0}

        real_io = ThreadPoolExecutor(max_workers=2)
        real_cpu = ThreadPoolExecutor(max_workers=2)

        def slow_init(self):
            with gate_lock:
                init_count["n"] += 1
                if init_count["n"] == 1:
                    entered.set()
                    release.wait()  # 首个线程在此停车，确保第二个线程也进入 __init__
            self._io_pool = real_io
            self._cpu_pool = real_cpu

        instances = []
        errors = []

        def worker():
            try:
                start.wait()
                instances.append(ThreadPoolManager())
            except Exception as e:  # pragma: no cover - 仅测试防御
                errors.append(e)

        with patch.object(ThreadPoolManager, "_init_pools", slow_init):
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
        assert init_count["n"] == 1, "并发首次访问时 _init_pools 应只执行一次"

        ThreadPoolManager._reset_singleton()
        real_io.shutdown(wait=False, cancel_futures=True)
        real_cpu.shutdown(wait=False, cancel_futures=True)


class TestThreadPoolManagerSubmit:
    def test_submit_sync_task(self):
        mgr = ThreadPoolManager()
        result = mgr.submit(TaskType.IO, lambda: 42)
        assert result.result(timeout=5) == 42

    def test_submit_with_args(self):
        mgr = ThreadPoolManager()
        result = mgr.submit(TaskType.IO, lambda x, y: x + y, 3, 4)
        assert result.result(timeout=5) == 7

    @pytest.mark.asyncio
    async def test_run_async(self):
        mgr = ThreadPoolManager()
        result = await mgr.run_async(TaskType.IO, lambda: "hello")
        assert result == "hello"

    @pytest.mark.asyncio
    async def test_run_async_with_kwargs(self):
        mgr = ThreadPoolManager()

        def greet(name, greeting="Hello"):
            return f"{greeting}, {name}"

        result = await mgr.run_async(TaskType.IO, greet, "World", greeting="Hi")
        assert result == "Hi, World"


class TestThreadPoolManagerResetSingletonErrorHandling:
    @patch("utils.thread_pool.ConfigHandler")
    def test_reset_singleton_handles_shutdown_runtime_error(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        tpm.shutdown = MagicMock(side_effect=RuntimeError("already shut down"))
        ThreadPoolManager._reset_singleton()
        assert ThreadPoolManager._instance is None

    @patch("utils.thread_pool.ConfigHandler")
    def test_reset_singleton_handles_shutdown_value_error(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        tpm.shutdown = MagicMock(side_effect=ValueError("bad value"))
        ThreadPoolManager._reset_singleton()
        assert ThreadPoolManager._instance is None


class TestThreadPoolManagerAtexitCleanup:
    """Tests for ThreadPoolManager._atexit_cleanup classmethod."""

    def test_atexit_cleanup_is_classmethod(self):
        assert isinstance(inspect.getattr_static(ThreadPoolManager, "_atexit_cleanup"), classmethod)

    @patch("utils.thread_pool.ConfigHandler")
    def test_atexit_cleanup_noop_when_no_instance(self, mock_ch):
        ThreadPoolManager._reset_singleton()
        assert ThreadPoolManager._instance is None
        ThreadPoolManager._atexit_cleanup()

    @patch("utils.thread_pool.ConfigHandler")
    def test_atexit_cleanup_does_not_call_shutdown_when_no_instance(self, mock_ch):
        ThreadPoolManager._reset_singleton()
        with patch.object(ThreadPoolManager, "shutdown") as mock_shutdown:
            ThreadPoolManager._atexit_cleanup()
            mock_shutdown.assert_not_called()

    @patch("utils.thread_pool.ConfigHandler")
    def test_atexit_cleanup_calls_shutdown_on_instance(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        tpm.shutdown = MagicMock()
        ThreadPoolManager._atexit_cleanup()
        tpm.shutdown.assert_called_once_with(wait=False, _quiet=True)

    @pytest.mark.parametrize(
        "error_class,error_msg",
        [
            (ValueError, "bad value"),
            (RuntimeError, "already shut down"),
            (OSError, "broken pipe"),
        ],
    )
    @patch("utils.thread_pool.ConfigHandler")
    def test_atexit_cleanup_handles_shutdown_exception(self, mock_ch, error_class, error_msg):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        tpm.shutdown = MagicMock(side_effect=error_class(error_msg))
        ThreadPoolManager._atexit_cleanup()


class TestThreadPoolManagerShutdownPoolAccess:
    @patch("utils.thread_pool.ConfigHandler")
    def test_io_pool_raises_after_shutdown(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        tpm.shutdown(wait=False)
        with pytest.raises(RuntimeError, match="Cannot access io_pool"):
            _ = tpm.io_pool

    @patch("utils.thread_pool.ConfigHandler")
    def test_cpu_pool_raises_after_shutdown(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        tpm.shutdown(wait=False)
        with pytest.raises(RuntimeError, match="Cannot access cpu_pool"):
            _ = tpm.cpu_pool


class TestThreadPoolManagerShutdownLoggingErrors:
    @patch("utils.thread_pool.ConfigHandler")
    def test_shutdown_handles_logger_info_value_error(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        with patch("utils.thread_pool.logger") as mock_logger:
            mock_logger.info = MagicMock(side_effect=ValueError("handler closed"))
            mock_logger.handlers = []
            tpm.shutdown(wait=False)
        assert tpm._io_pool is None
        assert tpm._cpu_pool is None

    @patch("utils.thread_pool.ConfigHandler")
    def test_shutdown_handles_logger_info_os_error(self, mock_ch):
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        with patch("utils.thread_pool.logger") as mock_logger:
            mock_logger.info = MagicMock(side_effect=OSError("broken pipe"))
            mock_logger.handlers = []
            tpm.shutdown(wait=False)
        assert tpm._io_pool is None
        assert tpm._cpu_pool is None


class TestThreadPoolManagerContextVarsPropagation:
    """OBS-010: Verify contextvars (e.g. correlation_id) propagate to worker threads."""

    @pytest.mark.asyncio
    async def test_correlation_id_propagates_to_worker(self):
        from utils.correlation import (
            set_correlation_id,
            get_correlation_id,
            clear_correlation_id,
        )

        clear_correlation_id()
        set_correlation_id("test-ctx-01")
        try:
            mgr = ThreadPoolManager()
            result = await mgr.run_async(TaskType.IO, get_correlation_id)
            assert result == "test-ctx-01"
        finally:
            clear_correlation_id()

    @pytest.mark.asyncio
    async def test_correlation_id_propagates_with_kwargs(self):
        from utils.correlation import (
            set_correlation_id,
            get_correlation_id,
            clear_correlation_id,
        )

        clear_correlation_id()
        set_correlation_id("test-ctx-02")
        try:
            mgr = ThreadPoolManager()

            def func(x, y=0):
                return get_correlation_id(), x + y

            cid, val = await mgr.run_async(TaskType.IO, func, 1, y=2)
            assert cid == "test-ctx-02"
            assert val == 3
        finally:
            clear_correlation_id()

    @pytest.mark.asyncio
    async def test_no_correlation_id_in_worker_when_none_set(self):
        from utils.correlation import get_correlation_id, clear_correlation_id

        clear_correlation_id()
        mgr = ThreadPoolManager()
        result = await mgr.run_async(TaskType.IO, get_correlation_id)
        assert result is None

    @pytest.mark.asyncio
    async def test_run_async_raises_on_coroutine_function(self):
        mgr = ThreadPoolManager()

        async def dummy_coro():
            pass

        with pytest.raises(ValueError) as excinfo:
            await mgr.run_async(TaskType.IO, dummy_coro)
        assert "Cannot run coroutine function" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_run_async_raises_on_partial_coroutine_function(self):
        import functools

        mgr = ThreadPoolManager()

        async def dummy_coro(a, b=2):
            pass

        partial_coro = functools.partial(dummy_coro, 1, b=3)
        with pytest.raises(ValueError) as excinfo:
            await mgr.run_async(TaskType.IO, partial_coro)
        assert "Cannot run coroutine function" in str(excinfo.value)
        assert "dummy_coro" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_run_async_plain_magicmock_executes(self):
        """CON-06：无 spec 的 MagicMock 经 iscoroutinefunction 判定为非协程，正常执行不抛。"""
        mgr = ThreadPoolManager()
        fn = MagicMock()
        result = await mgr.run_async(TaskType.IO, fn)
        assert result is not None
        fn.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_run_async_magicmock_spec_sync_func_raises(self):
        """CON-06：移除 mock 检测后的行为变更——MagicMock(spec=同步函数) 现被判为协程并拒绝。

        旧行为：NonCallableMock 短路返回 False，spec'd mock 静默进入 executor 执行；
        新行为：fail-fast 抛 ValueError（对 AsyncMock 属改进；对 spec'd 同步 mock 属已知语义误报的取舍）。"""
        mgr = ThreadPoolManager()

        def sync_func():
            pass

        with pytest.raises(ValueError) as excinfo:
            await mgr.run_async(TaskType.IO, MagicMock(spec=sync_func))
        assert "Cannot run coroutine function" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_run_async_asyncmock_raises(self):
        """CON-06：AsyncMock 判为协程，抛 ValueError。"""
        mgr = ThreadPoolManager()
        with pytest.raises(ValueError) as excinfo:
            await mgr.run_async(TaskType.IO, AsyncMock())
        assert "Cannot run coroutine function" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_run_async_partial_magicmock_executes(self):
        """CON-06：partial 包无 spec MagicMock——inspect 解包 partial 后仍判为非协程，正常执行。"""
        import functools

        mgr = ThreadPoolManager()
        fn = MagicMock()
        result = await mgr.run_async(TaskType.IO, functools.partial(fn))
        assert result is not None
        fn.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_run_async_partial_asyncmock_raises(self):
        """CON-06：partial 包 AsyncMock——inspect 解包 partial 后判为协程，抛 ValueError。"""
        import functools

        mgr = ThreadPoolManager()
        with pytest.raises(ValueError) as excinfo:
            await mgr.run_async(TaskType.IO, functools.partial(AsyncMock()))
        assert "Cannot run coroutine function" in str(excinfo.value)


class TestThreadPoolManagerMaxWorkersSnapshot:
    """CON-10: max_workers property 返回决策值快照，不读取 CPython 私有属性 _max_workers。"""

    @patch("utils.thread_pool.ConfigHandler")
    def test_cpu_zero_configured_returns_zero(self, mock_ch):
        """CPU 配置 0（未显式配置）时 property 返回 0，池仍可正常创建。"""
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 0
        tpm = ThreadPoolManager()
        assert isinstance(tpm.cpu_pool, ThreadPoolExecutor)
        assert tpm.cpu_pool_max_workers == 0

    @patch("utils.thread_pool.ConfigHandler")
    def test_io_zero_configured_returns_zero(self, mock_ch):
        """IO 配置 0（配置损坏防御）时 property 返回 0，池仍可正常创建。"""
        mock_ch.get_max_io_workers.return_value = 0
        mock_ch.get_max_cpu_workers.return_value = 4
        tpm = ThreadPoolManager()
        assert isinstance(tpm.io_pool, ThreadPoolExecutor)
        assert tpm.io_pool_max_workers == 0

    @patch("utils.thread_pool.ConfigHandler")
    def test_reload_zero_workers_no_value_error(self, mock_ch):
        """reload_config 遇 CPU/IO 配置 0 不再抛 ValueError（max_workers=0 非法）。

        修复前 reload_config 直接传 max_workers=0 抛 ValueError；
        修复后与 _init_pools 一致走 `> 0 else None`，property 返回 0。
        """
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        mock_ch.get_max_io_workers.return_value = 0
        mock_ch.get_max_cpu_workers.return_value = 0
        tpm.reload_config()
        assert tpm.io_pool_max_workers == 0
        assert tpm.cpu_pool_max_workers == 0

    @patch("utils.thread_pool.ConfigHandler")
    def test_recovery_syncs_max_workers(self, mock_ch):
        """io_pool property 的 recovery 分支重建池后，max_workers 快照同步更新。"""
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        tpm._io_pool = None
        assert isinstance(tpm.io_pool, ThreadPoolExecutor)
        assert tpm.io_pool_max_workers == 4

    @patch("utils.thread_pool.ConfigHandler")
    def test_max_workers_zero_after_shutdown(self, mock_ch):
        """CON-10: 停机后 max_workers property 返回 0（报告要求保持的语义）。

        TaskManager/diagnostics 依赖 0 语义走兜底，不能因改为快照字段后
        在停机场景抛异常或返回旧值。
        """
        mock_ch.get_max_io_workers.return_value = 4
        mock_ch.get_max_cpu_workers.return_value = 2
        tpm = ThreadPoolManager()
        tpm.shutdown(wait=False)
        assert tpm.io_pool_max_workers == 0
        assert tpm.cpu_pool_max_workers == 0


class TestThreadPoolManagerReloadQueuedWork:
    """D7-2: 热重载不取消在途排队工作；停机才取消（reviews/09-24/07.md §2 MAJOR-02）。

    报告 §5-1 标注「取消传播」为纯推演，本类实测 asyncio 链接语义：
    旧池若以 cancel_futures=True 关闭，排队中的 concurrent.futures.Future 被取消，
    经 loop.run_in_executor 链接的 asyncio Future 同步取消 → 等待协程抛
    CancelledError（R2 上抛）→ 运行中的同步/夜间预测被误判为「用户取消」。
    """

    @staticmethod
    def _old_pool_shutdown_spy(old_pool, fired: threading.Event):
        """包装 ThreadPoolExecutor.shutdown，在旧池 shutdown 完成后置位事件（确定性定序）。"""
        real_shutdown = ThreadPoolExecutor.shutdown

        def spy(self, *args, **kwargs):
            try:
                return real_shutdown(self, *args, **kwargs)
            finally:
                if self is old_pool:
                    fired.set()

        return spy

    @patch("utils.thread_pool.ConfigHandler")
    def test_reload_config_keeps_queued_submit_task(self, mock_ch):
        """核心实测：1 worker 下排队任务在 reload 后仍成功返回（修复前抛 CancelledError）。"""
        mock_ch.get_max_io_workers.return_value = 1
        mock_ch.get_max_cpu_workers.return_value = 1
        tpm = ThreadPoolManager()

        started = threading.Event()
        release = threading.Event()

        def blocking_task():
            started.set()
            release.wait(timeout=10)
            return "blocking-done"

        def queued_task():
            return "queued-done"

        blocking_future = tpm.submit(TaskType.IO, blocking_task)
        assert started.wait(timeout=10), "阻塞任务未在旧池启动"
        queued_future = tpm.submit(TaskType.IO, queued_task)  # 单 worker 下必然排队
        old_pool = tpm._io_pool

        mock_ch.get_max_io_workers.return_value = 8
        mock_ch.get_max_cpu_workers.return_value = 8
        shutdown_done = threading.Event()
        try:
            with patch.object(ThreadPoolExecutor, "shutdown", self._old_pool_shutdown_spy(old_pool, shutdown_done)):
                tpm.reload_config()
                # 确定性定序：旧池 shutdown（含 cancel_futures 语义）在后台完成后才释放阻塞
                # 任务。否则可能在后台 shutdown 执行前释放，让 worker 抢先取走排队任务而误判为绿。
                assert shutdown_done.wait(timeout=5), "旧池 shutdown 未在后台执行"
            release.set()
            assert queued_future.result(timeout=10) == "queued-done"
        finally:
            release.set()
        assert blocking_future.result(timeout=10) == "blocking-done"
        assert old_pool is not tpm._io_pool, "reload 应已换用新池"

    @pytest.mark.asyncio
    @patch("utils.thread_pool.ConfigHandler")
    async def test_reload_config_queued_run_async_not_cancelled(self, mock_ch):
        """实测 asyncio 链接：排队中的 run_async 在 reload 后不抛 CancelledError。"""
        mock_ch.get_max_io_workers.return_value = 1
        mock_ch.get_max_cpu_workers.return_value = 1
        tpm = ThreadPoolManager()

        started = threading.Event()
        release = threading.Event()

        def blocking_task():
            started.set()
            release.wait(timeout=10)
            return "blocking-done"

        def queued_task():
            return "queued-done"

        blocking_future = tpm.submit(TaskType.IO, blocking_task)
        assert started.wait(timeout=10), "阻塞任务未在旧池启动"

        queued_awaitable = asyncio.ensure_future(tpm.run_async(TaskType.IO, queued_task))
        # 协作式让出一次：令 queued run_async 推进到 loop.run_in_executor 提交点（提交在首个
        # await 之前同步发生），确保 reload 前该工作已在旧池队列中。非 wall-clock 抢跑。
        await asyncio.sleep(0)
        old_pool = tpm._io_pool

        mock_ch.get_max_io_workers.return_value = 8
        mock_ch.get_max_cpu_workers.return_value = 8
        shutdown_done = threading.Event()
        try:
            with patch.object(ThreadPoolExecutor, "shutdown", self._old_pool_shutdown_spy(old_pool, shutdown_done)):
                tpm.reload_config()
                assert shutdown_done.wait(timeout=5), "旧池 shutdown 未在后台执行"
            release.set()
            assert await queued_awaitable == "queued-done"
        finally:
            release.set()
        assert blocking_future.result(timeout=10) == "blocking-done"

    @patch("utils.thread_pool.ConfigHandler")
    def test_shutdown_still_cancels_queued_tasks(self, mock_ch):
        """停机路径（shutdown）仍为 cancel_futures=True：排队工作确实被取消。"""
        mock_ch.get_max_io_workers.return_value = 1
        mock_ch.get_max_cpu_workers.return_value = 1
        tpm = ThreadPoolManager()

        started = threading.Event()
        release = threading.Event()

        def blocking_task():
            started.set()
            release.wait(timeout=10)
            return "blocking-done"

        def queued_task():
            return "queued-done"

        tpm.submit(TaskType.IO, blocking_task)
        assert started.wait(timeout=10), "阻塞任务未在旧池启动"
        queued_future = tpm.submit(TaskType.IO, queued_task)
        try:
            tpm.shutdown(wait=False)  # 停机：同步排空并取消排队工作
            release.set()
            with pytest.raises(CancelledError) as excinfo:
                queued_future.result(timeout=10)
            assert excinfo.type is CancelledError
            assert queued_future.cancelled() is True
        finally:
            release.set()

    @patch("utils.thread_pool.ConfigHandler")
    def test_reload_config_shuts_old_pool_without_cancel_futures(self, mock_ch):
        """锁定修复：热重载关闭旧池使用 cancel_futures=False（与停机路径分离）。"""
        mock_ch.get_max_io_workers.return_value = 1
        mock_ch.get_max_cpu_workers.return_value = 1
        tpm = ThreadPoolManager()
        mock_ch.get_max_io_workers.return_value = 8
        mock_ch.get_max_cpu_workers.return_value = 8

        calls: list[dict] = []
        done = threading.Event()
        real_shutdown = ThreadPoolExecutor.shutdown

        def spy(self, *args, **kwargs):
            calls.append(kwargs)
            if len(calls) >= 2:  # reload 恰好关闭旧 IO + 旧 CPU 两个池
                done.set()
            return real_shutdown(self, *args, **kwargs)

        with patch.object(ThreadPoolExecutor, "shutdown", spy):
            tpm.reload_config()
            assert done.wait(timeout=5), "旧池 shutdown 未在后台执行"

        assert [c.get("cancel_futures") for c in calls] == [False, False]


class TestThreadPoolManagerRunAsyncCancelSemantics:
    """run_async 取消语义守护（M04 检视补测，R19）。

    run_async docstring 明确声明：取消 await 只取消等待（run_in_executor 返回的
    Future 被取消），**不会终止 worker 线程中正在执行的同步函数**（concurrent.futures
    固有语义）。此前该声明无测试锚定——若未来误改为「取消传播到 worker」，会在
    任务面板取消/热重载场景与 D7-2 语义（排队工作不被取消）产生漂移，故补测固化。
    """

    @pytest.mark.asyncio
    async def test_cancel_await_does_not_kill_worker(self):
        """取消 run_async 的 await 后，worker 线程中的同步函数仍执行完成。"""
        mgr = ThreadPoolManager()
        started = threading.Event()
        release = threading.Event()
        result_box: dict[str, str] = {}

        def slow_task():
            started.set()
            release.wait(timeout=10)
            result_box["value"] = "worker-completed-after-await-cancel"
            return result_box["value"]

        task = asyncio.ensure_future(mgr.run_async(TaskType.IO, slow_task))
        # 协作式让出一轮：令 run_async 推进到 run_in_executor 提交点（提交在首个
        # await 前同步发生）。若缺此让出，下方 started.wait() 会阻塞事件循环，
        # task 永不被调度、worker 永不启动（既有 test_reload_config_queued_run_async_
        # not_cancelled 同款编排）。
        await asyncio.sleep(0)
        # 确定性定序：等任务真正进入 worker 运行态，避免 cancel 抢在提交前命中
        # ensure_future 自身导致弱断言。
        assert started.wait(timeout=10), "任务未在 worker 线程启动"
        try:
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as excinfo:
                await task
        finally:
            release.set()  # 兜底：保证 worker 收尾，事件循环关闭前任务不悬挂
        # 精确断言：await 抛出的就是取消请求的 CancelledError 本类（排除其他
        # 异常被误捕获），且任务终态为 CANCELLED（取消作用于 await 本身，
        # 而非 worker 侧异常退出）。
        assert excinfo.type is asyncio.CancelledError
        assert task.cancelled(), "await 取消后任务应处于 CANCELLED 状态"
        # await 已取消，但 worker 不受影响：最终完成并写出结果
        for _ in range(100):
            if "value" in result_box:
                break
            await asyncio.sleep(0.05)
        assert result_box.get("value") == "worker-completed-after-await-cancel"


def _all_pools_shutdown(pools: list[ThreadPoolExecutor], timeout: float = 5.0) -> bool:
    """等待给定线程池全部进入 shutdown 状态（后台关闭线程可能异步执行）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(pool._shutdown for pool in pools):
            return True
        time.sleep(0.01)
    return False


class _RaceShutdownEvent(threading.Event):
    """D01-09 测试夹具：在 reload 的第二次 is_set 检查处注入一次并发 shutdown。

    reload_config/shutdown 只用到 `_shutdown_event` 的 `is_set`/`set`，故可继承
    threading.Event 并覆写 is_set，确定性复刻「检查通过后、swap 前并发停机」的 TOCTOU 时序。
    """

    def __init__(self, manager: ThreadPoolManager):
        super().__init__()
        self._manager = manager
        self.owner: int | None = None
        self._owner_checks = 0
        self.shutdown_thread: threading.Thread | None = None

    def is_set(self) -> bool:
        if self.owner is not None and threading.get_ident() == self.owner:
            self._owner_checks += 1
            if self._owner_checks == 2:
                self.shutdown_thread = threading.Thread(
                    target=self._manager.shutdown,
                    kwargs={"wait": False},
                )
                self.shutdown_thread.start()
                # 无锁实现下 shutdown 会在此窗口内完成置位+摘除；有锁实现下它阻塞在
                # _pool_lock，join 超时后由 reload 继续完成交换，随后 shutdown 再摘除新池。
                self.shutdown_thread.join(timeout=0.2)
                # 强制「检查已通过」：模拟竞态中 reload 仍看到未停机。
                return False
        return super().is_set()

    def real_is_set(self) -> bool:
        """绕过 owner 注入逻辑读取真实状态（供断言使用）。"""
        return super().is_set()


class TestThreadPoolManagerPoolLockInterleaving:
    """D01-09: reload_config 与 shutdown 的池引用交换/摘除必须互斥（无永久泄漏）。"""

    @patch("utils.thread_pool.ConfigHandler")
    def test_shutdown_between_recheck_and_swap_no_pool_leak(self, mock_ch):
        """re-check 通过后、swap 前并发 shutdown：新池不得写回已停机实例。"""
        mock_ch.get_max_io_workers.return_value = 2
        mock_ch.get_max_cpu_workers.return_value = 2
        ThreadPoolManager._reset_singleton()
        tpm = ThreadPoolManager()
        assert tpm._io_pool is not None
        assert tpm._cpu_pool is not None

        created: list[ThreadPoolExecutor] = [tpm._io_pool, tpm._cpu_pool]
        created_lock = threading.Lock()
        real_init = ThreadPoolExecutor.__init__

        def tracking_init(self, *args, **kwargs):
            real_init(self, *args, **kwargs)
            with created_lock:
                created.append(self)

        fake_event = _RaceShutdownEvent(tpm)
        tpm._shutdown_event = fake_event
        errors: list[BaseException] = []

        def do_reload():
            fake_event.owner = threading.get_ident()
            try:
                with patch.object(ThreadPoolExecutor, "__init__", tracking_init):
                    tpm.reload_config()
            except BaseException as exc:
                errors.append(exc)

        try:
            reload_thread = threading.Thread(target=do_reload)
            reload_thread.start()
            reload_thread.join(timeout=10)
            assert not reload_thread.is_alive(), "reload_config 未在超时内返回"
            assert not errors, errors

            shutdown_thread = fake_event.shutdown_thread
            assert shutdown_thread is not None, "未注入并发 shutdown"
            shutdown_thread.join(timeout=10)
            assert not shutdown_thread.is_alive(), "并发 shutdown 未在超时内返回"

            assert fake_event.real_is_set()
            assert tpm._io_pool is None
            assert tpm._cpu_pool is None
            assert _all_pools_shutdown(created), "存在未被 shutdown 的线程池（泄漏）"
        finally:
            tpm.shutdown(wait=False)
            ThreadPoolManager._reset_singleton()
            for pool in created:
                pool.shutdown(wait=False, cancel_futures=True)

    @patch("utils.thread_pool.ConfigHandler")
    def test_concurrent_reloads_do_not_lose_new_pools(self, mock_ch):
        """并发 reload 串行交换：被覆盖的中间池必须全部被关闭，不永久泄漏。"""
        mock_ch.get_max_io_workers.return_value = 3
        mock_ch.get_max_cpu_workers.return_value = 2
        ThreadPoolManager._reset_singleton()
        tpm = ThreadPoolManager()
        assert tpm._io_pool is not None
        assert tpm._cpu_pool is not None

        created: list[ThreadPoolExecutor] = [tpm._io_pool, tpm._cpu_pool]
        created_lock = threading.Lock()
        real_init = ThreadPoolExecutor.__init__

        def tracking_init(self, *args, **kwargs):
            real_init(self, *args, **kwargs)
            with created_lock:
                created.append(self)

        workers = 4
        barrier = threading.Barrier(workers)
        errors: list[BaseException] = []

        def do_reload():
            try:
                barrier.wait(timeout=10)
                tpm.reload_config()
            except BaseException as exc:
                errors.append(exc)

        try:
            with patch.object(ThreadPoolExecutor, "__init__", tracking_init):
                threads = [threading.Thread(target=do_reload) for _ in range(workers)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=10)

            assert all(not thread.is_alive() for thread in threads), "reload_config 未在超时内返回"
            assert not errors, errors
            assert len(created) == 2 + 2 * workers

            current = {id(tpm._io_pool), id(tpm._cpu_pool)}
            displaced = [pool for pool in created if id(pool) not in current]
            assert _all_pools_shutdown(displaced), "并发 reload 互相覆盖导致线程池泄漏"
        finally:
            tpm.shutdown(wait=False)
            ThreadPoolManager._reset_singleton()
            for pool in created:
                pool.shutdown(wait=False, cancel_futures=True)
