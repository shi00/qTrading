"""跨会话记忆/召回能力装配：延迟绑定、命名空间隔离、缺省不挂载。"""

from __future__ import annotations

from typing import Any, cast

import pytest
from pydantic_ai_harness.conversation_search import ConversationSearch
from pydantic_ai_harness.memory import Memory, PostgresMemoryStore

from services.agent_service.history_source import AgentDaoHistorySource
from services.agent_service.memory_wiring import MEMORY_AGENT_NAME, AgentMemoryServices

pytestmark = pytest.mark.unit


class _FakeDao:
    pass


class _FakeEngine:
    """仅作为绑定句柄：构造存储不触库，运行期才借连接。"""


def _services(dao: Any = None) -> AgentMemoryServices:
    return AgentMemoryServices(dao)


def _bind(services: AgentMemoryServices) -> None:
    services.bind_engine(cast(Any, _FakeEngine()))


class TestUnbound:
    def test_no_capabilities_before_engine_binding(self) -> None:
        services = _services(_FakeDao())

        assert services.capabilities("scope-a") == ()
        assert services.store() is None


class TestCapabilities:
    def test_memory_and_recall_are_scoped_to_user(self) -> None:
        services = _services(_FakeDao())
        _bind(services)

        capabilities = services.capabilities("scope-a")

        assert len(capabilities) == 2
        memory = capabilities[0]
        assert isinstance(memory, Memory)
        assert memory.agent_name == MEMORY_AGENT_NAME
        assert memory.namespace == "scope-a"
        assert memory.scanner is not None
        assert memory.write_metadata == {"updated_by": "agent", "namespace": "scope-a"}
        recall = capabilities[1]
        assert isinstance(recall, ConversationSearch)
        assert recall.scope == "all"
        assert isinstance(recall.source, AgentDaoHistorySource)

    def test_without_dao_only_memory_is_mounted(self) -> None:
        services = _services()
        _bind(services)

        capabilities = services.capabilities("scope-a")

        assert len(capabilities) == 1
        assert isinstance(capabilities[0], Memory)

    @pytest.mark.parametrize("user_scope", ["", "../escape", "bad scope"])
    def test_invalid_scope_is_not_mounted(self, user_scope: str) -> None:
        services = _services(_FakeDao())
        _bind(services)

        assert services.capabilities(user_scope) == ()


class TestStoreLifecycle:
    def test_store_is_cached_per_engine(self) -> None:
        services = _services()
        _bind(services)

        first = services.store()
        assert isinstance(first, PostgresMemoryStore)
        assert services.store() is first

    def test_rebinding_another_engine_rebuilds_store(self) -> None:
        services = _services()
        _bind(services)
        first = services.store()

        services.bind_engine(cast(Any, _FakeEngine()))

        second = services.store()
        assert isinstance(second, PostgresMemoryStore)
        assert second is not first
