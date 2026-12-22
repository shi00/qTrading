"""异步工具函数 — 封装 asyncio.gather 的 R2 合规变体。

项目规则 R2 要求 CancelledError 必须传播，但 asyncio.gather(return_exceptions=True)
会将 CancelledError 当作普通返回值吞没。本模块提供两种语义的封装：

1. gather_return_exceptions_propagating_cancel — 业务并发用
   普通异常保留在结果列表中，CancelledError 立即重新抛出。

2. gather_for_shutdown_cleanup — 关机清理用
   CancelledError 视为预期结果（已取消的任务），不重新抛出；
   普通异常记录 warning 日志，不抛出，避免打断清理流程。

3. await_cancel_aware — 长 await 的协作式取消竞速（详见函数 docstring）
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

# 协作式取消的轮询间隔（秒）：0.25s 足够让「长 await（限速 sleep / 线程池网络调用）」
# 在当前编排层被及时打断，满足项目「每 2s 检查 cancel_event」硬约束。
_CANCEL_POLL_INTERVAL_SECONDS = 0.25

# ``await_cancel_aware(..., raise_on_cancel=False)`` 的取消哨兵：调用方据此区分
# 「协作停止」与真实返回值（含 None），不伪造 CancelledError（见 data-sync.md C18）。
CANCEL_SENTINEL = object()


async def gather_return_exceptions_propagating_cancel(*coros: Awaitable[Any]) -> list[Any]:
    """asyncio.gather(return_exceptions=True) 的 R2 合规封装。

    与原生 gather(return_exceptions=True) 行为一致，但会检查返回值中
    是否包含 CancelledError，如果有则立即重新抛出，确保关机信号不被吞没。

    用法:
        results = await gather_return_exceptions_propagating_cancel(task1, task2)
        # results 中不会包含 CancelledError（已被重新抛出）
        # 普通异常仍保留在结果列表中，需调用方检查 isinstance(x, Exception)
    """
    results = await asyncio.gather(*coros, return_exceptions=True)
    for r in results:
        if isinstance(r, asyncio.CancelledError):
            raise r
    return results


async def gather_for_shutdown_cleanup(*coros: Awaitable[Any]) -> list[Any]:
    """关机清理场景专用的 gather 封装。

    CancelledError 不重新抛出（已取消的任务返回 CancelledError 是预期行为），
    普通异常记录 warning 日志但不抛出，避免打断关机清理流程。

    用法:
        results = await gather_for_shutdown_cleanup(task1, task2)
        # results 中可能包含 CancelledError 和普通异常
    """
    results = await asyncio.gather(*coros, return_exceptions=True)
    for r in results:
        if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
            # R9: 清理任务的异常可能来自 DB / HTTP 调用，其消息可能含凭证或 URL 参数，
            # 必须先经 DataSanitizer 脱敏再写日志。
            logger.warning(
                "[ShutdownCleanup] Task failed during cleanup: %s",
                DataSanitizer.sanitize_error(r),
            )
    return results


async def await_cancel_aware(
    awaitable: Awaitable[Any],
    cancel_check: Callable[[], bool],
    *,
    raise_on_cancel: bool = True,
) -> Any:
    """将 awaitable 与取消轮询竞速，使 cancel_event flag 协作式取消能打断长 await。

    ``run_in_executor`` / 限速 sleep 等长 await 期间仅靠 await 前后的 is_cancelled()
    检查无法及时中断，取消响应可能超过 2s 红线（项目硬约束「check cancel_event
    every 2s」）。本辅助以 ``_CANCEL_POLL_INTERVAL_SECONDS`` 轮询 ``cancel_check``；
    未取消则无限等待底层任务，不施加固定时长上限（超时语义由调用方自行决定）。

    取消语义（data-sync.md C18 两条通道不得混淆）：
    - ``raise_on_cancel=True``（默认）：命中取消即 cancel 内层任务并 raise
      ``CancelledError``——调用方语义是「真实取消异常」。
    - ``raise_on_cancel=False``：命中取消即 cancel 内层任务并返回 ``CANCEL_SENTINEL``
      ——调用方语义是「协作结果取消」，自行把 ``SyncResult.status`` 置 cancelled，
      不得伪造 ``CancelledError``。

    注：取消作用于事件循环层；底层 ``run_in_executor`` 线程无法被外部中断，仍按其
    自身的出站超时排空（参见 ``AkshareConceptClient`` 的请求超时），不影响 ≤2s 的
    编排层取消响应。
    """
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=_CANCEL_POLL_INTERVAL_SECONDS)
            if task in done:
                return task.result()
            if cancel_check():
                task.cancel()
                if raise_on_cancel:
                    raise asyncio.CancelledError()
                return CANCEL_SENTINEL
    finally:
        if not task.done():
            # 命中取消时内层任务已被上方 cancel() 取消，其 CancelledError 属预期收尾。
            # 用 ``asyncio.wait`` 而非 ``await task``：既不传播内层 CancelledError，
            # 也不会吞掉外层自身的取消（R2），并避免 "Task was destroyed but it is
            # pending"。内层若在取消窗口内以异常完成，其异常按 asyncio 默认语义
            # （"Task exception was never retrieved"）在回收时暴露，不被静默丢弃。
            task.cancel()
            await asyncio.wait({task})
