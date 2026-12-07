"""E-02-5 needs-spike 实证：真实 FastMCP stdio 传输。

验证的是本仓库适配层的可证事实（不重复测试 FastMCP 本身）：

1. 传输插入点：``FastMCPClientFactory`` 以绝对命令 + 最小环境 + ``log_file``
   启动受管子进程，能被共享连接管理器当作 ``MCPClientSessionPort`` 使用；
2. 真实发现/调用：``list_tools`` 得到完整 schema 文本，``call_tool`` 返回结构化字典；
3. 逐 send 门：关闭后拒绝发送；deadline 已过拒绝发送（都在 SDK 请求之前）；
4. FD 级 stderr：子进程 stderr 写入文件描述符，关闭后可按尾部读回；
5. 启动失败映射为 ``CONFIG_UNAVAILABLE``，不泄露进程输出细节；
6. 解析前入站限额（I03）：超限大帧/深 JSON 使连接 fail-closed 拆除，调用立即失败
   而非挂起，原因记入诊断（``inbound_limit:<family>``），且不以 ``CancelledError``
   形式呈现；
7. 退出码：自管子进程关闭后 ``exit_status`` 可观测为整数；
8. 单一账本：注入的 ``MCPBudgetGuard`` 同时承载入站（``receive_bytes``）与解析后
   （目录/解码）各族，不再由会话另建第二个 guard 分族计量。

残留（不得据本文件宣称）：限额族（目录/解码/schema/单条/留存）在解析后计量，
其拒绝点晚于接收；stdio 超限的异常类型不保证原样抵达调用方。
"""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from pathlib import Path

import pytest

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    MCPBudgetProfile,
    MCPServiceIdentity,
    MCPTransportKind,
)
from services.agent_service.mcp import MCPServerConfig, MCPTransportConfig
from services.agent_service.mcp_budget import MCPBudgetGuard, MCPDeadline
from services.agent_service.mcp_fastmcp import FastMCPClientFactory

pytestmark = [pytest.mark.integration, pytest.mark.no_db, pytest.mark.asyncio]

_SERVER_SOURCE = """
import sys

from fastmcp import FastMCP

print("spike-server-boot", file=sys.stderr, flush=True)

mcp = FastMCP("spike")


@mcp.tool
def echo(text: str) -> dict:
    "Echo text back."
    return {"echo": text, "len": len(text)}


@mcp.tool
def big() -> dict:
    "Return a payload larger than the receive budget."
    return {"blob": "x" * 50000}


@mcp.tool
def deep() -> dict:
    "Return a payload nested deeper than the structure depth budget."
    payload: dict = {"leaf": 1}
    for _ in range(20):
        payload = {"child": payload}
    return payload


if __name__ == "__main__":
    mcp.run()
"""


@pytest.fixture()
def server_script(tmp_path: Path) -> Path:
    path = tmp_path / "spike_server.py"
    path.write_text(textwrap.dedent(_SERVER_SOURCE), encoding="utf-8")
    return path


def _budget(**overrides: int) -> MCPBudgetProfile:
    values: dict[str, int] = {
        "receive_bytes": 4_000_000,
        "decoded_bytes": 4_000_000,
        "structure_depth": 64,
        "catalog_items": 64,
        "catalog_bytes": 1_000_000,
        "schema_bytes": 1_000_000,
        "single_result_bytes": 1_000_000,
        "retention_bytes": 4_000_000,
    }
    values.update(overrides)
    return MCPBudgetProfile(**values)


def _config(
    script: Path,
    *,
    budget: MCPBudgetProfile | None = None,
    connect_deadline_s: int = 30,
    tool_deadline_s: int = 30,
) -> MCPServerConfig:
    return MCPServerConfig(
        identity=MCPServiceIdentity(service_id="spike", config_version=1),
        display_name="spike",
        transport=MCPTransportConfig(
            kind=MCPTransportKind.STDIO,
            command=sys.executable,
            args=(str(script),),
            cwd=str(script.parent),
        ),
        budget=budget or _budget(),
        connect_deadline_s=connect_deadline_s,
        tool_deadline_s=tool_deadline_s,
    )


