"""F-02 会话流展示中心与 SDK 流事件投影单测。

覆盖：

- Hub：按会话/全会话分发、每订阅者有界丢旧保新、关闭干净结束、取消原样传播；
- 投影：公开事件映射（文本/工具/终止）、被取代 attempt 丢弃、新 attempt 先发 reset；
- 回调：可等待回调按背压 await、回调异常隔离、``CancelledError`` 传播（R2）。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic_ai.messages import (
    FinalResultEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelRequestAttempt,
    ModelResponse,
    ModelResponseOrigin,
    ModelResponseRejectedEvent,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ToolCallPart,
    ToolReturnPart,
)

from services.agent_service.stream_events import (
    SdkStreamProjector,
    SessionStreamEvent,
    SessionStreamHub,
    build_sdk_event_stream_handler,
    session_event_from_stream,
)


def _text_delta(text: str, *, origin: ModelResponseOrigin | None = None) -> PartDeltaEvent:
    return PartDeltaEvent(index=0, delta=TextPartDelta(content_delta=text), origin=origin)


async def _collect(subscription: Any, count: int) -> list[SessionStreamEvent]:
    events: list[SessionStreamEvent] = []
    for _ in range(count):
        event = await asyncio.wait_for(subscription.get(), timeout=0.2)
        assert event is not None
        events.append(event)
    return events


class TestSessionStreamHub:
    async def test_publish_delivers_to_session_and_wildcard(self) -> None:
        hub = SessionStreamHub()
        specific = hub.subscribe("s-1")
        wildcard = hub.subscribe(None)
        other = hub.subscribe("s-2")

        assert hub.publish("s-1", SessionStreamEvent(kind="text_delta", text_delta="你")) is True

        specific_events = await _collect(specific, 1)
        wildcard_events = await _collect(wildcard, 1)
        assert [event.text_delta for event in specific_events] == ["你"]
        assert [event.text_delta for event in wildcard_events] == ["你"]
        assert specific_events[0].session_id == "s-1"
        assert specific_events[0].sequence == 1
        # 其他会话订阅者不受影响：等待超时后任务被取消。
        pending = asyncio.create_task(other.get())
        with pytest.raises(TimeoutError) as exc_info:
            await asyncio.wait_for(pending, timeout=0.05)
        assert isinstance(exc_info.value, TimeoutError)
        assert pending.cancelled()

    async def test_bounded_queue_drops_oldest_keeps_newest(self) -> None:
        hub = SessionStreamHub(queue_maxsize=3)
        subscription = hub.subscribe("s-1")
        for index in range(5):
            hub.publish("s-1", SessionStreamEvent(kind="text_delta", text_delta=str(index)))

        events = await _collect(subscription, 3)
        assert [event.text_delta for event in events] == ["2", "3", "4"]
        assert [event.sequence for event in events] == [3, 4, 5]

    async def test_close_returns_none_and_stops_delivery(self) -> None:
        hub = SessionStreamHub()
        subscription = hub.subscribe("s-1")
        hub.publish("s-1", SessionStreamEvent(kind="text_delta", text_delta="a"))
        assert (await asyncio.wait_for(subscription.get(), timeout=0.2)).text_delta == "a"

        subscription.close()
        assert await asyncio.wait_for(subscription.get(), timeout=0.2) is None
        assert hub.publish("s-1", SessionStreamEvent(kind="text_delta", text_delta="b")) is False

    async def test_hub_close_ends_all_subscriptions(self) -> None:
        hub = SessionStreamHub()
        subscription = hub.subscribe(None)
        hub.close()

        assert await asyncio.wait_for(subscription.get(), timeout=0.2) is None
        assert hub.publish("s-1", SessionStreamEvent(kind="text_delta", text_delta="x")) is False

    async def test_get_propagates_cancellation(self) -> None:
        hub = SessionStreamHub()
        subscription = hub.subscribe("s-1")
        task = asyncio.create_task(subscription.get())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()


class TestSdkStreamProjector:
    def test_maps_public_events_only(self) -> None:
        projector = SdkStreamProjector()

        mapped = [
            *projector.project(PartStartEvent(index=0, part=TextPart(content="首片"))),
            *projector.project(_text_delta("续写")),
            *projector.project(FunctionToolCallEvent(ToolCallPart(tool_name="web_search"))),
            *projector.project(FinalResultEvent(tool_name=None, tool_call_id=None)),
        ]

        assert [event.kind for event in mapped] == ["text_delta", "text_delta", "tool_call", "finish"]
        assert [event.text_delta for event in mapped if event.kind == "text_delta"] == ["首片", "续写"]
        assert mapped[2].tool_name == "web_search"

    def test_superseded_attempt_is_dropped(self) -> None:
        projector = SdkStreamProjector()
        new = ModelResponseOrigin(run_id="run-1", run_step=0, attempt=2)
        old = ModelResponseOrigin(run_id="run-1", run_step=0, attempt=1)

        assert [event.kind for event in projector.project(_text_delta("新", origin=new))] == ["text_delta"]
        # 旧 attempt 的后到分片必须丢弃，且不得产生错误 reset。
        assert projector.project(_text_delta("旧", origin=old)) == ()

    def test_newer_attempt_emits_reset_before_new_text(self) -> None:
        projector = SdkStreamProjector()
        old = ModelResponseOrigin(run_id="run-1", run_step=0, attempt=1)
        new = ModelResponseOrigin(run_id="run-1", run_step=0, attempt=2)

        assert [event.kind for event in projector.project(_text_delta("旧", origin=old))] == ["text_delta"]
        mapped = projector.project(_text_delta("新", origin=new))
        assert [event.kind for event in mapped] == ["reset", "text_delta"]
        assert mapped[1].text_delta == "新"

    def test_attempt_tracking_is_scoped_per_request_step(self) -> None:
        projector = SdkStreamProjector()
        step0 = ModelResponseOrigin(run_id="run-1", run_step=0, attempt=1)
        step1 = ModelResponseOrigin(run_id="run-1", run_step=1, attempt=1)

        assert [event.kind for event in projector.project(_text_delta("步骤0", origin=step0))] == ["text_delta"]
        # 新步骤不是对旧步骤的取代：不产生 reset。
        assert [event.kind for event in projector.project(_text_delta("步骤1", origin=step1))] == ["text_delta"]

    def test_rejected_response_emits_reset(self) -> None:
        """2.78.0 #15126：被拒响应不再重试时必须清空本步骤已透出的旧分片。"""

        projector = SdkStreamProjector()
        rejected = ModelResponseRejectedEvent(
            response=ModelResponse(parts=[]),
            reason=ModelRequestAttempt(
                model_name="m-1",
                outcome="rejected",
                timestamp=datetime.now(UTC),
                duration=timedelta(seconds=1),
            ),
            run_step=0,
            attempt=1,
        )

        assert [event.kind for event in projector.project(rejected)] == ["reset"]

    def test_output_tool_parts_are_not_exposed_as_tool_calls(self) -> None:
        """2.78.0 #14707：输出工具（成果提交）与普通工具彻底隔离（按 tool_kind 判定）。"""

        projector = SdkStreamProjector()

        assert projector.project(FunctionToolCallEvent(ToolCallPart(tool_name="final_result"))) == ()
        assert [
            event.kind for event in projector.project(FunctionToolCallEvent(ToolCallPart(tool_name="web_search")))
        ] == ["tool_call"]
        assert projector.project(FunctionToolCallEvent(ToolCallPart(tool_name="leaf_report", tool_kind="output"))) == ()
        # 结果帧同规则隔离：输出工具的返回不是用户可见的工具结果。
        assert (
            projector.project(
                FunctionToolResultEvent(part=ToolReturnPart(tool_name="leaf_report", content="ok", tool_kind="output"))
            )
            == ()
        )
        visible = projector.project(FunctionToolResultEvent(part=ToolReturnPart(tool_name="web_search", content="ok")))
        assert [event.kind for event in visible] == ["tool_result"]
        assert visible[0].tool_name == "web_search"


