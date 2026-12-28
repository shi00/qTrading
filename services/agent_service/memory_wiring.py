"""跨会话记忆与历史召回的原生能力装配（C3）。

生产消费方：
- 主回合：``build_governed_turn_factory(extra_capabilities=...)`` 按请求用户域取能力；
- 叶：``run_leaf_agent(..., memory_services=...)`` 在归属事实解析后挂载。

能力构成（都来自原生 harness，零自研提示注入）：
- ``Memory`` + ``PostgresMemoryStore``：写 ``agent_ds.agent_memory``（用户级 namespace
  ``{user_scope}/main``）；``scanner`` 用 L1 原生产物扫描器（防注入）；
  ``write_metadata`` 记录写入者与命名空间；
- ``ConversationSearch`` + :class:`AgentDaoHistorySource`：只检索**公开**历史投影，
  source 已按用户域隔离，故 ``scope='all'`` 不越权；source 实现 ``search``，
  检索下推到 PostgreSQL（2.81.0 ``SearchableHistorySource``），不传
  ``max_scanned_messages``（原生对可检索源传非默认值直接 ``UserError``）。
  ``search_when`` 固定为 :data:`core.prompt_base.CONVERSATION_SEARCH_WHEN_DEFAULT`
  （按需检索），避免新任务盲目检索历史浪费步数（OPT-05）。

边界：引擎未绑定 / 用户域非法 → 一律**不挂载**并记录 warning（R21：不伪造可用记忆，
也不静默降级为「无历史」以外的行为）。本模块不做 SQL（SQL 在 data 层）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Final

import sqlalchemy as sa
from pydantic_ai_harness.conversation_search import ConversationSearch
from pydantic_ai_harness.memory import Memory, PostgresMemoryStore
from pydantic_ai_harness.memory._store import validate_store_path

from core.agent_types import AgentErrorCode, AgentServiceError
from core.prompt_base import CONVERSATION_SEARCH_WHEN_DEFAULT
from data.persistence.agent_memory_pool import PsycopgRawPoolAdapter, delete_memory_prefix
from services.agent_service.guardrail_wiring import build_artifact_scanner
from services.agent_service.history_source import AgentDaoHistorySource
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)

__all__ = [
    "MEMORY_AGENT_NAME",
    "AgentMemoryServices",
]

#: 记忆作用域中的 agent 段（主回合与叶共享，按用户域隔离）。
MEMORY_AGENT_NAME: Final[str] = "main"


class AgentMemoryServices:
    """记忆/召回能力的持有器（非单例）：延迟绑定运行时引擎，按用户域产出能力。

    Args:
        dao: ``AgentDao``（历史召回语料源）；``None`` 时只挂记忆、不挂召回。
        store: 显式记忆存储（测试注入）；缺省按绑定引擎惰性创建 ``PostgresMemoryStore``。
    """

    def __init__(
        self,
        dao: Any | None = None,
        *,
        store: PostgresMemoryStore | None = None,
        prefix_deleter: Callable[[sa.Engine, str], int] | None = None,
    ) -> None:
        self._dao = dao
        self._engine: sa.Engine | None = None
        self._store = store
        self._prefix_deleter = prefix_deleter if prefix_deleter is not None else delete_memory_prefix

    def bind_engine(self, engine: sa.Engine) -> None:
        """绑定 Agent 运行时引擎（组合根在宿主组装完成后调用）。

        换引擎时丢弃旧存储（旧适配器持有旧引擎的池）。
        """

        if self._engine is not engine:
            self._store = None
        self._engine = engine

    def store(self) -> PostgresMemoryStore | None:
        """返回记忆存储；引擎未绑定且未显式注入时返回 ``None``（调用方不挂载）。"""

        if self._store is not None:
            return self._store
        if self._engine is None:
            return None
        self._store = PostgresMemoryStore(PsycopgRawPoolAdapter(self._engine))
        return self._store

    def capabilities(self, user_scope: str, *, agent_name: str = MEMORY_AGENT_NAME) -> tuple[Any, ...]:
        """按用户域产出 ``Memory``（+ 可选 ``ConversationSearch``）；不可用即空元组。"""

        if not isinstance(user_scope, str) or not user_scope:
            logger.warning("[AgentMemory] invalid user scope, memory and recall not mounted")
            return ()
        try:
            validate_store_path(f"{user_scope}/{agent_name}")
        except ValueError:
            logger.warning("[AgentMemory] user scope is not a valid memory namespace, memory and recall not mounted")
            return ()
        store = self.store()
        if store is None:
            logger.warning("[AgentMemory] runtime engine not bound, memory and recall not mounted")
            return ()
        capabilities: list[Any] = [
            Memory(
                store=store,
                agent_name=agent_name,
                namespace=user_scope,
                scanner=build_artifact_scanner(),
                write_metadata={"updated_by": "agent", "namespace": user_scope},
            )
        ]
        if self._dao is not None:
            capabilities.append(
                ConversationSearch(
                    AgentDaoHistorySource(self._dao, user_scope=user_scope),
                    scope="all",
                    search_when=CONVERSATION_SEARCH_WHEN_DEFAULT,
                )
            )
        return tuple(capabilities)

    async def clear_user_memory(self, user_scope: str) -> int:
        """清除某用户命名空间下的全部记忆文件，返回删除行数（破坏性）。

        只删 ``agent_ds.agent_memory`` 中 ``<user_scope>/`` 前缀的行；操作收据表
        （``agent_memory_operations``）不含正文，不随记忆清理删除。清理作用于
        调用时已持久化的行：在途回合若随后写记忆，会留下新行（next-turn 语义）。

        Raises:
            AgentServiceError: 用户域非法（``INPUT_INVALID``）或引擎未绑定
                （``CONFIG_UNAVAILABLE``，未就绪宿主不得声称已清除）。
        """

        label = f"{user_scope}/clear_memory"
        if not isinstance(user_scope, str) or not user_scope:
            raise AgentServiceError(AgentErrorCode.INPUT_INVALID, "user_scope must be non-empty text", label)
        try:
            validate_store_path(f"{user_scope}/{MEMORY_AGENT_NAME}")
        except ValueError:
            raise AgentServiceError(
                AgentErrorCode.INPUT_INVALID, "user_scope is not a valid memory namespace", label
            ) from None
        engine = self._engine
        if engine is None:
            raise AgentServiceError(
                AgentErrorCode.CONFIG_UNAVAILABLE,
                "memory runtime engine is not bound; refusing to report cleared",
                label,
            )
        deleted = await _run_in_io_pool(self._prefix_deleter, engine, user_scope)
        # 可观测性：只记删除行数，不记 user_scope（R9：不落个人信息）。
        logger.info("[AgentMemory] cleared user memory rows=%d", deleted)
        return deleted


async def _run_in_io_pool(func: Callable[..., int], *args: Any) -> int:
    """把同步前缀删除提交到 IO 线程池（R16）。"""

    return await ThreadPoolManager().run_async(TaskType.IO, func, *args)
