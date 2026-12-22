import asyncio
import datetime
import logging

import pandas as pd
import sqlalchemy as sa

from data.persistence.models import MacroEconomy, ShiborDaily, get_model_columns, get_model_pk_columns
from data.sync.base import safe_error

from .base_dao import BaseDao, EngineDisposedError

logger = logging.getLogger(__name__)


def _build_macro_economy_latest_stmt(as_of_date: datetime.date | None = None) -> sa.CompoundSelect:
    """构造「最新月度行 + 最新 GDP 行」的单语句查询（D03-F01）。

    macro_economy 将月度（m2/m1/m0/cpi/ppi）与季度 GDP 作为独立行存储。全局
    ``publish_date desc limit(2)`` 在 GDP 之后出现 ≥2 条月度发布时会把 GDP 行
    挤出窗口，导致 AI 宏观上下文静默缺失 GDP 段。

    两个分支共用同一可见性条件（publish_date 非空、as_of 时 publish_date <=
    as_of），各自按 publish_date、period 稳定倒序取 1 行，再用 UNION 合并，
    保证同一快照、最多 2 行，且不改变既有返回列。分支以各自实际指标列非空
    识别（合法 0 值不算缺失；月度只缺部分列也不会被整体剔除）。
    """
    t = MacroEconomy.__table__
    cols = [
        t.c.period,
        t.c.publish_date,
        t.c.m2,
        t.c.m2_yoy,
        t.c.m1,
        t.c.m1_yoy,
        t.c.m0,
        t.c.m0_yoy,
        t.c.cpi,
        t.c.ppi,
        # Phase 2D §3.2.6：cn_gdp 全链路补全（8 个 GDP 字段）
        t.c.gdp,
        t.c.gdp_yoy,
        t.c.pi,
        t.c.pi_yoy,
        t.c.si,
        t.c.si_yoy,
        t.c.ti,
        t.c.ti_yoy,
    ]
    monthly_cols = (t.c.m2, t.c.m2_yoy, t.c.m1, t.c.m1_yoy, t.c.m0, t.c.m0_yoy, t.c.cpi, t.c.ppi)
    gdp_cols = (t.c.gdp, t.c.gdp_yoy, t.c.pi, t.c.pi_yoy, t.c.si, t.c.si_yoy, t.c.ti, t.c.ti_yoy)

    # DAT-06: publish_date 与 ann_date 同构的可空 PIT 键，显式排除 NULL；
    # as_of 时两分支共用同一 publish_date 上界，消除口径差。
    common = t.c.publish_date.is_not(None)
    if as_of_date is not None:
        common = sa.and_(common, t.c.publish_date <= as_of_date)

    def _latest(any_cols) -> sa.Select:
        stmt = sa.select(*cols).where(common, sa.or_(*[c.is_not(None) for c in any_cols]))
        return stmt.order_by(t.c.publish_date.desc(), t.c.period.desc()).limit(1)

    monthly_stmt = _latest(monthly_cols)
    gdp_stmt = _latest(gdp_cols)
    # UNION（去重）而非 UNION ALL：极端情况下同一行同时命中两分支也最多计 1 行。
    return sa.union(monthly_stmt.subquery().select(), gdp_stmt.subquery().select()).limit(2)


def _build_macro_monthly_latest_stmt() -> sa.Select:
    """构造月度指标（m2/cpi/ppi）各自最新 period 的聚合查询（D03-09）。

    ``macro_economy`` 同表混存月度行与季度 GDP 行。全表 ``MAX(period)`` 会被
    季度 GDP 行或领先发布的单一月度指标（如 M2 先于 CPI/PPI）推进，使滞后指标的
    续传窗口被永久跳过（R22）。此处按列非空（合法 0 值不算缺失，仅 NULL 视为
    缺口）分别取 ``MAX(period)``，仅含 GDP 的季度行不会影响任何月度水位。
    """
    t = MacroEconomy.__table__
    return sa.select(
        sa.func.max(sa.case((t.c.m2.is_not(None), t.c.period), else_=None)).label("m2"),
        sa.func.max(sa.case((t.c.cpi.is_not(None), t.c.period), else_=None)).label("cpi"),
        sa.func.max(sa.case((t.c.ppi.is_not(None), t.c.period), else_=None)).label("ppi"),
    )


