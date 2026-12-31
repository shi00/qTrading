"""allow partial_verified research verification state

Revision ID: 0053
Revises: 0052
Create Date: 2026-12-08 00:00:00.000000

C-1 引入 ``VerificationState.PARTIAL_VERIFIED``（部分引用通过确定性回溯核验），
``agent_asset_version.verification_state`` 的 CHECK 必须同步放宽，否则如实落库
部分核验结果会被数据库拒绝（把「部分核验」降级为不可写入）。

``upgrade`` 仅重建 CHECK，不改列类型、不动存量行（旧值仍全部合法）。
``downgrade`` 需先把 ``partial_verified`` 归并为 ``unverified``——旧约束无法表达
「部分核验」；该归并只丢失核验覆盖度细节，不会把未核验结果伪装成已核验。
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0053"
down_revision: str | Sequence[str] | None = "0052"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DROP_SQL = "ALTER TABLE agent_asset_version DROP CONSTRAINT ck_agent_asset_version_verification_state"
_ADD_WITH_PARTIAL_SQL = (
    "ALTER TABLE agent_asset_version ADD CONSTRAINT ck_agent_asset_version_verification_state "
    "CHECK (verification_state IN ('program_verified', 'partial_verified', 'human_verified', "
    "'unverified', 'unknown', 'source_unavailable'))"
)
_ADD_LEGACY_SQL = (
    "ALTER TABLE agent_asset_version ADD CONSTRAINT ck_agent_asset_version_verification_state "
    "CHECK (verification_state IN ('program_verified', 'human_verified', 'unverified', "
    "'unknown', 'source_unavailable'))"
)


def upgrade() -> None:
    """Rebuild the verification state CHECK with ``partial_verified`` allowed."""

    op.execute(_DROP_SQL)
    op.execute(_ADD_WITH_PARTIAL_SQL)


def downgrade() -> None:
    """Collapse ``partial_verified`` to ``unverified``, then restore the legacy CHECK."""

    op.execute(_DROP_SQL)
    op.execute(
        "UPDATE agent_asset_version SET verification_state = 'unverified' WHERE verification_state = 'partial_verified'"
    )
    op.execute(_ADD_LEGACY_SQL)
