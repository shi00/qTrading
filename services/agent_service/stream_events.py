"""进程内会话流展示中心（F-02）：受治理流事件 → 会话级有界广播。

设计边界：

- **仅临时展示通道**：不落库、不参与执行/结算；持久事实仍以会话事件与会话快照为准。
- **跨线程安全**：生产者可来自 owner loop（主回合，直接在 UI 任务链内）或 DBOS loop
  （叶 Agent）；订阅者队列用线程锁保护、以 ``call_soon_threadsafe`` 唤醒，生产者
  永不阻塞（满队列丢旧保新，背压不拖慢推理）。
- **每订阅者独立有界**（默认 128）：慢消费者只丢自己的旧事件，不影响其他订阅者。
- ``CancelledError`` 一律原样传播（R2）。

不在本模块：持久化事件、UI 渲染、账本/执行状态。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, cast

from pydantic_ai.messages import (
    CompactionEndEvent,
    CompactionStartEvent,
    FinalResultEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelResponseOrigin,
    ModelResponseRejectedEvent,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
)
from pydantic_ai.output import is_output_tool_part
from pydantic_ai_harness.warn_on_cache_busts import CacheBustDetectedEvent, CacheNotEnabledEvent

__all__ = [
    "SESSION_STREAM_QUEUE_MAXSIZE",
    "SdkStreamProjector",
    "SessionStreamEvent",
    "SessionStreamEventKind",
    "SessionStreamHub",
    "SessionStreamSubscription",
    "build_sdk_event_stream_handler",
    "session_event_from_stream",
]

logger = logging.getLogger(__name__)

#: 公开展示事件类别（不含思考、工具参数、供应商载荷）。
SessionStreamEventKind = Literal[
    "text_delta",
    "thinking_summary",
    "tool_call",
    "tool_result",
    "compaction_start",
    "compaction_end",
    "finish",
    "reset",
]

_KNOWN_KINDS: Final[frozenset[str]] = frozenset(
    {
        "text_delta",
        "thinking_summary",
        "tool_call",
        "tool_result",
        "compaction_start",
        "compaction_end",
        "finish",
        "reset",
    }
)

#: 每订阅者有界深度（满即丢最旧；不承载语义，仅需有限）。
SESSION_STREAM_QUEUE_MAXSIZE: Final[int] = 128


@dataclass(frozen=True, slots=True)
class SessionStreamEvent:
    """会话级受治理展示事件（只含展示所需事实，不含思考/参数/供应商载荷）。

    ``sequence`` 由 :meth:`SessionStreamHub.publish` 按会话单调分配；``source``
    区分主回合与叶 Agent（UI 在未知新会话时只采纳主回合事件，避免误采纳其他
    会话的叶流）。``reset`` 表示同一请求步骤的新 attempt 取代旧 attempt，消费方
    应先清空该会话的临时文本，避免旧分片与新分片混排。
    """

    kind: SessionStreamEventKind
    sequence: int = 0
    text_delta: str | None = None
    tool_name: str | None = None
    #: 压缩事件：原因码 + 压缩前/后消息数与上下文大小（缺失为 None，不填 0 冒充已知）。
    compaction_reason: str | None = None
    #: 压缩处理器名（如 ``SlidingWindowCompaction``），仅 ``compaction_end`` 有值。
    compaction_handler: str | None = None
    messages_before: int | None = None
    messages_after: int | None = None
    tokens_before: int | None = None
    session_id: str | None = None
    execution_id: str | None = None
    node_id: str | None = None
    source: Literal["main_turn", "leaf"] | None = None


class SessionStreamSubscription:
    """单个订阅者的有界缓冲 + 跨线程唤醒（生产者不阻塞）。

    仅 ``get`` 在订阅者事件循环内执行；``offer`` 可来自任意线程，只做加锁追加与
    唤醒投递。``CancelledError`` 由 ``get`` 的 ``await`` 原样传播。
    """

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        maxsize: int,
        on_close: Callable[[SessionStreamSubscription], None] | None = None,
    ) -> None:
        self._loop = loop
        self._buffer: deque[SessionStreamEvent] = deque(maxlen=maxsize)
        self._lock = threading.Lock()
        self._waiter: asyncio.Future[None] | None = None
        self._closed = False
        self._on_close = on_close

    def offer(self, event: SessionStreamEvent) -> None:
        """追加事件（满队列自动丢最旧）并唤醒等待者，永不阻塞生产者。"""

        with self._lock:
            if self._closed:
                return
            self._buffer.append(event)
        self._wake()

    async def get(self) -> SessionStreamEvent | None:
        """取下一个事件；关闭且取尽返回 ``None``；取消原样传播（R2）。"""

        while True:
            with self._lock:
                if self._buffer:
                    return self._buffer.popleft()
                if self._closed:
                    return None
                waiter: asyncio.Future[None] = self._loop.create_future()
                self._waiter = waiter
            try:
                await waiter
            finally:
                with self._lock:
                    if self._waiter is waiter:
                        self._waiter = None

    def close(self) -> None:
        """关闭订阅（幂等）：从 Hub 注销并唤醒等待者，使其返回 ``None`` 干净结束。"""

        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._on_close is not None:
            self._on_close(self)
        self._wake()

    @property
    def closed(self) -> bool:
        return self._closed

    def _wake(self) -> None:
        loop = self._loop
        if loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._wake_waiter)
        except RuntimeError:
            # 订阅者循环已关闭：没有消费者，事件自然丢弃（不吞取消，不重试）。
            return

    def _wake_waiter(self) -> None:
        with self._lock:
            waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)


class SessionStreamHub:
    """按 ``session_id`` 分发的进程内流展示中心（``None`` 订阅 = 全会话）。

    ``publish`` 为同步非阻塞；每会话 ``sequence`` 单调递增，供消费方按序合并。
    ``close`` 关闭全部订阅（宿主关闭/测试隔离），不再接收新事件。
    """

    def __init__(self, *, queue_maxsize: int = SESSION_STREAM_QUEUE_MAXSIZE) -> None:
        if queue_maxsize < 1:
            raise ValueError("session stream queue_maxsize must be >= 1")
        self._queue_maxsize = queue_maxsize
        self._lock = threading.Lock()
        self._subscribers: dict[str | None, list[SessionStreamSubscription]] = {}
        self._sequences: dict[str, int] = {}
        self._closed = False

    def subscribe(self, session_id: str | None) -> SessionStreamSubscription:
        """登记订阅者（在订阅者事件循环内调用）；``None`` 表示全会话。"""

        subscription = SessionStreamSubscription(
            loop=asyncio.get_running_loop(),
            maxsize=self._queue_maxsize,
            on_close=self._forget,
        )
        with self._lock:
            hub_closed = self._closed
            if not hub_closed:
                self._subscribers.setdefault(session_id, []).append(subscription)
        if hub_closed:
            # 锁外关闭：close 会回调 _forget 再取同一把锁（不可重入）。
            subscription.close()
        return subscription

    def _forget(self, subscription: SessionStreamSubscription) -> None:
        """从注册表移除已关闭订阅（``close`` 回调；不重复触发 ``close``）。"""

        with self._lock:
            for key in list(self._subscribers):
                items = self._subscribers[key]
                if subscription in items:
                    items.remove(subscription)
                if not items:
                    del self._subscribers[key]

    def unsubscribe(self, subscription: SessionStreamSubscription) -> None:
        """移除并关闭订阅（幂等）。"""

        subscription.close()

    def publish(self, session_id: str, event: SessionStreamEvent) -> bool:
        """发布事件（同步非阻塞）；无订阅者/已关闭/非法事件返回 ``False``。"""

        if not isinstance(session_id, str) or not session_id:
            return False
        if event.kind not in _KNOWN_KINDS:
            return False
        with self._lock:
            if self._closed:
                return False
            sequence = self._sequences.get(session_id, 0) + 1
            self._sequences[session_id] = sequence
            targets = [
                subscription
                for subscription in (
                    *self._subscribers.get(session_id, ()),
                    *self._subscribers.get(None, ()),
                )
                if not subscription.closed
            ]
        if not targets:
            return False
        stored = replace(event, session_id=session_id, sequence=sequence)
        for subscription in targets:
            subscription.offer(stored)
        return True

    def close(self) -> None:
        """关闭中心与全部订阅（幂等）。"""

        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscriptions = [item for items in self._subscribers.values() for item in items]
            self._subscribers.clear()
        for subscription in subscriptions:
            subscription.close()


def _map_sdk_event(event: object) -> SessionStreamEvent | None:
    """SDK 流事件 → 展示事件；未列入展示面的事件一律不透出。"""

    if isinstance(event, ModelResponseRejectedEvent):
        # 响应被拒且不再重试（2.78.0 #15126）：清空本步骤已透出的旧分片，避免
        # 被拒内容残留在界面上冒充有效输出。
        return SessionStreamEvent(kind="reset")
    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
        content = event.part.content
        return SessionStreamEvent(kind="text_delta", text_delta=content) if content else None
    if isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
        delta = event.delta.content_delta
        return SessionStreamEvent(kind="text_delta", text_delta=delta) if delta else None
    if isinstance(event, PartStartEvent) and isinstance(event.part, ThinkingPart):
        content = event.part.content
        return SessionStreamEvent(kind="thinking_summary", text_delta=content) if content else None
    if isinstance(event, PartDeltaEvent) and isinstance(event.delta, ThinkingPartDelta):
        delta = event.delta.content_delta
        return SessionStreamEvent(kind="thinking_summary", text_delta=delta) if delta else None
    if isinstance(event, FunctionToolCallEvent):
        # 输出工具（``tool_kind='output'``，2.78.0 #14707）是成果提交而非用户可见
        # 工具调用：与普通工具彻底隔离，不进调用展示面。
        if is_output_tool_part(event.part):
            return None
        return SessionStreamEvent(kind="tool_call", tool_name=event.part.tool_name)
    if isinstance(event, FunctionToolResultEvent):
        part = event.part
        if is_output_tool_part(part):
            return None
        tool_name = getattr(part, "tool_name", None)
        return SessionStreamEvent(kind="tool_result", tool_name=tool_name if isinstance(tool_name, str) else None)
    if isinstance(event, CompactionStartEvent):
        return SessionStreamEvent(
            kind="compaction_start",
            compaction_reason=str(event.reason),
            messages_before=event.messages_before,
            tokens_before=event.tokens_before,
        )
    if isinstance(event, CompactionEndEvent):
        record = event.record
        return SessionStreamEvent(
            kind="compaction_end",
            compaction_reason=str(record.reason),
            messages_before=record.messages_before,
            messages_after=record.messages_after,
            tokens_before=event.tokens_before,
            compaction_handler=record.handler,
        )
    if isinstance(event, FinalResultEvent):
        return SessionStreamEvent(kind="finish")
    return None


class SdkStreamProjector:
    """SDK 流事件 → 展示事件（按 ``(run_id, run_step)`` 去重并标记 attempt 重置）。

    同一请求步骤的较新 attempt 取代旧 attempt：旧 attempt 的后续分片丢弃，
    新 attempt 首次出现时先产出 ``reset``，让消费方清空旧分片而不与新分片混排
    （``ModelResponseOrigin.supersedes`` 语义，2.77.0 #14402）。
    """

    def __init__(self) -> None:
        self._latest: dict[tuple[str, int], ModelResponseOrigin] = {}

    def project(self, event: object) -> tuple[SessionStreamEvent, ...]:
        """返回本次事件应透出的展示事件（可能为空、可能含前置 reset）。"""

        projected: list[SessionStreamEvent] = []
        origin = getattr(event, "origin", None)
        if isinstance(origin, ModelResponseOrigin):
            key = (origin.run_id, origin.run_step)
            prior = self._latest.get(key)
            if prior is not None and prior.supersedes(origin):
                return ()  # 被取代的旧 attempt：丢弃其任何后到分片
            if prior is not None and origin.supersedes(prior):
                projected.append(SessionStreamEvent(kind="reset"))
            self._latest[key] = origin
        mapped = _map_sdk_event(event)
        if mapped is not None:
            projected.append(mapped)
        return tuple(projected)


def _log_cache_health_event(event: object) -> None:
    """提示缓存健康事件落日志（ERR-05）：不裸打控制台、不进用户展示事件。

    ``WarnOnCacheBusts(warn=False)`` 只发结构化事件；此处在既有流通道消费并
    按项目日志级别记录（事件只带 provider/model/step/token 计数，R9）。
    """

    if isinstance(event, CacheBustDetectedEvent):
        logger.warning(
            "[PromptCache] cache hit collapsed at request %d (%s): read %d cached tokens of ~%d "
            "established (~%d re-sent uncached; provider=%s model=%s)",
            event.step,
            event.reason,
            event.cache_read_tokens,
            event.established_tokens,
            event.missed_tokens,
            event.provider_name,
            event.model_name,
        )
    elif isinstance(event, CacheNotEnabledEvent):
        logger.info(
            "[PromptCache] prompt caching not configured at request %d: %d input tokens uncached "
            "(provider=%s model=%s)",
            event.step,
            event.input_tokens,
            event.provider_name,
            event.model_name,
        )


def build_sdk_event_stream_handler(
    on_event: Callable[[SessionStreamEvent], object] | None = None,
) -> Callable[[Any, Any], Any]:
    """构造 pydantic-ai ``event_stream_handler``：逐事件投影后交消费方。

    回调只具观察语义：异常隔离（记录类型名后继续）；``CancelledError`` 照常传播
    （R2）；可等待返回值按背压 ``await``。``on_event`` 为 ``None`` 时仍消费整条流，
    只落缓存健康日志、不做投影（BUG-06b：无订阅者叶回合 / 非流式主回合的
    ``WarnOnCacheBusts`` 结构化事件不再无人消费而断档）。
    """

    projector = SdkStreamProjector() if on_event is not None else None

    async def _handler(_run_context: Any, stream: Any) -> None:
        async for event in stream:
            # 观察语义：日志/投影失败不得中断推理流，也不得吞掉用户可见事件
            # （CancelledError 照常传播，R2）。
            try:
                _log_cache_health_event(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[AgentStream] cache health logging failed: %s", type(exc).__name__)
            if projector is None or on_event is None:
                continue
            try:
                projected = projector.project(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[AgentStream] event projection failed: %s", type(exc).__name__)
                continue
            for mapped in projected:
                try:
                    outcome = on_event(mapped)
                    if inspect.isawaitable(outcome):
                        await outcome
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "[AgentStream] event callback failed (kind=%s): %s",
                        mapped.kind,
                        type(exc).__name__,
                    )

    return _handler


def session_event_from_stream(event: object) -> SessionStreamEvent | None:
    """叶 Agent 公开事件 → 会话展示事件（未知类别/空文本不伪造）。"""

    kind = getattr(event, "kind", None)
    if kind not in _KNOWN_KINDS:
        return None
    text = getattr(event, "text_delta", None)
    tool_name = getattr(event, "tool_name", None)
    reason = getattr(event, "compaction_reason", None)
    handler = getattr(event, "compaction_handler", None)
    messages_before = getattr(event, "messages_before", None)
    messages_after = getattr(event, "messages_after", None)
    tokens_before = getattr(event, "tokens_before", None)
    execution_id = getattr(event, "execution_id", None)
    node_id = getattr(event, "node_id", None)
    return SessionStreamEvent(
        kind=cast(SessionStreamEventKind, kind),
        text_delta=text if isinstance(text, str) else None,
        tool_name=tool_name if isinstance(tool_name, str) else None,
        compaction_reason=reason if isinstance(reason, str) else None,
        # BUG-04：处理器名决定 UI 是否展示重型压缩横幅（轻量清理静默），不得丢弃。
        compaction_handler=handler if isinstance(handler, str) else None,
        messages_before=messages_before
        if isinstance(messages_before, int) and not isinstance(messages_before, bool)
        else None,
        messages_after=messages_after
        if isinstance(messages_after, int) and not isinstance(messages_after, bool)
        else None,
        tokens_before=tokens_before if isinstance(tokens_before, int) and not isinstance(tokens_before, bool) else None,
        execution_id=execution_id if isinstance(execution_id, str) else None,
        node_id=node_id if isinstance(node_id, str) else None,
        source="leaf",
    )
