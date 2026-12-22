import asyncio
import inspect
import logging
import os
import threading
import time
from dataclasses import dataclass
from collections.abc import Callable
from typing import Any

from utils.error_classifier import log_classified
from utils.sanitizers import DataSanitizer
from utils.singleton_registry import mark_graceful_shutdown_completed

logger = logging.getLogger(__name__)

# D01-03：强退前排空日志队列的预算（秒）。root handler 上的 ``_QueueHandler.flush`` 为
# no-op，只遍历 root handler 无法保证已入队记录写盘；末尾补一次同步有界排空，预算封顶
# 以保证写盘卡死时退出仍能完成。
_FLUSH_LOG_DRAIN_TIMEOUT_S = 0.3


def flush_log_handlers() -> None:
    """同步排空并 flush 全部日志 handler，确保强退前的关键日志落盘（D01-10 / D01-03）。

    ``asyncio.CancelledError`` 处理分支不得含 ``await``（二次取消会跳过强退），
    因此强退前只能同步 flush。步骤：

    ① flush ``logging.root.handlers``（含 console 与 ``_QueueHandler``）；
    ② 调 ``flush_logging_bounded``：在 ``_FLUSH_LOG_DRAIN_TIMEOUT_S`` 预算内等队列
       ``unfinished_tasks`` 归零并 flush listener 侧文件 handler——否则
       ``logger.critical`` 仍在队列中即被 ``os._exit`` 强杀，死因日志丢失。

    队列/线程排空失败（超时、下游卡死、handler 已关闭）不阻断退出：只可能丢尾部日志。
    """
    for handler in logging.root.handlers:
        try:
            handler.flush()
        except (OSError, ValueError):
            pass
    from utils.logger import (
        flush_logging_bounded,
    )  # lazy-import: 仅退出/强退路径需要，避免关机模块加载期拉起日志配置链

    flush_logging_bounded(timeout_s=_FLUSH_LOG_DRAIN_TIMEOUT_S)


@dataclass
class StepResult:
    name: str
    critical: bool
    ok: bool
    timed_out: bool
    elapsed_ms: float
    error: str = ""


# 停机步骤定义：(步骤名, 方法名, 是否关键步骤, 默认超时秒数)
# 注意：_run_cleanup_steps 使用 effective_timeout = min(default_timeout, step_timeout_s)。
# 步骤 0~8（含 5b）的默认超时均 <= 6.0s，因此调用方传入的 step_timeout_s (如 35.0s) 实际仅对
# Step 8 (35.0s) 生效，步骤 0~7（含 5b）始终受各自定义的默认超时上限保护，无法被外部放宽。
_CLEANUP_STEPS = [
    ("Step 0", "_step0_cancel_tasks", True, 6.0),
    ("Step 1", "_step1_stop_services", True, 5.0),
    ("Step 2", "_step2_flush_db_writes", True, 2.0),
    # D02-F02：停止/收敛 worker（Step 3）与 dispose 异步 engine（Step 3b）拆分，
    # 使 Recorder 最终落账可在 engine 释放前完成（预算合计仍为原 Step 3 的 3.0s；
    # stop 仅设置取消信号为同步操作，engine dispose 保留原步 2.0s 余量）。
    ("Step 3", "_step3_stop_processor_workers", True, 1.0),
    # D1-03：所有权锁由独立连接持有会话级 advisory lock，不释放会使 Step 8 的
    # `pg_ctl stop -m smart` 一直等待该会话退出直至超时。释放点必须在所有落账
    # （Step 2 flush + 动态回调如 Recorder 最终落账）之后、异步 engine dispose 之前。
    ("Step 3a", "_step3a_release_ownership", False, 1.0),
    ("Step 3b", "_step3b_dispose_async_engine", True, 2.0),
    ("Step 4", "_step4_clear_toast", False, 1.0),
    ("Step 5", "_step5_unload_ai_model", True, 2.0),
    ("Step 5b", "_step5b_stop_sentiment_scorer", True, 2.0),
    ("Step 6", "_step6_shutdown_thread_pools", True, 2.0),
    ("Step 7", "_step7_close_database_managers", True, 1.0),
    ("Step 8", "_step8_stop_embedded_postgres", True, 35.0),
]

# B9: Step 8 停止 PG 的 wait_for 超时（秒）。取值依据：Step 8 默认 step 预算 35.0s，
# 留 5s margin 给 force_exit 看门狗；超时后放弃等待 stop_sync 线程（proc.wait 会自然完成），
# 避免阻塞整个 shutdown。30s 是平衡值——无限等待会卡死退出，立即 SIGKILL 需崩溃恢复。
_STEP8_PG_STOP_TIMEOUT_S = 30.0

# D03-001: Step 0 取消并 drain 在途 misfire 补跑任务的超时（秒）。补跑任务被取消后
# 通常在首个 await 立即退出；预算 0.5s 使 Step 0 子预算合计
# 0.5 + 1.5(registered) + 1.0(persist) + 2.5(join) = 5.5s < 6.0s 默认预算，保留 0.5s 抖动余量。
_STEP0_MISFIRE_DRAIN_TIMEOUT_S = 0.5


