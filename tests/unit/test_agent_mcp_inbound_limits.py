"""I03：MCP 入站限额必须绑定真实插入点（解析前拒绝），无插入点即准入拒绝。

缺陷复核（修复前）：连接管理器只校验预算「有值」（``is_admitted``）就准入，而目录/
解码在 SDK 构造完整对象之后才计；``receive_bytes`` / ``structure_depth`` 的前置辅助
函数没有任何调用点。本文件证明修复后的合同：

1. 大帧（超限单条消息）在字节交付 SDK 之前拒绝；
2. 深 JSON 在完整帧到达之前拒绝（增量扫描，不做完整解析）；
3. progress 帧洪泛超出接收预算即拒绝（且不续期 deadline）；
4. 有真实插入点的传输（streamable HTTP / SSE）准入通过；
5. stdio 的前置限额族已绑定真实插入点（``_BudgetedLineReader.feed``），保存与启连均准入；
6. 取消沿入站包装层原样传播（不吞 ``CancelledError``）；
7. 压缩响应无法前置判定帧长/深度，显式拒绝而不是按「未限流」放行。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx2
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
    MCP_INBOUND_LIMIT_BINDINGS,
    PRE_PARSE_LIMIT_FAMILIES,
    MCPBudgetExceeded,
    MCPBudgetGuard,
    missing_pre_parse_bindings,
)
from services.agent_service.mcp_fastmcp import (
    MCPSessionDiagnostics,
    _ApprovedHTTPTarget,
    _BudgetedInboundStream,
    _guarded_http_client,
)

_URL = "https://mcp.example.test/rpc"
_SCHEMA = '{"type":"object","properties":{}}'
_FINGERPRINT = sha256_hex(b"mcp-local-implementation")


def _budget(**overrides: int | None) -> MCPBudgetProfile:
    values: dict[str, int | None] = {
        "receive_bytes": 1000,
        "decoded_bytes": 2000,
        "structure_depth": 8,
        "catalog_items": 10,
        "catalog_bytes": 10_000,
        "schema_bytes": 10_000,
        "single_result_bytes": 10_000,
        "retention_bytes": 20_000,
    }
    values.update(overrides)
    return MCPBudgetProfile(**values)


def _guard(**overrides: int | None) -> MCPBudgetGuard:
    return MCPBudgetGuard(_budget(**overrides), identity="svc-test@1")


class _ChunkedBody(httpx2.AsyncByteStream):
    """按块产出响应的字节流；记录真正被底层拉取的块（证明「未送达即拒绝」）。"""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.pulled: list[bytes] = []
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.pulled.append(chunk)
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class _StreamingTransport(httpx2.AsyncBaseTransport):
    """返回流式响应（不预读 content），使被包装的响应流成为唯一字节来源。"""

    def __init__(self, body: httpx2.AsyncByteStream, *, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self._headers = headers or {}
        self.requests = 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.requests += 1
        return httpx2.Response(200, headers=self._headers, stream=self._body, request=request)

    async def aclose(self) -> None:
        return None


def _client(
    body: httpx2.AsyncByteStream,
    *,
    guard: MCPBudgetGuard,
    headers: dict[str, str] | None = None,
) -> tuple[httpx2.AsyncClient, MCPSessionDiagnostics]:
    diagnostics = MCPSessionDiagnostics()
    factory = _guarded_http_client(
        _ApprovedHTTPTarget.from_url(_URL),
        diagnostics,
        "svc-test@1",
        inner=_StreamingTransport(body, headers=headers),
        inbound=guard,
    )
    return factory(), diagnostics


class TestPreParseLimits:
    async def test_single_frame_over_receive_budget_is_refused_before_delivery(self) -> None:
        """大帧：第 3 块即超出接收预算，后续块从未拉取，完整消息从未组装。"""

        body = _ChunkedBody([b"x" * 10] * 10)
        client, _diagnostics = _client(body, guard=_guard(receive_bytes=25))

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "receive_bytes"
        assert len(body.pulled) == 3

    async def test_deep_json_is_refused_before_the_frame_completes(self) -> None:
        """深 JSON：深度在第 3 块即超限，末块从未送达（判定先于完整帧/解析）。"""

        body = _ChunkedBody([b'{"a":', b'{"b":', b'{"c":{"d":{"e":1}', b"}}}}"])
        client, _diagnostics = _client(body, guard=_guard(receive_bytes=1000, structure_depth=3))

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"
        assert len(body.pulled) == 3
        # 拒绝类型是预算错误（不是 JSONDecodeError/ValidationError）：说明没有走完整解析。
        assert not isinstance(exc.value, ValueError)

    async def test_progress_frames_cannot_exceed_receive_budget(self) -> None:
        """progress 帧同样是入站字节：超出接收预算的第三帧不会被送达。"""

        frame = b'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":1}}\n\n'
        body = _ChunkedBody([frame] * 4)
        client, _diagnostics = _client(body, guard=_guard(receive_bytes=len(frame) * 2))

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "receive_bytes"
        assert len(body.pulled) == 3

    async def test_compressed_response_is_refused_as_unverifiable(self) -> None:
        """压缩响应无法前置判定帧长/深度：拒绝，且不拉取任何字节。"""

        body = _ChunkedBody([b"\x1f\x8bcompressed"])
        client, diagnostics = _client(body, guard=_guard(), headers={"content-encoding": "gzip"})

        with pytest.raises(AgentServiceError) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.code is AgentErrorCode.CAPABILITY_UNVERIFIED
        assert body.pulled == []
        assert body.closed is True
        assert diagnostics.protocol_errors == ["inbound_content_encoding_unverifiable"]

    async def test_cancellation_propagates_through_inbound_wrapper(self) -> None:
        """取消必须原样传播（R2）：包装层不捕获 BaseException。"""

        class _Cancelling(httpx2.AsyncByteStream):
            def __init__(self) -> None:
                self.yielded = 0

            async def __aiter__(self) -> AsyncIterator[bytes]:
                self.yielded += 1
                yield b'{"a":'
                raise asyncio.CancelledError()

            async def aclose(self) -> None:
                return None

        stream = _Cancelling()
        client, _diagnostics = _client(stream, guard=_guard())

        with pytest.raises(asyncio.CancelledError) as exc:
            async with client:
                await client.get(_URL)

        # 类型原样穿透（未被转译为 AgentServiceError），且包装层确实读到首个分片。
        assert type(exc.value) is asyncio.CancelledError
        assert stream.yielded == 1


def _deep_json(depth: int) -> bytes:
    """构造 ``depth`` 层嵌套的合法 JSON 文档。"""

    return b'{"a":' * depth + b"null" + b"}" * depth


_SSE_HEADERS = {"content-type": "text/event-stream"}


class TestSseStructureDepth:
    """D07-01：SSE 只计 ``data:`` 载荷，注释/字段行与事件边界不得污染深度判定。"""

    async def test_comment_quote_cannot_hide_deep_json_event(self) -> None:
        """注释行里的未闭合引号不得让后续事件的深层 JSON 逃过扫描。"""

        body = _ChunkedBody([b': "\n', b"data: " + _deep_json(200) + b"\n\n"])
        client, diagnostics = _client(
            body, guard=_guard(receive_bytes=100_000, structure_depth=8), headers=_SSE_HEADERS
        )

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"
        assert len(body.pulled) == 2
        # 拒绝发生在解析之前（不是 JSONDecodeError/ValidationError）。
        assert not isinstance(exc.value, ValueError)
        assert diagnostics.protocol_errors == []

    async def test_event_boundary_resets_after_unterminated_data_string(self) -> None:
        """上一事件 data 载荷中的未闭合引号，不得污染下一事件的深度判定。"""

        body = _ChunkedBody([b'data: "\n\n', b"data: " + _deep_json(200) + b"\n\n"])
        client, _diagnostics = _client(
            body, guard=_guard(receive_bytes=100_000, structure_depth=8), headers=_SSE_HEADERS
        )

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"

    async def test_depth_accumulates_across_data_lines_within_one_event(self) -> None:
        """事件内多行 data 会被 SDK 拼接为同一载荷：深度必须连续累计。"""

        body = _ChunkedBody(
            [
                b'data: {"a":{"b":\n',
                b'data: {"c":{"d":1}}\n',
                b"\n",
            ]
        )
        client, _diagnostics = _client(body, guard=_guard(receive_bytes=1000, structure_depth=3), headers=_SSE_HEADERS)

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"

    async def test_normal_sse_is_delivered_without_false_positive(self) -> None:
        """注释、event/id/retry 字段与字符串内的括号都不得触发误报。"""

        frames = [
            b": keep-alive {{{{{{\n",
            b"event: message\n",
            b"id: 1\n",
            b"retry: 1000\n",
            b'data: {"jsonrpc":"2.0","id":1,"result":{"text":"[[[[{{{{"}}\n',
            b"\n",
        ]
        body = _ChunkedBody(list(frames))
        client, _diagnostics = _client(body, guard=_guard(receive_bytes=1000, structure_depth=4), headers=_SSE_HEADERS)

        async with client:
            response = await client.get(_URL)
            payload = await response.aread()

        assert payload == b"".join(frames)

    async def test_comment_line_with_cr_terminator_cannot_swallow_data(self) -> None:
        """``\\r`` 也是合法行终止符：它后面的 ``data:`` 必须仍被扫描。"""

        body = _ChunkedBody([b": ignore\rdata: " + _deep_json(200) + b"\r\r"])
        client, _diagnostics = _client(
            body, guard=_guard(receive_bytes=100_000, structure_depth=8), headers=_SSE_HEADERS
        )

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"

    async def test_json_content_type_with_sse_parameter_is_still_scanned_as_json(self) -> None:
        """媒体类型按分号前精确判定，参数里出现 ``text/event-stream`` 不得改走 SSE 扫描。"""

        body = _ChunkedBody([_deep_json(200)])
        client, _diagnostics = _client(
            body,
            guard=_guard(receive_bytes=100_000, structure_depth=8),
            headers={"content-type": "application/json; x=text/event-stream"},
        )

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"


class TestSseIncrementalScan:
    """D08-06：``data:`` 载荷必须在本块交付下游之前逐段计入结构深度。

    修复前 ``_scan_event_stream`` 只在见到行终止符时才扫描：跨多块的超深单行
    ``data:`` 在被 ``yield`` 给 SDK 之前完全未判定，EOF 无尾随换行时更是整段跳过。
    下列用例断言超限在本块交付之前即抛出，且拒绝仍以 ``MCPBudgetExceeded`` 类型抵达。
    """

    async def test_deep_data_payload_spanning_chunks_is_refused_before_delivery(self) -> None:
        """跨块的单行超深 ``data:``：第二块从未被拉取（首块即拒）。"""

        body = _ChunkedBody([b"data: " + b"[" * 24, b"]" * 24 + b"\n\n"])
        client, _diagnostics = _client(
            body, guard=_guard(receive_bytes=100_000, structure_depth=8), headers=_SSE_HEADERS
        )

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"
        assert len(body.pulled) == 1
        # 拒绝类型是预算错误（不是 JSONDecodeError/ValidationError）：未走完整解析。
        assert not isinstance(exc.value, ValueError)

    async def test_first_deep_chunk_raises_before_any_yield(self) -> None:
        """超限块在 ``yield`` 之前即抛：下游一个字节都拿不到。"""

        stream = _BudgetedInboundStream(
            _ChunkedBody([b"data: " + b"[" * 24, b"]" * 24 + b"\n\n"]),
            guard=_guard(receive_bytes=100_000, structure_depth=8),
            sse=True,
        )
        delivered: list[bytes] = []

        with pytest.raises(MCPBudgetExceeded) as exc:
            async for chunk in stream:
                delivered.append(chunk)

        assert exc.value.family == "structure_depth"
        assert delivered == []

    async def test_unterminated_payload_without_trailing_newline_is_refused(self) -> None:
        """EOF 无尾随换行：超深载荷同样在交付前拒绝（不再整行缓冲到流结束才判）。"""

        body = _ChunkedBody([b'data: {"a":{"b":{"c":{"d":1}}}}'])
        client, _diagnostics = _client(
            body, guard=_guard(receive_bytes=100_000, structure_depth=3), headers=_SSE_HEADERS
        )

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"
        assert len(body.pulled) == 1

    async def test_shallow_unterminated_payload_at_eof_is_delivered(self) -> None:
        """无尾随换行的浅层载荷不得误报：字节原样交付。"""

        payload = b'data: {"a":1}'
        body = _ChunkedBody([payload])
        client, _diagnostics = _client(body, guard=_guard(receive_bytes=1000, structure_depth=4), headers=_SSE_HEADERS)

        async with client:
            response = await client.get(_URL)
            assert await response.aread() == payload

    async def test_field_name_split_across_chunks_is_scanned_as_data(self) -> None:
        """``data:`` 自身跨块拆分：行首缓冲期内的载荷不得漏扫。"""

        body = _ChunkedBody([b"da", b'ta: {"a":{"b":1}}', b"\n\n"])
        client, _diagnostics = _client(body, guard=_guard(receive_bytes=1000, structure_depth=1), headers=_SSE_HEADERS)

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"
        assert len(body.pulled) == 2

    async def test_crlf_split_across_chunks_keeps_event_depth_accumulating(self) -> None:
        """块尾 ``\\r`` + 下一块 ``\\n`` 属同一终止符：不得多算空行而复位累计深度。"""

        body = _ChunkedBody([b'data: {"a":{"b":\r', b'\ndata: {"c":{"d":1}}\n\n'])
        client, _diagnostics = _client(body, guard=_guard(receive_bytes=1000, structure_depth=3), headers=_SSE_HEADERS)

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"
        assert len(body.pulled) == 2

    async def test_crlf_split_after_non_data_line_does_not_reset_event_depth(self) -> None:
        """非 ``data`` 行的块尾 ``\\r`` 与下一块 ``\\n`` 同属一个终止符：不得误当空行复位。

        误复位会让攻击者在同一事件内用 ``id: x\\r``（CR/LF 跨块）清空已累计深度，
        从而把超深载荷切成多段绕过 ``structure_depth``。
        """

        body = _ChunkedBody([b'data: {"a":{"b":', b"\r", b"\nid: x\r", b'\ndata: {"c":1}\n\n'])
        client, _diagnostics = _client(body, guard=_guard(receive_bytes=1000, structure_depth=2), headers=_SSE_HEADERS)

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"
        assert len(body.pulled) == 4

    async def test_odd_short_lines_and_chunked_events_are_delivered_without_false_positive(self) -> None:
        """短注释行、无冒号的 ``data`` 行与多事件分块：不误报且字节原样交付。"""

        frames = [b":\n", b"event: message\n", b"data\n", b'data: {"a":1}\n', b"\n", b'data: {"b":', b"2}\n\n"]
        body = _ChunkedBody(list(frames))
        client, _diagnostics = _client(body, guard=_guard(receive_bytes=1000, structure_depth=4), headers=_SSE_HEADERS)

        async with client:
            response = await client.get(_URL)
            assert await response.aread() == b"".join(frames)


class TestInboundCharsetGate:
    """D08-06 复核新发现：声明字符集不是 UTF-8 时字节级结构门禁与 SDK 解码漂移。

    SDK（``httpx2.EventSource`` / ``Response.json``）按响应 ``charset`` **解码后**再
    切行与解析，而预解析门禁扫的是**原始字节**：``charset=utf-16`` 下 ``data:`` 前缀
    在字节层根本无法匹配（NUL 交错），超深载荷因此完全不经过 ``structure_depth``
    （等价于同族已显式拒绝的压缩响应：无法前置核验即不放行）。
    """

    async def test_utf16_event_stream_is_refused_before_any_byte_is_pulled(self) -> None:
        """``charset=utf-16`` 的 SSE：拒绝且零拉取（不按「预算有值」放行）。"""

        body = _ChunkedBody([("data: " + "[" * 24 + "\n\n").encode("utf-16")])
        client, diagnostics = _client(
            body,
            guard=_guard(receive_bytes=100_000, structure_depth=8),
            headers={"content-type": "text/event-stream; charset=utf-16"},
        )

        with pytest.raises(AgentServiceError) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.code is AgentErrorCode.CAPABILITY_UNVERIFIED
        assert body.pulled == []
        assert diagnostics.protocol_errors == ["inbound_charset_unverifiable"]

    async def test_utf16_json_body_is_refused_before_any_byte_is_pulled(self) -> None:
        """``charset=UTF-16`` 的 JSON 体同样无法字节级核验（大小写不敏感）。"""

        body = _ChunkedBody(['{"a":{"b":1}}'.encode("utf-16")])
        client, _diagnostics = _client(
            body,
            guard=_guard(receive_bytes=100_000, structure_depth=8),
            headers={"content-type": "application/json; charset=UTF-16"},
        )

        with pytest.raises(AgentServiceError) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.code is AgentErrorCode.CAPABILITY_UNVERIFIED
        assert body.pulled == []

    async def test_utf8_charset_parameter_keeps_sse_depth_scanning_active(self) -> None:
        """显式声明 ``charset="UTF-8"``（带引号）不影响判定，超深载荷照常卡住。"""

        body = _ChunkedBody([b"data: " + b"[" * 24, b"]" * 24 + b"\n\n"])
        client, _diagnostics = _client(
            body,
            guard=_guard(receive_bytes=100_000, structure_depth=8),
            headers={"content-type": 'text/event-stream; charset="UTF-8"'},
        )

        with pytest.raises(MCPBudgetExceeded) as exc:
            async with client:
                await client.get(_URL)

        assert exc.value.family == "structure_depth"
        assert len(body.pulled) == 1

    async def test_ascii_charset_is_accepted_and_bytes_are_delivered(self) -> None:
        """ASCII 是 UTF-8 子集：字节级判定仍精确，浅层载荷原样交付。"""

        payload = b'data: {"a":1}\n\n'
        body = _ChunkedBody([payload])
        client, _diagnostics = _client(
            body,
            guard=_guard(receive_bytes=1000, structure_depth=4),
            headers={"content-type": "text/event-stream; charset=us-ascii"},
        )

        async with client:
            response = await client.get(_URL)
            assert await response.aread() == payload


def _identity() -> MCPServiceIdentity:
    return MCPServiceIdentity(service_id="svc-local-fs", config_version=1)


def _transport(kind: MCPTransportKind) -> MCPTransportConfig:
    if kind is MCPTransportKind.STDIO:
        import os
        import sys

        return MCPTransportConfig(kind=kind, command=sys.executable, cwd=os.path.dirname(sys.executable))
    return MCPTransportConfig(kind=kind, url=_URL, http_risk_approved=True, sse_compat_approved=True)


def _config(kind: MCPTransportKind, **overrides: Any) -> MCPServerConfig:
    values: dict[str, Any] = {
        "identity": _identity(),
        "display_name": "本地 MCP",
        "transport": _transport(kind),
        "budget": _budget(),
        "audit": MCPReadOnlyAudit(
            service=_identity(),
            tool_scope=("read_file",),
            implementation_fingerprint=_FINGERPRINT,
            evidence_source="local-executable-inspection",
            reviewed_at="2026-11-13T00:00:00.000000Z",
            invalidation_conditions=("executable", "entry_script"),
        ),
    }
    values.update(overrides)
    return MCPServerConfig(**values)


class _Store:
    def __init__(self, config: MCPServerConfig | None) -> None:
        self.config = config
        self.saved: list[MCPServerConfig] = []

    async def load(self, identity: MCPServiceIdentity) -> MCPServerConfig | None:
        return self.config

    async def save(self, config: MCPServerConfig) -> None:
        self.saved.append(config)
        self.config = config


class _Session:
    def __init__(self) -> None:
        self.list_calls = 0
        self.closed = False

    async def list_tools(self, *, deadline_s: int) -> tuple[MCPToolDescriptor, ...]:
        self.list_calls += 1
        return (MCPToolDescriptor("read_file", _SCHEMA),)

    async def call_tool(self, name: str, arguments: dict[str, Any], *, deadline_s: int) -> dict[str, Any]:
        return {"content": []}

    async def aclose(self) -> None:
        self.closed = True


class _Factory:
    def __init__(self) -> None:
        self.opened = 0
        self.session = _Session()

    async def open(self, config: MCPServerConfig, *, guard: MCPBudgetGuard | None = None) -> _Session:
        self.guard = guard
        self.opened += 1
        return self.session


class _Probe:
    async def probe(self, config: MCPServerConfig) -> str | None:
        return _FINGERPRINT


class _NoFrozenUsers:
    """无研究冻结该配置版（入站限额用例不涉及断开/改配置）。"""

    async def frozen_users(self, identity: MCPServiceIdentity) -> tuple[str, ...]:
        return ()


def _manager(config: MCPServerConfig | None) -> tuple[SharedMCPConnectionManager, _Store, _Factory]:
    store = _Store(config)
    factory = _Factory()
    return (
        SharedMCPConnectionManager(store=store, factory=factory, probe=_Probe(), usage=_NoFrozenUsers()),
        store,
        factory,
    )


class TestInsertionPointAdmission:
    def test_http_transports_bind_both_pre_parse_families(self) -> None:
        for kind in (MCPTransportKind.STREAMABLE_HTTP, MCPTransportKind.SSE):
            bound = {binding.family for binding in MCP_INBOUND_LIMIT_BINDINGS[kind]}
            assert set(PRE_PARSE_LIMIT_FAMILIES) <= bound
            assert missing_pre_parse_bindings(kind, _budget()) == ()
            for binding in MCP_INBOUND_LIMIT_BINDINGS[kind]:
                assert binding.insertion_point and binding.source

    def test_stdio_binds_both_pre_parse_families(self) -> None:
        bound = {binding.family for binding in MCP_INBOUND_LIMIT_BINDINGS[MCPTransportKind.STDIO]}
        assert set(PRE_PARSE_LIMIT_FAMILIES) <= bound
        assert missing_pre_parse_bindings(MCPTransportKind.STDIO, _budget()) == ()
        for binding in MCP_INBOUND_LIMIT_BINDINGS[MCPTransportKind.STDIO]:
            assert binding.insertion_point.startswith("services.agent_service.mcp_stdio_transport.")
            assert binding.source

    async def test_transport_with_insertion_point_is_admitted(self) -> None:
        config = _config(MCPTransportKind.STREAMABLE_HTTP)
        manager, store, factory = _manager(config)

        await manager.save_config(config)
        await manager.connect(_identity())

        assert store.saved == [config]
        assert factory.opened == 1

    async def test_stdio_is_admitted_at_save(self) -> None:
        """stdio 前置限额族已有真实插入点：保存不再因 ``CAPABILITY_UNVERIFIED`` 被拒。"""

        config = _config(MCPTransportKind.STDIO)
        manager, store, factory = _manager(config)

        await manager.save_config(config)

        assert store.saved == [config]
        assert factory.opened == 0

    async def test_stdio_is_admitted_at_connect(self) -> None:
        """存储值不被信任：加载后的 stdio 配置在启连点重新过准入并通过。"""

        config = _config(MCPTransportKind.STDIO)
        manager, _store, factory = _manager(config)

        await manager.connect(_identity())

        assert factory.opened == 1
