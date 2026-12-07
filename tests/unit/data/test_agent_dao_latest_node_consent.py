"""``read_latest_node_data_consent`` 跨轮资料许可定位契约（F-06-2b）。

重试轮以新 round_id 重做同一叶：提供者需要「同 execution+node 的最近一条决定」，
且只认最近一次已提交 save（不回退更旧批准）。本文件用 capture conn 断言：
归属由执行行权威解析、无决定返回 None、坏摘要/坏载荷显式失败、零写。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    ConnectionAuthorizationRef,
    DataConsentBinding,
    DataConsentState,
    data_consent_source_scope_digest,
    encode_data_consent_binding,
)
from data.persistence.daos.agent_dao import AgentDao

pytestmark = pytest.mark.unit


def _binding() -> DataConsentBinding:
    return DataConsentBinding(
        schema_version=1,
        consent_id="dec-1",
        consent_revision=2,
        state=DataConsentState.APPROVED,
        approver_ref="user-1",
        user_scope="user-1",
        execution_id="execution-1",
        round_id="round-1",
        valid_from="2026-12-07T09:00:00.000000Z",
        expires_at="2026-12-07T09:30:00.000000Z",
        requires_egress_grant=False,
        connection_authorization_ref=ConnectionAuthorizationRef(
            connection_id="conn-local",
            target_fingerprint="fp-1",
            purpose="agent_research",
            scope_version=1,
            verified_connection_grant_id=None,
        ),
        connection_revision=1,
        security_revision=4,
        credential_version=None,
        target_fingerprint="fp-1",
        purpose="agent_research",
        scope_version=1,
        source_selections=(),
        source_scope_digest=data_consent_source_scope_digest(()),
    )


class _Conn:
    def __init__(self, *, user_scope: str | None, row: Any) -> None:
        self.user_scope = user_scope
        self.row = row
        self.statements: list[str] = []

    async def execute(self, statement: Any, params: Any = None) -> Any:
        sql = str(statement)
        self.statements.append(sql)
        result = MagicMock()
        if "FROM agent_execution" in sql:
            result.scalar_one_or_none.return_value = self.user_scope
        else:
            result.first.return_value = self.row
        return result


def _dao(conn: _Conn) -> AgentDao:
    engine = MagicMock(spec=AsyncEngine)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    engine.connect = MagicMock(return_value=cm)
    return AgentDao(engine)


def _decision_row(*, payload: Any, revision: int = 2) -> Any:
    return SimpleNamespace(decision_id="dec-1", revision=revision, data_consent_payload=payload)


class TestReadLatestNodeDataConsent:
    async def test_reads_latest_decision_payload(self) -> None:
        binding = _binding()
        conn = _Conn(user_scope="user-1", row=_decision_row(payload=encode_data_consent_binding(binding)))
        authority = await _dao(conn).read_latest_node_data_consent(execution_id="execution-1", node_id="n1")

        assert authority is not None
        assert authority.consent_id == "dec-1"
        assert authority.revision == 2
        assert authority.binding == binding
        assert not [sql for sql in conn.statements if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]

    async def test_missing_execution_fails_closed(self) -> None:
        conn = _Conn(user_scope=None, row=None)
        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(conn).read_latest_node_data_consent(execution_id="execution-1", node_id="n1")
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID

    async def test_no_decision_returns_none(self) -> None:
        conn = _Conn(user_scope="user-1", row=None)
        assert await _dao(conn).read_latest_node_data_consent(execution_id="execution-1", node_id="n1") is None

    async def test_missing_payload_fails_closed(self) -> None:
        conn = _Conn(user_scope="user-1", row=_decision_row(payload=None))
        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(conn).read_latest_node_data_consent(execution_id="execution-1", node_id="n1")
        assert excinfo.value.code is AgentErrorCode.OPERATION_UNKNOWN

    async def test_blank_node_id_fails_closed(self) -> None:
        conn = _Conn(user_scope="user-1", row=None)
        with pytest.raises(AgentServiceError) as excinfo:
            await _dao(conn).read_latest_node_data_consent(execution_id="execution-1", node_id="")
        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
