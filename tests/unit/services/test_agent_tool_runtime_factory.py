"""工具 runtime 工厂：按冻结 manifest 的 MCP 选择装配，未连接/无授权/漂移零工具。

锁步约束：工厂**绝不自动启连**；选择缺失/为空一律零工具（不猜全部允许）。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic_ai import DeferredToolRequests, DeferredToolResults, ToolApproved
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolAnnotations

from core.agent_types import MCPServiceIdentity, encode_mcp_service_identity
from services.agent_service.mcp import MCPToolDescriptor
from services.agent_service.mcp_grant import MCPToolSets
from services.agent_service.tool_runtime import (
    ToolRunScope,
    ToolRuntimeGroup,
    _question_payload,
    build_tool_runtime,
    build_tool_runtime_factory,
)

pytestmark = pytest.mark.unit

_IDENTITY = MCPServiceIdentity(service_id="svc-factory", config_version=1)
_OTHER = MCPServiceIdentity(service_id="svc-other", config_version=2)
_SCOPE = ToolRunScope(
    user_scope="user-1",
    session_id="session-1",
    execution_id="execution-1",
    round_id="round-1",
    node_id="n1",
)


def _schema() -> str:
    return json.dumps(
        {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        }
    )


def _manifest(*identities: MCPServiceIdentity) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "mcp_selection": [encode_mcp_service_identity(identity) for identity in identities],
        }
    )


class _Manager:
    def __init__(self) -> None:
        self.annotations: dict[str, dict[str, Any] | None] = {}

    def frozen_catalog(self, identity: MCPServiceIdentity) -> tuple[MCPToolDescriptor, ...]:
        return (MCPToolDescriptor("search", _schema(), self.annotations.get(identity.stable_key())),)

    def connection_generation(self, identity: MCPServiceIdentity) -> int:
        return 1

    def audit_tool_scope(self, identity: MCPServiceIdentity) -> tuple[str, ...]:
        return ("search",)


class _Lifecycle:
    def __init__(
        self,
        *,
        connected: tuple[MCPServiceIdentity, ...] = (_IDENTITY,),
        sets: MCPToolSets | None = None,
    ) -> None:
        self._connected = connected
        self._sets = sets if sets is not None else MCPToolSets(("search",), ("search",), ("search",))
        self.manager = _Manager()

    def is_connected(self, identity: MCPServiceIdentity) -> bool:
        return identity in self._connected

    def tool_sets(self, identity: MCPServiceIdentity) -> MCPToolSets | None:
        return self._sets if identity in self._connected else None


class _Dao:
    def __init__(self, manifest: str | None = None) -> None:
        self.manifest = manifest

    async def read_authoritative_manifest(self, *, user_scope: str, execution_id: str) -> str | None:
        assert (user_scope, execution_id) == ("user-1", "execution-1")
        return self.manifest

    async def admit_usage_and_save_tool_decision(self, request: Any) -> Any:
        raise AssertionError("factory must not persist")

    async def save_tool_result(self, request: Any) -> None:
        raise AssertionError("factory must not persist")

    async def read_operation_grant_scope(self, *, operation_id: str) -> Any:
        return None

    async def claim_tool_dispatch(self, request: Any) -> Any:
        raise AssertionError("factory must not claim")


class TestBuildToolRuntimeFactory:
    async def test_missing_manifest_returns_none(self) -> None:
        factory = build_tool_runtime_factory(
            dao=_Dao(None),  # type: ignore[arg-type]
            lifecycle=_Lifecycle(),  # type: ignore[arg-type]
        )
        assert await factory(_SCOPE) is None

    async def test_empty_selection_returns_none(self) -> None:
        factory = build_tool_runtime_factory(
            dao=_Dao(_manifest()),  # type: ignore[arg-type]
            lifecycle=_Lifecycle(),  # type: ignore[arg-type]
        )
        assert await factory(_SCOPE) is None

    async def test_selected_but_disconnected_returns_none(self) -> None:
        factory = build_tool_runtime_factory(
            dao=_Dao(_manifest(_IDENTITY)),  # type: ignore[arg-type]
            lifecycle=_Lifecycle(connected=()),  # type: ignore[arg-type]
        )
        assert await factory(_SCOPE) is None

    async def test_missing_grant_returns_none(self) -> None:
        lifecycle = _Lifecycle()
        lifecycle._sets = None  # type: ignore[assignment]
        factory = build_tool_runtime_factory(
            dao=_Dao(_manifest(_IDENTITY)),  # type: ignore[arg-type]
            lifecycle=lifecycle,  # type: ignore[arg-type]
        )
        assert await factory(_SCOPE) is None

    async def test_connected_with_grant_builds_tools_without_prefix(self) -> None:
        factory = build_tool_runtime_factory(
            dao=_Dao(_manifest(_IDENTITY)),  # type: ignore[arg-type]
            lifecycle=_Lifecycle(),  # type: ignore[arg-type]
        )

        runtime = await factory(_SCOPE)

        assert runtime is not None
        assert [tool.name for tool in runtime.build_tools()] == ["search"]
        assert runtime.identity == _IDENTITY
        assert runtime.connection_generation == 1

    async def test_empty_grant_builds_zero_tools(self) -> None:
        factory = build_tool_runtime_factory(
            dao=_Dao(_manifest(_IDENTITY)),  # type: ignore[arg-type]
            lifecycle=_Lifecycle(sets=MCPToolSets((), (), ())),  # type: ignore[arg-type]
        )

        runtime = await factory(_SCOPE)

        assert runtime is not None and runtime.build_tools() == ()

    async def test_multi_service_selection_builds_namespaced_group(self) -> None:
        factory = build_tool_runtime_factory(
            dao=_Dao(_manifest(_IDENTITY, _OTHER)),  # type: ignore[arg-type]
            lifecycle=_Lifecycle(connected=(_IDENTITY, _OTHER)),  # type: ignore[arg-type]
        )

        group = await factory(_SCOPE)

        assert isinstance(group, ToolRuntimeGroup)
        names = [tool.name for tool in group.build_tools()]
        assert len(names) == 2
        assert all(name.startswith("mcp_") and name.endswith("__search") for name in names)
        assert len(set(names)) == 2


def test_annotation_hints_become_tool_annotations_and_destructive_flag() -> None:
    manager = _Manager()
    manager.annotations[_IDENTITY.stable_key()] = {"readOnlyHint": False, "destructiveHint": True}
    dao = _Dao()
    runtime = build_tool_runtime(
        dao=dao,  # type: ignore[arg-type]
        manager=manager,  # type: ignore[arg-type]
        identity=_IDENTITY,
        scope=_SCOPE,
        role_tools=("search",),
        request_tools=("search",),
        permission_tools=("search",),
        boundary=_Boundary(),  # type: ignore[arg-type]
    )

    tool = runtime.build_tools()[0]

    assert tool.annotations is not None
    assert tool.annotations.destructive is True
    assert tool.annotations.read_only is False
    assert tool.requires_approval is True


class _Boundary:
    async def read_boundary_sources(self, **_kwargs: Any) -> Any:
        raise AssertionError("factory must not read boundary")


class _ApprovalRuntime:
    def __init__(self) -> None:
        self.requests: list[DeferredToolRequests] = []

    async def handle_deferred_tool_calls(self, ctx: Any, requests: DeferredToolRequests) -> DeferredToolResults | None:
        del ctx
        self.requests.append(requests)
        return DeferredToolResults(
            approvals={call.tool_call_id: ToolApproved() for call in requests.approvals},
            metadata={
                call.tool_call_id: {"operation_id": f"op-{call.tool_name}", "boundary_digest": "d"}
                for call in requests.approvals
            },
        )


async def test_group_routes_approval_by_prefix_and_restores_wire_name() -> None:
    first, second = _ApprovalRuntime(), _ApprovalRuntime()
    group = ToolRuntimeGroup(
        (
            ("mcp_a_11111111", cast(Any, first)),
            ("mcp_b_22222222", cast(Any, second)),
        )
    )
    call = ToolCallPart(tool_name="mcp_b_22222222__search", args={"query": "x"}, tool_call_id="call-1")
    requests = DeferredToolRequests(approvals=[call], validated_args={"call-1": {"query": "x"}})

    result = await group.handle_deferred_tool_calls(SimpleNamespace(), requests)

    assert result is not None
    assert first.requests == []
    assert [item.tool_name for item in second.requests[0].approvals] == ["search"]
    assert second.requests[0].validated_args == {"call-1": {"query": "x"}}
    assert result.approvals == {"call-1": ToolApproved()}
    assert result.metadata["call-1"]["operation_id"] == "op-search"


class _OrderedApprovalRuntime:
    """记录跨服务审批的真实执行顺序与并发度（BUG-03：必须串行）。"""

    def __init__(self, label: str, log: list[str], state: dict[str, int]) -> None:
        self.label = label
        self.log = log
        self.state = state
        self.requests: list[DeferredToolRequests] = []

    async def handle_deferred_tool_calls(self, ctx: Any, requests: DeferredToolRequests) -> DeferredToolResults | None:
        del ctx
        self.requests.append(requests)
        self.state["active"] += 1
        self.state["max_active"] = max(self.state["max_active"], self.state["active"])
        try:
            await asyncio.sleep(0)
        finally:
            self.state["active"] -= 1
        for call in requests.approvals:
            self.log.append(f"{self.label}:{call.tool_call_id}")
        return DeferredToolResults(approvals={call.tool_call_id: ToolApproved() for call in requests.approvals})


async def test_group_serializes_cross_service_approvals_by_tool_call_id() -> None:
    """ADR-0022 D5：多服务审批按 ``tool_call_id`` 全局升序串行，禁用 gather 并发占位。"""

    log: list[str] = []
    state = {"active": 0, "max_active": 0}
    first = _OrderedApprovalRuntime("a", log, state)
    second = _OrderedApprovalRuntime("b", log, state)
    group = ToolRuntimeGroup(
        (
            ("mcp_a_11111111", cast(Any, first)),
            ("mcp_b_22222222", cast(Any, second)),
        )
    )
    requests = DeferredToolRequests(
        approvals=[
            ToolCallPart(tool_name="mcp_b_22222222__search", args={}, tool_call_id="call-2"),
            ToolCallPart(tool_name="mcp_a_11111111__read", args={}, tool_call_id="call-1"),
        ]
    )

    result = await group.handle_deferred_tool_calls(SimpleNamespace(), requests)  # type: ignore[arg-type]

    assert result is not None
    assert log == ["a:call-1", "b:call-2"]
    assert state["max_active"] == 1
    assert [[call.tool_call_id for call in batch.approvals] for batch in (*first.requests, *second.requests)] == [
        ["call-1"],
        ["call-2"],
    ]
    assert result.approvals == {"call-1": ToolApproved(), "call-2": ToolApproved()}


def test_question_payload_marks_destructive_risk_and_bounded_annotations() -> None:
    payload = json.loads(
        _question_payload(
            _IDENTITY,
            "delete_all",
            "d" * 64,
            "b" * 64,
            resume_token="token-1",
            annotations=ToolAnnotations(destructive=True, read_only=False),
            destructive=True,
        )
    )

    assert payload["risk"] == "destructive"
    assert payload["annotations"] == {"read_only": False, "destructive": True}
    assert payload["question"] == "是否允许本次调用工具 delete_all？"


async def test_group_denies_approval_with_unknown_prefix() -> None:
    runtime = _ApprovalRuntime()
    group = ToolRuntimeGroup((("mcp_a_11111111", cast(Any, runtime)),))
    call = ToolCallPart(tool_name="unknown__search", args={}, tool_call_id="call-2")

    result = await group.handle_deferred_tool_calls(SimpleNamespace(), DeferredToolRequests(approvals=[call]))

    assert result is not None
    assert runtime.requests == []
    denied = result.approvals["call-2"]
    assert getattr(denied, "kind", None) == "tool-denied"
