"""0056 · 股本/成交量列升级为数值精度（R003-D03-12）。

Tushare ``daily_basic`` / ``index_dailybasic`` 的股本列（``total_share`` /
``float_share`` / ``free_share``）与 ``block_trade.vol`` 均为 float（万股/股），
原先 ``bigint`` 会把小数部分截断（< 1 万股直接落为 0，9.49 落为 9），
与同表 ``total_mv`` / ``circ_mv`` 的量纲精度不一致（R20）。

本 revision 将以下 7 列统一升级为 ``numeric(20, 4)``：
- ``daily_indicators``：total_share / float_share / free_share
- ``index_dailybasic``：total_share / float_share / free_share
- ``block_trade``：vol

``downgrade`` 还原 ``bigint``（小数按截断丢弃）；该回退只用于迁移回退与 CI
``downgrade base → upgrade head`` 回归，生产数据不应依赖回退保真。
"""

import sqlalchemy as sa

from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None

# (表名, 列名) —— 顺序即执行顺序，便于 downgrade 逆序还原。
_SHARE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("daily_indicators", "total_share"),
    ("daily_indicators", "float_share"),
    ("daily_indicators", "free_share"),
    ("index_dailybasic", "total_share"),
    ("index_dailybasic", "float_share"),
    ("index_dailybasic", "free_share"),
    ("block_trade", "vol"),
)

_PRECISION = 20
_SCALE = 4


def upgrade() -> None:
    """bigint → numeric(20, 4)：保留股本源数据的小数部分。"""
    for table_name, column_name in _SHARE_COLUMNS:
        op.alter_column(
            table_name,
            column_name,
            existing_type=sa.BigInteger(),
            type_=sa.Numeric(_PRECISION, _SCALE),
            existing_nullable=True,
        )


def downgrade() -> None:
    """numeric(20, 4) → bigint：回退到 0055 基线的列类型。"""
    for table_name, column_name in reversed(_SHARE_COLUMNS):
        op.alter_column(
            table_name,
            column_name,
            existing_type=sa.Numeric(_PRECISION, _SCALE),
            type_=sa.BigInteger(),
            existing_nullable=True,
        )
