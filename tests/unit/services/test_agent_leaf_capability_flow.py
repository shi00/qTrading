"""F-06 叶能力接线：冻结深度复核开关与压缩事件投影。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.messages import (
    CompactionEndEvent,
    CompactionPart,
    CompactionRecord,
    CompactionStartEvent,
    PartDeltaEvent,
    PartStartEvent,
    ThinkingPart,
    ThinkingPartDelta,
)

from core.agent_types import AgentValidationError, SkillVersionRef, stable_id
from services.agent_service import leaf_agent, stream_events
from services.agent_service.leaf_agent import LeafStreamEvent
from services.agent_service.skills import (
    VERSION_MANIFEST_FILENAME,
    ManagedSkillStore,
    SkillFileEntry,
    content_digest_of_files,
)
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
    async def _collect(self, event: object) -> list[LeafStreamEvent]:
        seen: list[leaf_agent.LeafStreamEvent] = []
        handler = leaf_agent._event_stream_handler(
            seen.append,
            session_id="session-1",
            execution_id="execution-1",
            node_id="n1",
        )

        async def _stream() -> Any:
            yield event

        await handler(None, _stream())
        return seen

    def test_compaction_start_maps_reason_and_counts(self) -> None:
        event = CompactionStartEvent(
            reason="threshold",
            model_name="m",
            provider_name="p",
            messages_before=12,
            tokens_before=2048,
        )

        mapped = asyncio.run(self._collect(event))

        assert len(mapped) == 1
        assert mapped[0].kind == "compaction_start"
        assert mapped[0].compaction_reason == "threshold"
        assert mapped[0].messages_before == 12
        assert mapped[0].tokens_before == 2048
        assert mapped[0].session_id == "session-1"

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

        mapped = asyncio.run(self._collect(event))

        assert len(mapped) == 1
        assert mapped[0].kind == "compaction_end"
        assert mapped[0].compaction_reason == "context_overflow"
        assert mapped[0].messages_before == 9
        assert mapped[0].messages_after == 3
        assert mapped[0].tokens_before == 4096
        assert mapped[0].compaction_handler == "summarizing"
        assert mapped[0].node_id == "n1"


def _write_skill_version(root: Path, *, skill_id: str, version: int = 1, tamper: bool = False) -> SkillVersionRef:
    directory = root / skill_id / str(version)
    directory.mkdir(parents=True)
    body = "---\nname: demo-skill\ndescription: 演示\nlicense: MIT\n---\n正文\n"
    data = body.encode("utf-8")
    (directory / "SKILL.md").write_bytes(data)
    entry = SkillFileEntry(name="SKILL.md", size=len(data), sha256=hashlib.sha256(data).hexdigest())
    manifest = {
        "schema_version": 1,
        "source_kind": "zip",
        "content_digest": content_digest_of_files([entry]),
        "files": [["SKILL.md", entry.size, entry.sha256]],
        "directories": [],
    }
    (directory / VERSION_MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    if tamper:
        (directory / "SKILL.md").write_bytes((body + "篡改").encode("utf-8"))
    return SkillVersionRef(skill_id=skill_id, version=version)


def _valid_skill_manifest(data: bytes) -> dict:
    entry = SkillFileEntry(name="SKILL.md", size=len(data), sha256=hashlib.sha256(data).hexdigest())
    return {
        "schema_version": 1,
        "source_kind": "zip",
        "content_digest": content_digest_of_files([entry]),
        "files": [["SKILL.md", entry.size, entry.sha256]],
        "directories": [],
    }


class TestFrozenSkills:
    def test_frozen_refs_parse_and_reject_malformed(self) -> None:
        ref = SkillVersionRef(skill_id="s1", version=2)

        assert leaf_agent._frozen_skill_refs(json.dumps({"skill_refs": [["s1", "2"]]})) == (ref,)
        assert leaf_agent._frozen_skill_refs(json.dumps({})) == ()
        with pytest.raises(ValueError, match="frozen skill ref"):
            leaf_agent._frozen_skill_refs(json.dumps({"skill_refs": [["s1"]]}))
        with pytest.raises(ValueError, match="duplicates"):
            leaf_agent._frozen_skill_refs(json.dumps({"skill_refs": [["s1", "2"], ["s1", "2"]]}))

    def test_verified_version_accepts_intact_package(self, tmp_path: Path) -> None:
        store = ManagedSkillStore(str(tmp_path))
        ref = _write_skill_version(tmp_path, skill_id="skill-abc")

        directory, manifest = store.read_verified_version(ref)

        assert directory == tmp_path / "skill-abc" / "1"
        assert manifest.name == "demo-skill"

    def test_verified_version_rejects_tampered_package(self, tmp_path: Path) -> None:
        store = ManagedSkillStore(str(tmp_path))
        ref = _write_skill_version(tmp_path, skill_id="skill-abc", tamper=True)

        with pytest.raises(AgentValidationError, match="skill_version_unverifiable"):
            store.read_verified_version(ref)

    def test_verified_version_rejects_unreadable_manifest(self, tmp_path: Path) -> None:
        (tmp_path / "skill-abc" / "1").mkdir(parents=True)

        with pytest.raises(AgentValidationError, match="skill_version_unverifiable"):
            ManagedSkillStore(str(tmp_path)).read_verified_version(SkillVersionRef(skill_id="skill-abc", version=1))

    def test_verified_version_rejects_missing_declared_file(self, tmp_path: Path) -> None:
        store = ManagedSkillStore(str(tmp_path))
        ref = _write_skill_version(tmp_path, skill_id="skill-abc")
        manifest_path = tmp_path / "skill-abc" / "1" / VERSION_MANIFEST_FILENAME
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload["files"].append(["NOTES.md", 4, "0" * 64])
        manifest_path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(AgentValidationError, match="skill_version_unverifiable"):
            store.read_verified_version(ref)

    def test_verified_version_rejects_content_digest_mismatch(self, tmp_path: Path) -> None:
        store = ManagedSkillStore(str(tmp_path))
        ref = _write_skill_version(tmp_path, skill_id="skill-abc")
        manifest_path = tmp_path / "skill-abc" / "1" / VERSION_MANIFEST_FILENAME
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload["content_digest"] = "0" * 64
        manifest_path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(AgentValidationError, match="skill_version_unverifiable"):
            store.read_verified_version(ref)

    def test_verified_version_rejects_missing_skill_md(self, tmp_path: Path) -> None:
        directory = tmp_path / "skill-abc" / "1"
        directory.mkdir(parents=True)
        (directory / VERSION_MANIFEST_FILENAME).write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "content_digest": content_digest_of_files([]),
                    "files": [],
                    "directories": [],
                }
            ),
            encoding="utf-8",
        )

        with pytest.raises(AgentValidationError, match="skill_version_unverifiable"):
            ManagedSkillStore(str(tmp_path)).read_verified_version(SkillVersionRef(skill_id="skill-abc", version=1))

    @pytest.mark.parametrize(
        "payload",
        [
            {"schema_version": 1, "files": [["SKILL.md", 4, "0" * 64], ["SKILL.md", 4, "0" * 64]], "directories": []},
            {"schema_version": 1, "files": [], "directories": ["dup", "dup"]},
        ],
        ids=["duplicate-file", "duplicate-directory"],
    )
    def test_verified_version_rejects_duplicate_entries(self, tmp_path: Path, payload: object) -> None:
        directory = tmp_path / "skill-abc" / "1"
        directory.mkdir(parents=True)
        (directory / VERSION_MANIFEST_FILENAME).write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(AgentValidationError, match="skill_version_unverifiable"):
            ManagedSkillStore(str(tmp_path)).read_verified_version(SkillVersionRef(skill_id="skill-abc", version=1))

    @pytest.mark.parametrize(
        ("payload", "extra_file", "extra_dir"),
        [
            ([], None, None),
            ({"schema_version": 2}, None, None),
            ({"schema_version": 1, "files": "bad", "directories": []}, None, None),
            ({"schema_version": 1, "files": [["SKILL.md"]], "directories": []}, None, None),
            ({"schema_version": 1, "files": [["SKILL.md", True, "0" * 64]], "directories": []}, None, None),
            ({"schema_version": 1, "files": [["SKILL.md", 1, "bad"]], "directories": []}, None, None),
            ({"schema_version": 1, "files": [["SKILL.md", 1, "0" * 64]], "directories": []}, None, None),
            ({"schema_version": 1, "files": [], "directories": []}, "extra.txt", None),
            ({"schema_version": 1, "files": [], "directories": []}, None, "extra-dir"),
            ({"schema_version": 1, "files": [], "directories": ["extra-dir"]}, None, "extra-dir"),
        ],
    )
    def test_verified_version_rejects_malformed_manifests(
        self, tmp_path: Path, payload: object, extra_file: str | None, extra_dir: str | None
    ) -> None:
        skill_id = "skill-bad"
        directory = tmp_path / skill_id / "1"
        directory.mkdir(parents=True)
        body = b"---\nname: demo-skill\ndescription: d\nlicense: MIT\n---\n"
        (directory / "SKILL.md").write_bytes(body)
        (directory / VERSION_MANIFEST_FILENAME).write_text(json.dumps(payload), encoding="utf-8")
        if extra_file is not None:
            (directory / extra_file).write_text("extra", encoding="utf-8")
        if extra_dir is not None:
            (directory / extra_dir).mkdir()
        store = ManagedSkillStore(str(tmp_path))

        with pytest.raises(AgentValidationError, match="skill_version_unverifiable"):
            store.read_verified_version(SkillVersionRef(skill_id=skill_id, version=1))

    def test_verified_version_rejects_undeclared_directory_deterministically(self, tmp_path: Path) -> None:
        """文件集完全自洽、仅多出未声明目录：稳定命中目录校验分支。

        ``rglob`` 的产出顺序随文件系统而变；当未声明目录与未声明文件同时存在时先命中哪个
        分支不确定，导致「拒绝未声明目录」分支的覆盖率在 90% 阈值上下漂移（CI 曾因此判红）。
        这里让文件集自洽，把唯一失配固定在目录侧，分支覆盖不依赖遍历顺序。
        """
        skill_id = "skill-dir"
        directory = tmp_path / skill_id / "1"
        directory.mkdir(parents=True)
        body = b"---\nname: demo-skill\ndescription: d\nlicense: MIT\n---\n"
        digest = hashlib.sha256(body).hexdigest()
        (directory / "SKILL.md").write_bytes(body)
        (directory / "undeclared").mkdir()
        manifest = {
            "schema_version": 1,
            "content_digest": content_digest_of_files(
                (SkillFileEntry(name="SKILL.md", size=len(body), sha256=digest),)
            ),
            "files": [["SKILL.md", len(body), digest]],
            "directories": [],
        }
        (directory / VERSION_MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")

        with pytest.raises(AgentValidationError, match="skill_version_unverifiable"):
            ManagedSkillStore(str(tmp_path)).read_verified_version(SkillVersionRef(skill_id=skill_id, version=1))

    @pytest.mark.asyncio
    async def test_materialized_session_loads_native_skills(self, tmp_path: Path) -> None:
        store = ManagedSkillStore(str(tmp_path))
        ref = _write_skill_version(tmp_path, skill_id=stable_id("skill", ["scope", "demo-skill"]))

        session = leaf_agent._materialize_skill_session(store, [ref])
        try:
            await session.capability.load()
            assert session.names == ("demo-skill",)
            assert (session.view_root / "demo-skill" / "SKILL.md").is_file()
        finally:
            await session.aclose()

        assert not session.view_root.exists()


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


def test_thinking_part_maps_to_thinking_summary_stream_event() -> None:
    mapped = stream_events._map_sdk_event(
        PartStartEvent(index=0, part=ThinkingPart(content="思考摘要", id="t1", signature=None))
    )

    assert mapped is not None
    assert mapped.kind == "thinking_summary"
    assert mapped.text_delta == "思考摘要"
    assert {"thinking_summary"} <= stream_events._KNOWN_KINDS


def test_thinking_delta_and_compaction_events_map_to_session_events() -> None:
    delta = stream_events._map_sdk_event(PartDeltaEvent(index=0, delta=ThinkingPartDelta(content_delta="续写")))
    assert (delta.kind, delta.text_delta) == ("thinking_summary", "续写")

    start = stream_events._map_sdk_event(
        CompactionStartEvent(
            reason="threshold",
            model_name="m",
            provider_name="p",
            messages_before=8,
            tokens_before=512,
        )
    )
    assert (start.kind, start.compaction_reason, start.messages_before, start.tokens_before) == (
        "compaction_start",
        "threshold",
        8,
        512,
    )

    record = CompactionRecord(
        part=CompactionPart(content="摘要"),
        handler="summarizing",
        reason="manual",
        model_name="m",
        provider_name="p",
        messages_before=8,
        messages_after=2,
        kept_from=1,
        part_message_index=0,
        part_index=0,
    )
    end = stream_events._map_sdk_event(CompactionEndEvent(record=record, tokens_before=512))
    assert (end.kind, end.compaction_reason, end.messages_before, end.messages_after, end.tokens_before) == (
        "compaction_end",
        "manual",
        8,
        2,
        512,
    )
    assert end.compaction_handler == "summarizing"
