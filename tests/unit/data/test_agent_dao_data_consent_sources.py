"""``read_data_consent_source_items`` 资料许可源项读取契约（F-06-2b）。

只读路径从资产冻结来源事实取定位/范围，正文取已准备选定表示；硬约束：

- 源版缺失 / 摘要不符 / 身份分叉 → 显式失败（不换版本、不猜定位）；
- 受限范围（selection != all）→ 拒绝：树内无节选提取器，不以整体正文冒充节选；
- 未读 / 不可用 / 缺正文 → 表示不可用（不伪造空成功）；
- 重复引用拒绝（不静默去重）；空引用返回空元组（合法：本叶不外发资料）。

真实查询由 sidecar PG 集成测试覆盖；本文件用 capture conn 断言读取语义与零写。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.agent_types import (
    DATA_CONSENT_REPRESENTATION_VERSION,
    AgentErrorCode,
    AgentServiceError,
    ReadState,
    Selection,
    SourceKind,
    SourceLocator,
    SourceRef,
    SourceVersionRef,
    encode_source_ref,
    sha256_hex,
    selected_range_digest,
)
from data.persistence.daos.agent_dao import AgentDao

pytestmark = pytest.mark.unit

_TEXT = "研究三家公司：A、B、C"
_DIGEST = sha256_hex(_TEXT)
_USER_SCOPE = "user-1"
_SOURCE_ID = "src-1"
_SOURCE_VERSION = "1"


def _ref() -> SourceVersionRef:
    return SourceVersionRef(
        source_kind=SourceKind.ATTACHMENT,
        source_id=_SOURCE_ID,
        source_version=_SOURCE_VERSION,
        source_digest=_DIGEST,
    )


def _source_ref(*, selection: Selection | None = None) -> SourceRef:
    return SourceRef(
        user_scope=_USER_SCOPE,
        source_id=_SOURCE_ID,
        version=_SOURCE_VERSION,
        digest=_DIGEST,
        source_kind=SourceKind.ATTACHMENT,
        display_name="附件.pdf",
        object_ref=None,
        locator=SourceLocator(
            locator_kind="source_range",
            origin_ref=_ref(),
            selection=selection or Selection(kind="all"),
        ),
        available_at="2026-11-01T00:00:00.000000Z",
        period=None,
        unit_note=None,
        read_state=ReadState.READY,
        missing_reason=None,
        provenance_refs=(),
    )


def _row(
    *,
    source_ref: SourceRef | None = None,
    read_state: str = "ready",
    verification_state: str = "program_verified",
    digest: str = _DIGEST,
    body_text: str | None = _TEXT,
    body_ref: str | None = None,
    disabled_at: Any = None,
    cleaned_at: Any = None,
    tombstoned: bool = False,
) -> Any:
    return SimpleNamespace(
        asset_id=_SOURCE_ID,
        asset_version=_SOURCE_VERSION,
        digest=digest,
        display_name="附件.pdf",
        metadata_payload={
            "schema_version": 1,
            "source_ref": encode_source_ref(source_ref or _source_ref()),
            "verification": verification_state,
        },
        read_state=read_state,
        verification_state=verification_state,
        body_text=body_text,
        body_ref=body_ref,
        available_at=None,
        disabled_at=disabled_at,
        cleaned_at=cleaned_at,
        tombstoned=tombstoned,
    )


class _SourceConn:
    """按 SQL 目标表返回资产行；记录语句（断言零写）。"""

    def __init__(self, row: Any) -> None:
        self.row = row
        self.statements: list[str] = []

    async def execute(self, statement: Any, params: Any = None) -> Any:
        sql = str(statement)
        self.statements.append(sql)
        result = MagicMock()
        result.first.return_value = self.row if "FROM agent_asset_version" in sql else None
        result.all.return_value = []
        return result


def _dao(conn: _SourceConn) -> AgentDao:
    engine = MagicMock(spec=AsyncEngine)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    engine.connect = MagicMock(return_value=cm)
    return AgentDao(engine)


async def _read(row: Any, refs: tuple[Any, ...] | None = None) -> Any:
    conn = _SourceConn(row)
    items = await _dao(conn).read_data_consent_source_items(user_scope=_USER_SCOPE, refs=refs or (_ref(),))
    assert not [sql for sql in conn.statements if sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))]
    return items


class TestReadDataConsentSourceItems:
    async def test_full_source_item_carries_frozen_facts_and_utf8_representation(self) -> None:
        items = await _read(_row())

        assert len(items) == 1
        item = items[0]
        assert item.source_kind is SourceKind.ATTACHMENT
        assert item.source_id == _SOURCE_ID
        assert item.source_version == _SOURCE_VERSION
        assert item.source_digest == _DIGEST
        assert item.locator == _source_ref().locator
        assert item.selected_range.selection == Selection(kind="all")
        assert item.selected_range_digest == selected_range_digest(item.selected_range)
        assert item.representation_version == DATA_CONSENT_REPRESENTATION_VERSION
        assert item.representation_digest == sha256_hex(_TEXT)
        assert item.provenance_refs == ()

    async def test_empty_refs_return_empty_tuple_without_reads(self) -> None:
        conn = _SourceConn(_row())
        items = await _dao(conn).read_data_consent_source_items(user_scope=_USER_SCOPE, refs=())

        assert items == ()
        assert conn.statements == []

    async def test_missing_source_version_fails_closed(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _read(None)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID

    async def test_digest_mismatch_fails_closed(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _read(_row(digest="0" * 64))
        assert excinfo.value.code is AgentErrorCode.REVISION_CONFLICT

    async def test_identity_mismatch_fails_closed(self) -> None:
        row = _row()
        # 冻结 source_ref 身份与资产行/请求引用分叉（坏元数据不得当可用来源）。
        row.metadata_payload["source_ref"]["source_id"] = "src-other"
        with pytest.raises(AgentServiceError) as excinfo:
            await _read(row)
        assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN

    async def test_limited_selection_fails_closed(self) -> None:
        from core.agent_types import CodepointsRange

        row = _row(
            source_ref=_source_ref(selection=Selection(kind="limited", ranges=(CodepointsRange(start=1, end=2),)))
        )
        with pytest.raises(AgentServiceError) as excinfo:
            await _read(row)
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID

    async def test_unread_source_has_no_representation(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _read(_row(read_state="unread"))
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_disabled_source_is_not_available(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _read(_row(read_state="disabled"))
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_missing_body_fails_closed(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _read(_row(body_text=None))
        assert excinfo.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_duplicate_refs_fail_closed(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _read(_row(), refs=(_ref(), _ref()))
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID

    async def test_non_source_version_ref_fails_closed(self) -> None:
        with pytest.raises(AgentServiceError) as excinfo:
            await _read(_row(), refs=("not-a-ref",))
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
