"""主回合会话存储适配器（ADR-0020 S1）。

把业务主库的 SQLAlchemy ``AsyncConnection``（asyncpg 方言）适配成
``pydantic_ai_harness.conversation_store.PostgresConversationStore`` 的
``connection=`` 入参，使会话读写与 ``AgentDao`` 的事件写入落在**同一事务**。

边界：
- 只从调用方已打开的连接取底层 asyncpg 驱动连接，不新建连接、不提交/回滚外层事务；
- 构造前若调用方已在事务中，用一条 ``SELECT 1`` 触发 asyncpg 方言的惰性 BEGIN，
  确保 store 写入真正加入外层事务（否则会落进自动提交，回滚失效）；
- store 的所有语句在该驱动连接上顺序执行，调用方不得在 store 调用期间并发使用同一连接；
- 提取失败（非 asyncpg 方言 / 驱动协议不符）即 fail-closed 抛
  ``PERSISTENCE_UNAVAILABLE``，不降级为内存成功（R21）；
- 表名与 media 策略为冻结常量：``step_persistence`` 前缀、``media_store=None``
  （迁移 0054 已预建四表，store 首用检测到即不建表，见 ADR-0020 §5）。
"""

from __future__ import annotations

from typing import Final

from pydantic_ai_harness.conversation_store import PostgresConversationStore
from pydantic_ai_harness.media import PostgresConnection
from sqlalchemy.ext.asyncio import AsyncConnection

from core.agent_types import AgentErrorCode, AgentServiceError

__all__ = ["CONVERSATION_STORE_TABLE", "asyncpg_connection", "build_conversation_store"]

#: harness 会话表前缀（与 step persistence 共前缀；四张表见迁移 0054）。
CONVERSATION_STORE_TABLE: Final = "step_persistence"

_IDENTITY: Final = "agent.conversation_store"


async def asyncpg_connection(connection: AsyncConnection) -> PostgresConnection:
    """取 ``AsyncConnection`` 当前使用的 asyncpg 驱动连接（协议不符即 fail-closed）。

    ``get_raw_connection().driver_connection`` 是 SQLAlchemy 公共属性面
    （asyncpg 方言实现为 ``AsyncAdapt_asyncpg_connection._connection``）；
    这里再用 ``PostgresConnection`` 结构协议兜底：方言替换或协议漂移时显式失败，
    而不是把不兼容连接交给 store 后静默写错表/写不进去。
    """

    raw = await connection.get_raw_connection()
    driver = getattr(raw, "driver_connection", None)
    if not isinstance(driver, PostgresConnection):
        raise AgentServiceError(
            AgentErrorCode.PERSISTENCE_UNAVAILABLE,
            f"conversation store requires an asyncpg driver connection, got {type(driver).__name__}",
            _IDENTITY,
        )
    return driver


async def _ensure_dbapi_transaction_started(connection: AsyncConnection) -> None:
    """让 SQLAlchemy 逻辑事务对应到数据库端的真实 BEGIN。

    SQLAlchemy 的 asyncpg 方言是**延迟 BEGIN**：``connection.begin()`` 只建立逻辑事务，
    直到首条经 SQLAlchemy 的语句执行时才在驱动连接上 ``BEGIN``。store 直接使用底层
    asyncpg 连接，若不先触发，写入会落在 asyncpg 的自动提交事务里，调用方 rollback
    无法回滚（ADR-0020「同事务」语义失效）。这里用一条无害语句触发惰性 BEGIN；
    不在事务中时（只读 load 场景）不额外开启事务。
    """

    if connection.in_transaction():
        result = await connection.exec_driver_sql("SELECT 1")
        result.close()


async def build_conversation_store(connection: AsyncConnection) -> PostgresConversationStore:
    """构造绑定到 ``connection`` 当前事务的会话存储。

    Returns:
        以 ``connection=`` 模式构造的 store：每次调用运行在调用方已打开的事务内，
        save/delete 自走 savepoint，``ConversationConflict`` 不会污染外层事务。
    """

    await _ensure_dbapi_transaction_started(connection)
    driver = await asyncpg_connection(connection)
    return PostgresConversationStore(
        connection=driver,
        table=CONVERSATION_STORE_TABLE,
        media_store=None,
    )
