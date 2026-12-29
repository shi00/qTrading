"""AgentDao 历史召回只读面：会话目录 + 公开消息语料 + 定向检索范围。

覆盖：行映射、已清理会话空语料、参数校验不改动数据库、``search_text`` 空值跳过，
以及 LIVE-06 的检索范围（分支覆盖继承前缀 / 源会话已清理只搜自身 / 非分支收窄）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.agent_types import AgentErrorCode, AgentServiceError
from data.persistence.daos.agent_dao import AgentDao

pytestmark = pytest.mark.unit


def _moment(day: int) -> datetime:
    return datetime(2026, 11, day, tzinfo=UTC)


class _Result:
    def __init__(self, *, first: Any = None, rows: list[Any] | None = None) -> None:
        self._first = first
        self._rows = rows or []

    def first(self) -> Any:
        return self._first

    def all(self) -> list[Any]:
        return list(self._rows)


class _Conn:
    def __init__(self, results: list[_Result]) -> None:
        self.results = list(results)
        self.statements: list[Any] = []

    async def execute(self, statement: Any, params: Any = None) -> _Result:
        self.statements.append(statement)
        return self.results.pop(0)


def _dao(*results: _Result) -> tuple[AgentDao, _Conn]:
    conn = _Conn(list(results))
    engine = MagicMock(spec=AsyncEngine)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    engine.connect = MagicMock(return_value=cm)
    return AgentDao(engine), conn


class TestListHistorySessions:
    async def test_maps_session_directory_rows(self) -> None:
        row = SimpleNamespace(
            session_id="s-1",
            title="复盘",
            created_at=_moment(1),
            updated_at=_moment(2),
            cleaned_at=None,
        )
        dao, conn = _dao(_Result(rows=[row]))

        sessions = await dao.list_history_sessions(user_scope="user-1", limit=10)

        assert len(sessions) == 1
        assert sessions[0].session_id == "s-1"
        assert sessions[0].title == "复盘"
        assert sessions[0].created_at == _moment(1)
        assert len(conn.statements) == 1

    @pytest.mark.parametrize("limit", [0, -1, True, 1.5])
    async def test_invalid_limit_rejected_without_io(self, limit: Any) -> None:
        dao, conn = _dao()

        with pytest.raises(AgentServiceError) as exc_info:
            await dao.list_history_sessions(user_scope="user-1", limit=limit)

        assert exc_info.value.code is AgentErrorCode.INPUT_INVALID
        assert conn.statements == []

    async def test_blank_scope_rejected_without_io(self) -> None:
        dao, conn = _dao()

        with pytest.raises(AgentServiceError) as exc_info:
            await dao.list_history_sessions(user_scope="", limit=10)

        assert exc_info.value.code is AgentErrorCode.INPUT_INVALID
        assert conn.statements == []


class TestReadHistoryMessages:
    async def test_maps_public_projection_and_skips_blank_text(self) -> None:
        session = SimpleNamespace(parent_session_id=None, branch_metadata=None, cleaned_at=None)
        # DAO 先按 session_seq 倒序取最近 N 条（替身按 SQL 结果顺序给出），再反转成时间序。
        rows = [
            SimpleNamespace(role="assistant", search_text="结论", occurred_at=_moment(2)),
            SimpleNamespace(role="assistant", search_text="", occurred_at=_moment(1)),
            SimpleNamespace(role="user", search_text="问题", occurred_at=_moment(1)),
        ]
        dao, conn = _dao(_Result(first=session), _Result(rows=rows))

        messages = await dao.read_history_messages(user_scope="user-1", session_id="s-1", limit=50)

        assert [(item.role, item.text) for item in messages] == [("user", "问题"), ("assistant", "结论")]
        assert len(conn.statements) == 2

    async def test_cleaned_or_unknown_session_yields_empty_corpus(self) -> None:
        dao, conn = _dao(_Result(first=None))

        messages = await dao.read_history_messages(user_scope="user-1", session_id="s-missing")

        assert messages == ()
        assert len(conn.statements) == 1

    @pytest.mark.parametrize("session_id", ["", None])
    async def test_blank_session_rejected_without_io(self, session_id: Any) -> None:
        dao, conn = _dao()

        with pytest.raises(AgentServiceError) as exc_info:
            await dao.read_history_messages(user_scope="user-1", session_id=session_id)

        assert exc_info.value.code is AgentErrorCode.INPUT_INVALID
        assert conn.statements == []

    async def test_cutoff_keeps_messages_up_to_cutoff_in_order(self) -> None:
        session = SimpleNamespace(parent_session_id=None, branch_metadata=None, cleaned_at=None)
        marker = SimpleNamespace(session_id="s-1", session_seq=2)
        rows = [
            SimpleNamespace(role="assistant", search_text="二答", occurred_at=_moment(2)),
            SimpleNamespace(role="user", search_text="二问", occurred_at=_moment(1)),
        ]
        dao, conn = _dao(_Result(first=session), _Result(first=marker), _Result(rows=rows))

        messages = await dao.read_history_messages(user_scope="user-1", session_id="s-1", cutoff_message_id="m2")

        assert [(item.role, item.text) for item in messages] == [("user", "二问"), ("assistant", "二答")]
        assert len(conn.statements) == 3

    async def test_branch_reads_inherited_prefix_then_own_messages(self) -> None:
        branch = SimpleNamespace(
            parent_session_id="s-1",
            branch_metadata={
                "schema_version": 1,
                "source_session_id": "s-1",
                "source_message_id": "m3",
                "source_message_version": 1,
                "causal_cutoff_message_id": "m2",
            },
            cleaned_at=None,
        )
        marker = SimpleNamespace(session_id="s-1", session_seq=2)
        inherited_rows = [
            SimpleNamespace(role="assistant", search_text="继承一答", occurred_at=_moment(1)),
            SimpleNamespace(role="user", search_text="继承一问", occurred_at=_moment(1)),
        ]
        own_rows = [SimpleNamespace(role="user", search_text="分支首问", occurred_at=_moment(2))]
        dao, conn = _dao(
            _Result(first=branch),
            _Result(first=marker),
            _Result(rows=inherited_rows),
            _Result(rows=own_rows),
        )

        messages = await dao.read_history_messages(user_scope="user-1", session_id="s-branch")

        assert [(item.role, item.text) for item in messages] == [
            ("user", "继承一问"),
            ("assistant", "继承一答"),
            ("user", "分支首问"),
        ]
        assert len(conn.statements) == 4

    async def test_branch_without_cutoff_has_empty_prefix(self) -> None:
        branch = SimpleNamespace(
            parent_session_id="s-1",
            branch_metadata={
                "schema_version": 1,
                "source_session_id": "s-1",
                "source_message_id": "m1",
                "source_message_version": 1,
                "causal_cutoff_message_id": None,
            },
            cleaned_at=None,
        )
        own_rows = [SimpleNamespace(role="user", search_text="分支首问", occurred_at=_moment(2))]
        dao, conn = _dao(_Result(first=branch), _Result(rows=own_rows))

        messages = await dao.read_history_messages(user_scope="user-1", session_id="s-branch")

        assert [(item.role, item.text) for item in messages] == [("user", "分支首问")]
        # 空前缀不查询源会话，只查分支自身。
        assert len(conn.statements) == 2


class TestSearchHistoryMessagesScope:
    """LIVE-06：定向检索的会话范围（分支覆盖继承前缀 / 源已清理 / 非分支收窄）。"""

    async def test_branch_scope_covers_inherited_prefix(self) -> None:
        branch = SimpleNamespace(
            parent_session_id="s-parent",
            branch_metadata={
                "schema_version": 1,
                "source_session_id": "s-parent",
                "source_message_id": "m2",
                "source_message_version": 1,
                "causal_cutoff_message_id": "m2",
            },
            cleaned_at=None,
        )
        hits = [SimpleNamespace(session_id="s-parent", session_seq=1)]
        window = [SimpleNamespace(session_seq=1, role="user", search_text="父会话命中", occurred_at=_moment(1))]
        dao, conn = _dao(
            _Result(first=branch),
            _Result(first=SimpleNamespace(cleaned_at=None)),
            _Result(first=SimpleNamespace(session_id="s-parent", session_seq=2)),
            _Result(rows=hits),
            _Result(rows=window),
        )

        matches = await dao.search_history_messages(user_scope="user-1", query="命中", session_id="s-branch")

        assert [(match.session_id, match.first_seq) for match in matches] == [("s-parent", 1)]
        assert [row.text for row in matches[0].messages] == ["父会话命中"]
        hits_sql = str(conn.statements[3])
        assert " OR " in hits_sql
        # 窗口查询合并为单次往返（不再 before/after 串行两次）。
        assert len(conn.statements) == 5

    async def test_cleaned_source_searches_branch_rows_only(self) -> None:
        branch = SimpleNamespace(
            parent_session_id="s-parent",
            branch_metadata={
                "schema_version": 1,
                "source_session_id": "s-parent",
                "source_message_id": "m2",
                "source_message_version": 1,
                "causal_cutoff_message_id": "m2",
            },
            cleaned_at=None,
        )
        hits = [SimpleNamespace(session_id="s-branch", session_seq=1)]
        window = [SimpleNamespace(session_seq=1, role="user", search_text="分支命中", occurred_at=_moment(1))]
        dao, conn = _dao(
            _Result(first=branch),
            _Result(first=SimpleNamespace(cleaned_at=_moment(3))),
            _Result(rows=hits),
            _Result(rows=window),
        )

        matches = await dao.search_history_messages(user_scope="user-1", query="命中", session_id="s-branch")

        assert [(match.session_id, match.first_seq) for match in matches] == [("s-branch", 1)]
        # 父会话已清理：不解析截点（截点消息可能已删），只查会话行 + 命中 + 单次窗口。
        assert len(conn.statements) == 4
        assert " OR " not in str(conn.statements[2])

    async def test_cleaned_or_unknown_target_session_is_empty(self) -> None:
        dao, conn = _dao(_Result(first=None))

        assert await dao.search_history_messages(user_scope="user-1", query="命中", session_id="s-x") == ()
        assert len(conn.statements) == 1

    async def test_non_branch_scope_narrows_to_single_session(self) -> None:
        session = SimpleNamespace(parent_session_id=None, branch_metadata=None, cleaned_at=None)
        hits = [SimpleNamespace(session_id="s-1", session_seq=2)]
        window = [SimpleNamespace(session_seq=2, role="assistant", search_text="命中", occurred_at=_moment(1))]
        dao, conn = _dao(_Result(first=session), _Result(rows=hits), _Result(rows=window))

        matches = await dao.search_history_messages(user_scope="user-1", query="命中", session_id="s-1")

        assert [(match.session_id, match.first_seq) for match in matches] == [("s-1", 2)]
        assert " OR " not in str(conn.statements[1])
