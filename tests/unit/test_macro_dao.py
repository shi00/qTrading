# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import contextlib
import datetime

import pytest
from unittest.mock import MagicMock, AsyncMock, patch
import pandas as pd
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine

from data.persistence.daos.base_dao import BaseDao, EngineDisposedError
from data.persistence.daos.macro_dao import (
    MacroDao,
    _build_macro_economy_latest_stmt,
    _build_macro_monthly_latest_stmt,
)
from data.persistence.models import MacroEconomy, ShiborDaily
from data.sync.macro import MacroSyncStrategy

pytestmark = pytest.mark.unit


class TestMacroDaoSaveMacroEconomy:
    @pytest.mark.asyncio
    async def test_none(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_macro_economy(None)
        assert result == 0

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_macro_economy(pd.DataFrame())
        assert result == 0

    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock(return_value=5)
        result = await dao.save_macro_economy(pd.DataFrame({"period": ["202406"]}))
        assert result == 5


class TestMacroDaoSaveShiborDaily:
    @pytest.mark.asyncio
    async def test_none(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_shibor_daily(None)
        assert result == 0

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_shibor_daily(pd.DataFrame())
        assert result == 0

    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock(return_value=3)
        result = await dao.save_shibor_daily(pd.DataFrame({"record_date": ["20240615"]}))
        assert result == 3


class TestMacroDaoSaveLprDaily:
    """S15 fix: save_lpr_daily 独立 upsert LPR 数据到 shibor_daily 表。"""

    @pytest.mark.asyncio
    async def test_none(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_lpr_daily(None)
        assert result == 0

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_lpr_daily(pd.DataFrame())
        assert result == 0

    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock(return_value=2)
        result = await dao.save_lpr_daily(
            pd.DataFrame(
                {
                    "record_date": ["20240615"],
                    "lpr_1y": [3.45],
                    "lpr_5y": [3.95],
                }
            )
        )
        assert result == 2
        # 验证仅传入 record_date/lpr_1y/lpr_5y 三列（不触碰其他 shibor 列）
        call_args = dao._save_upsert.call_args
        assert call_args.args[1] == "shibor_daily"
        columns = call_args.args[2]
        assert set(columns) == {"record_date", "lpr_1y", "lpr_5y"}


class TestMacroDaoGetMacroLatestDate:
    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"max_date": ["202406"]}))
        result = await dao.get_macro_latest_date()
        assert result == "202406"

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"max_date": [None]}))
        result = await dao.get_macro_latest_date()
        assert result is None


class TestMacroDaoGetShiborLatestDate:
    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({0: [datetime.date(2024, 6, 15)]}))
        result = await dao.get_shibor_latest_date()
        assert result == datetime.date(2024, 6, 15)

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({0: [None]}))
        result = await dao.get_shibor_latest_date()
        assert result is None


