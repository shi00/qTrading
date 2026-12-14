"""add agent message public history index

Revision ID: 0055
Revises: 0054
Create Date: 2026-12-14 00:00:00.000000

pydantic-ai 2.81.0 的 ``SearchableHistorySource`` 把跨会话历史召回下推到 PostgreSQL
（OPT-03）：命中扫描按用户域过滤公开投影，上下文窗口按 (会话, 序号) 取相邻公开消息。
内置 PostgreSQL sidecar 未启用 ``pg_trgm``（见 ``test_agent_dao_fulltext`` 的工程裁决），
故不建 GIN 三元组索引，改为部分复合索引 ``(user_scope, session_id, session_seq)``，
只覆盖可召回语料（``public_message_saved`` 且有 ``search_text``）。

``upgrade`` 只建索引，不改列/不动存量行；``downgrade`` 删除该索引（查询语义不变，
只回退性能）。索引名/列/谓词与 ``data/persistence/models.py`` 的 ``AgentMessage``
定义逐字一致，便于 ``alembic check`` 真实比对。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0055"
down_revision: str | Sequence[str] | None = "0054"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX_NAME = "idx_agent_message_history_public"
_WHERE = "event_kind = 'public_message_saved' AND search_text IS NOT NULL"


def upgrade() -> None:
    """Create the partial composite index for public history recall."""

    op.create_index(
        _INDEX_NAME,
        "agent_message",
        ["user_scope", "session_id", "session_seq"],
        unique=False,
        if_not_exists=True,
        postgresql_where=sa.text(_WHERE),
    )


def downgrade() -> None:
    """Drop the recall index (semantics unchanged, performance only)."""

    op.drop_index(_INDEX_NAME, table_name="agent_message", if_exists=True)
