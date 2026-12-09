"""add agent conversation store tables

Revision ID: 0054
Revises: 0053
Create Date: 2026-12-09 00:00:00.000000

ADR-0020：主回合会话历史改以 ``pydantic_ai_harness.conversation_store.PostgresConversationStore``
为正本（表前缀 ``step_persistence``）。本迁移预建其四张表与索引，使运行角色无需
``CREATE`` 权限：store 首用会以 ``to_regclass`` 检测四表是否齐备，齐备即短路、不再执行 DDL。

表结构逐字对齐锁定版本 ``pydantic-ai-harness==0.79.0`` 的
``conversation_store/_postgres.py``（列、外键、索引名与 store 自带建表语句一致，
故迁移后 store 的 ``CREATE ... IF NOT EXISTS`` 均为空操作）：

- ``step_persistence_conv_messages(sha256 PK, message)``：消息 JSON 去重存储；
- ``step_persistence_conv_entries(id PK, parent_id, kind, sha256, root_id)``：条目链；
- ``step_persistence_conv_records(conversation_id PK, revision, head_id, scope, updated_at, record, title, metadata)``：
  会话记录（头指针、修订、scope 与用量载体）；
- ``step_persistence_conv_branches(conversation_id, entry_id)``：分支尾集合。

downgrade 逆序删表（会话数据丢失，不可恢复）。SQL 全部为静态常量，无用户输入拼接（R4）。
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0054"
down_revision: str | Sequence[str] | None = "0053"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CREATE_MESSAGES = (
    "CREATE TABLE IF NOT EXISTS step_persistence_conv_messages (sha256 TEXT PRIMARY KEY, message TEXT NOT NULL)"
)
_CREATE_ENTRIES = (
    "CREATE TABLE IF NOT EXISTS step_persistence_conv_entries ("
    "id TEXT PRIMARY KEY, "
    "parent_id TEXT REFERENCES step_persistence_conv_entries (id), "
    "kind TEXT NOT NULL, "
    "sha256 TEXT NOT NULL REFERENCES step_persistence_conv_messages (sha256), "
    "root_id TEXT NOT NULL)"
)
_CREATE_ENTRIES_PARENT_INDEX = (
    "CREATE INDEX IF NOT EXISTS step_persistence_conv_entries_parent ON step_persistence_conv_entries (parent_id)"
)
_CREATE_ENTRIES_SHA256_INDEX = (
    "CREATE INDEX IF NOT EXISTS step_persistence_conv_entries_sha256 ON step_persistence_conv_entries (sha256)"
)
_CREATE_RECORDS = (
    "CREATE TABLE IF NOT EXISTS step_persistence_conv_records ("
    "conversation_id TEXT PRIMARY KEY, "
    "revision TEXT NOT NULL, "
    "head_id TEXT REFERENCES step_persistence_conv_entries (id), "
    "scope TEXT, "
    "updated_at TIMESTAMPTZ NOT NULL, "
    "record TEXT NOT NULL, "
    "title TEXT, "
    "metadata TEXT)"
)
_CREATE_RECORDS_HEAD_INDEX = (
    "CREATE INDEX IF NOT EXISTS step_persistence_conv_records_head ON step_persistence_conv_records (head_id)"
)
_CREATE_RECORDS_SCOPE_INDEX = (
    "CREATE INDEX IF NOT EXISTS step_persistence_conv_records_scope "
    "ON step_persistence_conv_records (scope, updated_at DESC)"
)
_CREATE_RECORDS_UPDATED_AT_INDEX = (
    "CREATE INDEX IF NOT EXISTS step_persistence_conv_records_updated_at "
    "ON step_persistence_conv_records (updated_at DESC)"
)
_CREATE_BRANCHES = (
    "CREATE TABLE IF NOT EXISTS step_persistence_conv_branches ("
    "conversation_id TEXT NOT NULL, "
    "entry_id TEXT NOT NULL REFERENCES step_persistence_conv_entries (id), "
    "PRIMARY KEY (conversation_id, entry_id))"
)
_CREATE_BRANCHES_ENTRY_INDEX = (
    "CREATE INDEX IF NOT EXISTS step_persistence_conv_branches_entry ON step_persistence_conv_branches (entry_id)"
)

_UPGRADE_SQL: tuple[str, ...] = (
    _CREATE_MESSAGES,
    _CREATE_ENTRIES,
    _CREATE_ENTRIES_PARENT_INDEX,
    _CREATE_ENTRIES_SHA256_INDEX,
    _CREATE_RECORDS,
    _CREATE_RECORDS_HEAD_INDEX,
    _CREATE_RECORDS_SCOPE_INDEX,
    _CREATE_RECORDS_UPDATED_AT_INDEX,
    _CREATE_BRANCHES,
    _CREATE_BRANCHES_ENTRY_INDEX,
)

_DOWNGRADE_SQL: tuple[str, ...] = (
    "DROP TABLE IF EXISTS step_persistence_conv_branches",
    "DROP TABLE IF EXISTS step_persistence_conv_records",
    "DROP TABLE IF EXISTS step_persistence_conv_entries",
    "DROP TABLE IF EXISTS step_persistence_conv_messages",
)


def upgrade() -> None:
    """Create the four conversation-store tables and their indexes."""

    for statement in _UPGRADE_SQL:
        op.execute(statement)


def downgrade() -> None:
    """Drop the conversation-store tables in reverse order (data loss)."""

    for statement in _DOWNGRADE_SQL:
        op.execute(statement)