class TestMacroDaoGetShiborLatestDateWatermark:
    """D03-09：Shibor 水位必须按 ``on_rate`` 非空隔离，LPR 行不得推进（R22）。

    用 SQLite 内存库执行 DAO 生成的真实查询：库内 ``2026-06-18`` 为完整 Shibor 行、
    ``2026-06-20`` 仅含 ``lpr_1y``（LPR 发布日可为周末）。若水位取全表
    ``MAX(record_date)``，续传起点会被推到 ``2026-06-21``，当日 Shibor 永久漏数。
    """

    @staticmethod
    def _row(record_date, **values):
        row = {c.name: None for c in ShiborDaily.__table__.columns}
        row.update(record_date=record_date)
        row.update(values)
        return row

    @staticmethod
    @contextlib.contextmanager
    def _sqlite_dao(rows):
        engine = sa.create_engine("sqlite://")
        try:
            ShiborDaily.__table__.create(engine)
            if rows:
                with engine.begin() as conn:
                    conn.execute(ShiborDaily.__table__.insert(), rows)

            async def _read_via_sqlite(stmt, *, suppress_errors=True, max_rows=None):
                with engine.connect() as conn:
                    res = conn.execute(stmt)
                    return pd.DataFrame(res.fetchall(), columns=list(res.keys()))

            dao = MacroDao(MagicMock(spec=AsyncEngine))
            dao._read_db_select = _read_via_sqlite
            yield dao
        finally:
            # 显式释放连接池，否则 sqlite3.Connection 在 GC 时触发 ResourceWarning
            engine.dispose()

    @pytest.mark.asyncio
    async def test_lpr_only_row_does_not_advance_shibor_watermark(self):
        # 乱序插入（R22）：先写较新的 LPR-only 行，再写较早的完整 Shibor 行
        with self._sqlite_dao(
            [
                self._row(datetime.date(2026, 6, 20), lpr_1y=3.10, lpr_5y=3.60),
                self._row(datetime.date(2026, 6, 18), on_rate=1.80, week_1=1.90),
            ]
        ) as dao:
            assert await dao.get_shibor_latest_date() == datetime.date(2026, 6, 18)
            # 两个水位互相隔离：LPR 仍能看到 2026-06-20
            assert await dao.get_lpr_latest_date() == datetime.date(2026, 6, 20)

    @pytest.mark.asyncio
    async def test_same_day_shibor_and_lpr_rows_count_as_watermark(self):
        with self._sqlite_dao([self._row(datetime.date(2026, 6, 18), on_rate=1.80, lpr_1y=3.10)]) as dao:
            assert await dao.get_shibor_latest_date() == datetime.date(2026, 6, 18)

    @pytest.mark.asyncio
    async def test_empty_table_returns_none(self):
        with self._sqlite_dao([]) as dao:
            assert await dao.get_shibor_latest_date() is None

    @pytest.mark.asyncio
    async def test_filters_on_rate_non_null(self):
        """生成的 SQL 必须显式排除 on_rate 为 NULL 的行（与 lpr_1y 对称）。"""
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({0: [datetime.date(2024, 6, 20)]}))
        await dao.get_shibor_latest_date()
        stmt = dao._read_db_select.call_args[0][0]
        assert "on_rate IS NOT NULL" in str(stmt)

    @pytest.mark.asyncio
    async def test_datetime_value_returns_date(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({0: [datetime.datetime(2024, 6, 20, 9, 30)]}))
        assert await dao.get_shibor_latest_date() == datetime.date(2024, 6, 20)


class TestMacroDaoGetShiborLatest:
    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240615"], "on_rate": [1.5]}))
        result = await dao.get_shibor_latest()
        assert not result.empty

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=None)
        result = await dao.get_shibor_latest()
        assert isinstance(result, pd.DataFrame)

    @pytest.mark.asyncio
    async def test_error(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(side_effect=Exception("DB Error"))
        result = await dao.get_shibor_latest()
        assert isinstance(result, pd.DataFrame)


class TestMacroDaoGetMacroEconomyLatest:
    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"period": ["202406"], "m2": [100]}))
        result = await dao.get_macro_economy_latest()
        assert not result.empty

    @pytest.mark.asyncio
    async def test_error(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(side_effect=Exception("DB Error"))
        result = await dao.get_macro_economy_latest()
        assert isinstance(result, pd.DataFrame)

    @pytest.mark.asyncio
    async def test_with_as_of_date(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"period": ["202312"], "m2": [90]}))
        result = await dao.get_macro_economy_latest(as_of_date="2024-01-01")
        assert not result.empty
        dao._read_db_select.assert_called_once()
        stmt = dao._read_db_select.call_args[0][0]
        sql_str = str(stmt)
        assert "publish_date <=" in sql_str
        # DAT-06: publish_date 与 ann_date 同构的可空 PIT 键，必须显式 IS NOT NULL
        assert "publish_date IS NOT NULL" in sql_str

    @pytest.mark.asyncio
    async def test_without_as_of_date(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"period": ["202406"], "m2": [100]}))
        result = await dao.get_macro_economy_latest(as_of_date=None)
        assert not result.empty
        stmt = dao._read_db_select.call_args[0][0]
        sql_str = str(stmt)
        assert "publish_date <=" not in sql_str
        # DAT-06: 非 as-of 分支同样必须显式 IS NOT NULL，消除两分支口径差
        assert "publish_date IS NOT NULL" in sql_str


