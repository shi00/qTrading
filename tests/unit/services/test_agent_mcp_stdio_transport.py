"""I03：stdio 入站限额的解析前插入点（``_BudgetedLineReader``）单测。

不依赖子进程：直接按字节块驱动读入器，证明限额判定严格先于切行/解码/解析，
且超限块不进入缓冲区、不产出任何消息。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.agent_types import AgentServiceError, MCPBudgetProfile
from mcp.shared.message import SessionMessage
from services.agent_service import mcp_stdio_transport
from services.agent_service.mcp_budget import MCPBudgetExceeded, MCPBudgetGuard
from services.agent_service.mcp_stdio_transport import _BudgetedLineReader

_IDENTITY = "svc-stdio@1"
_ECHO_RESPONSE = b'{"jsonrpc":"2.0","id":1,"result":{}}\n'
_DEEP_JSON = b'{"a":' * 200 + b"null" + b"}" * 200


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


def _reader(**overrides: int | None) -> tuple[_BudgetedLineReader, MCPBudgetGuard]:
    guard = MCPBudgetGuard(_budget(**overrides), identity=_IDENTITY)
    return _BudgetedLineReader(guard), guard


class TestReceiveBytes:
    def test_single_frame_over_budget_is_refused_before_buffer(self) -> None:
        reader, guard = _reader(receive_bytes=10)

        with pytest.raises(MCPBudgetExceeded) as exc:
            reader.feed(_ECHO_RESPONSE)

        assert exc.value.family == "receive_bytes"
        # 拒绝发生在计数之前：超限块既未计入也未进入缓冲区，消息对象从未构造。
        assert guard.used("receive_bytes") == 0

    def test_oversized_chunk_is_refused_again(self) -> None:
        """被拒的块不计数也不进缓冲区：同样超限的块再次喂入仍在同一族被拒。"""

        reader, _guard = _reader(receive_bytes=10)
        with pytest.raises(MCPBudgetExceeded) as first_exc:
            reader.feed(_ECHO_RESPONSE)
        assert first_exc.value.family == "receive_bytes"
        with pytest.raises(MCPBudgetExceeded) as exc:
            reader.feed(_ECHO_RESPONSE)
        assert exc.value.family == "receive_bytes"


class TestStructureDepth:
    def test_deep_json_is_refused_before_the_frame_completes(self) -> None:
        reader, _guard = _reader(receive_bytes=1000, structure_depth=3)

        assert reader.feed(b'{"a":') == []
        assert reader.feed(b'{"b":') == []
        with pytest.raises(MCPBudgetExceeded) as exc:
            reader.feed(b'{"c":{"d":1}')

        assert exc.value.family == "structure_depth"
        # 触发块未进入缓冲区（消息从未成形）；扫描器已记录超限深度，后续喂入继续被拒——
        # 调用方必须拆除连接，不得继续读取。
        with pytest.raises(MCPBudgetExceeded) as later:
            reader.feed(b"}}\n")
        assert later.value.family == "structure_depth"

    def test_brackets_inside_strings_do_not_count(self) -> None:
        reader, _guard = _reader(receive_bytes=1000, structure_depth=2)
        line = b'{"jsonrpc":"2.0","id":1,"result":{"text":"[[[[{{{{"}}\n'
        messages = reader.feed(line)

        assert len(messages) == 1
        assert isinstance(messages[0], SessionMessage)


class TestLineAssembly:
    def test_split_frame_is_emitted_only_when_line_completes(self) -> None:
        reader, _guard = _reader()

        assert reader.feed(b'{"jsonrpc":"2.0","id":1,') == []
        messages = reader.feed(b'"result":{}}\n')

        assert len(messages) == 1
        assert isinstance(messages[0], SessionMessage)

    def test_invalid_json_is_returned_as_value_and_later_lines_still_parse(self) -> None:
        reader, _guard = _reader()

        messages = reader.feed(b"not-json\n" + _ECHO_RESPONSE)

        assert len(messages) == 2
        assert isinstance(messages[0], Exception)
        assert isinstance(messages[1], SessionMessage)


class TestLineBoundaryReset:
    """D07-01：上一行未闭合的引号不得污染下一行的结构深度判定。"""

    def test_quote_in_previous_line_cannot_hide_later_deep_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reader, _guard = _reader(receive_bytes=10_000, structure_depth=8)
        parsed: list[str] = []
        adapter = SimpleNamespace(validate_json=lambda text, by_name=False: parsed.append(text))
        monkeypatch.setattr(mcp_stdio_transport, "types", SimpleNamespace(jsonrpc_message_adapter=adapter))

        with pytest.raises(MCPBudgetExceeded) as exc:
            reader.feed(b'"\n' + _DEEP_JSON + b"\n")

        assert exc.value.family == "structure_depth"
        # 拒绝发生在切行/解析之前：非法行从未送入 validate_json。
        assert parsed == []

    def test_quote_line_across_chunks_does_not_pollute_following_line(self) -> None:
        reader, _guard = _reader(receive_bytes=10_000, structure_depth=8)

        assert reader.feed(b'"') == []
        # 换行补全非法行：该行以异常值返回，但仍必须复位扫描器。
        assert isinstance(reader.feed(b"\n")[0], Exception)
        with pytest.raises(MCPBudgetExceeded) as exc:
            reader.feed(_DEEP_JSON + b"\n")

        assert exc.value.family == "structure_depth"

    def test_invalid_quote_line_does_not_block_normal_frame(self) -> None:
        reader, _guard = _reader(receive_bytes=1000, structure_depth=8)

        messages = reader.feed(b'"\n' + _ECHO_RESPONSE)

        assert len(messages) == 2
        assert isinstance(messages[0], Exception)
        assert isinstance(messages[1], SessionMessage)


class TestFailureSemantics:
    def test_exceed_is_not_a_cancellation(self) -> None:
        """超限是预算错误而非取消：不得以 ``CancelledError`` 形式呈现（R2 语义边界）。"""

        reader, _guard = _reader(receive_bytes=10)
        with pytest.raises(MCPBudgetExceeded) as exc:
            reader.feed(_ECHO_RESPONSE)

        assert isinstance(exc.value, AgentServiceError)
        assert not isinstance(exc.value, asyncio.CancelledError)


class TestDecodeAndRepresentation:
    def test_undecodable_bytes_returned_as_exception_value(self) -> None:
        """非法 UTF-8 行以异常值返回（不抛出、不中断后续行解析）。"""
        reader, _guard = _reader(receive_bytes=1000)

        messages = reader.feed(b"\xff\xfe\n" + _ECHO_RESPONSE)

        assert len(messages) == 2
        assert isinstance(messages[0], UnicodeDecodeError)
        assert isinstance(messages[1], SessionMessage)

    def test_transport_repr_includes_command_and_args(self) -> None:
        from services.agent_service.mcp_budget import MCPBudgetGuard
        from services.agent_service.mcp_stdio_transport import BudgetedStdioTransport

        transport = BudgetedStdioTransport(
            "python", ["-m", "server"], guard=MCPBudgetGuard(_budget(), identity=_IDENTITY)
        )

        assert repr(transport) == "<BudgetedStdioTransport(command='python', args=['-m', 'server'])>"