class TestStreamEventHandler:
    async def test_handler_awaits_callback_and_exposes_events(self) -> None:
        seen: list[str] = []

        async def _sink(event: SessionStreamEvent) -> None:
            await asyncio.sleep(0)
            seen.append(event.kind)

        async def _stream() -> Any:
            yield PartStartEvent(index=0, part=TextPart(content="a"))
            yield FinalResultEvent(tool_name=None, tool_call_id=None)

        handler = build_sdk_event_stream_handler(_sink)
        await handler(None, _stream())

        assert seen == ["text_delta", "finish"]

    async def test_handler_isolates_callback_failure(self) -> None:
        seen: list[str] = []

        def _sink(event: SessionStreamEvent) -> None:
            seen.append(event.kind)
            if event.kind == "tool_call":
                raise RuntimeError("observer failed")

        async def _stream() -> Any:
            yield FunctionToolCallEvent(ToolCallPart(tool_name="web_search"))
            yield FinalResultEvent(tool_name=None, tool_call_id=None)

        handler = build_sdk_event_stream_handler(_sink)
        await handler(None, _stream())

        assert seen == ["tool_call", "finish"]

    async def test_handler_propagates_cancellation(self) -> None:
        seen: list[str] = []

        def _cancel(_event: SessionStreamEvent) -> None:
            seen.append("cancelled")
            raise asyncio.CancelledError()

        async def _stream() -> Any:
            yield FinalResultEvent(tool_name=None, tool_call_id=None)

        handler = build_sdk_event_stream_handler(_cancel)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await handler(None, _stream())
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert seen == ["cancelled"]

    async def test_handler_logs_cache_health_without_user_surface(self, caplog: pytest.LogCaptureFixture) -> None:
        """ERR-05：缓存命中崩塌落日志，不进入用户展示事件（不裸打控制台）。"""
        from pydantic_ai_harness.warn_on_cache_busts import CacheBustDetectedEvent

        seen: list[SessionStreamEvent] = []

        async def _stream() -> Any:
            yield CacheBustDetectedEvent(
                step=2,
                reason="unexpected",
                established_tokens=4000,
                cache_read_tokens=0,
                missed_tokens=4000,
                earlier_run=False,
                idle_seconds=5.0,
                retention_seconds=300.0,
                provider_name="openai",
                model_name="gpt-4o",
            )

        handler = build_sdk_event_stream_handler(seen.append)
        with caplog.at_level(logging.WARNING):
            await handler(None, _stream())

        assert seen == []  # 不进入用户展示面
        assert any("cache hit collapsed" in record.getMessage() for record in caplog.records)

    async def test_handler_logs_cache_not_enabled(self, caplog: pytest.LogCaptureFixture) -> None:
        """ERR-05：未配置缓存的提示也只在日志侧记录（INFO），不进用户展示面。"""

        from pydantic_ai_harness.warn_on_cache_busts import CacheNotEnabledEvent

        seen: list[SessionStreamEvent] = []

        async def _stream() -> Any:
            yield CacheNotEnabledEvent(step=1, input_tokens=3000, provider_name="openai", model_name="gpt-4o")

        handler = build_sdk_event_stream_handler(seen.append)
        with caplog.at_level(logging.INFO):
            await handler(None, _stream())

        assert seen == []
        assert any("prompt caching not configured" in record.getMessage() for record in caplog.records)

    async def test_handler_isolates_cache_health_logging_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """观察语义：缓存健康日志自身失败不得中断流（N4）。"""

        import services.agent_service.stream_events as stream_events

        def _boom(_event: object) -> None:
            raise RuntimeError("log failed")

        monkeypatch.setattr(stream_events, "_log_cache_health_event", _boom)
        seen: list[str] = []

        async def _stream() -> Any:
            yield FinalResultEvent(tool_name=None, tool_call_id=None)

        handler = build_sdk_event_stream_handler(lambda event: seen.append(event.kind))
        await handler(None, _stream())

        assert seen == ["finish"]


