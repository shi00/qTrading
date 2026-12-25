"""agent_dao 线格式解码与只读投影的降级边界（R21：不可解释即显式失败/未知）。

只覆盖纯解码函数与"行事实替身"下的只读方法；真实 PG 语义由 embedded_real 集成
用例覆盖。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.agent_types import AgentErrorCode, AgentServiceError, ReadState, SourceVersionRef
from data.persistence.daos.agent_dao import (
    AgentDao,
    _clarification_answer_text,
    _clarification_question_text,
    _decode_dispatch_gate,
    _parse_answer_payload,
    _tool_approval,
    _wire_timestamp_or_none,
)
from services.agent_service.tool_boundary import BLOCKED_REASON_SOURCE_DISABLED, DaoToolBoundaryPort

pytestmark = pytest.mark.unit


class _RowConn:
    """最小只读连接替身：按语句返回固定行集合/标量。"""

    def __init__(self, rows: list[Any] | None = None, scalar: Any = None) -> None:
        self.rows = rows or []
        self.scalar = scalar

    async def execute(self, statement: Any, params: Any = None) -> Any:
        del statement, params
        result = MagicMock()
        result.all.return_value = self.rows
        result.fetchall.return_value = self.rows
        result.first.return_value = self.rows[0] if self.rows else None
        result.scalar_one_or_none.return_value = self.scalar
        return result


def _dao(conn: Any) -> AgentDao:
    engine = MagicMock(spec=AsyncEngine)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    engine.connect = MagicMock(return_value=cm)
    return AgentDao(engine)


class TestWireTimestampDecoding:
    """available_at 线格式：NULL 透传、非法/无时区显式拒绝（不猜 UTC）。"""

    def test_none_passthrough(self) -> None:
        assert _wire_timestamp_or_none(None, "id") is None

    def test_rejects_non_text_and_empty(self) -> None:
        for value in (123, ""):
            with pytest.raises(AgentServiceError) as exc:
                _wire_timestamp_or_none(value, "id")
            assert exc.value.code is AgentErrorCode.INPUT_INVALID

    def test_rejects_non_iso_text(self) -> None:
        with pytest.raises(AgentServiceError, match="ISO-8601"):
            _wire_timestamp_or_none("2026-13-01T99:00:00Z", "id")

    def test_rejects_naive_timestamp(self) -> None:
        with pytest.raises(AgentServiceError, match="timezone"):
            _wire_timestamp_or_none("2026-01-02T03:04:05", "id")

    def test_parses_utc_text(self) -> None:
        parsed = _wire_timestamp_or_none("2026-01-02T03:04:05Z", "id")

        assert parsed == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class TestDispatchGateDecoding:
    """MCP 停用门载荷：坏 JSON / 非对象 / 未知状态一律 PERSISTENCE_UNAVAILABLE。"""

    def test_rejects_undecodable_payload(self) -> None:
        with pytest.raises(AgentServiceError) as exc:
            _decode_dispatch_gate("{not-json")
        assert exc.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    def test_rejects_non_object_payload(self) -> None:
        with pytest.raises(AgentServiceError, match="not an object"):
            _decode_dispatch_gate(["active"])

    def test_rejects_unknown_state(self) -> None:
        with pytest.raises(AgentServiceError, match="state is unknown"):
            _decode_dispatch_gate({"state": "paused"})

    def test_accepts_known_state(self) -> None:
        assert _decode_dispatch_gate({"state": "active"}) == {"state": "active"}


class TestAnswerAndClarificationDecoding:
    """答复/澄清载荷：结构不明返回 None 或 INPUT_INVALID，不伪造"已回答"。"""

    def test_tool_approval_requires_mapping_with_bool(self) -> None:
        assert _tool_approval(["approve"]) is None
        assert _tool_approval({"approve": "yes"}) is None
        assert _tool_approval({"approve": True}) is True

    def test_answer_payload_rejects_bad_json_and_non_object(self) -> None:
        with pytest.raises(AgentServiceError, match="not valid JSON"):
            _parse_answer_payload("{bad", "identity")
        with pytest.raises(AgentServiceError, match="must be a JSON object"):
            _parse_answer_payload("[1, 2]", "identity")
        assert _parse_answer_payload('{"approve": false}', "identity") == {"approve": False}

    def test_clarification_question_text_guards(self) -> None:
        assert _clarification_question_text("question") is None
        assert _clarification_question_text({"question": "   "}) is None
        assert _clarification_question_text({"question": "选哪只？"}) == "选哪只？"

    def test_clarification_answer_text_legacy_and_missing(self) -> None:
        assert _clarification_answer_text("text") is None
        assert _clarification_answer_text({"text": "  "}) is None
        assert _clarification_answer_text({"text": "回答"}) == "回答"
        assert _clarification_answer_text({"answers": []}) is None

    def test_clarification_answer_text_rejects_malformed_items(self) -> None:
        assert _clarification_answer_text({"answers": ["raw"]}) is None
        assert _clarification_answer_text({"answers": [{"header": " "}]}) is None
        assert _clarification_answer_text({"answers": [{"header": "A"}]}) is None

    def test_clarification_answer_text_renders_selected_and_custom(self) -> None:
        payload = {
            "answers": [
                {"header": "标的", "selected": ["600519.SH", " ", 5]},
                {"header": "备注", "custom_answer": "  自定义  "},
            ]
        }

        assert _clarification_answer_text(payload) == "标的: 600519.SH\n备注: 自定义"


class TestExecutionCostRefs:
    """执行成本引用投影：去重保序；attempt_refs 结构不可读 → None（不按 0 计费）。"""

    async def test_rejects_blank_identifiers(self) -> None:
        dao = _dao(_RowConn())
        for user_scope, execution_id in (("", "e1"), ("u1", "")):
            with pytest.raises(AgentServiceError) as exc:
                await dao.read_execution_cost_refs(user_scope=user_scope, execution_id=execution_id)
            assert exc.value.code is AgentErrorCode.INPUT_INVALID

    async def test_returns_deduplicated_refs(self) -> None:
        rows = [
            SimpleNamespace(invocation_id="op-1", attempt_refs=["a1"]),
            SimpleNamespace(invocation_id="op-1", attempt_refs=["a1", "a2"]),
            SimpleNamespace(invocation_id=None, attempt_refs=["a2"]),
        ]

        result = await _dao(_RowConn(rows)).read_execution_cost_refs(user_scope="u1", execution_id="e1")

        assert result == (("op-1",), ("a1", "a2"))

    async def test_unreadable_attempt_refs_return_none(self) -> None:
        rows = [SimpleNamespace(invocation_id="op-1", attempt_refs="{not-json")]

        assert await _dao(_RowConn(rows)).read_execution_cost_refs(user_scope="u1", execution_id="e1") is None


def _boundary_row(
    source_id: str = "s1",
    source_version: str = "1",
    *,
    asset_row: bool = True,
    read_state: str = "ready",
    disabled_at: datetime | None = None,
    tombstoned: bool = False,
    disabled_inherited: bool = False,
) -> SimpleNamespace:
    """边界来源行替身：``source_link LEFT JOIN agent_asset_version`` 的显式列投影。"""

    return SimpleNamespace(
        source_id=source_id,
        source_version=source_version,
        disabled_inherited=disabled_inherited,
        asset_id=source_id if asset_row else None,
        read_state=read_state if asset_row else None,
        disabled_at=disabled_at if asset_row else None,
        tombstoned=tombstoned if asset_row else None,
    )


#: 五类「不可继续使用」来源行：读态禁用、停用时刻、墓碑化、派生继承禁用、资产版本缺行。
_BOUNDARY_DISABLED_ROWS = [
    pytest.param(_boundary_row(read_state="disabled"), id="read_state_disabled"),
    pytest.param(_boundary_row(disabled_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)), id="disabled_at"),
    pytest.param(_boundary_row(tombstoned=True), id="tombstoned"),
    pytest.param(_boundary_row(disabled_inherited=True), id="disabled_inherited"),
    pytest.param(_boundary_row(asset_row=False), id="missing_asset_row"),
]


class _CountingConn(_RowConn):
    """记录语句次数的只读连接替身（断言单条 SQL 取齐全部事实）。"""

    def __init__(self, rows: list[Any] | None = None) -> None:
        super().__init__(rows)
        self.statements: list[Any] = []

    async def execute(self, statement: Any, params: Any = None) -> Any:
        self.statements.append(statement)
        return await super().execute(statement, params)


class TestBoundarySourceKeys:
    """研究边界来源键：单条 outerjoin 取齐边与资产投影；禁用/墓碑/缺行一律 fail-closed。"""

    async def test_rejects_blank_identifiers(self) -> None:
        dao = _dao(_RowConn())
        for user_scope, execution_id in (("", "e1"), ("u1", "")):
            with pytest.raises(AgentServiceError) as exc:
                await dao.read_boundary_source_keys(user_scope=user_scope, execution_id=execution_id)
            assert exc.value.code is AgentErrorCode.INPUT_INVALID

    async def test_empty_active_set_short_circuits(self) -> None:
        assert await _dao(_RowConn([])).read_boundary_source_keys(user_scope="u1", execution_id="e1") == (
            frozenset(),
            frozenset(),
        )

    async def test_healthy_sources_stay_active(self) -> None:
        rows = [_boundary_row("s1", "1"), _boundary_row("s2", "2")]

        active, disabled = await _dao(_RowConn(rows)).read_boundary_source_keys(user_scope="u1", execution_id="e1")

        assert active == frozenset({("s1", "1"), ("s2", "2")})
        assert disabled == frozenset()

    @pytest.mark.parametrize("row", _BOUNDARY_DISABLED_ROWS)
    async def test_disabled_tombstoned_and_missing_rows_block(self, row: SimpleNamespace) -> None:
        active, disabled = await _dao(_RowConn([row])).read_boundary_source_keys(user_scope="u1", execution_id="e1")

        # active 语义不变：缺行也不从 active 中移除（只额外标记禁用）。
        assert active == frozenset({("s1", "1")})
        assert disabled == frozenset({("s1", "1")})

    async def test_row_amplification_keeps_any_disabled_link(self) -> None:
        rows = [_boundary_row("s1", "1"), _boundary_row("s1", "1", disabled_inherited=True), _boundary_row("s2", "1")]

        active, disabled = await _dao(_RowConn(rows)).read_boundary_source_keys(user_scope="u1", execution_id="e1")

        assert active == frozenset({("s1", "1"), ("s2", "1")})
        assert disabled == frozenset({("s1", "1")})

    async def test_reads_all_facts_in_single_statement(self) -> None:
        conn = _CountingConn([_boundary_row("s1", "1"), _boundary_row("s2", "2")])

        await _dao(conn).read_boundary_source_keys(user_scope="u1", execution_id="e1")

        assert len(conn.statements) == 1
        assert "LEFT OUTER JOIN" in str(conn.statements[0])

    @pytest.mark.parametrize("row", _BOUNDARY_DISABLED_ROWS)
    async def test_tool_boundary_port_blocks_disabled_sources(self, row: SimpleNamespace) -> None:
        port = DaoToolBoundaryPort(dao=_dao(_RowConn([row])), user_scope="u1", execution_id="e1")

        assert (await port.attest()).blocked_reason == BLOCKED_REASON_SOURCE_DISABLED

    async def test_tool_boundary_port_allows_healthy_sources(self) -> None:
        port = DaoToolBoundaryPort(dao=_dao(_RowConn([_boundary_row()])), user_scope="u1", execution_id="e1")

        assert (await port.attest()).blocked_reason is None


class TestAuthoritativeManifestRead:
    """权威受理 manifest：空正文返回 None（不猜、不补默认）。"""

    async def test_returns_none_for_empty_payload(self) -> None:
        dao = _dao(_RowConn())
        dao._authoritative_input_command = AsyncMock(return_value=(1, ""))  # type: ignore[method-assign]  # 单测桩替换 DAO 私有方法以固定取数结果

        assert await dao.read_authoritative_manifest(user_scope="u1", execution_id="e1") is None

    async def test_returns_stored_manifest(self) -> None:
        dao = _dao(_RowConn())
        dao._authoritative_input_command = AsyncMock(return_value=(2, '{"a": 1}'))  # type: ignore[method-assign]  # 单测桩替换 DAO 私有方法以固定取数结果

        assert await dao.read_authoritative_manifest(user_scope="u1", execution_id="e1") == '{"a": 1}'


class TestBusinessSourceItemReads:
    """冻结来源版本读回：缺失/摘要不符/非 source_ref 一律显式失败（不跳过）。"""

    @staticmethod
    def _ref(row_digest: str = "d" * 64) -> SourceVersionRef:
        from core.agent_types import SourceKind

        return SourceVersionRef(
            source_kind=SourceKind.BUSINESS_SNAPSHOT,
            source_id="stock:600519.SH",
            source_version="1",
            source_digest=row_digest,
        )

    @staticmethod
    def _row(digest: str = "d" * 64, metadata: Any = None) -> Any:
        from core.agent_types import ReadState, SourceKind, SourceLocator, SourceRef, Selection, to_wire_dict

        ref = SourceRef(
            user_scope="u1",
            source_id="stock:600519.SH",
            version="1",
            digest=digest,
            source_kind=SourceKind.BUSINESS_SNAPSHOT,
            display_name="贵州茅台",
            object_ref=None,
            locator=SourceLocator(
                locator_kind="source_range",
                origin_ref=SourceVersionRef(
                    source_kind=SourceKind.BUSINESS_SNAPSHOT,
                    source_id="stock:600519.SH",
                    source_version="1",
                    source_digest=digest,
                ),
                selection=Selection(kind="all"),
            ),
            available_at=None,
            period=None,
            unit_note=None,
            read_state=ReadState.READY,
            missing_reason=None,
            provenance_refs=(),
        )
        return SimpleNamespace(
            asset_kind="source",
            asset_id="stock:600519.SH",
            asset_version="1",
            digest=digest,
            display_name="贵州茅台",
            read_state=ReadState.READY.value,
            verification_state="program_verified",
            metadata_payload=metadata
            if metadata is not None
            else {"schema_version": 1, "source_ref": to_wire_dict(ref), "verification": "program_verified"},
            body_text=None,
            body_ref=None,
            available_at=None,
            disabled_at=None,
            tombstoned=False,
        )

    async def test_empty_refs_returns_empty_tuple(self) -> None:
        assert await _dao(_RowConn()).read_business_source_items(user_scope="u1", refs=()) == ()

    async def test_returns_decoded_items(self) -> None:
        items = await _dao(_RowConn([self._row()])).read_business_source_items(user_scope="u1", refs=(self._ref(),))

        assert len(items) == 1
        assert items[0].source.source_id == "stock:600519.SH"

    async def test_missing_row_fails_closed(self) -> None:
        with pytest.raises(AgentServiceError) as exc:
            await _dao(_RowConn([])).read_business_source_items(user_scope="u1", refs=(self._ref(),))
        assert exc.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    async def test_digest_mismatch_is_operation_unknown(self) -> None:
        with pytest.raises(AgentServiceError) as exc:
            await _dao(_RowConn([self._row(digest="e" * 64)])).read_business_source_items(
                user_scope="u1", refs=(self._ref(),)
            )
        assert exc.value.code is AgentErrorCode.OPERATION_UNKNOWN

    async def test_non_source_ref_metadata_rejected(self) -> None:
        with pytest.raises(AgentServiceError, match="not a registered source_ref asset"):
            await _dao(_RowConn([self._row(metadata={"schema_version": 1})])).read_business_source_items(
                user_scope="u1", refs=(self._ref(),)
            )


class TestPlanItemAndHeadValidation:
    """计划步骤写入前校验与版本行 head 选择：非法结构/版本一律 fail-closed。"""

    def test_plan_items_must_be_sequence_not_text(self) -> None:
        from data.persistence.daos.agent_dao import _validate_plan_items_for_save

        for items in ("text", 42):
            with pytest.raises(AgentServiceError) as exc:
                _validate_plan_items_for_save(items, execution_id="e1", identity="id")
            assert exc.value.code is AgentErrorCode.INPUT_INVALID

    def test_plan_items_must_be_snapshots(self) -> None:
        from data.persistence.daos.agent_dao import _validate_plan_items_for_save

        with pytest.raises(AgentServiceError, match=r"items\[0\] must be PlanItemSnapshot"):
            _validate_plan_items_for_save([{"id": "a"}], execution_id="e1", identity="id")

    def test_plan_items_normalized(self) -> None:
        from core.agent_types import PlanItemSnapshot
        from data.persistence.daos.agent_dao import _validate_plan_items_for_save

        item = PlanItemSnapshot(
            id="step-1",
            content="内容",
            status="pending",
            active_form="处理中",
            parent_id=None,
            depends_on=(),
        )
        assert _validate_plan_items_for_save([item], execution_id="e1", identity="id") == (item,)

    def test_head_row_rejects_non_text_version(self) -> None:
        from data.persistence.daos.agent_dao import _plan_head_row

        with pytest.raises(AgentServiceError) as exc:
            _plan_head_row([SimpleNamespace(asset_version=1)], "id")
        assert exc.value.code is AgentErrorCode.OPERATION_UNKNOWN

    def test_head_row_rejects_non_numeric_and_non_positive(self) -> None:
        from data.persistence.daos.agent_dao import _plan_head_row

        for version in ("abc", "0", "-1"):
            with pytest.raises(AgentServiceError) as exc:
                _plan_head_row([SimpleNamespace(asset_version=version)], "id")
            assert exc.value.code is AgentErrorCode.OPERATION_UNKNOWN

    def test_head_row_selects_max_revision(self) -> None:
        from data.persistence.daos.agent_dao import _plan_head_row

        rows = [
            SimpleNamespace(asset_version="1"),
            SimpleNamespace(asset_version="3"),
            SimpleNamespace(asset_version="2"),
        ]
        head, revision = _plan_head_row(rows, "id")

        assert head.asset_version == "3"
        assert revision == 3

    def test_empty_rows_have_no_head(self) -> None:
        from data.persistence.daos.agent_dao import _plan_head_row

        assert _plan_head_row([], "id") == (None, 0)


class TestCommitConfirmationClassification:
    """提交确认通道中断判定：仅传输层中断才视为「可能已提交」。"""

    def test_timeout_and_oserror_are_confirmation_lost(self) -> None:
        from data.persistence.daos.agent_dao import _commit_confirmation_lost

        assert _commit_confirmation_lost(TimeoutError("t")) is True
        assert _commit_confirmation_lost(OSError("o")) is True

    def test_dbapi_connection_invalidated(self) -> None:
        from sqlalchemy.exc import DBAPIError

        from data.persistence.daos.agent_dao import _commit_confirmation_lost

        exc = DBAPIError.instance("select 1", {}, RuntimeError("lost"), RuntimeError, connection_invalidated=True)
        assert _commit_confirmation_lost(exc) is True

    def test_other_errors_are_not_confirmation_lost(self) -> None:
        from data.persistence.daos.agent_dao import _commit_confirmation_lost

        assert _commit_confirmation_lost(ValueError("constraint")) is False


class TestSourceMetadataStaticDecoders:
    """来源元数据静态解码：缺失给安全默认，形态坏一律 OPERATION_UNKNOWN（R21）。"""

    def test_facts_default_empty_and_reject_non_list(self) -> None:
        assert AgentDao._source_facts({}, "id") == ()
        with pytest.raises(AgentServiceError) as exc:
            AgentDao._source_facts({"facts": {"k": 1}}, "id")
        assert exc.value.code is AgentErrorCode.OPERATION_UNKNOWN

    def test_facts_reject_invalid_item(self) -> None:
        with pytest.raises(AgentServiceError, match="source facts are invalid"):
            AgentDao._source_facts({"facts": ["not-a-fact"]}, "id")

    def test_blocks_default_empty_and_reject_non_list(self) -> None:
        assert AgentDao._source_blocks({}, "id") == ()
        with pytest.raises(AgentServiceError, match="are unreadable"):
            AgentDao._source_blocks({"structured_blocks": "raw"}, "id")

    def test_blocks_reject_non_text_item(self) -> None:
        with pytest.raises(AgentServiceError, match=r"structured_blocks\[0\] is not canonical json text"):
            AgentDao._source_blocks({"structured_blocks": [1]}, "id")

    def test_blocks_reject_invalid_json_item(self) -> None:
        with pytest.raises(AgentServiceError, match=r"structured_blocks\[0\] is invalid"):
            AgentDao._source_blocks({"structured_blocks": ["{bad"]}, "id")

    def test_coverage_defaults_unknown_and_accepts_known(self) -> None:
        from data.persistence.daos.agent_dao import SOURCE_COVERAGES

        known = next(iter(SOURCE_COVERAGES))
        assert AgentDao._source_coverage({}, "id") == "unknown"
        assert AgentDao._source_coverage({"coverage": known}, "id") == known
        with pytest.raises(AgentServiceError, match="coverage is invalid"):
            AgentDao._source_coverage({"coverage": "partial-ish"}, "id")

    def test_limitations_default_and_rejects_malformed(self) -> None:
        assert AgentDao._source_limitations({}, "id") == ()
        with pytest.raises(AgentServiceError, match="limitations are unreadable"):
            AgentDao._source_limitations({"limitations": "x"}, "id")
        with pytest.raises(AgentServiceError, match="limitations are invalid"):
            AgentDao._source_limitations({"limitations": ["not-a-limitation"]}, "id")

    def test_owner_columns_consistency(self) -> None:
        assert AgentDao._owner_columns_consistent(
            SimpleNamespace(owner_kind="message", message_id="m1", owner_id="m1", owner_version="1")
        )
        assert not AgentDao._owner_columns_consistent(
            SimpleNamespace(owner_kind="message", message_id="m1", owner_id="m2", owner_version="1")
        )
        assert AgentDao._owner_columns_consistent(
            SimpleNamespace(
                owner_kind="artifact", artifact_id="a1", artifact_version=2, owner_id="a1", owner_version="2"
            )
        )
        assert not AgentDao._owner_columns_consistent(
            SimpleNamespace(
                owner_kind="artifact", artifact_id="a1", artifact_version=None, owner_id="a1", owner_version="2"
            )
        )
        assert AgentDao._owner_columns_consistent(
            SimpleNamespace(owner_kind="asset", asset_id="s1", asset_version="1", owner_id="s1", owner_version="1")
        )
        assert not AgentDao._owner_columns_consistent(SimpleNamespace(owner_kind="unknown"))

    def test_selected_range_defaults_to_locator_and_rejects_bad_payload(self) -> None:
        from core.agent_types import ReadState, SourceKind, SourceLocator, SourceRef, Selection

        ref = SourceRef(
            user_scope="u1",
            source_id="stock:600519.SH",
            version="1",
            digest="d" * 64,
            source_kind=SourceKind.BUSINESS_SNAPSHOT,
            display_name="贵州茅台",
            object_ref=None,
            locator=SourceLocator(locator_kind="source_range", origin_ref=None, selection=Selection(kind="all")),
            available_at=None,
            period=None,
            unit_note=None,
            read_state=ReadState.READY,
            missing_reason=None,
            provenance_refs=(),
        )

        derived = AgentDao._source_selected_range({}, ref, "id")
        assert derived.selection == ref.locator.selection
        with pytest.raises(AgentServiceError, match="selected_range is invalid"):
            AgentDao._source_selected_range({"selected_range": "raw"}, ref, "id")


class TestSkillAndRoleAssetComparisons:
    """技能/角色资产重放比对：类别或摘要不符即 INPUT_CONFLICT（不静默复用旧版本）。"""

    def test_skill_row_kind_mismatch(self) -> None:
        from data.persistence.daos.agent_dao import _compare_skill_asset_row

        row = SimpleNamespace(asset_kind="role")
        request = SimpleNamespace(user_scope="u1", skill_id="s", version="1", content_digest="d" * 64)
        with pytest.raises(AgentServiceError) as exc:
            _compare_skill_asset_row(row, request, {}, "id")
        assert exc.value.code is AgentErrorCode.INPUT_CONFLICT

    def test_skill_row_digest_mismatch(self) -> None:
        from data.persistence.daos.agent_dao import _compare_skill_asset_row

        row = SimpleNamespace(asset_kind="skill", digest="e" * 64, metadata_payload={})
        request = SimpleNamespace(user_scope="u1", skill_id="s", version="1", content_digest="d" * 64)
        with pytest.raises(AgentServiceError, match="differs from stored facts"):
            _compare_skill_asset_row(row, request, {}, "id")

    def test_role_row_kind_mismatch(self) -> None:
        from data.persistence.daos.agent_dao import _compare_role_assignment_row

        row = SimpleNamespace(asset_kind="skill")
        with pytest.raises(AgentServiceError) as exc:
            _compare_role_assignment_row(row, SimpleNamespace(), "d", {}, "u1", (), "id")
        assert exc.value.code is AgentErrorCode.INPUT_CONFLICT

    def test_role_row_digest_mismatch(self) -> None:
        from data.persistence.daos.agent_dao import _compare_role_assignment_row

        row = SimpleNamespace(asset_kind="role", digest="e" * 64, metadata_payload={})
        with pytest.raises(AgentServiceError, match="role version differs"):
            _compare_role_assignment_row(row, SimpleNamespace(), "d" * 64, {}, "u1", (), "id")


class TestManifestAndArtifactSourceRefs:
    """冻结 manifest / 成果载荷中的来源引用：缺键即空，坏形状 fail-closed。"""

    def test_revised_refs_reject_bad_json_and_non_object(self) -> None:
        from data.persistence.daos.agent_dao import _revised_input_source_refs

        with pytest.raises(AgentServiceError, match="not valid JSON"):
            _revised_input_source_refs("{bad", "id")
        with pytest.raises(AgentServiceError, match="must be an object"):
            _revised_input_source_refs("[1]", "id")

    def test_revised_refs_shared_section_must_be_object(self) -> None:
        from data.persistence.daos.agent_dao import _revised_input_source_refs

        with pytest.raises(AgentServiceError, match="shared section must be an object"):
            _revised_input_source_refs('{"shared": []}', "id")

    def test_revised_refs_absent_and_non_list(self) -> None:
        from data.persistence.daos.agent_dao import _revised_input_source_refs

        assert _revised_input_source_refs("{}", "id") == ()
        with pytest.raises(AgentServiceError, match="source_refs must be a list"):
            _revised_input_source_refs('{"source_refs": "x"}', "id")

    def test_revised_refs_invalid_item(self) -> None:
        from data.persistence.daos.agent_dao import _revised_input_source_refs

        with pytest.raises(AgentServiceError, match="source ref is invalid"):
            _revised_input_source_refs('{"source_refs": [{"bad": 1}]}', "id")

    def test_artifact_refs_none_and_non_object(self) -> None:
        assert AgentDao._artifact_source_refs(None, "id") == ()
        assert AgentDao._artifact_source_refs("[1]", "id") == ()
        assert AgentDao._artifact_source_refs('{"trace": "x"}', "id") == ()
        assert AgentDao._artifact_source_refs('{"trace": {}}', "id") == ()

    def test_artifact_refs_unreadable_payload(self) -> None:
        with pytest.raises(AgentServiceError, match="result payload is unreadable"):
            AgentDao._artifact_source_refs("{bad", "id")

    def test_artifact_refs_non_list_and_invalid_item(self) -> None:
        with pytest.raises(AgentServiceError, match="source refs are unreadable"):
            AgentDao._artifact_source_refs('{"trace": {"source_refs": "x"}}', "id")
        with pytest.raises(AgentServiceError, match="source refs are unreadable"):
            AgentDao._artifact_source_refs('{"trace": {"source_refs": [{"bad": 1}]}}', "id")


class TestAnswerSchemaValidation:
    """答复按原问题 schema 校验：schema 不可解释 → POLICY_DENIED，违背 → INPUT_INVALID。"""

    def test_missing_schema_is_unconstrained(self) -> None:
        from data.persistence.daos.agent_dao import _validate_answer_against_question_schema

        _validate_answer_against_question_schema({"approve": True}, None, "id")

    def test_non_object_schema_denied(self) -> None:
        from data.persistence.daos.agent_dao import _validate_answer_against_question_schema

        with pytest.raises(AgentServiceError) as exc:
            _validate_answer_against_question_schema({"approve": True}, "bad-schema", "id")
        assert exc.value.code is AgentErrorCode.POLICY_DENIED

    def test_invalid_json_schema_denied(self) -> None:
        from data.persistence.daos.agent_dao import _validate_answer_against_question_schema

        with pytest.raises(AgentServiceError) as exc:
            _validate_answer_against_question_schema({"approve": True}, {"type": "not-a-type"}, "id")
        assert exc.value.code is AgentErrorCode.POLICY_DENIED

    def test_payload_violation_is_input_invalid(self) -> None:
        from data.persistence.daos.agent_dao import _validate_answer_against_question_schema

        schema = {"type": "object", "properties": {"approve": {"type": "boolean"}}, "required": ["approve"]}
        with pytest.raises(AgentServiceError, match="violates original schema") as exc:
            _validate_answer_against_question_schema({"approve": "yes"}, schema, "id")
        assert exc.value.code is AgentErrorCode.INPUT_INVALID


class TestRepresentationAndProjection:
    """正文三表示派生与可用性投影：空正文不造影子表示，禁用/清理显式标注。"""

    def test_text_representations_empty_and_branches(self) -> None:
        from unittest.mock import patch

        from data.persistence.daos.agent_dao import _text_representations

        assert _text_representations(None, untrusted=True) is None
        with (
            patch("data.persistence.daos.agent_dao.convert_untrusted_text", return_value="U") as untrusted,
            patch("data.persistence.daos.agent_dao.convert_user_text", return_value="S") as user,
        ):
            assert _text_representations("raw", untrusted=True) == "U"
            assert _text_representations("raw", untrusted=False) == "S"
        untrusted.assert_called_once_with("raw")
        user.assert_called_once_with("raw")

    def test_source_projection_available(self) -> None:
        row = SimpleNamespace(disabled_at=None, tombstoned=False, cleaned_at=None)
        assert AgentDao._source_projection(row, ReadState.READY, body_text="正文", frozen_reason=None) == (True, None)

    def test_source_projection_disabled_keeps_frozen_body(self) -> None:
        row = SimpleNamespace(disabled_at="2026-01-01", tombstoned=False, cleaned_at=None)
        assert AgentDao._source_projection(row, ReadState.READY, body_text="正文", frozen_reason=None) == (
            False,
            "source_disabled",
        )

    def test_source_projection_unavailable_and_representation_missing(self) -> None:
        tombstones = SimpleNamespace(disabled_at=None, tombstoned=True, cleaned_at=None)
        assert AgentDao._source_projection(tombstones, ReadState.READY, body_text="正文", frozen_reason=None) == (
            False,
            "source_unavailable",
        )
        clean = SimpleNamespace(disabled_at=None, tombstoned=False, cleaned_at=None)
        assert AgentDao._source_projection(clean, ReadState.READY, body_text=None, frozen_reason=None) == (
            True,
            "representation_not_available",
        )

    def test_delivery_source_state_labels(self) -> None:
        ref = SimpleNamespace(source_digest="d" * 64)
        assert AgentDao._delivery_source_state(None, ref) == "unknown"
        assert AgentDao._delivery_source_state(SimpleNamespace(read_state="bogus"), ref) == "unknown"

        disabled = SimpleNamespace(
            read_state="ready", disabled_at="x", tombstoned=False, cleaned_at=None, digest="d" * 64
        )
        assert AgentDao._delivery_source_state(disabled, ref) == "disabled"

        tombstoned = SimpleNamespace(
            read_state="ready", disabled_at=None, tombstoned=True, cleaned_at=None, digest="d" * 64
        )
        assert AgentDao._delivery_source_state(tombstoned, ref) == "unavailable"

        unread = SimpleNamespace(
            read_state="unread", disabled_at=None, tombstoned=False, cleaned_at=None, digest="d" * 64
        )
        assert AgentDao._delivery_source_state(unread, ref) == "unknown"

        ready = SimpleNamespace(
            read_state="ready", disabled_at=None, tombstoned=False, cleaned_at=None, digest="d" * 64
        )
        assert AgentDao._delivery_source_state(ready, ref) == "available"


class TestPlanProposalRowDecoding:
    """计划提案行解码：正文/就绪态/版本/规范性/摘要任一不符即 OPERATION_UNKNOWN。"""

    @staticmethod
    def _proposal() -> Any:
        from core.agent_types import PlanProposal

        return PlanProposal(execution_id="exec-1", plan_revision=1, items=())

    def _document(self) -> str:
        from core.agent_types import normalize_plan_proposal

        return normalize_plan_proposal(self._proposal())

    def _row(self, **overrides: Any) -> Any:
        from core.agent_types import plan_proposal_digest

        base: dict[str, Any] = {
            "body_text": self._document(),
            "read_state": "ready",
            "asset_version": "1",
            "digest": plan_proposal_digest(self._proposal()),
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_missing_body_rejected(self) -> None:
        from data.persistence.daos.agent_dao import _decode_plan_proposal_row

        for body in (None, ""):
            with pytest.raises(AgentServiceError, match="body missing"):
                _decode_plan_proposal_row(self._row(body_text=body), execution_id="exec-1", identity="id")

    def test_non_ready_row_rejected(self) -> None:
        from data.persistence.daos.agent_dao import _decode_plan_proposal_row

        with pytest.raises(AgentServiceError, match="row is not ready"):
            _decode_plan_proposal_row(self._row(read_state="unread"), execution_id="exec-1", identity="id")

    def test_invalid_document_rejected(self) -> None:
        from data.persistence.daos.agent_dao import _decode_plan_proposal_row

        with pytest.raises(AgentServiceError, match="plan proposal row invalid"):
            _decode_plan_proposal_row(self._row(body_text="{bad"), execution_id="exec-1", identity="id")

    def test_revision_and_canonical_and_digest_mismatches(self) -> None:
        from data.persistence.daos.agent_dao import _decode_plan_proposal_row

        with pytest.raises(AgentServiceError, match="plan revision row mismatch"):
            _decode_plan_proposal_row(self._row(asset_version="2"), execution_id="exec-1", identity="id")

        padded = self._document()  # 非规范形态：多余空白
        with pytest.raises(AgentServiceError, match="plan proposal body is not canonical"):
            _decode_plan_proposal_row(self._row(body_text=padded + "\n"), execution_id="exec-1", identity="id")

        with pytest.raises(AgentServiceError, match="plan proposal digest mismatch"):
            _decode_plan_proposal_row(self._row(digest="e" * 64), execution_id="exec-1", identity="id")

    def test_valid_row_roundtrips(self) -> None:
        from data.persistence.daos.agent_dao import _decode_plan_proposal_row

        proposal = _decode_plan_proposal_row(self._row(), execution_id="exec-1", identity="id")

        assert proposal.execution_id == "exec-1"
        assert proposal.plan_revision == 1

    def test_wire_to_dt_none_passthrough(self) -> None:
        from data.persistence.daos.agent_dao import _wire_to_dt

        assert _wire_to_dt(None) is None


class TestSessionReadGuards:
    """会话首读入参守卫：身份/目标/游标语法非法即 INPUT_INVALID（零 DB 访问）。"""

    async def test_rejects_blank_user_scope(self) -> None:
        from core.agent_types import SessionReadQuery

        with pytest.raises(AgentServiceError) as exc:
            await _dao(_RowConn()).get_session_read(SessionReadQuery(session_id="s1"), user_scope="")
        assert exc.value.code is AgentErrorCode.INPUT_INVALID

    async def test_rejects_blank_session_id(self) -> None:
        from core.agent_types import SessionReadQuery

        with pytest.raises(AgentServiceError) as exc:
            await _dao(_RowConn()).get_session_read(SessionReadQuery(session_id=""), user_scope="u1")
        assert exc.value.code is AgentErrorCode.INPUT_INVALID

    async def test_rejects_invalid_query_shape(self) -> None:
        from core.agent_types import SessionReadQuery

        with pytest.raises(AgentServiceError) as exc:
            await _dao(_RowConn()).get_session_read(SessionReadQuery(session_id="s1", limit=0), user_scope="u1")
        assert exc.value.code is AgentErrorCode.INPUT_INVALID

    async def test_round_target_requires_execution(self) -> None:
        from core.agent_types import SessionReadQuery

        with pytest.raises(AgentServiceError, match="round_id target requires execution_id"):
            await _dao(_RowConn()).get_session_read(SessionReadQuery(session_id="s1", round_id="r1"), user_scope="u1")


class TestCommandInputReplays:
    """命令输入重放比对：摘要命中即重放；旧式摘要则逐事实比对，载荷缺失不算重放。"""

    def test_digest_match_replays(self) -> None:
        from data.persistence.daos.agent_dao import _command_input_replays

        existing = SimpleNamespace(input_digest="abc", expected_revision=1, request_payload=None)
        assert _command_input_replays(
            existing, text="t", manifest_payload="{}", expected_revision=1, command_input_digest="abc"
        )

    def test_legacy_digest_with_missing_payload_does_not_replay(self) -> None:
        from core.agent_types import legacy_command_input_digest
        from data.persistence.daos.agent_dao import _command_input_replays

        legacy = legacy_command_input_digest("想研究白酒")
        existing = SimpleNamespace(input_digest=legacy, expected_revision=3, request_payload=None)

        assert not _command_input_replays(
            existing,
            text="想研究白酒",
            manifest_payload="{}",
            expected_revision=3,
            command_input_digest="new-digest",
        )
