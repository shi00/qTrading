"""MCP 生命周期全链（管理器 + 门面 + 工具工厂）：保存 → 测试 → 启连 → 零工具回退。

本文件用**受控传输替身**验证装配语义（准入、授权冻结、目录漂移、断开后零工具），
不重复验证真实 FastMCP 传输——后者已由 ``test_agent_mcp_fastmcp_transport.py`` 覆盖。
I03 起 stdio 已有解析前限额插入点并可准入，``TestRealStdioToolChain`` 用真实子进程
验证「发现 → 注册 → 调用 → 拒绝」整链；remote 实现指纹仍本机不可核定（trust_limited）。
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import DeferredToolRequests
from pydantic_ai.messages import ToolCallPart

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    MCPBudgetProfile,
    MCPReadOnlyAudit,
    MCPServiceIdentity,
    MCPTransportKind,
    OperationGrantScope,
    ToolGrantFact,
    ToolGrantState,
    encode_mcp_service_identity,
    sha256_hex,
)
from services.agent_service.mcp_tools import ToolCallState
from services.agent_service.mcp import (
    MCPServerConfig,
    MCPToolDescriptor,
    MCPTransportConfig,
    SharedMCPConnectionManager,
)
from services.agent_service.mcp_config_store import AppStateMCPConfigStore
from services.agent_service.mcp_fastmcp import FastMCPClientFactory
from services.agent_service.mcp_grant import AppStateMCPGrantStore
from services.agent_service.mcp_lifecycle import MCPServiceLifecycle
from services.agent_service.tool_runtime import ToolRunScope, build_tool_runtime_factory

pytestmark = [pytest.mark.integration, pytest.mark.no_db, pytest.mark.asyncio]

_IDENTITY = MCPServiceIdentity(service_id="svc-flow", config_version=1)
_FINGERPRINT = sha256_hex(b"flow-impl")
_SCHEMA = '{"type":"object","properties":{"query":{"type":"string"}},"additionalProperties":false}'


def _config() -> MCPServerConfig:
    return MCPServerConfig(
        identity=_IDENTITY,
        display_name="流程服务",
        transport=MCPTransportConfig(
            kind=MCPTransportKind.STREAMABLE_HTTP,
            url="https://mcp.example.test/tools",
            http_risk_approved=True,
        ),
        budget=MCPBudgetProfile(
            receive_bytes=1024,
            decoded_bytes=2048,
            structure_depth=32,
            catalog_items=10,
            catalog_bytes=1024,
            schema_bytes=2048,
            single_result_bytes=1024,
            retention_bytes=2048,
        ),
        audit=MCPReadOnlyAudit(
            service=_IDENTITY,
            tool_scope=("search",),
            implementation_fingerprint=_FINGERPRINT,
            evidence_source="integration",
            reviewed_at="2026-11-20T00:00:00.000000Z",
            invalidation_conditions=("executable",),
        ),
    )


def _config_for(identity: MCPServiceIdentity) -> MCPServerConfig:
    """同内容的另一服务身份配置（审核记录绑定到该身份）。"""

    base = _config()
    assert base.audit is not None
    return replace(base, identity=identity, audit=replace(base.audit, service=identity))


class _Session:
    def __init__(self) -> None:
        self.closed = False
        self.list_calls = 0
        self._lost_handler: Any = None

    async def list_tools(self, *, deadline_s: int) -> tuple[MCPToolDescriptor, ...]:
        self.list_calls += 1
        return (MCPToolDescriptor("search", _SCHEMA),)

    async def call_tool(self, name: str, arguments: dict[str, Any], *, deadline_s: int) -> dict[str, Any]:
        return {"content": []}

    async def aclose(self) -> None:
        self.closed = True

    def set_lost_handler(self, notify: Any) -> None:
        self._lost_handler = notify

    def mark_lost(self) -> None:
        """模拟子进程自行退出：经已绑定回调在同步段揭示失联。"""

        if self._lost_handler is not None:
            self._lost_handler()


class _Factory:
    def __init__(self) -> None:
        self.session = _Session()
        self.opened = 0

    async def open(self, config: MCPServerConfig, *, guard: Any = None) -> _Session:
        self.opened += 1
        return self.session


class _PerOpenFactory:
    """每次 open 返回独立会话，便于模拟某一身份的进程自行退出。"""

    def __init__(self) -> None:
        self.sessions: list[_Session] = []

    async def open(self, config: MCPServerConfig, *, guard: Any = None) -> _Session:
        session = _Session()
        self.sessions.append(session)
        return session


class _Probe:
    async def probe(self, config: MCPServerConfig) -> str | None:
        return _FINGERPRINT


class _Usage:
    async def frozen_users(self, identity: MCPServiceIdentity) -> tuple[str, ...]:
        return ()


def _frozen_manifest(*identities: MCPServiceIdentity) -> str:
    """冻结 manifest：工厂只按显式 mcp_selection 装配（缺省零选择）。"""

    return json.dumps(
        {"schema_version": 1, "mcp_selection": [encode_mcp_service_identity(identity) for identity in identities]}
    )


class _Dao:
    def __init__(self, selected: tuple[MCPServiceIdentity, ...] = (_IDENTITY,)) -> None:
        self.selected = selected

    async def read_authoritative_manifest(self, *, user_scope: str, execution_id: str) -> str | None:
        return _frozen_manifest(*self.selected)

    async def save_tool_decision(self, request: Any) -> Any:
        raise AssertionError("not used")

    async def save_tool_result(self, request: Any) -> None:
        raise AssertionError("not used")

    async def read_operation_grant_scope(self, *, operation_id: str) -> Any:
        return None

    async def claim_tool_dispatch(self, request: Any) -> Any:
        raise AssertionError("not used")

    async def read_boundary_source_keys(
        self, *, user_scope: str, execution_id: str
    ) -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]]:
        return frozenset(), frozenset()


class _Memory:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def read(self, key: str) -> str | None:
        return self.values.get(key)

    async def write(self, key: str, value: str) -> None:
        self.values[key] = value

    async def scan(self, prefix: str) -> dict[str, str]:
        return {key: value for key, value in self.values.items() if key.startswith(prefix)}


def _build() -> tuple[MCPServiceLifecycle, _Factory]:
    memory = _Memory()
    factory = _Factory()
    manager = SharedMCPConnectionManager(
        store=AppStateMCPConfigStore(read=memory.read, write=memory.write, scan=memory.scan),
        factory=factory,
        probe=_Probe(),
        usage=_Usage(),
    )
    lifecycle = MCPServiceLifecycle(
        manager=manager,
        configs=manager_store(memory),
        grants=AppStateMCPGrantStore(read=memory.read, write=memory.write),
    )
    return lifecycle, factory


def manager_store(memory: _Memory) -> AppStateMCPConfigStore:
    return AppStateMCPConfigStore(read=memory.read, write=memory.write, scan=memory.scan)


class TestLifecycleFlow:
    async def test_save_test_connect_factory_disconnect(self) -> None:
        lifecycle, factory = _build()
        scope = ToolRunScope(
            user_scope="user-1",
            session_id="session-1",
            execution_id="execution-1",
            round_id="round-1",
            node_id="n1",
        )

        await lifecycle.save_config(_config())
        assert [item.config.identity for item in await lifecycle.list_services() if item.config is not None] == [
            _IDENTITY
        ]

        receipt = await lifecycle.connection_test(_IDENTITY)
        assert receipt.closed is True
        assert receipt.research_calls == 0
        assert receipt.tool_names == ("search",)
        assert lifecycle.manager.is_connected(_IDENTITY) is False

        tool_factory = build_tool_runtime_factory(dao=_Dao(), lifecycle=lifecycle)
        assert await tool_factory(scope) is None

        connected = await lifecycle.connect(_IDENTITY, approved_tools=["search"], test_receipt=receipt)
        assert connected.tools == ("search",)
        assert lifecycle.manager.is_connected(_IDENTITY) is True
        runtime = await tool_factory(scope)
        assert runtime is not None
        assert [tool.name for tool in runtime.build_tools()] == ["search"]

        await lifecycle.disconnect(_IDENTITY)
        assert lifecycle.manager.is_connected(_IDENTITY) is False
        assert await tool_factory(scope) is None

    async def test_disconnect_blocked_by_frozen_users_keeps_connection(self) -> None:
        memory = _Memory()
        factory = _Factory()

        class _Frozen(_Usage):
            users: tuple[str, ...] = ()

            async def frozen_users(self, identity: MCPServiceIdentity) -> tuple[str, ...]:
                return self.users

        usage = _Frozen()
        manager = SharedMCPConnectionManager(
            store=manager_store(memory),
            factory=factory,
            probe=_Probe(),
            usage=usage,
        )
        lifecycle = MCPServiceLifecycle(
            manager=manager,
            configs=manager_store(memory),
            grants=AppStateMCPGrantStore(read=memory.read, write=memory.write),
        )
        await lifecycle.save_config(_config())
        receipt = await lifecycle.connection_test(_IDENTITY)
        await lifecycle.connect(_IDENTITY, approved_tools=["search"], test_receipt=receipt)
        # 启连后出现排队/暂停研究：断开前必须核持久化使用者并拒绝。
        usage.users = ("execution-paused",)

        with pytest.raises(AgentServiceError) as exc:
            await lifecycle.disconnect(_IDENTITY)

        assert exc.value.code is AgentErrorCode.POLICY_DENIED
        assert lifecycle.manager.is_connected(_IDENTITY) is True


class TestSessionLossDropsStaleLifecycleEntry:
    """A 进程自行退出后，门面缓存必须不再遮蔽唯一在线服务 B（D07-07）。"""

    async def test_active_identity_and_factory_follow_surviving_service(self) -> None:
        identity_b = MCPServiceIdentity(service_id="svc-flow-b", config_version=1)
        memory = _Memory()
        factory = _PerOpenFactory()
        manager = SharedMCPConnectionManager(
            store=manager_store(memory),
            factory=factory,
            probe=_Probe(),
            usage=_Usage(),
        )
        lifecycle = MCPServiceLifecycle(
            manager=manager,
            configs=manager_store(memory),
            grants=AppStateMCPGrantStore(read=memory.read, write=memory.write),
        )
        scope = ToolRunScope(
            user_scope="user-1",
            session_id="session-1",
            execution_id="execution-1",
            round_id="round-1",
            node_id="n1",
        )

        await lifecycle.save_config(_config())
        await lifecycle.save_config(_config_for(identity_b))
        receipt_a = await lifecycle.connection_test(_IDENTITY)
        await lifecycle.connect(_IDENTITY, approved_tools=["search"], test_receipt=receipt_a)

        # A 子进程自行退出：经真实失联回调在同步段摘除管理器会话。
        factory.sessions[-1].mark_lost()
        assert manager.is_connected(_IDENTITY) is False

        receipt_b = await lifecycle.connection_test(identity_b)
        await lifecycle.connect(identity_b, approved_tools=["search"], test_receipt=receipt_b)

        assert lifecycle.is_connected(_IDENTITY) is False
        assert lifecycle.active_identity() == identity_b
        assert lifecycle.connected_identities() == (identity_b,)

        # 冻结选择指向存活服务 B：工厂不得回退到已失联的旧活动身份。
        tool_factory = build_tool_runtime_factory(dao=_Dao(selected=(identity_b,)), lifecycle=lifecycle)
        runtime = await tool_factory(scope)
        assert runtime is not None
        assert runtime.identity == identity_b
        assert [tool.name for tool in runtime.build_tools()] == ["search"]

        # 关闭链输入只含存活服务：断开后归零、工厂回到零工具。
        await lifecycle.disconnect(identity_b)
        assert lifecycle.connected_identities() == ()
        assert await tool_factory(scope) is None


#: 真实 stdio 服务：一个在审核范围内（echo），一个范围外（hidden）。
_SERVER_SOURCE = """
from fastmcp import FastMCP

