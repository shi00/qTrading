"""启连授权记录：构造校验、编解码、存储往返与损坏载荷。"""

from __future__ import annotations

import json

import pytest

from core.agent_types import AgentErrorCode, AgentServiceError, AgentValidationError, MCPServiceIdentity, sha256_hex
from services.agent_service.mcp_grant import AppStateMCPGrantStore, MCPConnectGrant, MCPToolSets

pytestmark = pytest.mark.unit

_IDENTITY = MCPServiceIdentity(service_id="svc-grant", config_version=3)
_DIGEST = sha256_hex(b"catalog")


def _grant(*tools: str) -> MCPConnectGrant:
    return MCPConnectGrant(
        identity=_IDENTITY,
        tools=tools,
        catalog_digest=_DIGEST,
        approved_at="2026-11-20T00:00:00.000000Z",
    )


class _Memory:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def read(self, key: str) -> str | None:
        return self.values.get(key)

    async def write(self, key: str, value: str) -> None:
        self.values[key] = value


class TestMCPConnectGrant:
    def test_empty_tools_is_valid(self) -> None:
        assert _grant().tools == ()

    def test_invalid_digest_rejected(self) -> None:
        with pytest.raises(AgentValidationError) as exc:
            MCPConnectGrant(
                identity=_IDENTITY,
                tools=(),
                catalog_digest="not-a-digest",
                approved_at="2026-11-20T00:00:00.000000Z",
            )
        assert "catalog_digest" in str(exc.value)

    def test_invalid_tool_name_rejected(self) -> None:
        with pytest.raises(AgentValidationError) as exc:
            _grant("")
        assert "tools" in str(exc.value)

    def test_invalid_timestamp_rejected(self) -> None:
        with pytest.raises(AgentValidationError) as exc:
            MCPConnectGrant(
                identity=_IDENTITY,
                tools=(),
                catalog_digest=_DIGEST,
                approved_at="2026-11-20T00:00:00Z",
            )
        assert "approved_at" in str(exc.value)

    def test_codec_round_trip(self) -> None:
        grant = _grant("search")
        assert MCPConnectGrant.decode(grant.encode()) == grant

    def test_tool_sets_from_grant(self) -> None:
        sets = MCPToolSets.from_grant(_grant("search", "quote"))
        assert sets.role_tools == sets.request_tools == sets.permission_tools == ("search", "quote")

    def test_decode_rejects_extra_key(self) -> None:
        wire = _grant("search").encode()
        wire["extra"] = 1
        with pytest.raises(AgentValidationError) as exc:
            MCPConnectGrant.decode(wire)
        assert "keys mismatch" in str(exc.value)

    def test_decode_rejects_non_string_tools(self) -> None:
        wire = _grant("search").encode()
        wire["tools"] = ["search", 1]
        with pytest.raises(AgentValidationError) as exc:
            MCPConnectGrant.decode(wire)
        assert "list of strings" in str(exc.value)

    def test_decode_rejects_non_string_digest(self) -> None:
        wire = _grant("search").encode()
        wire["catalog_digest"] = 1
        with pytest.raises(AgentValidationError) as exc:
            MCPConnectGrant.decode(wire)
        assert "must be strings" in str(exc.value)


class TestAppStateMCPGrantStore:
    async def test_key_and_round_trip(self) -> None:
        memory = _Memory()
        store = AppStateMCPGrantStore(read=memory.read, write=memory.write)
        await store.save(_grant("search"))

        assert AppStateMCPGrantStore.key_for(_IDENTITY) == f"agent.mcp.grant.{_IDENTITY.stable_key()}"
        assert await store.load(_IDENTITY) == _grant("search")

    async def test_missing_returns_none(self) -> None:
        store = AppStateMCPGrantStore(read=_Memory().read, write=_Memory().write)
        assert await store.load(_IDENTITY) is None

    async def test_corrupt_payload_is_explicit_failure(self) -> None:
        memory = _Memory()
        memory.values[AppStateMCPGrantStore.key_for(_IDENTITY)] = "[]"
        store = AppStateMCPGrantStore(read=memory.read, write=memory.write)
        with pytest.raises(AgentServiceError) as exc:
            await store.load(_IDENTITY)
        assert exc.value.code is AgentErrorCode.CONFIG_UNAVAILABLE

    async def test_identity_mismatch_is_explicit_failure(self) -> None:
        """存储里是另一服务身份的授权：不得当作本身份许可。"""

        other = MCPServiceIdentity(service_id="svc-other", config_version=3)
        memory = _Memory()
        memory.values[AppStateMCPGrantStore.key_for(other)] = json.dumps(_grant("search").encode())
        store = AppStateMCPGrantStore(read=memory.read, write=memory.write)

        with pytest.raises(AgentServiceError) as exc:
            await store.load(other)
        assert "identity mismatch" in str(exc.value)

    async def test_delete_without_port_is_rejected(self) -> None:
        """未接线删除端口时显式拒绝，不静默「已删除」。"""

        store = AppStateMCPGrantStore(read=_Memory().read, write=_Memory().write)
        with pytest.raises(AgentServiceError) as exc:
            await store.delete(_IDENTITY)
        assert exc.value.code is AgentErrorCode.CONFIG_UNAVAILABLE

    async def test_delete_uses_wired_port(self) -> None:
        memory = _Memory()
        await AppStateMCPGrantStore(read=memory.read, write=memory.write).save(_grant("search"))
        keys: list[str] = []

        async def _delete(key: str) -> bool:
            keys.append(key)
            return memory.values.pop(key, None) is not None

        store = AppStateMCPGrantStore(read=memory.read, write=memory.write, delete=_delete)

        assert await store.delete(_IDENTITY) is True
        assert keys == [AppStateMCPGrantStore.key_for(_IDENTITY)]
