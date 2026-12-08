"""``AgentDao.list_prepared_sources`` 只读投影（A-5a）。

只做最小行事实替身：验证输入版过滤（缺省取数值最大版）与来源摘要解码；
真实 PG 上的同口径语义由后续集成用例覆盖。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.agent_types import (
    ReadState,
    Selection,
    SourceKind,
    SourceLocator,
    SourceRef,
    SourceVersionRef,
    VerificationState,
    to_wire_dict,
)
from data.persistence.daos.agent_dao import AgentDao

pytestmark = pytest.mark.unit

_DIGEST = "d" * 64


def _source_ref(source_id: str = "stock:600519.SH", version: str = "1") -> SourceRef:
    locator = SourceLocator(
        locator_kind="source_range",
        origin_ref=SourceVersionRef(
            source_kind=SourceKind.BUSINESS_SNAPSHOT,
            source_id=source_id,
            source_version=version,
            source_digest=_DIGEST,
        ),
        selection=Selection(kind="all"),
    )
    return SourceRef(
        user_scope="u1",
        source_id=source_id,
        version=version,
        digest=_DIGEST,
        source_kind=SourceKind.BUSINESS_SNAPSHOT,
        display_name=source_id,
        object_ref=None,
        locator=locator,
        available_at=None,
        period=None,
        unit_note=None,
        read_state=ReadState.READY,
        missing_reason=None,
        provenance_refs=(),
    )


def _row(source_id: str, revision: int) -> Any:
    ref = _source_ref(source_id, version=str(revision))
    return SimpleNamespace(
        link_id=f"link-{source_id}-{revision}",
        source_id=source_id,
        source_version=str(revision),
        consumer_kind="execution",
        consumer_id="exec-1",
        consumer_version=str(revision),
        locator_payload=to_wire_dict(ref.locator),
        claim_ref=None,
        relation_kind="input",
        disabled_inherited=False,
        asset_kind="source",
        metadata_payload={"source_ref": to_wire_dict(ref)},
        display_name=source_id,
        digest=_DIGEST,
        read_state=ReadState.READY.value,
        verification_state=VerificationState.PROGRAM_VERIFIED.value,
        available_at=None,
        disabled_at=None,
        tombstoned=False,
    )


class _SourceConn:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.statements: list[str] = []

    async def execute(self, statement: Any, params: Any = None) -> Any:
        del params
        sql = str(statement)
        self.statements.append(sql)
        result = MagicMock()
        result.all.return_value = self.rows if "FROM agent_source_link" in sql else []
        result.first.return_value = None
        return result


def _dao(conn: _SourceConn) -> AgentDao:
    engine = MagicMock(spec=AsyncEngine)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    engine.connect = MagicMock(return_value=cm)
    return AgentDao(engine)


async def test_returns_only_latest_revision_by_default() -> None:
    conn = _SourceConn([_row("stock:600519.SH", 1), _row("stock:600519.SH", 2)])
    summaries = await _dao(conn).list_prepared_sources(user_scope="u1", execution_id="exec-1")

    assert [(item.source_id, item.source_version) for item in summaries] == [("stock:600519.SH", "2")]
    assert summaries[0].source_kind == SourceKind.BUSINESS_SNAPSHOT.value
    assert summaries[0].locator_payload is not None


async def test_explicit_input_revision_narrows_rows() -> None:
    conn = _SourceConn([_row("stock:600519.SH", 1), _row("stock:600519.SH", 2)])
    summaries = await _dao(conn).list_prepared_sources(user_scope="u1", execution_id="exec-1", input_revision=1)

    assert [(item.source_id, item.source_version) for item in summaries] == [("stock:600519.SH", "1")]


async def test_no_links_returns_empty_not_synthetic_source() -> None:
    summaries = await _dao(_SourceConn([])).list_prepared_sources(user_scope="u1", execution_id="exec-1")

    assert summaries == ()
