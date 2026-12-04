"""跨会话历史召回语料源：公开投影 → 原生 ``HistorySource`` 映射。

覆盖：会话目录 → ``RunRecord``（as_of/标题/时间）、公开消息 → ``ModelMessage``
（仅 user/assistant）、未知会话空语料、用户域隔离、构造参数校验。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from services.agent_service.history_source import (
    AGENT_HISTORY_AGENT_NAME,
    DEFAULT_HISTORY_MAX_MESSAGES,
    DEFAULT_HISTORY_MAX_SESSIONS,
    AgentDaoHistorySource,
)

pytestmark = pytest.mark.unit


@dataclass(frozen=True)
class _SessionRow:
    session_id: str
    title: str
    created_at: datetime
    updated_at: datetime
    cleaned_at: datetime | None = None


@dataclass(frozen=True)
class _MessageRow:
    role: str
    text: str
    occurred_at: datetime


class _FakeDao:
    def __init__(self, sessions: list[_SessionRow], messages: dict[str, list[_MessageRow]]) -> None:
        self._sessions = sessions
        self._messages = messages
        self.session_calls: list[tuple[str, int]] = []
        self.message_calls: list[tuple[str, str, int]] = []
        self.marker_calls: list[tuple[str | None, str | None]] = []

    async def list_history_sessions(self, *, user_scope: str, limit: int) -> list[_SessionRow]:
        self.session_calls.append((user_scope, limit))
        return self._sessions

    async def read_history_messages(
        self,
        *,
        user_scope: str,
        session_id: str,
        limit: int,
        cutoff_message_id: str | None = None,
        source_message_id: str | None = None,
    ) -> list[_MessageRow]:
        self.message_calls.append((user_scope, session_id, limit))
        self.marker_calls.append((cutoff_message_id, source_message_id))
        return self._messages.get(session_id, [])


def _moment(day: int) -> datetime:
    return datetime(2026, 11, day, tzinfo=UTC)


class TestListRuns:
    async def test_projects_public_sessions_with_as_of(self) -> None:
        session = _SessionRow(
            session_id="s-1",
            title="银行板块复盘",
            created_at=_moment(1),
            updated_at=_moment(5),
        )
        dao = _FakeDao([session], {})

        runs = await AgentDaoHistorySource(dao, user_scope="scope-a").list_runs()

        assert len(runs) == 1
        run = runs[0]
        assert run.run_id == "s-1"
        assert run.conversation_id is None
        assert run.agent_name == AGENT_HISTORY_AGENT_NAME
        assert run.started_at == _moment(1)
        assert run.metadata["as_of"] == _moment(5).isoformat()
        assert run.metadata["title"] == "银行板块复盘"
        assert dao.session_calls == [("scope-a", DEFAULT_HISTORY_MAX_SESSIONS)]

    async def test_runs_are_sorted_by_started_at_ascending(self) -> None:
        # DAO 按最近更新倒序返回；契约要求 started_at 升序（工具据此判断「最新」）。
        newer = _SessionRow("s-new", "新会话", _moment(3), _moment(6))
        older = _SessionRow("s-old", "旧会话", _moment(1), _moment(2))
        dao = _FakeDao([newer, older], {})

        runs = await AgentDaoHistorySource(dao, user_scope="scope-a").list_runs()

        assert [run.run_id for run in runs] == ["s-old", "s-new"]

    async def test_title_is_bounded(self) -> None:
        session = _SessionRow("s-1", "x" * 500, _moment(1), _moment(2))
        dao = _FakeDao([session], {})

        run = (await AgentDaoHistorySource(dao, user_scope="scope-a").list_runs())[0]

        assert len(run.metadata["title"]) == 120


class TestRunHistory:
    async def test_maps_only_user_and_assistant_public_text(self) -> None:
        dao = _FakeDao(
            [],
            {
                "s-1": [
                    _MessageRow("user", "上次结论是什么？", _moment(1)),
                    _MessageRow("assistant", "结论是估值处于中位。", _moment(1)),
                    _MessageRow("tool", "工具载荷", _moment(1)),
                    _MessageRow("public_status", "状态", _moment(1)),
                    _MessageRow("assistant", "   ", _moment(1)),
                ]
            },
        )

        messages = await AgentDaoHistorySource(dao, user_scope="scope-a").run_history(run_id="s-1")

        assert len(messages) == 2
        assert isinstance(messages[0], ModelRequest)
        assert isinstance(messages[0].parts[0], UserPromptPart)
        assert messages[0].parts[0].content == "上次结论是什么？"
        assert isinstance(messages[1], ModelResponse)
        assert messages[1].parts == [TextPart(content="结论是估值处于中位。")]
        assert dao.message_calls == [("scope-a", "s-1", DEFAULT_HISTORY_MAX_MESSAGES)]

    async def test_unknown_or_blank_run_yields_empty_corpus(self) -> None:
        dao = _FakeDao([], {})

        source = AgentDaoHistorySource(dao, user_scope="scope-a")
        assert await source.run_history(run_id="missing") == []
        assert await source.run_history(run_id="") == []
        # 空 run_id 不触库；未知 run 照常读取并得到空语料。
        assert dao.message_calls == [("scope-a", "missing", DEFAULT_HISTORY_MAX_MESSAGES)]

    async def test_user_scope_is_forwarded_not_guessed(self) -> None:
        dao = _FakeDao([], {})

        await AgentDaoHistorySource(dao, user_scope="scope-b", max_messages=7).run_history(run_id="s-9")

        assert dao.message_calls == [("scope-b", "s-9", 7)]

    async def test_cutoff_and_source_markers_are_forwarded_only_when_set(self) -> None:
        dao = _FakeDao([], {})
        source = AgentDaoHistorySource(dao, user_scope="scope-a")

        await source.run_history(run_id="s-1", cutoff_message_id="m2", source_message_id="m3")
        await source.run_history(run_id="s-1")

        assert dao.marker_calls == [("m2", "m3"), (None, None)]


class TestConstruction:
    @pytest.mark.parametrize("user_scope", ["", None])
    def test_blank_scope_is_rejected(self, user_scope: Any) -> None:
        with pytest.raises(ValueError, match="user_scope must be non-empty"):
            AgentDaoHistorySource(_FakeDao([], {}), user_scope=user_scope)

    @pytest.mark.parametrize("value", [0, -1, True, 1.5])
    def test_non_positive_bounds_are_rejected(self, value: Any) -> None:
        with pytest.raises(ValueError, match="max_sessions must be a positive int"):
            AgentDaoHistorySource(_FakeDao([], {}), user_scope="scope-a", max_sessions=value)
        with pytest.raises(ValueError, match="max_messages must be a positive int"):
            AgentDaoHistorySource(_FakeDao([], {}), user_scope="scope-a", max_messages=value)