class MacroDao(BaseDao):
    """DAO for Macroeconomic data (M2, CPI, PPI) and Interbank Rates (Shibor)."""

    async def save_macro_economy(self, df: pd.DataFrame):
        """
        Save Macro Economy data (M2, CPI, etc.)
        Table: macro_economy
        Note: created_at is handled by DB-level server_default, not injected here.
        """
        if df is None or df.empty:
            return 0

        cols = get_model_columns(MacroEconomy)
        pk_columns = get_model_pk_columns(MacroEconomy)
        # R003-D03-01：与 save_shibor_daily 对齐，只写本轮 DataFrame 实际携带的列。
        # 未携带的列不进入 UPSERT 更新分支（否则会被 BaseDao 以 None 补齐），避免
        # 「本轮未取该指标」等同于「该指标应为 NULL」。
        available = [c for c in cols if c in df.columns]
        return await self._save_upsert(
            df,
            "macro_economy",
            available,
            pk_columns=pk_columns,
        )

    async def save_shibor_daily(self, df: pd.DataFrame):
        """
        Save Daily Shibor rates.
        Table: shibor_daily
        Tushare 'shibor' API fields: date, on, 1w, 2w, 1m, 3m, 6m, 9m, 1y
        """
        if df is None or df.empty:
            return 0

        cols = get_model_columns(ShiborDaily)
        pk_columns = get_model_pk_columns(ShiborDaily)
        available = [c for c in cols if c in df.columns]
        return await self._save_upsert(
            df,
            "shibor_daily",
            available,
            pk_columns=pk_columns,
        )

    async def save_lpr_daily(self, df: pd.DataFrame) -> int:
        """Save LPR (Loan Prime Rate) data independently by record_date primary key.

        S15 fix: LPR 发布日可能为周末（shibor 主表无该日行），独立 upsert 到
        shibor_daily 表的 lpr_1y/lpr_5y 列，避免依赖 shibor record_date 匹配
        导致数据丢失。仅写入 record_date/lpr_1y/lpr_5y 三列，_save_upsert 仅
        更新 columns 参数指定的列，其他 shibor 列不受影响。
        """
        if df is None or df.empty:
            return 0

        pk_columns = get_model_pk_columns(ShiborDaily)
        columns = ["record_date", "lpr_1y", "lpr_5y"]
        available = [c for c in columns if c in df.columns]
        return await self._save_upsert(
            df,
            "shibor_daily",
            available,
            pk_columns=pk_columns,
        )

    async def get_macro_latest_date(self):
        """Get latest period in macro_economy."""
        df = await self._read_db("SELECT MAX(period) as max_date FROM macro_economy")
        if not df.empty and df.iloc[0]["max_date"]:
            return df.iloc[0]["max_date"]
        return None

    async def get_macro_monthly_latest_dates(self) -> dict[str, datetime.date | None]:
        """返回 m2/cpi/ppi 各自的最新月度 period（无数据为 None，D03-09）。

        与全表 ``MAX(period)`` 不同：季度 GDP 行或领先发布的单一指标不会推进
        其他指标的水位，滞后指标仍能从自身缺口续传（R22）。
        """
        df = await self._read_db_select(_build_macro_monthly_latest_stmt())
        latest: dict[str, datetime.date | None] = {"m2": None, "cpi": None, "ppi": None}
        if df is None or df.empty:
            return latest
        row = df.iloc[0]
        for key in latest:
            value = row.get(key)
            if value is None or pd.isna(value):
                continue
            latest[key] = value.date() if isinstance(value, datetime.datetime) else value
        return latest

    async def get_lpr_latest_date(self) -> datetime.date | None:
        """返回 ``lpr_1y`` 非空的最新 record_date（D03-09）。

        LPR 与 Shibor 同表，但 Shibor 落库会把全表 ``MAX(record_date)`` 推至
        最新交易日。为 LPR 建立独立水位后，瞬时失败不会导致 LPR 永久漏数（R22）。
        """
        t = ShiborDaily.__table__
        stmt = sa.select(sa.func.max(t.c.record_date)).where(t.c.lpr_1y.is_not(None))
        df = await self._read_db_select(stmt)
        if df is None or df.empty:
            return None
        value = df.iloc[0, 0]
        if isinstance(value, datetime.datetime):
            return value.date()
        if isinstance(value, datetime.date):
            return value
        return None

    async def get_gdp_periods(
        self,
        start_date: datetime.date,
        end_date: datetime.date,
    ) -> list[datetime.date]:
        """返回 [start_date, end_date] 内 ``gdp IS NOT NULL`` 的季度末 period 列表。

        D2-06：GDP 与月度指标同表，``MAX(period)`` 由月度行主导，不能作为 GDP
        水位。同步层据此建立独立季度水位并按缺口补齐（合法 0 值不算缺失，
        仅 NULL 视为缺口，遵循 R21）。
        """
        t = MacroEconomy.__table__
        stmt = sa.select(t.c.period).where(
            t.c.gdp.is_not(None),
            t.c.period >= start_date,
            t.c.period <= end_date,
        )
        df = await self._read_db_select(stmt)
        if df is None or df.empty:
            return []
        periods: list[datetime.date] = []
        for value in df["period"]:
            if value is None or pd.isna(value):
                continue
            periods.append(value.date() if isinstance(value, datetime.datetime) else value)
        return periods

    async def get_shibor_latest_date(self) -> datetime.date | None:
        """返回 ``on_rate`` 非空的最新 record_date（D03-09）。

        LPR 与 Shibor 同表，LPR 发布日（可能落在周末）以仅含 ``lpr_1y``/``lpr_5y``
        的行独立入库。若用全表 ``MAX(record_date)`` 作 Shibor 水位，这类行会把水位
        推过当日，使当日 Shibor 的续传窗口（``last_dt + 1 day``）永久跳过（R22）。
        此处只以 Shibor 行（``on_rate`` 非空）为水位，与 ``get_lpr_latest_date`` 对称。
        """
        t = ShiborDaily.__table__
        stmt = sa.select(sa.func.max(t.c.record_date)).where(t.c.on_rate.is_not(None))
        df = await self._read_db_select(stmt)
        if df is None or df.empty:
            return None
        value = df.iloc[0, 0]
        if isinstance(value, datetime.datetime):
            return value.date()
        if isinstance(value, datetime.date):
            return value
        return None

    async def get_shibor_latest(self, as_of_date=None) -> pd.DataFrame:
        """
        获取Shibor利率数据。

        Args:
            as_of_date: 截止日期（含），用于历史回放场景防止前视偏差。
                        None 表示不限制（取最新一期）。

        Returns:
            DataFrame with latest shibor rates (record_date, on_rate, week_1, week_2,
            month_1, month_3, month_6, month_9, year_1, lpr_1y, lpr_5y)
        """
        try:
            # R17：迁移 0015 后列名 record_date/on_rate/week_1 等均非保留字，
            # 可直接用 t.c.<attr> 访问，无需 getattr(t.c, "1w") 转义。
            t = ShiborDaily.__table__
            cols = [
                t.c.record_date,
                t.c.on_rate,
                t.c.week_1,
                t.c.week_2,
                t.c.month_1,
                t.c.month_3,
                t.c.month_6,
                t.c.month_9,
                t.c.year_1,
                # Phase 3G §4.3.4：LPR 字段
                t.c.lpr_1y,
                t.c.lpr_5y,
            ]
            stmt = sa.select(*cols)
            # DAT-26: as_of_date（调用方以 8 位 YYYYMMDD 串传入，如 ai_mixin
            # _normalize_trade_date_for_cache 的产物）在 DAO 边界显式归一化为 date
            # 对象——SA asyncpg dialect 对 Date 列的 bind_processor 为空透传，
            # asyncpg date codec 仅接受 date 对象，8 位串会编码失败并被下方
            # except Exception 降级为空 DataFrame（宏观上下文静默失效）。
            as_of_date = self._to_db_date(as_of_date)
            if as_of_date is not None:
                stmt = stmt.where(t.c.record_date <= as_of_date)
            stmt = stmt.order_by(t.c.record_date.desc()).limit(1)

            df = await self._read_db_select(stmt)
            return df if df is not None else pd.DataFrame()
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            logger.warning("[MacroDao] Failed to get shibor latest: %s", safe_error(e))
            return pd.DataFrame()

    async def get_macro_economy_latest(self, as_of_date=None) -> pd.DataFrame:
        """
        获取宏观经济数据。

        Args:
            as_of_date: 截止日期（含），用于历史回放场景防止前视偏差。
                        使用 publish_date（保守估算发布日）过滤，而非 period（报告期）。
                        None 表示不限制（取最新一期）。

        Returns:
            DataFrame with latest macro economy data
            (period, publish_date, m2, m2_yoy, m1, m1_yoy, m0, m0_yoy, cpi, ppi,
             gdp, gdp_yoy, pi, pi_yoy, si, si_yoy, ti, ti_yoy)

        Note:
            Phase 2D §3.2.6：GDP 行与月度行 period 不同（季度末日 vs 月初），
            二者作为独立行存储。返回最多 2 行：最新月度行 + 最新 GDP 行，各自
            按 publish_date、period 倒序取 1 行（见 ``_build_macro_economy_latest_stmt``）。
            调用方需用 ``pd.notna()`` 判断各字段是否可用。
        """
        try:
            # DAT-26: 同 get_shibor_latest——8 位 YYYYMMDD 串在 DAO 边界归一化为
            # date 对象，避免 asyncpg date codec 编码失败导致回放静默失效。
            as_of_date = self._to_db_date(as_of_date)
            stmt = _build_macro_economy_latest_stmt(as_of_date)

            df = await self._read_db_select(stmt)
            return df if df is not None else pd.DataFrame()
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            logger.warning("[MacroDao] Failed to get macro economy latest: %s", safe_error(e))
            return pd.DataFrame()
