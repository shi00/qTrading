"""add screening_history.ai_status

Revision ID: 0052
Revises: 0051
Create Date: 2026-12-01 00:00:00.000000

D3-01：``screening_history`` 新增 ``ai_status`` 列，显式承载 AI 结论状态
（``analyzed`` / ``rejected``），使「AI 推荐」与「AI 明确否决」在持久化层可区分，
供复盘统计与 few-shot 学习分桶在「最近运行」去重之后隔离否决行。

列可为 NULL：旧调用方/存量历史行未记录状态（R21 缺失用 NULL 哨兵，不冒充具体状态）。
本迁移仅 add_column，**不回填**存量：``ai_score=0`` 且 ``conclusion_label != 'reject'``
的歧义行无法可靠判定，强行归类会制造伪事实；查询层以 ``conclusion_label='reject'``
兜底识别旧数据的明确否决。``downgrade`` 丢弃该列数据（不可逆）。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0052"
down_revision: str | Sequence[str] | None = "0051"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable screening_history.ai_status."""
    op.add_column(
        "screening_history",
        sa.Column("ai_status", sa.String(20), nullable=True),
    )


def downgrade() -> None:
    """Drop screening_history.ai_status (data loss, non-recoverable)."""
    op.drop_column("screening_history", "ai_status")