class TestRealStdioTransport:
    async def test_discover_and_call_real_server(self, server_script: Path) -> None:
        factory = FastMCPClientFactory()
        session = await factory.open(_config(server_script))
        try:
            tools = await session.list_tools(deadline_s=30)
            names = [tool.name for tool in tools]
            assert names == ["echo", "big", "deep"]
            schema = json.loads(tools[names.index("echo")].schema_json)
            assert schema["properties"]["text"]["type"] == "string"

            result = await session.call_tool("echo", {"text": "hi"}, deadline_s=30)
            assert result == {"echo": "hi", "len": 2}
            assert session.gate.sends == 2
        finally:
            await session.aclose()

    async def test_injected_guard_accumulates_all_families(self, server_script: Path) -> None:
        """单一账本：入站（receive_bytes）与解析后（目录/解码）计量累计在注入的同一实例上。"""

        config = _config(server_script)
        guard = MCPBudgetGuard(config.budget, identity=config.identity.stable_key())
        factory = FastMCPClientFactory()
        session = await factory.open(config, guard=guard)
        try:
            tools = await session.list_tools(deadline_s=30)
            assert guard.used("catalog_items") == len(tools)
            assert guard.used("catalog_bytes") > 0
            await session.call_tool("echo", {"text": "hi"}, deadline_s=30)
            assert guard.used("receive_bytes") > 0
            assert guard.used("decoded_bytes") > 0
        finally:
            await session.aclose()

    async def test_stderr_is_captured_at_fd_level(self, server_script: Path) -> None:
        factory = FastMCPClientFactory()
        session = await factory.open(_config(server_script))
        await session.list_tools(deadline_s=30)
        await session.aclose()

        assert "spike-server-boot" in session.diagnostics.stderr_tail

    async def test_closed_session_refuses_to_send(self, server_script: Path) -> None:
        factory = FastMCPClientFactory()
        session = await factory.open(_config(server_script))
        await session.aclose()

        with pytest.raises(AgentServiceError) as error:
            await session.call_tool("echo", {"text": "x"}, deadline_s=30)
        assert error.value.code is AgentErrorCode.CONFIG_UNAVAILABLE
        # 门在 SDK 请求之前拦截：只记一次尝试，不产生真实发送
        assert session.gate.sends == 1

    async def test_expired_deadline_blocks_before_send(self, server_script: Path) -> None:
        ticks = iter([0.0, 100.0, 100.0, 100.0])

        def _monotonic() -> float:
            return next(ticks, 100.0)

        factory = FastMCPClientFactory(deadline_factory=lambda seconds: MCPDeadline(seconds=1, monotonic=_monotonic))
        session = await factory.open(_config(server_script))
        try:
            with pytest.raises(AgentServiceError) as error:
                await session.list_tools(deadline_s=30)
            assert error.value.code is AgentErrorCode.POLICY_DENIED
            assert session.diagnostics.protocol_errors == []
        finally:
            await session.aclose()

    async def test_startup_failure_maps_to_config_unavailable(self, tmp_path: Path) -> None:
        factory = FastMCPClientFactory()
        with pytest.raises(AgentServiceError) as error:
            await factory.open(_config(tmp_path / "missing_server.py", connect_deadline_s=5))
        assert error.value.code is AgentErrorCode.CONFIG_UNAVAILABLE
        assert "missing_server" not in error.value.sanitized_message


class TestPreParseInboundLimits:
    """I03：超限在解析前拒绝，连接 fail-closed 拆除且不挂起。"""

    async def test_oversized_frame_tears_down_without_hanging(self, server_script: Path) -> None:
        factory = FastMCPClientFactory()
        session = await factory.open(_config(server_script, budget=_budget(receive_bytes=6000)))
        try:
            with pytest.raises(Exception) as error:
                async with asyncio.timeout(5):
                    await session.call_tool("big", {}, deadline_s=30)
            # fail-closed：超限必须在 5 秒外框内以连接错误结束，而不是挂到调用方 deadline。
            assert not isinstance(error.value, (asyncio.CancelledError, TimeoutError))
            assert any("inbound_limit:receive_bytes" in entry for entry in session.diagnostics.protocol_errors)
            # 读流已关闭：后续请求立即失败，不留「已连接但无响应」的半开连接。
            with pytest.raises(Exception) as second:
                async with asyncio.timeout(5):
                    await session.call_tool("big", {}, deadline_s=30)
            assert not isinstance(second.value, (asyncio.CancelledError, TimeoutError))
        finally:
            await session.aclose()

    async def test_deep_json_tears_down_without_hanging(self, server_script: Path) -> None:
        factory = FastMCPClientFactory()
        session = await factory.open(_config(server_script, budget=_budget(structure_depth=12)))
        try:
            with pytest.raises(Exception) as error:
                async with asyncio.timeout(5):
                    await session.call_tool("deep", {}, deadline_s=30)
            # 同大帧：深度超限同样必须在读流关闭后立即失败，不挂到调用方 deadline。
            assert not isinstance(error.value, (asyncio.CancelledError, TimeoutError))
            assert any("inbound_limit:structure_depth" in entry for entry in session.diagnostics.protocol_errors)
        finally:
            await session.aclose()

    async def test_exit_status_is_observable_after_close(self, server_script: Path) -> None:
        factory = FastMCPClientFactory()
        session = await factory.open(_config(server_script))
        await session.list_tools(deadline_s=30)
        await session.aclose()

        assert isinstance(session.diagnostics.exit_status, int)


_EXITING_SERVER_SOURCE = """
import os
import threading

from fastmcp import FastMCP

mcp = FastMCP("exiting")


@mcp.tool
def ping() -> dict:
    "Ping."
    return {"ok": True}


def _exit_later() -> None:
    threading.Event().wait(3.0)
    os._exit(0)


if __name__ == "__main__":
    threading.Thread(target=_exit_later, daemon=True).start()
    mcp.run()
"""


class TestProcessExitNotification:
    """N11：子进程自行退出必须通知会话，而不是只结束读循环后维持「已连接」。"""

    async def test_natural_exit_fires_lost_handler_and_blocks_sends(self, tmp_path: Path) -> None:
        script = tmp_path / "exiting_server.py"
        script.write_text(textwrap.dedent(_EXITING_SERVER_SOURCE), encoding="utf-8")
        factory = FastMCPClientFactory()
        session = await factory.open(_config(script))
        lost = asyncio.Event()
        session.set_lost_handler(lost.set)
        try:
            async with asyncio.timeout(30):
                await lost.wait()
            # 发送门随进程退出立即失效：不再把请求发给已退出的子进程。
            with pytest.raises(AgentServiceError) as error:
                await session.call_tool("ping", {}, deadline_s=30)
            assert error.value.code is AgentErrorCode.CONFIG_UNAVAILABLE
        finally:
            await session.aclose()