class TestMacroDaoGetShiborLatestWithAsOfDate:
    @pytest.mark.asyncio
    async def test_with_as_of_date(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240101"], "on_rate": [1.5]}))
        result = await dao.get_shibor_latest(as_of_date="2024-01-15")
        assert not result.empty
        dao._read_db_select.assert_called_once()
        stmt = dao._read_db_select.call_args[0][0]
        sql_str = str(stmt)
        assert "record_date <=" in sql_str

    @pytest.mark.asyncio
    async def test_without_as_of_date(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240615"], "on_rate": [1.5]}))
        result = await dao.get_shibor_latest(as_of_date=None)
        assert not result.empty


class TestMacroDaoAsOfDateNormalization:
    """DAT-26 一致性：as_of_date 8 位 YYYYMMDD 串必须在 DAO 边界归一化为 date 对象。

    回归背景（review08-M08-F1）：get_shibor_latest / get_macro_economy_latest 此前
    未做 _to_db_date 归一化，SA asyncpg dialect 对 Date 列 bind_processor 为空透传，
    asyncpg date codec 仅接受 date 对象——上游 ai_mixin 经
    _normalize_trade_date_for_cache 传入 8 位串时参数编码失败，异常被 except
    Exception 降级为空 DataFrame，宏观/Shibor AI 上下文静默失效。
    """

    @pytest.mark.asyncio
    async def test_get_shibor_latest_normalizes_yyyymmdd_string(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240101"], "on_rate": [1.5]}))
        result = await dao.get_shibor_latest(as_of_date="20240115")
        assert not result.empty
        stmt = dao._read_db_select.call_args[0][0]
        # limit 的行数在默认方言 compile 下也是绑定参数（int），故只提取 date 形参断言
        date_values = [v for v in stmt.compile().params.values() if isinstance(v, datetime.date)]
        assert date_values == [datetime.date(2024, 1, 15)]

    @pytest.mark.asyncio
    async def test_get_shibor_latest_keeps_none_unbound(self):
        """as_of_date=None 不产生日期绑定参数（不限制时间窗）。"""
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240101"], "on_rate": [1.5]}))
        await dao.get_shibor_latest(as_of_date=None)
        stmt = dao._read_db_select.call_args[0][0]
        assert "record_date <=" not in str(stmt)
        assert not [v for v in stmt.compile().params.values() if isinstance(v, datetime.date)]

    @pytest.mark.asyncio
    async def test_get_macro_economy_latest_normalizes_yyyymmdd_string(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"period": ["202312"], "m2": [90]}))
        result = await dao.get_macro_economy_latest(as_of_date="20240115")
        assert not result.empty
        stmt = dao._read_db_select.call_args[0][0]
        sql_str = str(stmt)
        assert "publish_date <=" in sql_str
        assert "publish_date IS NOT NULL" in sql_str
        date_values = [v for v in stmt.compile().params.values() if isinstance(v, datetime.date)]
        # 月度/ GDP 两分支共用同一归一化 bind 参数，SQL 两处 WHERE 复用同一日期
        assert date_values == [datetime.date(2024, 1, 15)]
        assert sql_str.count("publish_date <=") == 2

    @pytest.mark.asyncio
    async def test_get_macro_economy_latest_accepts_date_object(self):
        """date 对象输入行为不变（归一化幂等）。"""
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"period": ["202312"], "m2": [90]}))
        await dao.get_macro_economy_latest(as_of_date=datetime.date(2024, 1, 15))
        stmt = dao._read_db_select.call_args[0][0]
        date_values = [v for v in stmt.compile().params.values() if isinstance(v, datetime.date)]
        assert date_values == [datetime.date(2024, 1, 15)]
        assert str(stmt).count("publish_date <=") == 2


