"""0057 · 成交量类列升级为数值精度（R20 同型）。

Tushare 的成交量列以「手」为单位且上游为浮点，``bigint`` 落库会把小数手取整
（2.5 手 → 2/3，0.85 手 → 0/1），与同表金额列 ``numeric(20, 4)`` 的量纲精度不一致，
属于 R20（单位/量纲未核对）同型缺陷，与 0056 修正的 ``block_trade.vol``「万股」
完全同型，只是单位不同：

- ``daily_quotes``：vol（daily，doc_id=27，vol 为 float「手」，1 手 = 100 股）
- ``moneyflow_daily``：buy/sell_sm|md|lg|elg_vol、net_mf_vol（moneyflow，
  doc_id=170，9 列均为「手」）
- ``index_daily``：vol（index_daily，doc_id=95，vol 为 float「手」）
- ``screening_history``：vol（选股快照，值派生自 ``daily_quotes.vol``，同单位；
  不随源列升级会让同一字段存在两种精度并在快照写入处继续取整）

保持 ``bigint`` 的成交量列（不属本 revision 范围）：
``northbound_holding.vol``（hk_hold，官方字段 int「持股数量(股)」）、
``repurchase.vol``（回购数量，单位「股」，整数语义）。0056 已升级的股本列与
``block_trade.vol`` 不在本 revision 内。

读取侧无需额外改造：DAO 读取统一经 ``base_dao._build_df_normalized`` →
``utils.df_normalize.normalize_decimal_columns`` 把 Decimal 列转 float64，
``threshold_in_data_unit`` 与 Polars/pandas 下游拿到的仍是 float。

``downgrade`` 逆序还原为 ``bigint``（小数部分按 PostgreSQL 赋值转换丢弃）；
该回退只用于迁移回退与 CI ``downgrade base → upgrade head`` 回归，
生产数据不应依赖回退保真。
"""

import sqlalchemy as sa

from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None

# (表名, 列名) —— 顺序即执行顺序，便于 downgrade 逆序还原。
_VOLUME_COLUMNS: tuple[tuple[str, str], ...] = (
    ("daily_quotes", "vol"),
    ("moneyflow_daily", "buy_sm_vol"),
    ("moneyflow_daily", "sell_sm_vol"),
    ("moneyflow_daily", "buy_md_vol"),
    ("moneyflow_daily", "sell_md_vol"),
    ("moneyflow_daily", "buy_lg_vol"),
    ("moneyflow_daily", "sell_lg_vol"),
    ("moneyflow_daily", "buy_elg_vol"),
    ("moneyflow_daily", "sell_elg_vol"),
    ("moneyflow_daily", "net_mf_vol"),
    ("index_daily", "vol"),
    ("screening_history", "vol"),
)

_PRECISION = 20
_SCALE = 4


def upgrade() -> None:
    """bigint → numeric(20, 4)：保留小数手，与金额列量纲精度一致。"""
    for table_name, column_name in _VOLUME_COLUMNS:
        op.alter_column(
            table_name,
            column_name,
            existing_type=sa.BigInteger(),
            type_=sa.Numeric(_PRECISION, _SCALE),
            existing_nullable=True,
        )


def downgrade() -> None:
    """numeric(20, 4) → bigint：回退到 0056 后的列类型。"""
    for table_name, column_name in reversed(_VOLUME_COLUMNS):
        op.alter_column(
            table_name,
            column_name,
            existing_type=sa.Numeric(_PRECISION, _SCALE),
            type_=sa.BigInteger(),
            existing_nullable=True,
        )
