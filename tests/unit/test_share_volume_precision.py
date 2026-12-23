"""R003-D03-12：股本/成交量列的数值精度守卫。

Tushare ``daily_basic`` / ``index_dailybasic`` 的股本列（万股/股）与
``block_trade.vol``（万股）都是浮点，落库列若为 ``bigint`` 会截断小数
（0.85 万股 → 0）。本模块守护 ORM 列类型与迁移链，避免回退到整数列。

0057 起同型扩展：单位「手」的成交量列（``daily_quotes.vol``、``moneyflow_daily``
的 9 个 ``*_vol``、``index_daily.vol``、``screening_history.vol``）同为浮点，
一并守卫生效（R20 量纲精度）。
"""

import decimal
from pathlib import Path

import pandas as pd
import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql

from data.constants import DAILY_QUOTES_VOL_UNIT_SOURCE, attach_column_unit_sources, attach_column_units
from data.persistence.models import (
    BlockTrade,
    DailyIndicators,
    DailyQuotes,
    IndexDaily,
    IndexDailyBasic,
    MoneyflowDaily,
    NorthboundHolding,
    Repurchase,
    ScreeningHistory,
)
from strategies.utils import threshold_in_data_unit
from utils.df_normalize import normalize_decimal_columns

pytestmark = pytest.mark.unit

_PRECISION_COLUMNS = (
    (DailyIndicators, "total_share"),
    (DailyIndicators, "float_share"),
    (DailyIndicators, "free_share"),
    (IndexDailyBasic, "total_share"),
    (IndexDailyBasic, "float_share"),
    (IndexDailyBasic, "free_share"),
    (BlockTrade, "vol"),
)

# 0057：单位为「手」且上游为浮点的成交量列（screening_history.vol 派生自 daily_quotes.vol）。
_VOLUME_PRECISION_COLUMNS = (
    (DailyQuotes, "vol"),
    (MoneyflowDaily, "buy_sm_vol"),
    (MoneyflowDaily, "sell_sm_vol"),
    (MoneyflowDaily, "buy_md_vol"),
    (MoneyflowDaily, "sell_md_vol"),
    (MoneyflowDaily, "buy_lg_vol"),
    (MoneyflowDaily, "sell_lg_vol"),
    (MoneyflowDaily, "buy_elg_vol"),
    (MoneyflowDaily, "sell_elg_vol"),
    (MoneyflowDaily, "net_mf_vol"),
    (IndexDaily, "vol"),
    (ScreeningHistory, "vol"),
)

# 单位为「股」的成交量列：整数语义，保持 bigint。
_INTEGER_VOLUME_COLUMNS = (
    (NorthboundHolding, "vol"),
    (Repurchase, "vol"),
)


class TestShareColumnPrecision:
    def test_columns_use_numeric_20_4(self):
        for model, column_name in _PRECISION_COLUMNS:
            column = model.__table__.c[column_name]
            assert isinstance(column.type, sa.Numeric), f"{model.__tablename__}.{column_name} 必须为 Numeric"
            assert (column.type.precision, column.type.scale) == (20, 4), (
                f"{model.__tablename__}.{column_name} 精度应为 NUMERIC(20, 4)"
            )
            assert column.type.python_type is decimal.Decimal

    def test_float_fraction_survives_binding(self):
        """0.85 万股这类小数必须原样下发到 numeric 列，不再被整数列取整。"""
        dialect = postgresql.dialect()
        for model, column_name in _PRECISION_COLUMNS:
            column = model.__table__.c[column_name]
            processor = column.type.bind_processor(dialect)
            bound = 0.85 if processor is None else processor(0.85)
            assert float(bound) == pytest.approx(0.85), f"{model.__tablename__}.{column_name} 的绑定值丢失小数部分"