class ShutdownCoordinator:
    """
    Centralized shutdown state and cleanup logic.

    Separated from main.py to enable unit testing without Flet dependencies.
    Usage in main.py:
        coordinator = ShutdownCoordinator(page)
        coordinator.start_watchdog(10)
        await coordinator.do_cleanup()
    """

    def __init__(
        self,
        page=None,
        *,
        service_stop_delay: float = 0.5,
        force_exit_callback: Callable[[int], None] | None = None,
        watchdog_timeout_s: float = 25.0,
    ):
        self._page = page
        self._cleanup_started = False
        self._cleanup_done = False
        self._cleanup_running = False
        self._cleanup_success = False
        self._cleanup_task = None
        self._step_results: list[StepResult] = []
        self._watchdog_started = False
        self._watchdog_cancel_event: threading.Event | None = None
        self._service_stop_delay = service_stop_delay
        self._watchdog_timeout_s = watchdog_timeout_s
        self._force_exit = force_exit_callback or self._default_force_exit
        # D02-001：强制退出是终态动作，多入口（窗口关闭 / disconnect / upgrade /
        # watchdog）可能重叠触发；首次请求生效，避免重复强退与重复回调。
        self._force_exit_requested = False
        self._force_exit_lock = threading.Lock()
        # Phase 2A.1 Task 2A.1.9：注册的 fire-and-forget 任务（如启动期 auto probe），
        # 关机时先于 TaskManager 任务取消，避免资源泄漏
        self._registered_tasks: set[asyncio.Task] = set()
        # S3（D8）/D02-F02：动态清理回调注册点——在 Step 3（worker 收敛）后、
        # Step 3b（异步 engine dispose）前穿插执行，保证账本最终落账先于 engine 释放
        self._dynamic_cleanup_callbacks: list[tuple[str, Callable[[], Any], bool, float]] = []

    def register_cleanup_callback(
        self,
        name: str,
        callback: Callable[[], Any],
        *,
        critical: bool = True,
        timeout_s: float = 5.0,
    ) -> None:
        """注册动态清理步骤（S3 D8 / D02-F02）：在 Step 3 之后、Step 3b 之前穿插执行。

        callback 可为 sync 或 async callable；不动 _CLEANUP_STEPS 静态表
        （避免破坏索引断言）。注册顺序即执行顺序（worker 收敛 → Recorder.aclose），
        确保 Recorder 最终落账发生在异步 DB engine dispose 之前。
        """
        self._dynamic_cleanup_callbacks.append((name, callback, critical, timeout_s))

    def register_task(self, task: asyncio.Task) -> None:
        """Phase 2A.1 Task 2A.1.9：注册 fire-and-forget asyncio.Task 以便关机时取消。

        采用项目既有 ``_background_tasks: set + add_done_callback`` 模式（见
        market_data_service / task_manager / news_subscription_service）。
        已完成的任务通过 ``discard`` 自动从集合中移除，避免内存泄漏。
        """
        self._registered_tasks.add(task)
        task.add_done_callback(self._registered_tasks.discard)

    @staticmethod
    def _default_force_exit(code: int) -> None:
        import sys

        # D01-10：先 flush 已缓冲日志，再记录 critical 后补一次 flush，
        # 保证强退原因本身也落盘（此前 critical 之后不再 flush）。
        flush_log_handlers()
        logger.critical(
            "[Shutdown] Force-exiting process with code %s. Call stack and cleanup state have been logged above.",
            code,
        )
        flush_log_handlers()
        try:
            sys.exit(code)
        except SystemExit:
            os._exit(code)

    def force_exit(self, code: int) -> None:
        """公开入口：委托给构造时注入的 ``force_exit_callback`` 或默认实现。

        供 ``app/`` 层调用，避免跨模块访问 ``_force_exit`` 私有属性。

        D02-001：多入口（窗口关闭 / disconnect / upgrade / watchdog）可能同时或先后
        请求强制退出，此处按「首次请求生效」幂等化，避免重复强退与重复回调。
        清理是否成功由 ``cleanup_success`` 单独表达，不依赖本方法被重复调用。
        """
        with self._force_exit_lock:
            duplicate = self._force_exit_requested
            if not duplicate:
                self._force_exit_requested = True
        if duplicate:
            logger.info("[Shutdown] force_exit(%s) ignored: an exit was already requested.", code)
            return
        self._force_exit(code)

    @property
    def cleanup_done(self) -> bool:
        return self._cleanup_done

    @property
    def cleanup_success(self) -> bool:
        return self._cleanup_success

    @property
    def watchdog_started(self) -> bool:
        return self._watchdog_started

    @property
    def step_results(self) -> list[StepResult]:
        return self._step_results[:]

    def start_watchdog(self, timeout_s: float | None = None):
        if (
            self._watchdog_started
            and self._watchdog_cancel_event is not None
            and not self._watchdog_cancel_event.is_set()
        ):
            return
        effective_timeout = timeout_s if timeout_s is not None else self._watchdog_timeout_s
        self._watchdog_started = True
        self._watchdog_cancel_event = threading.Event()
        cancel_event = self._watchdog_cancel_event

        def _force_exit_thread():
            if cancel_event.wait(effective_timeout):
                logger.info("[Shutdown] Watchdog canceled before timeout.")
                return
            step_snapshot = list(self._step_results)
            step_summary = [
                f"{r.name}(ok={r.ok}, timed_out={r.timed_out}, elapsed={r.elapsed_ms:.0f}ms"
                f"{', error=' + r.error if r.error else ''})"
                for r in step_snapshot
            ]
            logger.error(
                "[Shutdown] Watchdog timeout (%ss) — forcing exit. "
                "cleanup_done=%s, "
                "cleanup_running=%s, "
                "step_results=%s",
                effective_timeout,
                self._cleanup_done,
                self._cleanup_running,
                step_summary,
            )
            # D02-001：经公开 force_exit 共享「首次请求生效」保护，避免与
            # disconnect / 窗口关闭路径重复强退。
            self.force_exit(1)

        threading.Thread(target=_force_exit_thread, daemon=True).start()
        logger.info("[Shutdown] Watchdog armed (%ss).", effective_timeout)

    def cancel_watchdog(self):
        if self._watchdog_cancel_event is not None:
            self._watchdog_cancel_event.set()
        self._watchdog_started = False
        self._watchdog_cancel_event = None

    async def do_cleanup(self, timeout_s: float = 60.0, step_timeout_s: float = 35.0) -> bool:
        """
        Core cleanup coroutine. Stops all background services, flushes DB writes, closes pools.

        Safety rules:
        - Never call singleton factories (e.g. DataProcessor()), only access Class._instance
        - No exit statements (sys.exit / os._exit), caller decides how to exit
        - Each step is independently wrapped; a critical failure is logged but does NOT
          skip remaining steps — resource-release steps (thread pools, AI model) always run
        - Returns False if any critical step failed, even if all steps were executed
        """
        if self._cleanup_done and self._cleanup_task is None:
            logger.info("[Shutdown] Cleanup already completed, skipping.")
            return self._cleanup_success

        if self._cleanup_task is None:
            self._cleanup_started = True
            self._cleanup_running = True
            logging.getLogger("asyncio").setLevel(logging.ERROR)
            logger.info(
                "[Shutdown] ========== Graceful Shutdown Initiated =========="
                " (timeout=%.1fs, step_timeout=%.1fs) ==========",
                timeout_s,
                step_timeout_s,
            )
            self._cleanup_task = asyncio.create_task(
                self._execute_cleanup(timeout_s=timeout_s, step_timeout_s=step_timeout_s)
            )
        else:
            logger.info("[Shutdown] Cleanup already running, joining existing cleanup task.")

        return await asyncio.shield(self._cleanup_task)

    async def _execute_cleanup(self, timeout_s: float, step_timeout_s: float) -> bool:
        try:
            self._step_results = await asyncio.wait_for(
                self._run_cleanup_steps(step_timeout_s=step_timeout_s, total_timeout_s=timeout_s),
                timeout=timeout_s,
            )
            critical_failures = [r for r in self._step_results if r.critical and not r.ok]
            self._cleanup_success = len(critical_failures) == 0
            if self._cleanup_success:
                logger.info("[Shutdown] ========== Shutdown Sequence Complete ==========")
                # B10: 仅成功路径标记。禁止放 finally——超时/异常/外部取消路径也执行 finally，
                # 会把非成功关机错误标记为"优雅完成"，导致 atexit 兜底被短路、资源清理不再执行。
                mark_graceful_shutdown_completed()
            else:
                failed_names = ", ".join(r.name for r in critical_failures)
                logger.error("[Shutdown] Shutdown completed with CRITICAL step failures: %s", failed_names)
            return self._cleanup_success
        except asyncio.CancelledError:
            self._cleanup_success = False
            logger.warning("[Shutdown] Cleanup was cancelled externally.")
            raise
        except TimeoutError:
            self._cleanup_success = False
            logger.error("[Shutdown] Cleanup timed out after %.1fs.", timeout_s)
            return False
        except Exception as ex:
            self._cleanup_success = False
            log_classified(
                logger,
                ex,
                "general",
                "[Shutdown] Cleanup failed unexpectedly (%s): %s",
                exc_info=True,
            )
            return False
        finally:
            self._cleanup_done = True
            self._cleanup_running = False
            self._cleanup_task = None
            # D01-04：仅在清理成功时撤销看门狗。失败/超时/取消路径同样会走本 finally，
            # 若一并撤销，则调用方随后的 force_exit 一旦被取消（Flet session 断开、
            # 任务取消）就再无兜底——进程僵尸驻留并继续占锁内嵌 PG。保留看门狗使
            # 「清理已失败」时仍有一条按预算到期的强杀路径。
            if self._cleanup_success:
                self.cancel_watchdog()
            # D01-03：收口到 flush_log_handlers——手写的 root handler flush 循环对
            # _QueueHandler 是 no-op，队列中尚未写盘的记录会随进程退出丢失。
            flush_log_handlers()

    async def _run_cleanup_steps(
        self, step_timeout_s: float = 2.0, total_timeout_s: float | None = None
    ) -> list[StepResult]:
        """按序执行清理步骤。

        ``total_timeout_s``（D01-03）为外层硬截止预算：非 None 时用单调时钟计算
        截止时间，每步（含动态回调）执行前检查剩余预算，耗尽即 ``break``，且每步
        有效超时被钳制到剩余预算，避免单步超时后仍按满额预算串行拖延、击穿调用方
        的 ``asyncio.wait_for(timeout=...)`` 硬上限。为 None 时行为保持原状
        （外部取消后收尾并 re-raise 的既有契约不变）。
        """
        results: list[StepResult] = []
        cancelled = False
        deadline = time.monotonic() + total_timeout_s if total_timeout_s is not None else None

        def _budget_left() -> float | None:
            """返回剩余总预算秒数；未设置总预算时返回 None。"""
            return None if deadline is None else deadline - time.monotonic()

        for step_def in _CLEANUP_STEPS:
            name, method_name, critical, default_timeout = step_def[0], step_def[1], step_def[2], step_def[3]
            # D01-03：总预算耗尽则立即结束循环，让外层 wait_for 及时抛出 TimeoutError
            remaining = _budget_left()
            if remaining is not None and remaining <= 0:
                break
            # S3（D8）/D02-F02：动态清理回调在 Step 3 后、Step 3b（engine dispose）前穿插执行
            # D1-03：穿插点绑定在 Step 3a（释放所有权锁）之前——回调（如 Recorder 最终落账）
            # 仍需持有业务库唯一所有权，释放后即不再允许新增写库。
            if method_name == "_step3a_release_ownership" and self._dynamic_cleanup_callbacks:
                for dyn_name, dyn_callback, dyn_critical, dyn_timeout in self._dynamic_cleanup_callbacks:
                    remaining = _budget_left()
                    if remaining is not None and remaining <= 0:
                        break
                    start_dyn = time.perf_counter()
                    dyn_effective_timeout = (
                        min(dyn_timeout, step_timeout_s)
                        if remaining is None
                        else min(dyn_timeout, step_timeout_s, remaining)
                    )

                    # S3（D8）：sync/async callable 统一适配为 awaitable step
                    # （_run_async_step 以 await asyncio.wait_for(step()) 执行，sync
                    # callable 直接传入会 TypeError；默认参数规避循环变量晚绑定）
                    async def dyn_step(_cb=dyn_callback):
                        result = _cb()
                        if inspect.isawaitable(result):
                            result = await result

                    try:
                        dyn_result = await self._run_async_step(
                            name=dyn_name,
                            step=dyn_step,
                            step_timeout_s=dyn_effective_timeout,
                            critical=dyn_critical,
                        )
                    except asyncio.CancelledError as dyn_cancel:
                        results.append(
                            StepResult(
                                name=dyn_name,
                                critical=dyn_critical,
                                ok=False,
                                timed_out=False,
                                elapsed_ms=(time.perf_counter() - start_dyn) * 1000,
                                error="cancelled",
                            )
                        )
                        cancelled = True
                        pending_cancel = dyn_cancel
                        continue
                    results.append(dyn_result)
                    if dyn_critical and not dyn_result.ok:
                        logger.error(
                            "[Shutdown] Critical dynamic step '%s' failed. Continuing remaining steps.",
                            dyn_name,
                        )
                # D01-03：动态回调耗尽总预算后，不再执行本轮静态步骤
                remaining = _budget_left()
                if remaining is not None and remaining <= 0:
                    break
            # Use the smaller of per-step default, caller-provided step_timeout_s and remaining budget
            remaining = _budget_left()
            if remaining is not None and remaining <= 0:
                break
            effective_timeout = (
                min(default_timeout, step_timeout_s)
                if remaining is None
                else min(default_timeout, step_timeout_s, remaining)
            )
            step_func = getattr(self, method_name)
            start = time.perf_counter()
            try:
                result = await self._run_async_step(
                    name=name,
                    step=step_func,
                    step_timeout_s=effective_timeout,
                    critical=critical,
                )
            except asyncio.CancelledError as orig_cancel:
                elapsed_ms = (time.perf_counter() - start) * 1000
                result = StepResult(
                    name=name,
                    critical=critical,
                    ok=False,
                    timed_out=False,
                    elapsed_ms=elapsed_ms,
                    error="cancelled",
                )
                cancelled = True
                # 保存原始 CancelledError 以保留取消发起者堆栈，便于关机调试
                pending_cancel = orig_cancel
            results.append(result)
            if critical and not result.ok:
                logger.error(
                    "[Shutdown] Critical step '%s' failed. Continuing remaining steps to release resources.",
                    name,
                )
        if cancelled:
            # 优先 re-raise 原始 CancelledError 保留上下文；fallback 新建（理论不触发）
            raise pending_cancel  # type: ignore[misc]  # pending_cancel 在 except 块赋值，静态分析无法推断
        return results

    async def _run_async_step(self, name: str, step, step_timeout_s: float, critical: bool) -> StepResult:
        start = time.perf_counter()
        try:
            await asyncio.wait_for(step(), timeout=step_timeout_s)
            elapsed_ms = (time.perf_counter() - start) * 1000
            logger.info("[Shutdown] %s done in %.1fms", name, elapsed_ms)
            return StepResult(
                name=name,
                critical=critical,
                ok=True,
                timed_out=False,
                elapsed_ms=elapsed_ms,
            )
        except asyncio.CancelledError:
            elapsed_ms = (time.perf_counter() - start) * 1000
            logger.warning("[Shutdown] %s cancelled", name)
            raise
        except TimeoutError as ex:
            elapsed_ms = (time.perf_counter() - start) * 1000
            logger.error("[Shutdown] %s timed out after %.1fs", name, step_timeout_s)
            return StepResult(
                name=name,
                critical=critical,
                ok=False,
                timed_out=True,
                elapsed_ms=elapsed_ms,
                error=DataSanitizer.sanitize_error(ex),
            )
        except Exception as ex:
            log_classified(
                logger,
                ex,
                "general",
                "[Shutdown] Shutdown step failed (likely shutdown-related) (%s: %s); step=%s",
                name,
                exc_info=True,
            )
            elapsed_ms = (time.perf_counter() - start) * 1000
            return StepResult(
                name=name,
                critical=critical,
                ok=False,
                timed_out=False,
                elapsed_ms=elapsed_ms,
                error=DataSanitizer.sanitize_error(ex),
            )

    async def _step0_cancel_tasks(self):
        logger.info("[Shutdown] Step 0: Cancelling managed tasks...")

        # D03-001: 业务准入必须先于取消快照关闭，顺序为
        # 停调度触发 → 取消并 drain misfire 补跑 → 关闭 TaskManager 准入 →
        # cancel/join 已接纳任务。否则 misfire 补跑可在取消快照之后 await 交易日历
        # 并 submit_task 启动新 runner，与 flush / dispose / 线程池 / PG 关闭交错。
        from utils.scheduler_service import SchedulerService  # lazy-import: 关机步骤按需加载

        if SchedulerService._instance is not None:
            logger.info("[Shutdown]   - Scheduler (stop triggers + drain misfire recovery)")
            await SchedulerService._instance.stop_async(drain_timeout=_STEP0_MISFIRE_DRAIN_TIMEOUT_S)

        # Phase 2A.1 Task 2A.1.9：先取消 ShutdownCoordinator 注册的 fire-and-forget
        # 任务（如启动期 auto probe），再取消 TaskManager 的任务。注册任务通常为
        # 网络 IO，先取消可释放连接池资源给后续 DB flush 步骤使用。
        if self._registered_tasks:
            pending = [t for t in self._registered_tasks if not t.done()]
            if pending:
                logger.info(
                    "[Shutdown]   - Cancelling %s registered task(s) (auto probe etc.)",
                    len(pending),
                )
                for task in pending:
                    task.cancel()
                # 用 asyncio.wait（而非 gather(return_exceptions=True)）等待 drain：
                # wait 不会重新抛出任务异常，符合"不传播 CancelledError 到 _step0"
                # 的需求，且不违反 R2（未用 except 吞没 CancelledError）。
                # CON-03: timeout 调谐为 1.5s，配合 TaskManager 的 2.5s join + 1.0s persist
                # 与 D03-001 misfire drain 0.5s，子超时之和 5.5s 严格小于 Step 0 的 6.0s
                # 默认预算，预留 0.5s 抖动余量。
                await asyncio.wait(pending, timeout=1.5)
            self._registered_tasks.clear()

        from services.task_manager import TaskManager  # lazy-import: 关机步骤按需加载，避免模块加载即拉起全栈

        if TaskManager._instance is not None:
            # D03-001: 在取消快照前关闭业务提交准入——此后 submit_task 一律返回 None
            # （不登记 unique_key 占位），已投递未 tick 的 _enqueue 在准入边界二次检查处
            # 释放本 owner 并拒绝启动 runner。最后状态持久化通道（_persist_task* /
            # flush_persistence）不受闸门影响，Step 2 仍可完成落账。
            TaskManager._instance.close_admission()
            # CON-03: TaskManager.cancel_all_running_async 默认使用校准后的 join_timeout=2.5, persist_timeout=1.0，
            # 配合 registered_tasks 的 1.5s 与 D03-001 misfire drain 的 0.5s，内部子超时之和
            # 5.5s < Step 0 的 6.0s 默认预算，预留 0.5s 抖动余量。此处无参调用以完全兼容存量零参数 mock。
            await TaskManager._instance.cancel_all_running_async()

    async def _step1_stop_services(self):
        logger.info("[Shutdown] Step 1: Stopping background services...")

        from data.domain_services.market_data_service import (
            MarketDataService,
        )  # lazy-import: 关机步骤按需加载，避免模块加载即拉起全栈
        from services.news_subscription_service import NewsSubscriptionService  # lazy-import: 同上
        from utils.scheduler_service import SchedulerService

        if SchedulerService._instance is not None:
            svc = SchedulerService._instance
            if hasattr(svc, "scheduler") and svc.scheduler.running:
                logger.info("[Shutdown]   - Scheduler")
                svc.stop()

        if NewsSubscriptionService._instance is not None:
            logger.info("[Shutdown]   - NewsSubscriptionService")
            await NewsSubscriptionService._instance.stop_async(drain_timeout=2.0)

        if MarketDataService._instance is not None:
            logger.info("[Shutdown]   - MarketDataService")
            await MarketDataService._instance.stop_async()

        if self._service_stop_delay > 0:
            await asyncio.sleep(self._service_stop_delay)

    async def _step2_flush_db_writes(self):
        logger.info("[Shutdown] Step 2: Flushing pending DB writes...")
        from services.task_manager import TaskManager  # lazy-import: 关机步骤按需加载，避免模块加载即拉起全栈

        if TaskManager._instance is None:
            logger.info("[Shutdown]   - TaskManager not initialized, skipping flush.")
            return

        try:
            await TaskManager._instance.flush_persistence(timeout_s=1.5)
            logger.info("[Shutdown]   - Task persistence flush completed.")
        except TimeoutError as e:
            # CON-10: 区分内部 1.5s 刷盘超时与 Step 2 整体 2.0s 预算超时，
            # 避免被外层 _run_async_step 误报为 "Step 2 timed out after 2.0s"。
            logger.warning(
                "[Shutdown] TaskManager.flush_persistence timed out (1.5s limit reached): %s",
                DataSanitizer.sanitize_error(e),
            )
            raise RuntimeError(f"Task persistence flush timed out (internal 1.5s limit): {e}") from e

    async def _step3_stop_processor_workers(self):
        """D02-F02：仅停止/收敛 DataProcessor worker，不在此阶段 dispose 异步 engine。"""
        logger.info("[Shutdown] Step 3: Stopping DataProcessor workers...")
        from data.data_processor import DataProcessor  # lazy-import: 关机步骤按需加载，避免模块加载即拉起全栈

        if DataProcessor._instance is not None:
            try:
                await DataProcessor._instance.stop()
            except Exception as e:
                # 保持原 DataProcessor.close 的错误隔离语义（仅记录，不阻断后续释放步骤）
                logger.error(
                    "[Shutdown]   - DataProcessor stop failed: %s",
                    DataSanitizer.sanitize_error(e),
                    exc_info=True,
                )
            else:
                logger.info("[Shutdown]   - DataProcessor workers stopped (engine disposal deferred to Step 3b).")
        else:
            logger.info("[Shutdown]   - DataProcessor not initialized, skipping.")

    async def _step3a_release_ownership(self):
        """D1-03：释放业务库唯一所有权锁（会话级 advisory lock）。

        该锁由独立单连接引擎持有；不释放会让 Step 8 的 ``pg_ctl stop -m smart`` 等待
        该会话退出直至超时。释放时机必须在所有落账（Step 2 + 动态回调）之后、
        异步 engine dispose 之前——释放后不得再有业务写库。

        直接读取 ``TaskManager._instance``，不调用单例工厂（关机路径不得因清理创建单例）。
        释放异常由 ``release_ownership_async`` 记录（进程退出时 PG 回收会话锁）；
        若确实未释放，Step 8 会以超时/失败独立暴露，不在此处重复判定关键失败。
        """
        logger.info("[Shutdown] Step 3a: Releasing business database ownership lock...")
        from services.task_manager import TaskManager  # lazy-import: 关机步骤按需加载

        instance = TaskManager._instance
        if instance is None:
            logger.info("[Shutdown]   - TaskManager not initialized, no ownership lock to release.")
            return
        await instance.release_ownership_async()
        logger.info("[Shutdown]   - Ownership lock released.")

    async def _step3b_dispose_async_engine(self):
        """D02-F02：在 Recorder 最终落账后释放异步 DB engine（不经 DataProcessor.close 合并）。"""
        logger.info("[Shutdown] Step 3b: Disposing async DB engine...")
        from data.data_processor import DataProcessor  # lazy-import: 关机步骤按需加载

        processor = DataProcessor._instance
        cache = processor.cache if processor is not None else None
        if cache is None:
            # D02-R03：启动早期错误页/onboarding 页期间 DataProcessor 可能尚未创建，
            # 但 CacheManager 已建异步 engine；兜底直接释放，避免 Step 8 停 PG 前连接残留。
            from data.cache.cache_manager import CacheManager  # lazy-import: 关机步骤按需加载

            cache = CacheManager._instance
        if cache is None:
            logger.info("[Shutdown]   - CacheManager not initialized, skipping engine disposal.")
            return
        # D02-R03：CacheManager.close 支持 dispose 异常后重试（_disposed 已置位但 engine 仍在时
        # 不会 early-return）；首次失败补试一次，仍失败则上报关键步骤失败，不静默吞掉泄漏。
        for attempt in (1, 2):
            try:
                await cache.close()
            except Exception as e:
                if attempt == 2:
                    logger.error(
                        "[Shutdown]   - Async DB engine disposal failed after retry: %s",
                        DataSanitizer.sanitize_error(e),
                        exc_info=True,
                    )
                    raise
                logger.warning(
                    "[Shutdown]   - Async DB engine disposal failed (attempt %d), retrying: %s",
                    attempt,
                    DataSanitizer.sanitize_error(e),
                )
            else:
                if attempt == 2:
                    logger.info("[Shutdown]   - Async DB engine disposed after retry.")
                else:
                    logger.info("[Shutdown]   - Async DB engine disposed.")
                return

    async def _step4_clear_toast(self):
        logger.info("[Shutdown] Step 4: Clearing Toast Manager...")
        page = self._page
        if page is None:
            logger.info("[Shutdown]   - Toast Manager not initialized, skipping.")
            return
        try:
            await page.toast.stop_all()
            logger.info("[Shutdown]   - Toast Manager stopped.")
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Shutdown]   - Toast Manager cleanup skipped (%s): %s",
                exc_info=True,
            )

    async def _step5_unload_ai_model(self):
        logger.info("[Shutdown] Step 5: Unloading AI model...")
        # 关机路径专用，不依赖 ThreadPoolManager（避免关机时与池关闭竞态）
        await asyncio.to_thread(self._step5_unload_ai_model_sync)

    def _step5_unload_ai_model_sync(self):
        from services.local_model_manager import (
            LocalModelManager,
        )  # lazy-import: 关机步骤按需加载，避免模块加载即拉起全栈

        if LocalModelManager._instance is not None and (
            LocalModelManager._instance._worker_ready
            or LocalModelManager._instance._model_path
            # D02-R01: 首次加载 spawn 后、ready/path 置位前被取消（Step 0/服务停止），
            # 取消 await 不会终止子进程；须按 _worker_proc 同口径清理（与 Step 5b 一致）。
            or LocalModelManager._instance._worker_proc is not None
        ):
            LocalModelManager._instance.unload_model(force=True)
            logger.info("[Shutdown]   - Llama.cpp model evicted (subprocess terminated).")
        else:
            logger.info("[Shutdown]   - AI model not loaded, skipping.")

    async def _step5b_stop_sentiment_scorer(self):
        logger.info("[Shutdown] Step 5b: Stopping news sentiment scoring subprocess...")
        # 关机路径专用，不依赖 ThreadPoolManager（避免关机时与池关闭竞态）
        await asyncio.to_thread(self._step5b_stop_sentiment_scorer_sync)

    def _step5b_stop_sentiment_scorer_sync(self):
        from services.news_sentiment_scorer import (
            NewsSentimentScorer,
        )  # lazy-import: 关机步骤按需加载，避免模块加载即拉起全栈

        inst = NewsSentimentScorer._instance
        if inst is None:
            logger.info("[Shutdown]   - News sentiment scorer not initialized, skipping.")
            return
        # 三条件守卫：_worker_proc 非 None 覆盖「worker 启动中关机」窗口——
        # proc.start() 后、ready 置位前 _worker_ready/_model_path 均为假值（对抗性检视 Q6）。
        if not (inst._worker_ready or inst._model_path or inst._worker_proc is not None):
            logger.info("[Shutdown]   - News sentiment scorer not loaded, skipping.")
            return
        inst.unload_model(force=True)
        logger.info("[Shutdown]   - News sentiment scoring subprocess terminated.")

    async def _step6_shutdown_thread_pools(self):
        logger.info("[Shutdown] Step 6: Shutting down Thread Pools...")
        # 关机路径专用，不依赖 ThreadPoolManager（避免关机时与池关闭竞态）
        await asyncio.to_thread(self._step6_shutdown_thread_pools_sync)

    def _step6_shutdown_thread_pools_sync(self):
        from utils.thread_pool import ThreadPoolManager

        # CON-04: 停机前先终止在途可取消 sidecar 命令（如用户备份中关闭应用），
        # 避免 subprocess 被进程退出强杀残留 .partial；restore 类不可取消命令不受影响。
        # 注：shutdown(wait=False) 不等待在途任务——运行中 subprocess 由本处提前 terminate
        # 让其自然结束，配合看门狗兜底；不引入 wait=True（会阻塞停机至多 3600s）。
        from services.embedded_pg_maintenance_service import (  # lazy-import: 关机步骤按需加载，避免模块加载即拉起全栈
            EmbeddedPgMaintenanceService,
        )

        if EmbeddedPgMaintenanceService._instance is not None:
            EmbeddedPgMaintenanceService._instance.request_cancel()

        if ThreadPoolManager._instance is not None:
            ThreadPoolManager._instance.shutdown(wait=False)
            logger.info("[Shutdown]   - Thread pools shut down.")
        else:
            logger.info("[Shutdown]   - Thread pools not initialized, skipping.")

    async def _step7_close_database_managers(self):
        """关闭 DataExplorerView 持有的共享同步 SQLAlchemy 引擎。

        DataExplorerQueryClient 使用类级别共享引擎，View 的 will_unmount 在应用退出时
        不会被触发，通过 close_all() 统一关闭共享引擎。

        E-1 决策：本步关闭的是 DataExplorerQueryClient 独立的同步 sa.Engine，
        与 Step 3 关闭的 CacheManager AsyncEngine 相互独立、无耦合。关闭顺序
        合理：Step 3 已先 dispose 异步引擎并置 DAO.engine=None（R5 守护），
        Step 4-6 无 DAO 操作，Step 7 才关闭同步引擎，Step 8 最后停止 PG 进程。
        """
        logger.info("[Shutdown] Step 7: Closing DataExplorerQueryClient shared engine...")
        # 关机路径专用，不依赖 ThreadPoolManager（避免关机时与池关闭竞态）
        await asyncio.to_thread(self._step7_close_database_managers_sync)

    def _step7_close_database_managers_sync(self):
        # lazy import to avoid circular dependency
        from data.persistence.data_explorer_query_client import (
            DataExplorerQueryClient,
        )  # lazy-import: 打破循环依赖 + 关机步骤按需加载

        DataExplorerQueryClient.close_all()
        logger.info("[Shutdown]   - DataExplorerQueryClient shared engine closed.")

    async def _step8_stop_embedded_postgres(self) -> None:
        """停止 EmbeddedPostgresService（如已启动）。Phase 2 §3.5。

        - 未注册或未初始化：无操作
        - 已启动：通过 asyncio.to_thread 包装同步 stop_sync，避免阻塞事件循环
        - H1: asyncio.to_thread 内的 stop_sync 无法响应取消（线程不可强制终止），
          使用 asyncio.wait_for(timeout=30.0) 兜底，超时后放弃等待线程（leaked
          thread 会在 proc.wait 完成后自然退出），避免 Step 8 阻塞整个 shutdown
        - D02-F03: 超时/异常经 DataSanitizer 脱敏记录后重新抛出，由 _run_async_step
          聚合为 StepResult(ok=False, timed_out 真实)，避免关键失败被误判为成功；
          其余清理步骤仍继续执行（_run_cleanup_steps 的错误隔离语义不变）

        R2 红线：CancelledError 是 BaseException 子类，不被 `except Exception` 捕获，
        自然传播至 _run_async_step → do_cleanup，配合优雅停机。
        """
        from data.persistence.embedded_postgres.service import (
            EmbeddedPostgresService,
        )  # lazy-import: 关机步骤按需加载，避免模块加载即拉起全栈

        try:
            service = EmbeddedPostgresService.get_instance()
        except RuntimeError:
            # 单例未注册（external 模式或从未启动）— 无操作
            return
        try:
            # H1: _STEP8_PG_STOP_TIMEOUT_S(30s) < Step 8 default 35s，留 5s margin 给 force_exit
            await asyncio.wait_for(asyncio.to_thread(service.stop_sync), timeout=_STEP8_PG_STOP_TIMEOUT_S)
            logger.info("[Shutdown] Step 8: EmbeddedPostgresService stopped.")
        except TimeoutError:
            # 线程仍在后台运行（stop_sync 中的 proc.wait 会完成），放弃等待。
            # B9 可观测性：日志补充超时常量来源 + 频繁出现时的定位提示（PG checkpoint 慢）。
            logger.warning(
                "[Shutdown] Step 8: stop_sync timed out after %.1fs "
                "(timeout constant _STEP8_PG_STOP_TIMEOUT_S); abandoning thread. "
                "If this recurs frequently, investigate slow PG checkpoint/stop: "
                "check wal_keep_size, max_wal_size, and active connections.",
                _STEP8_PG_STOP_TIMEOUT_S,
            )
            # D02-F03: 重新抛出，交由 _run_async_step 记录 timed_out=True 与关键失败状态
            raise
        except Exception as e:
            logger.error(
                "[Shutdown] Step 8 stop embedded postgres failed: %s",
                DataSanitizer.sanitize_error(e),
                exc_info=True,
            )
            # D02-F03: 重新抛出，交由 _run_async_step 聚合为 ok=False（不吞没关键失败）
            raise
