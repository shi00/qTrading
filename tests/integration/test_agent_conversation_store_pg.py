"""会话存储适配器真实 PostgreSQL 契约（ADR-0020 S1）。

验证迁移 0054 预建的四表可被 ``PostgresConversationStore(connection=...)`` 直接使用，
且适配器取得的驱动连接确实运行在**调用方事务**内：

- save 后 load 可见，内容一致；
- 外层事务回滚后会话不可见（不另起事务提交）；
- 冲突（``ConversationConflict``）在 savepoint 内回滚，外层事务仍可继续写入并提交。

会话 ID 使用随机值，避免共享测试库跨轮次残留导致 revision 冲突。
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic_ai import Conversation, ModelRequest, UserPromptPart
from pydantic_ai.conversation_store import ConversationConflict, ConversationEntry, ConversationRecord
from pydantic_ai.messages import ModelResponse, OperatorSource, OperatorText, TextPart
from pydantic_ai_harness.compaction import CompactionReceiptPart
from sqlalchemy.ext.asyncio import AsyncEngine

from data.persistence.conversation_store_adapter import build_conversation_store

pytestmark = pytest.mark.integration

_SCOPE = "scope-conv-s1"


def _conversation(conversation_id: str, content: str) -> Conversation:
    return Conversation(
        conversation_id=conversation_id,
        messages=[ModelRequest(parts=[UserPromptPart(content=content)])],
    )


class TestConversationStoreRoundTrip:
    async def test_save_then_load_in_caller_transaction(self, test_engine: AsyncEngine) -> None:
        conversation_id = f"conv-{uuid4().hex}"

        async with test_engine.begin() as connection:
            store = await build_conversation_store(connection)
            await store.save(_conversation(conversation_id, "第一轮"), scope=_SCOPE)

        async with test_engine.connect() as connection:
            store = await build_conversation_store(connection)
            loaded = await store.load(conversation_id, scope=_SCOPE)

        assert loaded is not None
        assert loaded.conversation_id == conversation_id
        first = loaded.messages[0]
        assert isinstance(first, ModelRequest)
        part = first.parts[0]
        assert isinstance(part, UserPromptPart)
        assert part.content == "第一轮"

    async def test_outer_rollback_discards_saved_conversation(self, test_engine: AsyncEngine) -> None:
        conversation_id = f"conv-{uuid4().hex}"

        async with test_engine.connect() as connection:
            transaction = await connection.begin()
            store = await build_conversation_store(connection)
            await store.save(_conversation(conversation_id, "将回滚"), scope=_SCOPE)
            await transaction.rollback()

        async with test_engine.connect() as connection:
            store = await build_conversation_store(connection)
            assert await store.load(conversation_id, scope=_SCOPE) is None

    async def test_conflict_rolls_back_savepoint_and_keeps_transaction_usable(self, test_engine: AsyncEngine) -> None:
        conflict_id = f"conv-{uuid4().hex}"
        survivor_id = f"conv-{uuid4().hex}"

        async with test_engine.connect() as connection:
            transaction = await connection.begin()
            store = await build_conversation_store(connection)

            # 新条目的 parent 不存在：写记录阶段在 savepoint 内抛 ConversationConflict。
            dangling = ConversationEntry(
                parent_id="missing-parent",
                message=ModelRequest(parts=[UserPromptPart(content="悬空")]),
            )
            with pytest.raises(ConversationConflict) as excinfo:
                await store.write_record(
                    ConversationRecord(conversation_id=conflict_id, head_id=None),
                    new_entries=[dangling],
                    expected_revision=None,
                )
            assert excinfo.value.conversation_id == conflict_id

            # 外层事务未被冲突污染：仍可正常保存另一个会话。
            await store.save(_conversation(survivor_id, "存活"), scope=_SCOPE)
            await transaction.commit()

        async with test_engine.connect() as connection:
            store = await build_conversation_store(connection)
            assert await store.load(conflict_id, scope=_SCOPE) is None
            survivor = await store.load(survivor_id, scope=_SCOPE)
        assert survivor is not None
        survivor_part = survivor.messages[0].parts[0]
        assert isinstance(survivor_part, UserPromptPart)
        assert survivor_part.content == "存活"

    async def test_stale_revision_save_fails_closed(self, test_engine: AsyncEngine) -> None:
        conversation_id = f"conv-{uuid4().hex}"

        async with test_engine.begin() as connection:
            store = await build_conversation_store(connection)
            await store.save(_conversation(conversation_id, "第一轮"), scope=_SCOPE)

        async with test_engine.connect() as connection:
            transaction = await connection.begin()
            store = await build_conversation_store(connection)
            # revision=None 的新对象冒充「未落库」再次写入同一会话 → 冲突，不覆盖已存记录。
            with pytest.raises(ConversationConflict) as excinfo:
                await store.save(_conversation(conversation_id, "覆盖尝试"), scope=_SCOPE)
            assert excinfo.value.conversation_id == conversation_id
            await transaction.commit()

        async with test_engine.connect() as connection:
            store = await build_conversation_store(connection)
            loaded = await store.load(conversation_id, scope=_SCOPE)

        assert loaded is not None
        first = loaded.messages[0]
        assert isinstance(first, ModelRequest)
        part = first.parts[0]
        assert isinstance(part, UserPromptPart)
        assert part.content == "第一轮"


class TestCompactionReceiptPersistence:
    async def test_receipt_survives_reload_and_fork(self, test_engine: AsyncEngine) -> None:
        parent_id = f"conv-{uuid4().hex}"
        branch_id = f"conv-{uuid4().hex}"
        receipt = CompactionReceiptPart(
            content=OperatorText("此前 6 条消息已压缩"),
            source=OperatorSource(),
            scope="conversation",
            capability_id=None,
        )
        conversation = Conversation(
            conversation_id=parent_id,
            messages=[
                ModelRequest(parts=[receipt]),
                ModelRequest(parts=[UserPromptPart(content="压缩后问")]),
                ModelResponse(parts=[TextPart(content="压缩后答")]),
            ],
        )

        async with test_engine.begin() as connection:
            store = await build_conversation_store(connection)
            await store.save(conversation, scope=_SCOPE)

        async with test_engine.connect() as connection:
            store = await build_conversation_store(connection)
            loaded = await store.load(parent_id, scope=_SCOPE)

        assert loaded is not None
        head = loaded.messages[0]
        assert isinstance(head, ModelRequest)
        assert isinstance(head.parts[0], CompactionReceiptPart)

        async with test_engine.begin() as connection:
            store = await build_conversation_store(connection)
            forked = await store.fork(
                parent_id,
                new_conversation_id=branch_id,
                scope=_SCOPE,
                source_scope=_SCOPE,
            )

        assert forked.conversation_id == branch_id
        assert len(forked.messages) == 3
        forked_head = forked.messages[0]
        assert isinstance(forked_head, ModelRequest)
        assert isinstance(forked_head.parts[0], CompactionReceiptPart)
