"""F-06 叶能力接线：冻结深度复核开关与压缩事件投影。"""

from __future__ import annotations

import json

from pydantic_ai.messages import (
    CompactionEndEvent,
    CompactionPart,
    CompactionRecord,
    CompactionStartEvent,
)

from services.agent_service import leaf_agent
from services.agent_service.leaf_agent import LeafStreamEvent
from services.agent_service.stream_events import session_event_from_stream


class TestFrozenDeepReview:
    def test_missing_key_is_disabled(self) -> None:
        payload = json.dumps({"schema_version": 1, "text": "问题"})

        assert leaf_agent._frozen_deep_review(payload) is False

    def test_explicit_true_is_enabled(self) -> None:
        payload = json.dumps({"schema_version": 1, "deep_review": True})

        assert leaf_agent._frozen_deep_review(payload) is True

    def test_shared_section_is_used_for_comparison_manifest(self) -> None:
        payload = json.dumps({"shared": {"deep_review": True}})

        assert leaf_agent._frozen_deep_review(payload) is True

    def test_non_bool_is_disabled(self) -> None:
        payload = json.dumps({"deep_review": "yes"})

        assert leaf_agent._frozen_deep_review(payload) is False

    def test_unreadable_payload_is_disabled(self) -> None:
        assert leaf_agent._frozen_deep_review("not-json") is False


class TestLeafCompactionEvents:
    def test_compaction_start_maps_reason_and_counts(self) -> None:
        event = CompactionStartEvent(
            reason="threshold",
            model_name="m",
            provider_name="p",
            messages_before=12,
            tokens_before=2048,
        )

        mapped = leaf_agent._leaf_stream_event(event, 3)

        assert mapped is not None
        assert mapped.kind == "compaction_start"
        assert mapped.compaction_reason == "threshold"
        assert mapped.messages_before == 12
        assert mapped.tokens_before == 2048

    def test_compaction_end_maps_record_facts(self) -> None:
        record = CompactionRecord(
            part=CompactionPart(content="摘要"),
            handler="summarizing",
            reason="context_overflow",
            model_name="m",
            provider_name="p",
            messages_before=9,
            messages_after=3,
            kept_from=1,
            part_message_index=0,
            part_index=0,
        )
        event = CompactionEndEvent(record=record, tokens_before=4096)

        mapped = leaf_agent._leaf_stream_event(event, 4)

        assert mapped is not None
        assert mapped.kind == "compaction_end"
        assert mapped.compaction_reason == "context_overflow"
        assert mapped.messages_before == 9
        assert mapped.tokens_before == 4096


def test_session_event_from_leaf_stream_keeps_compaction_facts() -> None:
    leaf_event = LeafStreamEvent(
        kind="compaction_start",
        sequence=1,
        compaction_reason="manual",
        messages_before=5,
        tokens_before=1024,
    )

    projected = session_event_from_stream(leaf_event)

    assert projected is not None
    assert projected.kind == "compaction_start"
    assert projected.compaction_reason == "manual"
    assert projected.messages_before == 5
    assert projected.tokens_before == 1024
    assert projected.source == "leaf"