class TestMacroDaoErrorPropagation:
    """R2/R5：get_shibor_latest / get_macro_economy_latest 的取消与引擎停机信号必须传播。"""

    @pytest.mark.asyncio
    async def test_get_shibor_latest_propagates_cancelled_error(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        cancel_err = asyncio.CancelledError()
        dao._read_db_select = AsyncMock(side_effect=cancel_err)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await dao.get_shibor_latest()
        assert exc_info.value is cancel_err  # R2: 取消信号必须原样传播同一实例，不可吞没或包装

    @pytest.mark.asyncio
    async def test_get_shibor_latest_propagates_engine_disposed(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError, match="disposed"):
            await dao.get_shibor_latest()

    @pytest.mark.asyncio
    async def test_get_macro_economy_latest_propagates_cancelled_error(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        cancel_err = asyncio.CancelledError()
        dao._read_db_select = AsyncMock(side_effect=cancel_err)
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await dao.get_macro_economy_latest()
        assert exc_info.value is cancel_err  # R2: 取消信号必须原样传播同一实例，不可吞没或包装

    @pytest.mark.asyncio
    async def test_get_macro_economy_latest_propagates_engine_disposed(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(side_effect=EngineDisposedError("disposed"))
        with pytest.raises(EngineDisposedError, match="disposed"):
            await dao.get_macro_economy_latest()


class TestMacroDaoMixedFrequencySelection:
    """D03-F01：月度行 + GDP 行混频选行必须是「各频率最新可见 1 行」。

    既有实现按 publish_date 全表倒序 limit(2)，在 GDP 之后有 ≥2 条月度发布时
    会把 GDP 行挤出窗口。此处用 SQLite 内存库执行 DAO 生成的真实 SQL，
    覆盖 PIT 可见性、混频缺失、合法零值、稳定排序与 NULL publish_date。
    """

    @staticmethod
    def _row(period, publish_date, **values):
        row = {c.name: None for c in MacroEconomy.__table__.columns}
        row.update(period=period, publish_date=publish_date)
        row.update(values)
        return row

    @staticmethod
    def _execute(rows, as_of_date=None):
        engine = sa.create_engine("sqlite://")
        try:
            MacroEconomy.__table__.create(engine)
            with engine.begin() as conn:
                conn.execute(MacroEconomy.__table__.insert(), rows)
            with engine.connect() as conn:
                return conn.execute(_build_macro_economy_latest_stmt(as_of_date)).mappings().all()
        finally:
            # 显式释放连接池，否则 sqlite3.Connection 在 GC 时触发 ResourceWarning
            engine.dispose()

    def test_returns_latest_monthly_and_latest_visible_gdp(self):
        """验收：两条新月度 + 一条旧但可见 GDP → 返回最新月度与 GDP。"""
        rows = [
            self._row(
                datetime.date(2024, 4, 30),
                datetime.date(2024, 4, 20),
                gdp=100.0,
                gdp_yoy=5.2,
                pi_yoy=3.1,
                si_yoy=5.0,
                ti_yoy=5.8,
            ),
            self._row(datetime.date(2024, 5, 1), datetime.date(2024, 5, 16), m2_yoy=8.5, cpi=0.2, ppi=-1.5),
            self._row(datetime.date(2024, 6, 1), datetime.date(2024, 6, 16), m2_yoy=8.4, cpi=0.3, ppi=-1.4),
        ]

        result = self._execute(rows, datetime.date(2024, 6, 20))

        assert len(result) == 2
        by_period = {row["period"]: row for row in result}
        assert set(by_period) == {datetime.date(2024, 4, 30), datetime.date(2024, 6, 1)}

        gdp = by_period[datetime.date(2024, 4, 30)]
        assert float(gdp["gdp_yoy"]) == pytest.approx(5.2)
        assert float(gdp["pi_yoy"]) == pytest.approx(3.1)
        # 值不得互填：GDP 行不带月度字段
        assert gdp["m2_yoy"] is None
        assert gdp["cpi"] is None
        assert gdp["ppi"] is None

        monthly = by_period[datetime.date(2024, 6, 1)]
        assert float(monthly["m2_yoy"]) == pytest.approx(8.4)
        assert float(monthly["cpi"]) == pytest.approx(0.3)
        assert float(monthly["ppi"]) == pytest.approx(-1.4)
        assert monthly["gdp_yoy"] is None
        assert monthly["pi_yoy"] is None

    def test_as_of_before_gdp_publish_excludes_gdp(self):
        """as_of 早于 GDP 发布日 → 无 GDP（即使月度行同样不可见则整体为空）。"""
        rows = [
            self._row(datetime.date(2024, 4, 30), datetime.date(2024, 4, 20), gdp_yoy=5.2),
            self._row(datetime.date(2024, 5, 1), datetime.date(2024, 5, 16), m2_yoy=8.5),
        ]

        assert len(self._execute(rows, datetime.date(2024, 4, 19))) == 0

        # GDP 已发布但月度尚未发布：只返回 GDP 行，不得用月度值补 GDP
        result = self._execute(rows, datetime.date(2024, 5, 1))
        assert len(result) == 1
        assert result[0]["period"] == datetime.date(2024, 4, 30)
        assert float(result[0]["gdp_yoy"]) == pytest.approx(5.2)
        assert result[0]["m2_yoy"] is None

    def test_monthly_missing_returns_gdp_only(self):
        rows = [self._row(datetime.date(2024, 4, 30), datetime.date(2024, 4, 20), gdp_yoy=5.2)]
        result = self._execute(rows, datetime.date(2024, 6, 20))
        assert len(result) == 1
        assert result[0]["period"] == datetime.date(2024, 4, 30)
        assert float(result[0]["gdp_yoy"]) == pytest.approx(5.2)
        assert result[0]["m2_yoy"] is None

    def test_gdp_missing_returns_latest_monthly_only(self):
        rows = [
            self._row(datetime.date(2024, 5, 1), datetime.date(2024, 5, 16), m2_yoy=8.5),
            self._row(datetime.date(2024, 6, 1), datetime.date(2024, 6, 16), m2_yoy=8.4),
        ]
        result = self._execute(rows, datetime.date(2024, 6, 20))
        assert len(result) == 1
        assert result[0]["period"] == datetime.date(2024, 6, 1)
        assert float(result[0]["m2_yoy"]) == pytest.approx(8.4)
        assert result[0]["gdp_yoy"] is None

    def test_same_publish_date_uses_period_desc_as_tiebreaker(self):
        """同 publish_date 时两个分支均按 period 稳定降序取最新一行。"""
        rows = [
            self._row(datetime.date(2024, 5, 1), datetime.date(2024, 6, 16), m2_yoy=8.0),
            self._row(datetime.date(2024, 6, 1), datetime.date(2024, 6, 16), m2_yoy=8.4),
            self._row(datetime.date(2024, 3, 31), datetime.date(2024, 7, 20), gdp_yoy=5.0),
            self._row(datetime.date(2024, 6, 30), datetime.date(2024, 7, 20), gdp_yoy=5.3),
        ]
        result = self._execute(rows, datetime.date(2024, 7, 31))
        by_period = {row["period"]: row for row in result}
        assert set(by_period) == {datetime.date(2024, 6, 1), datetime.date(2024, 6, 30)}
        assert float(by_period[datetime.date(2024, 6, 1)]["m2_yoy"]) == pytest.approx(8.4)
        assert float(by_period[datetime.date(2024, 6, 30)]["gdp_yoy"]) == pytest.approx(5.3)

    def test_legal_zero_and_partial_monthly_columns_are_kept(self):
        """合法零值不算缺失；月度缺某列（仅 cpi）不应被整体剔除。"""
        rows = [
            self._row(datetime.date(2024, 4, 30), datetime.date(2024, 4, 20), gdp_yoy=0.0),
            self._row(datetime.date(2024, 6, 1), datetime.date(2024, 6, 16), cpi=0.2),
        ]
        result = self._execute(rows, datetime.date(2024, 6, 20))
        assert len(result) == 2
        by_period = {row["period"]: row for row in result}
        assert float(by_period[datetime.date(2024, 4, 30)]["gdp_yoy"]) == pytest.approx(0.0)
        assert float(by_period[datetime.date(2024, 6, 1)]["cpi"]) == pytest.approx(0.2)
        # 不得用 0 或他行值补缺失字段
        assert by_period[datetime.date(2024, 6, 1)]["m2_yoy"] is None
        assert by_period[datetime.date(2024, 4, 30)]["cpi"] is None

    def test_null_publish_date_rows_are_excluded(self):
        """DAT-06：publish_date 为 NULL 的行不可见（保持既有 PIT 口径）。"""
        rows = [
            self._row(datetime.date(2024, 7, 1), None, m2_yoy=9.9),
            self._row(datetime.date(2024, 6, 1), datetime.date(2024, 6, 16), m2_yoy=8.4),
        ]
        result = self._execute(rows, None)
        assert len(result) == 1
        assert result[0]["period"] == datetime.date(2024, 6, 1)
        assert float(result[0]["m2_yoy"]) == pytest.approx(8.4)


class TestMacroDaoMonthlyWatermarks:
    """D03-09：季度 GDP 行/领先指标不得推进其他月度指标水位（R22）。

    用 SQLite 内存库执行 DAO 生成的真实 SQL，验证 m2/cpi/ppi 各自按列非空取
    MAX(period)，仅含 GDP 的季度行被排除，合法 0 值不算缺失。
    """

    @staticmethod
    def _row(period, **values):
        row = {c.name: None for c in MacroEconomy.__table__.columns}
        row.update(period=period, publish_date=period)
        row.update(values)
        return row

    @staticmethod
    def _execute(rows):
        engine = sa.create_engine("sqlite://")
        try:
            MacroEconomy.__table__.create(engine)
            with engine.begin() as conn:
                conn.execute(MacroEconomy.__table__.insert(), rows)
            with engine.connect() as conn:
                return conn.execute(_build_macro_monthly_latest_stmt()).mappings().one()
        finally:
            # 显式释放连接池，否则 sqlite3.Connection 在 GC 时触发 ResourceWarning
            engine.dispose()

    def test_gdp_only_quarter_does_not_advance_monthly(self):
        rows = [
            self._row(datetime.date(2024, 12, 31), gdp=35000000.0),
            self._row(datetime.date(2024, 12, 1), m2=100.0, ppi=0.0),
            self._row(datetime.date(2024, 11, 1), m2=99.0, cpi=0.3),
            self._row(datetime.date(2024, 10, 1), cpi=0.2, ppi=-1.0),
        ]
        result = self._execute(rows)
        # 季末 GDP 行（2024-12-31）不得把任何月度水位推过各自最新月度行
        assert result["m2"] == datetime.date(2024, 12, 1)
        assert result["cpi"] == datetime.date(2024, 11, 1)
        # 合法 0 值不算缺失，ppi 水位应到 2024-12
        assert result["ppi"] == datetime.date(2024, 12, 1)

    def test_gdp_only_table_yields_no_monthly_watermark(self):
        rows = [self._row(datetime.date(2024, 12, 31), gdp=35000000.0)]
        result = self._execute(rows)
        assert result["m2"] is None
        assert result["cpi"] is None
        assert result["ppi"] is None


class TestMacroDaoGetMacroMonthlyLatestDates:
    @pytest.mark.asyncio
    async def test_normalizes_values(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "m2": [datetime.datetime(2024, 12, 1, 0, 0)],
                    "cpi": [None],
                    "ppi": [float("nan")],
                }
            )
        )
        result = await dao.get_macro_monthly_latest_dates()
        assert result == {
            "m2": datetime.date(2024, 12, 1),
            "cpi": None,
            "ppi": None,
        }

    @pytest.mark.asyncio
    async def test_empty_result(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        result = await dao.get_macro_monthly_latest_dates()
        assert result == {"m2": None, "cpi": None, "ppi": None}


class TestMacroDaoGetLprLatestDate:
    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({0: [datetime.date(2024, 6, 20)]}))
        result = await dao.get_lpr_latest_date()
        assert result == datetime.date(2024, 6, 20)

    @pytest.mark.asyncio
    async def test_empty_result(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_lpr_latest_date() is None

    @pytest.mark.asyncio
    async def test_null_result(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({0: [None]}))
        assert await dao.get_lpr_latest_date() is None

    @pytest.mark.asyncio
    async def test_filters_lpr_non_null_rows(self):
        """LPR 水位必须排除仅有 Shibor 的行（独立水位，R22）。"""
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({0: [datetime.date(2024, 6, 20)]}))
        await dao.get_lpr_latest_date()
        stmt = dao._read_db_select.call_args[0][0]
        assert "lpr_1y IS NOT NULL" in str(stmt)


class TestMacroDaoLprAndGdpPeriods:
    """LPR 独立水位与 GDP 季度 period 口径（R21/R22：NULL 才视为缺口）。"""

    @pytest.mark.asyncio
    async def test_get_lpr_latest_date_datetime_value_returns_date(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({0: [datetime.datetime(2024, 6, 20, 9, 30)]}))

        assert await dao.get_lpr_latest_date() == datetime.date(2024, 6, 20)

    @pytest.mark.asyncio
    async def test_get_gdp_periods_normalizes_values_and_skips_missing(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "period": [
                        datetime.datetime(2024, 3, 31, 0, 0),
                        datetime.date(2024, 6, 30),
                        None,
                    ]
                }
            )
        )

        periods = await dao.get_gdp_periods(datetime.date(2024, 1, 1), datetime.date(2024, 12, 31))

        assert periods == [datetime.date(2024, 3, 31), datetime.date(2024, 6, 30)]

    @pytest.mark.asyncio
    async def test_get_gdp_periods_none_result_returns_empty(self):
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._read_db_select = AsyncMock(return_value=None)

        assert await dao.get_gdp_periods(datetime.date(2024, 1, 1), datetime.date(2024, 12, 31)) == []


