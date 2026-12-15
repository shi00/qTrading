r"""申万行业 as-of（DAT-08②）集成取证：回测按交易日还原「当时」行业归属。

背景：review03 DAT-08② 记录的前视是「``sw_industry_member`` 主键不含日期，回测用今天的
行业快照」。事实链：迁移 0020 已把主键改为 ``(ts_code, l3_code, in_date)`` 并新增
``out_date``；``data/sync/sw_industry.py`` 按 ``(ts_code, l3_code, in_date)`` 去重以保留
同一股票多次进出区间；``ScreenerDao`` 单日模板以 ``$5``、区间模板以 ``cal.cal_date``
做 as-of ``LATERAL`` 过滤（``in_date <= as_of AND (out_date IS NULL OR out_date > as_of)``）。
本用例在真实查询路径上验证该语义，而不是断言 SQL 字符串：

- 单日 / 区间查询均返回**查询时点当期**行业，而非当前快照（同一 ``ts_code`` 两段归属）；
- as-of 区间为左闭右开 ``[in_date, out_date)``：``d == out_date`` 当日不命中该区间
  （无后继区间时行业为空，不返回过期归属），``d == in_date`` 当日命中新区间；
- 区间查询逐交易日还原（回测实际路径），同一区间内不同日期可得不同行业。

隔离约定（R7 / P0-1）：只使用 ``real_embedded_pg`` 临时 sidecar 上的**独占库**
（``tests/_dao_reset.py`` 的 ``dao_embedded_url`` + ``truncate_dao_tables``），
不连接、也不 DROP 任何公共服务库，避免污染他人数据。

本地无 PostgreSQL 时本文件由 CI 集成 job 判定（见 PR 说明），不在本地冒充通过。
"""

from __future__ import annotations

import datetime
import typing

import pandas as pd
import pytest
import sqlalchemy as sa

from data.persistence.daos.screener_dao import ScreenerDao
from data.persistence.embedded_postgres.protocol import ConnectionInfo
from data.persistence.models import StockBasic, SwIndustryMember, TradeCal
from tests._dao_reset import dao_embedded_url, truncate_dao_tables
from tests._helpers import create_test_engine

pytestmark = [pytest.mark.integration, pytest.mark.embedded_real]

# 主场景：A 区间 [2020-01-01, 2021-06-30) → B 区间 [2021-07-01, ∞)
_TS_CODE = "999996.SZ"
# 边界场景：B 区间与 A 区间在 2021-06-30 首尾相接（out_date == 后继 in_date）
_TS_CODE_ADJACENT = "999995.SZ"

_DATE_BEFORE_SWITCH = datetime.date(2021, 3, 1)
_DATE_OUT_DATE = datetime.date(2021, 6, 30)
_DATE_IN_DATE = datetime.date(2021, 7, 1)
_DATE_AFTER_SWITCH = datetime.date(2021, 9, 1)


async def _setup(url: str) -> ScreenerDao:
    """独占库清空 + 建 engine；不触碰默认库/公共服务库。"""
    await truncate_dao_tables(url)
    return ScreenerDao(create_test_engine(url))


async def _seed(dao: ScreenerDao) -> None:
    async with dao.engine.begin() as conn:
        await conn.execute(
            sa.insert(StockBasic),
            [
                {
                    "ts_code": _TS_CODE,
                    "symbol": "999996",
                    "name": "行业取证股",
                    "industry": "旧行业",
                    "market": "主板",
                    "list_date": datetime.date(2019, 1, 1),
                    "list_status": "L",
                },
                {
                    "ts_code": _TS_CODE_ADJACENT,
                    "symbol": "999995",
                    "name": "边界取证股",
                    "industry": "旧行业",
                    "market": "主板",
                    "list_date": datetime.date(2019, 1, 1),
                    "list_status": "L",
                },
            ],
        )
        await conn.execute(
            sa.insert(TradeCal),
            [
                {"cal_date": day, "exchange": "SSE", "is_open": 1}
                for day in (_DATE_BEFORE_SWITCH, _DATE_OUT_DATE, _DATE_IN_DATE, _DATE_AFTER_SWITCH)
            ],
        )
        await conn.execute(
            sa.insert(SwIndustryMember),
            [
                # 主场景 A：2020-01-01 起纳入，2021-06-30 剔除（左闭右开 → 当日已不生效）
                {
                    "ts_code": _TS_CODE,
                    "l3_code": "850011.SI",
                    "in_date": datetime.date(2020, 1, 1),
                    "l1_code": "801000.SI",
                    "l1_name": "一级行业",
                    "l2_code": "801010.SI",
                    "l2_name": "旧行业",
                    "l3_name": "旧三级行业",
                    "name": "行业取证股",
                    "out_date": datetime.date(2021, 6, 30),
                    "is_new": "N",
                },
                # 主场景 B：2021-07-01 起纳入，当前有效（out_date IS NULL）
                {
                    "ts_code": _TS_CODE,
                    "l3_code": "850012.SI",
                    "in_date": datetime.date(2021, 7, 1),
                    "l1_code": "801000.SI",
                    "l1_name": "一级行业",
                    "l2_code": "801020.SI",
                    "l2_name": "新行业",
                    "l3_name": "新三级行业",
                    "name": "行业取证股",
                    "out_date": None,
                    "is_new": "Y",
                },
                # 边界场景 A/B 首尾相接：2021-06-30 同时是 A 的 out_date 与 B 的 in_date。
                # 正确实现只命中 B；若把 out_date 条件写成 >=，两行同时命中且 ORDER BY
                # l2_code 会选中 A（801010.SI < 801020.SI），本用例即失败。
                {
                    "ts_code": _TS_CODE_ADJACENT,
                    "l3_code": "850021.SI",
                    "in_date": datetime.date(2020, 1, 1),
                    "l1_code": "801000.SI",
                    "l1_name": "一级行业",
                    "l2_code": "801010.SI",
                    "l2_name": "旧行业",
                    "l3_name": "旧三级行业",
                    "name": "边界取证股",
                    "out_date": datetime.date(2021, 6, 30),
                    "is_new": "N",
                },
                {
                    "ts_code": _TS_CODE_ADJACENT,
                    "l3_code": "850022.SI",
                    "in_date": datetime.date(2021, 6, 30),
                    "l1_code": "801000.SI",
                    "l1_name": "一级行业",
                    "l2_code": "801020.SI",
                    "l2_name": "边界行业",
                    "l3_name": "边界三级行业",
                    "name": "边界取证股",
                    "out_date": None,
                    "is_new": "Y",
                },
            ],
        )


