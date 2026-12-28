"""跨会话记忆/召回能力装配：延迟绑定、命名空间隔离、缺省不挂载。"""

from __future__ import annotations

from typing import Any, cast

import pytest
from core.agent_types import AgentErrorCode, AgentServiceError
from core.prompt_base import CONVERSATION_SEARCH_WHEN_DEFAULT
from pydantic_ai_harness.conversation_search import ConversationSearch, SearchableHistorySource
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
        # OPT-03：source 实现 search（原生识别为 SearchableHistorySource），
        # 且不改写 max_scanned_messages（原生对可检索源传非默认值直接 UserError）。
        assert isinstance(recall.source, SearchableHistorySource)
        assert recall.max_scanned_messages == 2000

    def test_recall_search_timing_is_when_needed(self) -> None:
        """OPT-05：检索时机固定为按需（`when_needed`），提示同时给出调用与不调用条件。"""

        services = _services(_FakeDao())
        _bind(services)

        recall = cast(ConversationSearch[Any], services.capabilities("scope-a")[1])

        assert recall.search_when == CONVERSATION_SEARCH_WHEN_DEFAULT == "when_needed"
        instructions = recall.get_instructions()
        assert isinstance(instructions, str)
        # 调用条件：任务依赖此前的讨论。
        assert "depends on earlier work" in instructions
        # 不调用条件：任务看似完整时也只在与历史对象有关时才先查（避免无脑检索）。
        assert "Even when a task looks fully specified" in instructions
        # 未开启「动手前必查」，不对每轮任务强制检索（省钱、少浪费步数）。
        assert "Before acting" not in instructions

    def test_free_text_search_timing_is_rejected_by_native_contract(self) -> None:
        """原生 `search_when` 只接受 `'when_needed'` / `'always'`，自由文本提示直接拒收。"""

        with pytest.raises(ValueError, match="search_when"):
            ConversationSearch(
                AgentDaoHistorySource(_FakeDao(), user_scope="scope-a"),
                scope="all",
                search_when=cast(Any, "当用户提到过往研究结论时调用"),
            )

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


class TestClearUserMemory:
    async def test_bound_engine_deletes_user_prefix(self) -> None:
        calls: list[tuple[Any, str]] = []
        engine = _FakeEngine()

        def _delete(target: Any, user_scope: str) -> int:
            calls.append((target, user_scope))
            return 7

        services = AgentMemoryServices(prefix_deleter=_delete)
        services.bind_engine(cast(Any, engine))

        assert await services.clear_user_memory("scope-a") == 7
        assert calls == [(engine, "scope-a")]

    async def test_unbound_engine_refuses_to_report_cleared(self) -> None:
        calls: list[str] = []

        def _delete(_engine: Any, scope: str) -> int:
            calls.append(scope)
            return 0

        services = AgentMemoryServices(prefix_deleter=_delete)

        with pytest.raises(AgentServiceError) as excinfo:
            await services.clear_user_memory("scope-a")

        assert excinfo.value.code is AgentErrorCode.CONFIG_UNAVAILABLE
        assert calls == []

    @pytest.mark.parametrize("user_scope", ["", "../escape", "bad scope"])
    async def test_invalid_scope_is_rejected_without_delete(self, user_scope: str) -> None:
        calls: list[str] = []

        def _delete(_engine: Any, scope: str) -> int:
            calls.append(scope)
            return 0

        services = AgentMemoryServices(prefix_deleter=_delete)
        services.bind_engine(cast(Any, _FakeEngine()))

        with pytest.raises(AgentServiceError) as excinfo:
            await services.clear_user_memory(user_scope)

        assert excinfo.value.code is AgentErrorCode.INPUT_INVALID
        assert calls == []

    async def test_deleter_error_propagates(self) -> None:
        def _delete(_engine: Any, _scope: str) -> int:
            raise RuntimeError("db gone")

        services = AgentMemoryServices(prefix_deleter=_delete)
        services.bind_engine(cast(Any, _FakeEngine()))

        with pytest.raises(RuntimeError, match="db gone"):
            await services.clear_user_memory("scope-a")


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