class TestVolumeColumnPrecision:
    """0057：单位「手」的成交量列必须是 NUMERIC(20, 4)，小数手不得被取整。"""

    def test_columns_use_numeric_20_4(self):
        for model, column_name in _VOLUME_PRECISION_COLUMNS:
            column = model.__table__.c[column_name]
            assert isinstance(column.type, sa.Numeric), f"{model.__tablename__}.{column_name} 必须为 Numeric"
            assert (column.type.precision, column.type.scale) == (20, 4), (
                f"{model.__tablename__}.{column_name} 精度应为 NUMERIC(20, 4)"
            )
            assert column.type.compile(dialect=postgresql.dialect()) == "NUMERIC(20, 4)"
            assert column.type.python_type is decimal.Decimal

    def test_fractional_lot_survives_binding(self):
        """2.5 手 / -1.25 手（净流入为负）必须原样下发，不被取整为 2 / -1。"""
        dialect = postgresql.dialect()
        for model, column_name in _VOLUME_PRECISION_COLUMNS:
            column = model.__table__.c[column_name]
            processor = column.type.bind_processor(dialect)
            for raw in (2.5, -1.25):
                bound = raw if processor is None else processor(raw)
                assert decimal.Decimal(str(bound)) == decimal.Decimal(str(raw)), (
                    f"{model.__tablename__}.{column_name} 的绑定值 {raw} 丢失小数部分"
                )

    def test_integer_share_volume_columns_stay_bigint(self):
        """单位为「股」的成交量列（hk_hold 持股数量 / 回购数量）保持整数语义。"""
        for model, column_name in _INTEGER_VOLUME_COLUMNS:
            column = model.__table__.c[column_name]
            assert isinstance(column.type, sa.BigInteger), (
                f"{model.__tablename__}.{column_name} 单位「股」应保持 bigint"
            )


class TestVolumeReadNormalization:
    """读取路径：Numeric 列读回 Decimal，必须经归一化转成 float64 供阈值换算与 Polars 使用。"""

    @staticmethod
    def _read_back_frame(values: list) -> pd.DataFrame:
        """模拟 DAO 读取（``_build_df_normalized``）后的 DataFrame 形态。"""
        return normalize_decimal_columns(pd.DataFrame({"vol": values}))

    def test_decimal_read_back_normalized_to_float64(self):
        frame = self._read_back_frame([decimal.Decimal("2.5000"), decimal.Decimal("-1.2500")])
        assert frame["vol"].dtype == "float64"
        assert frame["vol"].tolist() == [2.5, -1.25]

    def test_threshold_conversion_consistent_on_normalized_frame(self):
        """float64 读回值与「手/股」阈值换算口径一致（R20 统一入口）。"""
        frame = attach_column_unit_sources(
            attach_column_units(self._read_back_frame([decimal.Decimal("2.5000")]), {"vol": "lot"}),
            {"vol": DAILY_QUOTES_VOL_UNIT_SOURCE},
        )
        assert threshold_in_data_unit(frame, "vol", "lot", 2.5, "lot") == pytest.approx(2.5)
        assert threshold_in_data_unit(frame, "vol", "lot", 250, "share") == pytest.approx(2.5)
        assert threshold_in_data_unit(frame, "vol", "lot", 2.5, "lot") == frame["vol"].iloc[0]


class TestPrecisionMigrationWiring:
    def test_revision_0056_follows_baseline(self):
        """0056 必须接在冻结基线 0055 之后，且迁移链保持单 head。"""
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "alembic"))
        script = ScriptDirectory.from_config(config)

        revision = script.get_revision("0056")
        assert revision is not None, "缺少 0056 迁移（股本列精度升级）"
        assert revision.down_revision == "0055"
        assert len(script.get_heads()) == 1, "迁移链必须保持单 head"

    def test_revision_0057_follows_0056(self):
        """0057（成交量列精度升级）必须接在 0056 之后，且为唯一 head。"""
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "alembic"))
        script = ScriptDirectory.from_config(config)

        revision = script.get_revision("0057")
        assert revision is not None, "缺少 0057 迁移（成交量列精度升级）"
        assert revision.down_revision == "0056"
        assert script.get_heads() == ["0057"]