class TestMacroEconomyNullProtected:
    """R003-D03-01：CPI/PPI 与 M2 错峰发布时，重跑补拉滞后指标不得抹空既有指标值。

    触发链：水位常态为 m2=上月、cpi/ppi=本月；`_sync_macro_data` 以 how="outer" 合并后，
    上月行缺 cpi/ppi（NaN）。若 UPSERT 更新分支直接取 EXCLUDED，这些 NaN 会把库里既有
    CPI/PPI 永久写成 NULL（R21 已知缺失被升级为「数据被删除」）。此处在真实
    BaseDao._save_upsert + 真实 MacroEconomy 元数据上生成 UPSERT 语句，验证指标列走
    coalesce(EXCLUDED, table)。
    """

    METRIC_COLUMNS = (
        "m2",
        "m2_yoy",
        "m1",
        "m1_yoy",
        "m0",
        "m0_yoy",
        "cpi",
        "ppi",
        "gdp",
        "gdp_yoy",
        "pi",
        "pi_yoy",
        "si",
        "si_yoy",
        "ti",
        "ti_yoy",
    )

    @staticmethod
    async def _capture_upsert(dao: MacroDao, df: pd.DataFrame):
        """执行真实 save_macro_economy → _save_upsert，仅把连接换成桩以捕获 SQL 与记录。"""
        conn = AsyncMock()
        real_save_upsert = BaseDao._save_upsert

        async def _save_with_conn(_df, table_name, columns, pk_columns, **kwargs):
            return await real_save_upsert(dao, _df, table_name, columns, pk_columns, conn=conn, **kwargs)

        with (
            patch.object(dao, "_save_upsert", _save_with_conn),
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert", side_effect=postgresql.insert),
        ):
            mock_tpm.return_value.run_async = AsyncMock(side_effect=lambda _task, fn, arg: fn(arg))
            await dao.save_macro_economy(df)
        stmt, records = conn.execute.call_args.args
        return stmt, records

    def test_all_indicator_columns_declare_null_protected(self):
        table = MacroEconomy.__table__
        actual = {c.name for c in table.columns if c.info.get("null_protected", False)}
        assert actual == set(self.METRIC_COLUMNS)

    def test_non_indicator_columns_are_not_null_protected(self):
        """publish_date 每轮都会按 period 重算，主键/时间戳不进更新保护。"""
        table = MacroEconomy.__table__
        for name in ("period", "publish_date", "created_at", "updated_at"):
            assert table.c[name].info.get("null_protected", False) is False

    def test_null_protected_does_not_alter_schema(self):
        """info 仅影响 UPSERT 更新分支，不进入 DDL（无需 Alembic 迁移）。"""
        table = MacroEconomy.__table__
        assert isinstance(table.c.m2.type, sa.Numeric)
        assert isinstance(table.c.cpi.type, sa.Numeric)
        assert (table.c.m2.type.precision, table.c.m2.type.scale) == (20, 4)
        assert (table.c.cpi.type.precision, table.c.cpi.type.scale) == (12, 4)
        for name in self.METRIC_COLUMNS:
            assert table.c[name].nullable is True

    @pytest.mark.asyncio
    async def test_save_macro_economy_only_passes_available_columns(self):
        """与 save_shibor_daily 对齐：未携带的指标列不进入更新分支（不补 None）。"""
        dao = MacroDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock(return_value=1)
        df = pd.DataFrame({"period": ["2026-08-01"], "cpi": [0.5], "ppi": [-1.2]})

        await dao.save_macro_economy(df)

        columns = dao._save_upsert.call_args.args[2]
        assert set(columns) == {"period", "cpi", "ppi"}

    @pytest.mark.asyncio
    async def test_rerun_for_lagging_m2_does_not_null_prior_cpi_ppi(self):
        """验收：预置 2026-08 全指标 + 2026-09 仅 CPI/PPI，重跑补拉 M2 不抹空 2026-08 的 CPI/PPI。"""
        merged = MacroSyncStrategy._merge_macro_data(
            pd.DataFrame({"period": ["202608"], "m2": [310.0]}),
            pd.DataFrame({"period": ["202609"], "cpi": [0.4]}),
            pd.DataFrame({"period": ["202609"], "ppi": [-1.1]}),
        )
        assert merged is not None
        dao = MacroDao(MagicMock(spec=AsyncEngine))

        stmt, records = await self._capture_upsert(dao, merged)

        by_period = {row["period"]: row for row in records}
        prior = by_period[datetime.date(2026, 8, 1)]
        # 前件：外连接后上月行确实不含 cpi/ppi（同步层如实保留缺失，不填 0，R21）
        assert prior["cpi"] is None
        assert prior["ppi"] is None
        assert float(prior["m2"]) == pytest.approx(310.0)
        # 2026-09 行尚无 M2 数据，同样不得伪造
        assert by_period[datetime.date(2026, 9, 1)]["m2"] is None

        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "ON CONFLICT (period) DO UPDATE" in sql
        for col in ("m2", "cpi", "ppi"):
            assert f"{col} = coalesce(excluded.{col}, macro_economy.{col})" in sql, (
                f"{col} 的 UPSERT 更新分支必须 coalesce 保护，否则 NaN 会抹空既有值"
            )
        # 本轮携带的 3 个指标列全部受保护；publish_date 属每轮重算的派生键，不纳入保护
        assert sql.count("coalesce(excluded.") == 3
        assert "publish_date = excluded.publish_date" in sql
        # 本轮未携带的指标列根本不进 SET 子句（与 coalesce 等价：不写即不覆盖）
        set_clause = sql.split("DO UPDATE SET", 1)[1]
        for col in set(self.METRIC_COLUMNS) - {"m2", "cpi", "ppi"}:
            assert f" {col} =" not in set_clause, f"{col} 未被本轮取到，不得出现在更新分支"
