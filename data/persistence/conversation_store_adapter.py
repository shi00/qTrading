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

from collections.abc import Mapping, Sequence
from typing import Any, Final

import sqlalchemy as sa
from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai_harness.conversation_store import PostgresConversationStore
from pydantic_ai_harness.media import PostgresConnection
from sqlalchemy.ext.asyncio import AsyncConnection

from core.agent_types import AgentErrorCode, AgentServiceError

__all__ = [
    "CONVERSATION_BRANCHES_TABLE",
    "CONVERSATION_RECORDS_TABLE",
    "CONVERSATION_STORE_TABLE",
    "PUBLIC_ENTRY_LINKS_KEY",
    "answer_entry_id",
    "asyncpg_connection",
    "build_conversation_store",
    "count_conversation_residual_rows",
    "entry_links",
    "prompt_entry_id",
    "write_entry_links",
]

#: harness 会话表前缀（与 step persistence 共前缀；四张表见迁移 0054）。
CONVERSATION_STORE_TABLE: Final = "step_persistence"

#: 会话记录表（按 ``conversation_id`` 归属会话：删会话即删该行）。
CONVERSATION_RECORDS_TABLE: Final = "step_persistence_conv_records"

#: 分支指向表（``conversation_id`` + ``entry_id``：随会话记录一起删除，条目本身共享）。
CONVERSATION_BRANCHES_TABLE: Final = "step_persistence_conv_branches"

#: 清理残留核验的常量 SQL（R4：不拼接；集合经 ``:ids`` 数组参数绑定）。
_CONVERSATION_RESIDUAL_SQL: Final[tuple[str, ...]] = (
    "SELECT COUNT(*) FROM step_persistence_conv_records WHERE conversation_id = ANY(:ids)",
    "SELECT COUNT(*) FROM step_persistence_conv_branches WHERE conversation_id = ANY(:ids)",
)

#: 会话记录 metadata 中「公开消息 ID → 会话条目 ID」映射的保留键（ADR-0020 S3）。
#: 公开消息与原生条目各自铸 ID（条目在保存时新铸 uuid7），fork 需要该映射才能
#: 把旧的 ``cutoff_message_id`` / ``source_message_id`` 定位到条目；映射随会话
#: 记录一起持久化，不新建表，映射缺失即显式失败、不按文本猜测。
PUBLIC_ENTRY_LINKS_KEY: Final = "public_message_entries"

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


async def count_conversation_residual_rows(connection: AsyncConnection, *, conversation_ids: Sequence[str]) -> int:
    """统计集合内会话在原生会话表的残留行数（``0`` 才允许 ``verified``，R21）。

    只核会话记录与分支指向（二者按 ``conversation_id`` 归属会话，删会话即应归零）；
    条目与消息是跨会话共享内容（fork 共享同一历史），无法按会话归属计数，其回收由
    删除侧的「无引用者孤儿」判定保证。SQL 为常量、集合经 ``:ids`` 数组参数绑定（R4）。
    """

    ids = list(conversation_ids)
    residual = 0
    for statement in _CONVERSATION_RESIDUAL_SQL:
        bound = sa.text(statement).bindparams(sa.bindparam("ids", value=ids, type_=sa.ARRAY(sa.Text)))
        residual += int((await connection.execute(bound)).scalar_one() or 0)
    return residual


def prompt_entry_id(entries: Sequence[ConversationEntry]) -> str | None:
    """本次新存条目中第一条第用户提示消息的条目 ID（无则 ``None``）。

    只做结构判定（``ModelRequest`` 且含 ``UserPromptPart``），不按正文匹配：
    用户提示在「本次新增条目」中总是第一条提示消息，正文重复不影响定位。
    """

    for entry in entries:
        message = entry.message
        if isinstance(message, ModelRequest) and any(isinstance(part, UserPromptPart) for part in message.parts):
            return entry.id
    return None


def answer_entry_id(entries: Sequence[ConversationEntry]) -> str | None:
    """本次新存条目中最后一条含非空文本的模型答复条目 ID（无则 ``None``）。"""

    for entry in reversed(entries):
        message = entry.message
        if isinstance(message, ModelResponse) and any(
            isinstance(part, TextPart) and isinstance(part.content, str) and part.content.strip()
            for part in message.parts
        ):
            return entry.id
    return None


def entry_links(record: ConversationRecord, *, identity: str) -> dict[str, str]:
    """读取会话记录中的公开消息 → 条目映射（缺失即空表；损坏显式失败，R21）。"""

    metadata = record.metadata
    if metadata is None:
        return {}
    if not isinstance(metadata, dict):
        raise AgentServiceError(
            AgentErrorCode.OPERATION_UNKNOWN,
            "conversation metadata is not an object",
            identity,
        )
    raw = metadata.get(PUBLIC_ENTRY_LINKS_KEY)
    if raw is None:
        return {}
    if not isinstance(raw, dict) or any(
        not isinstance(key, str) or not key or not isinstance(value, str) or not value for key, value in raw.items()
    ):
        raise AgentServiceError(
            AgentErrorCode.OPERATION_UNKNOWN,
            "conversation entry link metadata is invalid",
            identity,
        )
    return dict(raw)


async def write_entry_links(
    store: PostgresConversationStore,
    conversation_id: str,
    *,
    links: Mapping[str, str],
    identity: str,
) -> None:
    """把公开消息 → 条目映射合并进会话记录 metadata（不改修订，随调用方事务提交）。

    映射只增不减：同一公开消息重复保存时以新条目 ID 为准（重放场景由上层跳过）。
    记录不存在即显式失败，不静默丢弃映射。
    """

    if not links or not conversation_id:
        return
    record = await store.read_record(conversation_id)
    if record is None:
        raise AgentServiceError(
            AgentErrorCode.PERSISTENCE_UNAVAILABLE,
            "conversation record unavailable for entry links",
            identity,
        )
    merged = entry_links(record, identity=identity)
    merged.update(links)
    metadata: dict[str, Any] = dict(record.metadata or {})
    metadata[PUBLIC_ENTRY_LINKS_KEY] = merged
    await store.update(conversation_id, metadata=metadata)