def _industry_of(frame: pd.DataFrame, *, ts_code: str) -> str | None:
    """单日查询按 ts_code 取 industry_sw_l2；缺失时为 None（不伪造具体行业）。

    单日模板的 trade_date 列来自 ``q.trade_date``（LEFT JOIN 行情），无行情时为 NULL，
    故单日断言只按 ts_code 定位行，不按 trade_date 过滤。
    """
    rows = frame[frame["ts_code"] == ts_code]
    assert len(rows) == 1, f"期望 {ts_code} 恰好一行，实际 {len(rows)} 行"
    # DB 行的 industry_sw_l2 为文本列，空为 NULL；object dtype 下显式收窄供 pd.isna 判定。
    return typing.cast(str | None, rows["industry_sw_l2"].iloc[0])


def _industry_at(
    frame: pd.DataFrame,
    *,
    trade_date: datetime.date,
    ts_code: str,
) -> str | None:
    """区间查询按 (trade_date, ts_code) 取 industry_sw_l2；缺失时为 None。"""
    rows = frame[(frame["trade_date"] == trade_date) & (frame["ts_code"] == ts_code)]
    assert len(rows) == 1, f"期望 ({trade_date}, {ts_code}) 恰好一行，实际 {len(rows)} 行"
    return typing.cast(str | None, rows["industry_sw_l2"].iloc[0])


class TestSwIndustryAsOf:
    """DAT-08②：申万行业按查询时点还原，回测不再使用当前快照。"""

    @pytest.mark.asyncio(loop_scope="session")
    async def test_single_day_returns_period_industry_not_current_snapshot(
        self, real_embedded_pg: ConnectionInfo
    ) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed(dao)
        try:
            old = await dao.get_fundamental_screening_data(_DATE_BEFORE_SWITCH)
            assert _industry_of(old, ts_code=_TS_CODE) == "旧行业"

            new = await dao.get_fundamental_screening_data(_DATE_AFTER_SWITCH)
            assert _industry_of(new, ts_code=_TS_CODE) == "新行业"
        finally:
            await dao.engine.dispose()

    @pytest.mark.asyncio(loop_scope="session")
    async def test_out_date_boundary_day_is_exclusive(self, real_embedded_pg: ConnectionInfo) -> None:
        """d == out_date 不命中该区间；无后继区间时行业为空（不回退过期归属）。"""
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed(dao)
        try:
            frame = await dao.get_fundamental_screening_data(_DATE_OUT_DATE)
            value = _industry_of(frame, ts_code=_TS_CODE)
            assert pd.isna(value), f"d == out_date 不得命中已剔除区间，实际返回 {value!r}"
        finally:
            await dao.engine.dispose()

    @pytest.mark.asyncio(loop_scope="session")
    async def test_in_date_boundary_day_hits_new_period(self, real_embedded_pg: ConnectionInfo) -> None:
        """首尾相接场景：d == 后继 in_date == 前驱 out_date 时应命中后继区间。"""
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed(dao)
        try:
            frame = await dao.get_fundamental_screening_data(_DATE_OUT_DATE)
            assert _industry_of(frame, ts_code=_TS_CODE_ADJACENT) == "边界行业"
        finally:
            await dao.engine.dispose()

    @pytest.mark.asyncio(loop_scope="session")
    async def test_range_resolves_as_of_per_trade_date(self, real_embedded_pg: ConnectionInfo) -> None:
        """回测实际路径（区间模板以 cal.cal_date 逐日 as-of）：同一区间内行业随日期切换。"""
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed(dao)
        try:
            frame = await dao.get_fundamental_screening_data_range("20210301", "20210901")
            assert not frame.empty
            assert _industry_at(frame, trade_date=_DATE_BEFORE_SWITCH, ts_code=_TS_CODE) == "旧行业"
            assert pd.isna(_industry_at(frame, trade_date=_DATE_OUT_DATE, ts_code=_TS_CODE))
            assert _industry_at(frame, trade_date=_DATE_IN_DATE, ts_code=_TS_CODE) == "新行业"
            assert _industry_at(frame, trade_date=_DATE_AFTER_SWITCH, ts_code=_TS_CODE) == "新行业"
        finally:
            await dao.engine.dispose()