mcp = FastMCP("real-chain")


@mcp.tool
def echo(text: str) -> dict:
    "Echo text back."
    return {"echo": text, "len": len(text)}


@mcp.tool
def hidden() -> dict:
    "A tool outside the reviewed read-only scope."
    return {"hidden": True}


if __name__ == "__main__":
    mcp.run()
"""


def _stdio_config(script: Path) -> MCPServerConfig:
    return MCPServerConfig(
        identity=_IDENTITY,
        display_name="真实 stdio 链",
        transport=MCPTransportConfig(
            kind=MCPTransportKind.STDIO,
            command=sys.executable,
            args=(str(script),),
            cwd=str(script.parent),
        ),
        budget=MCPBudgetProfile(
            receive_bytes=4_000_000,
            decoded_bytes=4_000_000,
            structure_depth=64,
            catalog_items=64,
            catalog_bytes=1_000_000,
            schema_bytes=1_000_000,
            single_result_bytes=1_000_000,
            retention_bytes=4_000_000,
        ),
        audit=MCPReadOnlyAudit(
            service=_IDENTITY,
            tool_scope=("echo",),
            implementation_fingerprint=_FINGERPRINT,
            evidence_source="integration",
            reviewed_at="2026-11-20T00:00:00.000000Z",
            invalidation_conditions=("executable",),
        ),
    )


class _GrantDao:
    """最小 DAO：决定/结果留痕，授权范围由已保存决定反查（模拟生产单账本）。

    本场景模拟「恢复重放时决定已授」：``save_tool_decision`` 直接回 ``GRANTED``，
    原生 handler 因此短路批准（不再等待人答），只验证调用门链路。
    """

    def __init__(self) -> None:
        self.decisions: list[Any] = []
        self.results: list[Any] = []
        self._revision = 1

    async def read_authoritative_manifest(self, *, user_scope: str, execution_id: str) -> str | None:
        return _frozen_manifest(_IDENTITY)

    async def save_tool_decision(self, request: Any) -> Any:
        self.decisions.append(request)
        return ToolGrantFact(
            decision_id=request.decision_id,
            grant_id="grant-1",
            grant_revision=self._revision,
            grant_state=ToolGrantState.GRANTED,
        )

    async def admit_usage(self, request: Any) -> None:
        return None

    async def save_tool_result(self, request: Any) -> None:
        self.results.append(request)

    async def read_boundary_source_keys(
        self, *, user_scope: str, execution_id: str
    ) -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]]:
        """本场景未登记来源：空集合即「无禁用来源」（与生产 DAO 的空结果语义一致）。"""

        return frozenset(), frozenset()

    async def read_operation_grant_scope(self, *, operation_id: str) -> OperationGrantScope | None:
        decision = next((item for item in self.decisions if item.operation_id == operation_id), None)
        if decision is None:
            return None
        return OperationGrantScope(
            user_scope=decision.user_scope,
            operation_id=operation_id,
            execution_id=decision.execution_id,
            round_id=decision.round_id,
            grant_id="grant-1",
            decision_id=decision.decision_id,
            grant_revision=self._revision,
            grant_state=ToolGrantState.GRANTED,
            tool_call_id=decision.tool_call_id,
            parameter_digest=decision.parameter_digest,
        )

    async def claim_tool_dispatch(self, request: Any) -> Any:
        return ToolGrantFact(
            decision_id=request.decision_id,
            grant_id="grant-1",
            grant_revision=self._revision,
            grant_state=ToolGrantState.CLAIMED,
        )


async def _approve_and_execute(runtime: Any, *, tool_name: str, arguments: dict[str, Any], tool_call_id: str) -> Any:
    """走原生审批 handler（本场景短时回 GRANTED）→ 调用门派发。"""

    results = await runtime.handle_deferred_tool_calls(  # type: ignore[arg-type]  # 单测不构造 RunContext
        None,
        DeferredToolRequests(
            approvals=[ToolCallPart(tool_name=tool_name, args=arguments, tool_call_id=tool_call_id)],
            validated_args={tool_call_id: arguments},
        ),
    )
    meta = results.metadata[tool_call_id]
    return await runtime.execute_approved(
        tool_name=tool_name,
        arguments=arguments,
        tool_call_id=tool_call_id,
        operation_id=meta["operation_id"],
        boundary_digest=meta["boundary_digest"],
    )


def _real_chain() -> tuple[MCPServiceLifecycle, _GrantDao]:
    memory = _Memory()
    manager = SharedMCPConnectionManager(
        store=manager_store(memory),
        factory=FastMCPClientFactory(),
        probe=_Probe(),
        usage=_Usage(),
    )
    lifecycle = MCPServiceLifecycle(
        manager=manager,
        configs=manager_store(memory),
        grants=AppStateMCPGrantStore(read=memory.read, write=memory.write),
    )
    return lifecycle, _GrantDao()


class TestRealStdioToolChain:
    """发现 → 注册 → 真实调用 → 拒绝：整条工具链路（含未授权/非法参数/断开后）。"""

    async def test_discover_register_invoke_and_refuse(self, tmp_path: Path) -> None:
        script = tmp_path / "real_chain_server.py"
        script.write_text(_SERVER_SOURCE, encoding="utf-8")
        config = _stdio_config(script)
        lifecycle, dao = _real_chain()
        scope = ToolRunScope(
            user_scope="user-1",
            session_id="session-1",
            execution_id="execution-1",
            round_id="round-1",
            node_id="n1",
        )

        await lifecycle.save_config(config)
        receipt = await lifecycle.connection_test(_IDENTITY)
        connected = await lifecycle.connect(_IDENTITY, approved_tools=["echo"], test_receipt=receipt)
        assert connected.tools == ("echo",)
        discovered = {item.name for item in lifecycle.manager.frozen_catalog(_IDENTITY)}
        assert discovered == {"echo", "hidden"}

        tool_factory = build_tool_runtime_factory(dao=dao, lifecycle=lifecycle)
        runtime = await tool_factory(scope)
        assert runtime is not None
        # 审核范围外的 hidden 已发现但未注册。
        assert [tool.name for tool in runtime.build_tools()] == ["echo"]

        outcome = await _approve_and_execute(runtime, tool_name="echo", arguments={"text": "hi"}, tool_call_id="call-1")
        assert outcome.state is ToolCallState.COMPLETED
        assert outcome.result == {"echo": "hi", "len": 2}
        assert [item.tool_name for item in dao.decisions] == ["echo"]
        assert dao.results[-1].outcome_state == "completed"

        refused = await _approve_and_execute(runtime, tool_name="hidden", arguments={}, tool_call_id="call-2")
        assert refused.state is ToolCallState.FAILED
        assert refused.result == {"state": "denied", "reason": AgentErrorCode.POLICY_DENIED.value}
        assert dao.results[-1].outcome_state == "failed"

        invalid = await _approve_and_execute(runtime, tool_name="echo", arguments={}, tool_call_id="call-3")
        assert invalid.state is ToolCallState.FAILED
        assert invalid.result == {"state": "denied", "reason": AgentErrorCode.INPUT_INVALID.value}

        await lifecycle.disconnect(_IDENTITY)
        with pytest.raises(AgentServiceError) as exc:
            await _approve_and_execute(runtime, tool_name="echo", arguments={"text": "hi"}, tool_call_id="call-4")
        assert exc.value.code is AgentErrorCode.CONFIG_UNAVAILABLE
        assert await tool_factory(scope) is None