def test_session_event_from_stream_carries_leaf_routing() -> None:
    event = session_event_from_stream(
        type(
            "LeafEvent",
            (),
            {
                "kind": "text_delta",
                "text_delta": "叶分片",
                "tool_name": None,
                "execution_id": "execution-1",
                "node_id": "node-1",
            },
        )()
    )

    assert event is not None
    assert event.kind == "text_delta"
    assert event.text_delta == "叶分片"
    assert event.execution_id == "execution-1"
    assert event.node_id == "node-1"
    assert event.source == "leaf"


def test_session_event_from_stream_carries_compaction_handler() -> None:
    """BUG-04：处理器名必须透传，UI 才能区分轻量清理与重型压缩。"""

    event = session_event_from_stream(
        type(
            "LeafEvent",
            (),
            {
                "kind": "compaction_end",
                "compaction_reason": "threshold",
                "compaction_handler": "deduplicate_file_reads",
                "messages_before": 8,
                "messages_after": 6,
                "execution_id": "execution-1",
                "node_id": "node-1",
            },
        )()
    )

    assert event is not None
    assert event.kind == "compaction_end"
    assert event.compaction_handler == "deduplicate_file_reads"
    assert event.messages_before == 8
    assert event.messages_after == 6
    # 缺失处理器名保持 None（R21：不填业务上合法的默认值）。
    missing = session_event_from_stream(
        type("LeafEvent", (), {"kind": "compaction_end", "compaction_reason": "threshold"})()
    )
    assert missing is not None
    assert missing.compaction_handler is None


def test_handler_without_subscriber_still_logs_cache_health(caplog: pytest.LogCaptureFixture) -> None:
    """BUG-06b：无订阅者（无 on_event）时处理器仍消费流，缓存崩塌可观测不断档。"""

    import logging

    from pydantic_ai_harness.warn_on_cache_busts import CacheBustDetectedEvent

    event = CacheBustDetectedEvent(
        step=2,
        reason="unexpected",
        established_tokens=9000,
        cache_read_tokens=100,
        missed_tokens=8900,
        earlier_run=False,
        idle_seconds=5.0,
        retention_seconds=300.0,
        provider_name="anthropic",
        model_name="claude-sonnet-4-5",
    )

    async def _stream() -> Any:
        yield event

    handler = build_sdk_event_stream_handler()

    with caplog.at_level(logging.WARNING, logger="services.agent_service.stream_events"):
        asyncio.run(handler(None, _stream()))

    assert any(
        "[PromptCache]" in record.getMessage() and "cache hit collapsed" in record.getMessage()
        for record in caplog.records
    )
