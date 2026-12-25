"""E-02 接收/解码/深度/目录/schema/单结果/留存预算与 deadline 单元测试。

设计（§10.4 / HANDOFF §9）要求上述预算在大量分配之前冻结并执行，恰等通过、
超一拒绝；本测试只验证计量与早拒绝合同，不声明任何产品数值已批准。
入站字节/深度的真实插入点（HTTP 响应流）见 ``test_agent_mcp_inbound_limits.py``；
只能解析后得到的族（目录/解码/schema/单条/留存）的增量计量（超限即中止、不为比较
物化完整文本）见本文件 ``TestIncrementalJsonMetering`` 与 ``TestPreAllocationMetering``。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import pytest

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    MCPBudgetProfile,
    MCPReadOnlyAudit,
    MCPServiceIdentity,
    MCPTransportKind,
    sha256_hex,
)
from services.agent_service.mcp import (
    MCPServerConfig,
    MCPToolDescriptor,
    MCPTransportConfig,
    SharedMCPConnectionManager,
)
from services.agent_service.mcp_budget import (
    JsonDepthScanner,
    MCPBudgetExceeded,
    MCPBudgetGuard,
    MCPDeadline,
    encode_json_text_capped,
    measure_json_bytes,
)
from services.agent_service.mcp_fastmcp import FastMCPSession, MCPSendGate, MCPSessionDiagnostics
from services.agent_service.mcp_tools import (
    MCPToolDispatcher,
    ToolBoundaryAttestation,
    ToolCallRequest,
    ToolCallState,
    ToolDispatchVerdict,
    canonical_arguments_digest,
)

_IDENTITY = MCPServiceIdentity(service_id="svc-local-fs", config_version=1)


def _profile(**overrides: int | None) -> MCPBudgetProfile:
    values: dict[str, int | None] = {
        "receive_bytes": 100,
        "decoded_bytes": 200,
        "structure_depth": 4,
        "catalog_items": 3,
        "catalog_bytes": 100,
        "schema_bytes": 100,
        "single_result_bytes": 50,
        "retention_bytes": 80,
    }
    values.update(overrides)
    return MCPBudgetProfile(**values)


def _guard(**overrides: int | None) -> MCPBudgetGuard:
    return MCPBudgetGuard(_profile(**overrides), identity="svc-local-fs@1")


class TestBudgetAdmission:
    def test_unfrozen_profile_cannot_construct_guard(self) -> None:
        from core.agent_types import AgentErrorCode, AgentServiceError

        with pytest.raises(AgentServiceError) as exc:
            MCPBudgetGuard(MCPBudgetProfile(), identity="svc@1")
        assert exc.value.code is AgentErrorCode.CAPABILITY_UNVERIFIED
        assert "receive_bytes" in exc.value.sanitized_message


class TestReceiveBytes:
    def test_exact_receive_limit_passes(self) -> None:
        guard = _guard(receive_bytes=100)
        guard.receive_bytes(100)
        assert guard.used("receive_bytes") == 100

    def test_one_byte_over_is_rejected(self) -> None:
        guard = _guard(receive_bytes=25)
        guard.receive_bytes(20)
        with pytest.raises(MCPBudgetExceeded) as exc:
            guard.receive_bytes(6)
        assert exc.value.family == "receive_bytes"
        # 超限不计入：账本保持最后一次成功计入的值。
        assert guard.used("receive_bytes") == 20


class TestDecodedBytes:
    def test_compression_amplification_is_measured_after_decode(self) -> None:
        guard = _guard(decoded_bytes=10)
        guard.decoded_bytes(10)
        with pytest.raises(MCPBudgetExceeded) as exc:
            guard.decoded_bytes(1)
        assert exc.value.family == "decoded_bytes"


class TestStructureDepth:
    def test_depth_exactly_at_limit_passes(self) -> None:
        scanner = JsonDepthScanner()
        assert scanner.feed(b'{"a":{"b":{"c":{"d":1}}}}') == 4
        _guard(structure_depth=4).structure_depth(scanner.max_depth)

    def test_depth_over_limit_rejected(self) -> None:
        scanner = JsonDepthScanner()
        scanner.feed(b'{"a":{"b":{"c":{"d":{"e":1}}}}}')
        with pytest.raises(MCPBudgetExceeded) as exc:
            _guard(structure_depth=4).structure_depth(scanner.max_depth)
        assert exc.value.family == "structure_depth"

    def test_braces_inside_strings_do_not_count_as_depth(self) -> None:
        scanner = JsonDepthScanner()
        assert scanner.feed(b'{"a":"{{{{{{"}') == 1
        assert scanner.depth == 0

    def test_chunk_boundaries_do_not_change_depth(self) -> None:
        scanner = JsonDepthScanner()
        for chunk in (b'{"a":', b'{"b":', b"[1,2]", b"}}"):
            scanner.feed(chunk)
        assert scanner.max_depth == 3
        assert scanner.depth == 0

    def test_reset_clears_string_state_so_next_frame_is_scanned(self) -> None:
        """D07-01：未闭合引号状态不得跨帧延续，否则后续括号全部不计。"""

        scanner = JsonDepthScanner()
        scanner.feed(b'"unterminated')
        scanner.reset()
        assert scanner.feed(b'{"a":1}') == 1
        assert scanner.depth == 0

    def test_reset_clears_observed_max_depth(self) -> None:
        scanner = JsonDepthScanner()
        scanner.feed(b'{"a":{"b":1}}')
        assert scanner.max_depth == 2
        scanner.reset()
        assert scanner.max_depth == 0
        assert scanner.depth == 0
        assert scanner.feed(b'{"a":1}') == 1


class TestCatalogAndSchema:
    def test_catalog_items_exact_and_plus_one(self) -> None:
        guard = _guard(catalog_items=2)
        guard.catalog_item()
        guard.catalog_item()
        with pytest.raises(MCPBudgetExceeded) as exc:
            guard.catalog_item()
        assert exc.value.family == "catalog_items"

    def test_catalog_bytes_exact_and_plus_one(self) -> None:
        guard = _guard(catalog_bytes=20)
        guard.catalog_bytes(20)
        with pytest.raises(MCPBudgetExceeded) as exc:
            guard.catalog_bytes(1)
        assert exc.value.family == "catalog_bytes"

    def test_schema_bytes_accumulate_across_tools(self) -> None:
        guard = _guard(schema_bytes=100)
        guard.schema_bytes(60)
        guard.schema_bytes(40)
        with pytest.raises(MCPBudgetExceeded) as exc:
            guard.schema_bytes(1)
        assert exc.value.family == "schema_bytes"


class TestSingleResultAndRetention:
    def test_single_result_is_per_result_not_cumulative(self) -> None:
        """单条结果族按单条比较：两条各 50 字节的小结果都通过，超一才拒绝。"""

        guard = _guard(single_result_bytes=50)
        guard.single_result_bytes(50)
        guard.single_result_bytes(50)
        assert guard.used("single_result_bytes") == 50
        with pytest.raises(MCPBudgetExceeded) as exc:
            guard.single_result_bytes(51)
        assert exc.value.family == "single_result_bytes"

    def test_retention_accumulates_across_operations(self) -> None:
        guard = _guard(retention_bytes=80)
        guard.retention_bytes(50)
        guard.retention_bytes(30)
        with pytest.raises(MCPBudgetExceeded) as exc:
            guard.retention_bytes(1)
        assert exc.value.family == "retention_bytes"


class TestDeadline:
    def test_deadline_counts_down_from_construction_only(self) -> None:
        """单一总 deadline：不因 progress/分片续期，时间轴只前进。"""

        now = [1000.0]
        deadline = MCPDeadline(seconds=30, monotonic=lambda: now[0])
        assert deadline.remaining() == 30

        now[0] += 10
        assert deadline.remaining() == 20
        assert deadline.expired() is False

        now[0] += 20
        assert deadline.remaining() == 0
        assert deadline.expired() is True


@pytest.fixture(autouse=True)
def _no_side_effects() -> None:
    """本模块不触达真实 SDK/网络/数据库。"""


class TestIncrementalJsonMetering:
    """I56：计量必须增量推进，超限即中止，不为比较而物化完整规范文本。"""

    def test_measure_matches_canonical_json_length(self) -> None:
        payload = {"b": [1, 2, {"c": "é"}], "a": None}
        expected = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        size = len(expected.encode("utf-8"))
        assert measure_json_bytes(payload, limit=size) == size

    def test_measure_returns_none_once_over_limit(self) -> None:
        assert measure_json_bytes({"a": "x" * 100}, limit=10) is None

    def test_exhausted_limit_does_not_encode_anything(self) -> None:
        assert measure_json_bytes({"a": 1}, limit=-1) is None
        assert encode_json_text_capped({"a": 1}, limit=-1) == (None, 0)

    def test_capped_text_within_limit_is_identical_to_canonical_json(self) -> None:
        schema = {"type": "object", "properties": {"path": {"type": "string"}}}
        expected = json.dumps(schema, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        text, size = encode_json_text_capped(schema, limit=len(expected.encode("utf-8")))
        assert text == expected
        assert size == len(expected.encode("utf-8"))

    def test_capped_text_over_limit_yields_no_text(self) -> None:
        text, measured = encode_json_text_capped({"type": "object", "description": "x" * 50}, limit=10)
        assert text is None
        assert measured > 10


class _Tool:
    """最小工具描述（``FastMCPSession`` 只读取 ``name`` / ``input_schema``）。"""

    def __init__(self, name: str, input_schema: dict[str, Any]) -> None:
        self.name = name
        self.input_schema = input_schema


class _CallResult:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data


class _FakeClient:
    """返回固定目录/结果的假客户端（不触达 SDK/网络）。"""

    def __init__(self, *, tools: list[_Tool] | None = None, result: dict[str, Any] | None = None) -> None:
        self._tools = list(tools or [])
        self._result: dict[str, Any] = {"content": []} if result is None else result

    async def list_tools(self) -> list[_Tool]:
        return list(self._tools)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> _CallResult:
        return _CallResult(self._result)


def _session(
    client: _FakeClient,
    *,
    profile: MCPBudgetProfile,
) -> FastMCPSession:
    return FastMCPSession(
        cast(Any, client),
        config=MCPServerConfig(
            identity=_IDENTITY,
            display_name="svc-local-fs",
            transport=MCPTransportConfig(kind=MCPTransportKind.STDIO, command="server.exe"),
            budget=profile,
        ),
        guard=MCPBudgetGuard(profile, identity="svc-local-fs@1"),
        gate=MCPSendGate(
            alive=lambda: True,
            deadline_factory=lambda seconds: MCPDeadline(seconds=seconds),
            identity="svc-local-fs@1",
        ),
        diagnostics=MCPSessionDiagnostics(),
        stderr_drain=None,
        on_close=lambda: None,
    )


class TestPreAllocationMetering:
    """I56：目录/schema/解码在超限时于增量计量处拒绝（不先物化完整文本）。"""

    async def test_oversized_schema_is_rejected_without_full_text(self) -> None:
        schema = {"type": "object", "description": "x" * 200}
        session = _session(_FakeClient(tools=[_Tool("read_file", schema)]), profile=_profile(schema_bytes=20))

        with pytest.raises(MCPBudgetExceeded) as exc:
            await session.list_tools(deadline_s=30)

        assert exc.value.family == "schema_bytes"

    async def test_catalog_item_beyond_limit_is_rejected(self) -> None:
        tools = [_Tool(f"tool-{index}", {}) for index in range(3)]
        session = _session(_FakeClient(tools=tools), profile=_profile(catalog_items=2))

        with pytest.raises(MCPBudgetExceeded) as exc:
            await session.list_tools(deadline_s=30)

        assert exc.value.family == "catalog_items"

    async def test_catalog_items_exactly_at_limit_pass(self) -> None:
        tools = [_Tool(f"tool-{index}", {}) for index in range(2)]
        session = _session(_FakeClient(tools=tools), profile=_profile(catalog_items=2))

        descriptors = await session.list_tools(deadline_s=30)

        assert [descriptor.name for descriptor in descriptors] == ["tool-0", "tool-1"]

    async def test_decoded_bytes_exact_boundary_passes(self) -> None:
        payload = {"echo": "a"}
        session = _session(_FakeClient(result=payload), profile=_profile(decoded_bytes=len(b'{"echo":"a"}')))

        assert await session.call_tool("echo", {"text": "a"}, deadline_s=30) == payload

    async def test_decoded_bytes_one_over_is_rejected(self) -> None:
        payload = {"echo": "a"}
        session = _session(_FakeClient(result=payload), profile=_profile(decoded_bytes=len(b'{"echo":"a"}') - 1))

        with pytest.raises(MCPBudgetExceeded) as exc:
            await session.call_tool("echo", {"text": "a"}, deadline_s=30)

        assert exc.value.family == "decoded_bytes"


# ---------------------------------------------------------------------------
# D08-07：调用门的预算族分流（异常穿透 + 在途归属释放/保留）
# ---------------------------------------------------------------------------

_FINGERPRINT = sha256_hex(b"impl")
_EMPTY_SCHEMA = '{"type":"object","properties":{}}'
_DESCRIPTOR = MCPToolDescriptor("read_file", _EMPTY_SCHEMA)
_BOUNDARY_DIGEST = sha256_hex(b"boundary")


def _dispatcher_profile(**overrides: int | None) -> MCPBudgetProfile:
    """调用门用例的宽预算：默认各族都不触发，仅被测族收紧。"""

    values: dict[str, int | None] = {
        "receive_bytes": 10_000,
        "decoded_bytes": 10_000,
        "structure_depth": 16,
        "catalog_items": 10,
        "catalog_bytes": 10_000,
        "schema_bytes": 10_000,
        "single_result_bytes": 10_000,
        "retention_bytes": 10_000,
    }
    values.update(overrides)
    return MCPBudgetProfile(**values)


class _DispatcherStore:
    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config

    async def load(self, identity: MCPServiceIdentity) -> MCPServerConfig | None:
        return self.config if identity == _IDENTITY else None

    async def save(self, config: MCPServerConfig) -> None:
        self.config = config

    async def delete(self, identity: MCPServiceIdentity) -> bool:
        return False


class _DispatcherProbe:
    async def probe(self, config: MCPServerConfig) -> str | None:
        return _FINGERPRINT


class _NoFrozenUsers:
    async def frozen_users(self, identity: MCPServiceIdentity) -> tuple[str, ...]:
        return ()


class _DispatcherSession:
    """可注入预算异常/关闭失败的会话替身（不触达 SDK/网络）。"""

    def __init__(
        self,
        *,
        raises: BaseException | None = None,
        result: dict[str, Any] | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self.raises = raises
        self.result = result if result is not None else {"content": []}
        self.close_error = close_error
        self.calls: list[tuple[str, dict[str, Any], int]] = []
        self.closed = False

    async def list_tools(self, *, deadline_s: int) -> tuple[MCPToolDescriptor, ...]:
        return (_DESCRIPTOR,)

    async def call_tool(self, name: str, arguments: dict[str, Any], *, deadline_s: int) -> dict[str, Any]:
        self.calls.append((name, arguments, deadline_s))
        if self.raises is not None:
            raise self.raises
        return self.result

    async def aclose(self) -> None:
        if self.close_error is not None:
            raise self.close_error
        self.closed = True


class _ReconnectingSession(_DispatcherSession):
    """首次调用期间旧连接断线（``reconnect`` 时再被重连替换），随后才收到入站预算超限。"""

    manager: SharedMCPConnectionManager

    def __init__(self, *, reconnect: bool = True) -> None:
        super().__init__()
        self.reconnect = reconnect

    async def call_tool(self, name: str, arguments: dict[str, Any], *, deadline_s: int) -> dict[str, Any]:
        self.calls.append((name, arguments, deadline_s))
        await self.manager.mark_session_lost(_IDENTITY)
        if self.reconnect:
            await self.manager.connect(_IDENTITY)
        raise MCPBudgetExceeded("receive_bytes", "svc-local-fs@1")


class _DispatcherFactory:
    """首个会话用于首次启连；提供给 ``replacement`` 时供断线重连再取一个会话。"""

    def __init__(self, session: _DispatcherSession, replacement: _DispatcherSession | None = None) -> None:
        self.session = session
        self.replacement = replacement
        self.opened: list[_DispatcherSession] = []

    async def open(self, config: MCPServerConfig, *, guard: MCPBudgetGuard | None = None) -> _DispatcherSession:
        if self.replacement is not None and self.opened:
            self.opened.append(self.replacement)
            return self.replacement
        self.opened.append(self.session)
        return self.session


class _PermissiveValidator:
    def validate(self, schema_json: str, arguments: dict[str, Any]) -> None:
        return None


class _ClaimedGrants:
    def __init__(self) -> None:
        self.claims: list[str] = []

    async def claim(
        self,
        *,
        identity: MCPServiceIdentity,
        tool_name: str,
        operation_id: str,
        schema_digest: str,
        arguments_digest: str,
        audit_scope_digest: str,
        boundary_digest: str,
    ) -> ToolDispatchVerdict:
        self.claims.append(operation_id)
        return ToolDispatchVerdict.CLAIMED


class _StableBoundary:
    async def attest(self) -> ToolBoundaryAttestation:
        return ToolBoundaryAttestation(_BOUNDARY_DIGEST)


def _dispatcher_config(budget: MCPBudgetProfile) -> MCPServerConfig:
    return MCPServerConfig(
        identity=_IDENTITY,
        display_name="svc-local-fs",
        transport=MCPTransportConfig(
            kind=MCPTransportKind.STREAMABLE_HTTP,
            url="https://mcp.example.test/tools",
            http_risk_approved=True,
        ),
        budget=budget,
        audit=MCPReadOnlyAudit(
            service=_IDENTITY,
            tool_scope=("read_file",),
            implementation_fingerprint=_FINGERPRINT,
            evidence_source="local-executable-inspection",
            reviewed_at="2026-11-13T00:00:00.000000Z",
            invalidation_conditions=("executable",),
        ),
    )


async def _dispatcher(
    *,
    session: _DispatcherSession,
    budget: MCPBudgetProfile,
    replacement: _DispatcherSession | None = None,
) -> tuple[MCPToolDispatcher, SharedMCPConnectionManager, _ClaimedGrants]:
    manager = SharedMCPConnectionManager(
        store=_DispatcherStore(_dispatcher_config(budget)),
        factory=_DispatcherFactory(session, replacement),
        probe=_DispatcherProbe(),
        usage=_NoFrozenUsers(),
    )
    await manager.connect(_IDENTITY)
    grants = _ClaimedGrants()
    dispatcher = MCPToolDispatcher(
        manager=manager,
        validator=_PermissiveValidator(),
        grants=grants,
        boundary=_StableBoundary(),
    )
    return dispatcher, manager, grants


def _request(operation_id: str = "op-1", *, connection_generation: int = 1) -> ToolCallRequest:
    arguments: dict[str, Any] = {"path": "a.txt"}
    return ToolCallRequest(
        identity=_IDENTITY,
        tool_name="read_file",
        arguments=arguments,
        arguments_digest=canonical_arguments_digest(arguments),
        catalog=(_DESCRIPTOR,),
        role_tools=("read_file",),
        request_tools=("read_file",),
        permission_tools=("read_file",),
        operation_id=operation_id,
        connection_generation=connection_generation,
        boundary_digest=_BOUNDARY_DIGEST,
    )


class TestDispatcherBudgetFamilyRouting:
    """D08-07：预算超限必须穿透到调用方（叶运行以 BUDGET_BLOCKED 终止），

    并严格按族分流在途归属：传输已完成族释放归属、连接继续可用；入站中途截断族
    保留归属并按 fail-closed 拆会话（I53）。
    """

    async def test_decoded_bytes_exceeded_propagates_and_releases_ownership(self) -> None:
        session = _DispatcherSession(raises=MCPBudgetExceeded("decoded_bytes", "svc-local-fs@1"))
        dispatcher, manager, _grants = await _dispatcher(session=session, budget=_dispatcher_profile())

        with pytest.raises(MCPBudgetExceeded) as exc:
            await dispatcher.call(_request())

        assert exc.value.family == "decoded_bytes"
        # 穿透为 BUDGET_BLOCKED：调用方（ToolRuntime）据此终止叶运行，而非折成 UNKNOWN 结果。
        assert exc.value.code is AgentErrorCode.BUDGET_BLOCKED
        assert [call[0] for call in session.calls] == ["read_file"]
        # 传输已完成（结果已完整到达本端后计量超限）：归属释放，连接继续可用。
        assert manager.in_flight_operations(_IDENTITY) == ()
        assert manager.is_connected(_IDENTITY) is True
        assert session.closed is False

    async def test_single_result_bytes_exceeded_propagates_and_releases_ownership(self) -> None:
        session = _DispatcherSession(result={"content": [{"type": "text", "text": "x" * 100}]})
        dispatcher, manager, _grants = await _dispatcher(
            session=session, budget=_dispatcher_profile(single_result_bytes=10)
        )

        with pytest.raises(MCPBudgetExceeded) as exc:
            await dispatcher.call(_request())

        assert exc.value.family == "single_result_bytes"
        assert exc.value.code is AgentErrorCode.BUDGET_BLOCKED
        assert manager.in_flight_operations(_IDENTITY) == ()
        assert manager.is_connected(_IDENTITY) is True
        assert session.closed is False

    async def test_retention_bytes_exceeded_propagates_and_releases_ownership(self) -> None:
        session = _DispatcherSession()
        dispatcher, manager, _grants = await _dispatcher(session=session, budget=_dispatcher_profile(retention_bytes=5))

        with pytest.raises(MCPBudgetExceeded) as exc:
            await dispatcher.call(_request())

        assert exc.value.family == "retention_bytes"
        assert exc.value.code is AgentErrorCode.BUDGET_BLOCKED
        assert manager.in_flight_operations(_IDENTITY) == ()
        assert manager.is_connected(_IDENTITY) is True
        assert session.closed is False

    async def test_receive_bytes_exceeded_retains_ownership_and_tears_down_session(self) -> None:
        session = _DispatcherSession(raises=MCPBudgetExceeded("receive_bytes", "svc-local-fs@1"))
        dispatcher, manager, _grants = await _dispatcher(session=session, budget=_dispatcher_profile())

        with pytest.raises(MCPBudgetExceeded) as exc:
            await dispatcher.call(_request())

        assert exc.value.family == "receive_bytes"
        assert exc.value.code is AgentErrorCode.BUDGET_BLOCKED
        # 流中途截断：fail-closed 拆会话（连接随即不再登记，新派发在 gate 前被拒）。
        assert session.closed is True
        assert manager.is_connected(_IDENTITY) is False
        # 归属在 owner 句柄真实退出被确认后才清（此处关闭已确认，故为空）。
        assert manager.in_flight_operations(_IDENTITY) == ()

    async def test_structure_depth_exceeded_retains_ownership_and_tears_down_session(self) -> None:
        session = _DispatcherSession(raises=MCPBudgetExceeded("structure_depth", "svc-local-fs@1"))
        dispatcher, manager, _grants = await _dispatcher(session=session, budget=_dispatcher_profile())

        with pytest.raises(MCPBudgetExceeded) as exc:
            await dispatcher.call(_request())

        assert exc.value.family == "structure_depth"
        assert exc.value.code is AgentErrorCode.BUDGET_BLOCKED
        assert session.closed is True
        assert manager.is_connected(_IDENTITY) is False
        assert manager.in_flight_operations(_IDENTITY) == ()

    async def test_unconfirmed_session_close_keeps_ownership_and_surfaces_budget_error(self) -> None:
        """关闭未确认：归属仍保留（I17/I53），且关闭失败不得掩盖预算超限本身。"""

        session = _DispatcherSession(
            raises=MCPBudgetExceeded("receive_bytes", "svc-local-fs@1"),
            close_error=RuntimeError("close failed"),
        )
        dispatcher, manager, _grants = await _dispatcher(session=session, budget=_dispatcher_profile())

        with pytest.raises(MCPBudgetExceeded) as exc:
            await dispatcher.call(_request())

        assert exc.value.family == "receive_bytes"
        assert session.closed is False
        assert manager.is_connected(_IDENTITY) is False
        assert manager.in_flight_operations(_IDENTITY) == ("op-1",)

    async def test_cancellation_during_session_teardown_propagates(self) -> None:
        """拆会话期间被取消：``CancelledError`` 原样传播（R2），不折成预算异常。"""

        session = _DispatcherSession(
            raises=MCPBudgetExceeded("structure_depth", "svc-local-fs@1"),
            close_error=asyncio.CancelledError(),
        )
        dispatcher, _manager, _grants = await _dispatcher(session=session, budget=_dispatcher_profile())

        with pytest.raises(asyncio.CancelledError) as cancelled:
            await dispatcher.call(_request())

        # 取消优先于预算异常传播：不得折成 BUDGET_BLOCKED，也不得伪装成已关闭。
        assert not isinstance(cancelled.value, MCPBudgetExceeded)
        assert session.closed is False

    async def test_teardown_skips_connection_replaced_during_failed_call(self) -> None:
        """本次调用期间连接已被断线重连替换：不得把新连接当作坏连接拆掉。"""

        replacement = _DispatcherSession()
        lost = _ReconnectingSession()
        dispatcher, manager, _grants = await _dispatcher(
            session=lost, budget=_dispatcher_profile(), replacement=replacement
        )
        lost.manager = manager

        with pytest.raises(MCPBudgetExceeded) as exceeded:
            await dispatcher.call(_request())

        assert exceeded.value.family == "receive_bytes"
        # 新连接不受影响：仍登记且未被关闭，后续调用可正常派发到它。
        assert manager.is_connected(_IDENTITY) is True
        assert replacement.closed is False
        assert lost.closed is True

        outcome = await dispatcher.call(_request("op-2", connection_generation=2))

        assert outcome.state is ToolCallState.COMPLETED
        assert [call[0] for call in replacement.calls] == ["read_file"]

    async def test_teardown_is_skipped_when_session_already_lost(self) -> None:
        """会话已在本次调用期间断线明示移除：不重复拆除，预算超限仍穿透。"""

        lost = _ReconnectingSession(reconnect=False)
        dispatcher, manager, _grants = await _dispatcher(session=lost, budget=_dispatcher_profile())
        lost.manager = manager

        with pytest.raises(MCPBudgetExceeded) as exceeded:
            await dispatcher.call(_request())

        assert exceeded.value.family == "receive_bytes"
        assert manager.is_connected(_IDENTITY) is False
        assert lost.closed is True

    async def test_inbound_exceeded_blocks_next_dispatch_on_torn_down_connection(self) -> None:
        """拆会话后同一调用门不得再派发到该连接（零 claim/零外发，fail-closed）。"""

        session = _DispatcherSession(raises=MCPBudgetExceeded("receive_bytes", "svc-local-fs@1"))
        dispatcher, _manager, grants = await _dispatcher(session=session, budget=_dispatcher_profile())

        with pytest.raises(MCPBudgetExceeded) as exceeded:
            await dispatcher.call(_request())

        assert exceeded.value.family == "receive_bytes"
        assert exceeded.value.code is AgentErrorCode.BUDGET_BLOCKED

        with pytest.raises(AgentServiceError) as refused:
            await dispatcher.call(_request("op-2"))

        assert refused.value.code is AgentErrorCode.CONFIG_UNAVAILABLE
        assert grants.claims == ["op-1"]
        assert [call[0] for call in session.calls] == ["read_file"]
