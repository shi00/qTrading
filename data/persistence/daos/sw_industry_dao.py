"""DAO for sw_industry_classify + sw_industry_member (申万行业分类).

Phase 3F-1 §4.3.2：申万行业分类建表，对应 Tushare index_classify /
index_member_all 接口。全局快照，月度更新，供 AI 行业景气度分析与
screener 查询时计算 industry_sw_l2（DAT-08③，与 stock_basic.industry
Tushare 原始值拆列输出，不再混列覆写）。
"""

import asyncio
import datetime
import logging

import pandas as pd

from data.persistence.models import (
    StockNameHistory,
    SwIndustryClassify,
    SwIndustryMember,
    get_model_columns,
    get_model_pk_columns,
)
from utils.sanitizers import DataSanitizer

from .base_dao import BaseDao, EngineDisposedError

logger = logging.getLogger(__name__)


class SwIndustryClassifyDao(BaseDao):
    """DAO for sw_industry_classify table (申万行业分类)."""

    async def save_sw_industry_classify(self, df: pd.DataFrame):
        """UPSERT sw_industry_classify rows. R8: 使用 _save_upsert 而非 _write_db(is_many=True)。"""
        if df is None or df.empty:
            return 0
        cols = get_model_columns(SwIndustryClassify)
        pk_columns = get_model_pk_columns(SwIndustryClassify)
        return await self._save_upsert(
            df,
            "sw_industry_classify",
            cols,
            pk_columns=pk_columns,
        )


class SwIndustryMemberDao(BaseDao):
    """DAO for sw_industry_member table (申万行业成分股映射)."""

    async def save_sw_industry_member(self, df: pd.DataFrame):
        """UPSERT sw_industry_member rows. R8: 使用 _save_upsert 而非 _write_db(is_many=True)。"""
        if df is None or df.empty:
            return 0
        cols = get_model_columns(SwIndustryMember)
        pk_columns = get_model_pk_columns(SwIndustryMember)
        return await self._save_upsert(
            df,
            "sw_industry_member",
            cols,
            pk_columns=pk_columns,
        )

    async def get_sw_industry_by_ts_code(self, ts_code: str) -> pd.DataFrame:
        """按 ts_code 反查所属申万行业（v1.10.0 P2-6 命名，DATA-04 L2 更新列）。

        返回该 ts_code 关联的全部申万行业成分记录（含 L1/L2/L3 行业代码/名称、纳入/剔除
        日期与是否当前有效），按 l3_code 排序。空结果时返回空 DataFrame。

        Args:
            ts_code: 股票代码（如 "000001.SZ"）。

        Returns:
            DataFrame，包含 ts_code / l1_code..l3_name / name / in_date / out_date / is_new 列。
        """
        if not ts_code:
            return pd.DataFrame()

        try:
            return await self._read_db(
                """
                SELECT ts_code, l1_code, l1_name, l2_code, l2_name,
                       l3_code, l3_name, name, in_date, out_date, is_new
                FROM sw_industry_member
                WHERE ts_code = $1
                ORDER BY l3_code
                """,
                (ts_code,),
            )
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            logger.warning(
                "[SwIndustryMemberDao] Failed to get sw_industry by ts_code: %s",
                DataSanitizer.sanitize_error(e),
            )
            return pd.DataFrame()

    async def get_sw_l2_mapping(
        self,
        ts_codes: list[str] | None = None,
        as_of_date: datetime.date | None = None,
    ) -> dict[str, str]:
        """批量查询 ts_code → 申万二级行业名（l2_name）映射。

        用于 ``prefetch_auxiliary_data`` 批量预取 AI 行业上下文。同一 ts_code 在
        sw_industry_member（DATA-04 L2 后）可能因行业重分类对应多个 l2_name。

        R24 时点正确性：传入 ``as_of_date`` 时按 ``in_date <= as_of_date AND
        (out_date IS NULL OR out_date > as_of_date)`` 还原该时点生效的行业归属，
        避免历史回放/回测引用当前快照引入前视泄漏；``as_of_date=None`` 时回退为
        仅取当前有效（out_date IS NULL）记录，保持既有调用语义。结果按
        ``ts_code, l2_code`` 确定性排序，同一 ts_code 取首个非空 l2_name。

        Args:
            ts_codes: 股票代码列表，None 表示查询全表。
            as_of_date: 截止日期（含），None 表示不限制（仅当前有效记录）。

        Returns:
            {ts_code: l2_name} 字典。无映射或不在此列表的 ts_code 不包含在结果中。
        """
        as_of_param = self._to_db_date(as_of_date)
        try:
            if ts_codes is None:
                if as_of_param is None:
                    df = await self._read_db(
                        """
                        SELECT DISTINCT ts_code, l2_code, l2_name
                        FROM sw_industry_member
                        WHERE out_date IS NULL
                          AND l2_name IS NOT NULL AND l2_name <> ''
                        ORDER BY ts_code, l2_code
                        """,
                    )
                else:
                    df = await self._read_db(
                        """
                        SELECT DISTINCT ts_code, l2_code, l2_name
                        FROM sw_industry_member
                        WHERE in_date <= $1
                          AND (out_date IS NULL OR out_date > $1)
                          AND l2_name IS NOT NULL AND l2_name <> ''
                        ORDER BY ts_code, l2_code
                        """,
                        (as_of_param,),
                    )
            elif len(ts_codes) == 0:
                return {}
            elif as_of_param is None:
                df = await self.chunked_in_query(
                    self._read_db,
                    """
                    SELECT DISTINCT ts_code, l2_code, l2_name
                    FROM sw_industry_member
                    WHERE out_date IS NULL
                      AND l2_name IS NOT NULL AND l2_name <> ''
                      AND ts_code IN ({placeholders})
                    ORDER BY ts_code, l2_code
                    """,
                    ts_codes,
                )
            else:
                df = await self.chunked_in_query(
                    self._read_db,
                    """
                    SELECT DISTINCT ts_code, l2_code, l2_name
                    FROM sw_industry_member
                    WHERE in_date <= $1
                      AND (out_date IS NULL OR out_date > $1)
                      AND l2_name IS NOT NULL AND l2_name <> ''
                      AND ts_code IN ({placeholders})
                    ORDER BY ts_code, l2_code
                    """,
                    ts_codes,
                    extra_params=[as_of_param],
                )
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            logger.warning(
                "[SwIndustryMemberDao] Failed to get sw_l2 mapping: %s",
                DataSanitizer.sanitize_error(e),
            )
            return {}

        if df is None or df.empty:
            return {}
        mapping: dict[str, str] = {}
        for ts_code, l2_name in zip(df["ts_code"], df["l2_name"], strict=False):
            key = str(ts_code)
            if key in mapping or l2_name is None or str(l2_name) == "":
                continue
            mapping[key] = str(l2_name)
        return mapping


class StockNameHistoryDao(BaseDao):
    """DAO for stock_name_history table (股票名称变更历史，DATA-04 L3).

    记录每股历次名称（含 ST/*ST 前缀）生效区间，供 as-of 还原历史时点名称/ST 状态，
    消除回测引用当前名称（stock_basic.name）引入的前视偏差。
    """

    async def save_stock_name_history(self, df: pd.DataFrame):
        """UPSERT stock_name_history rows. R8: 使用 _save_upsert 而非 _write_db(is_many=True)。"""
        if df is None or df.empty:
            return 0
        cols = get_model_columns(StockNameHistory)
        pk_columns = get_model_pk_columns(StockNameHistory)
        return await self._save_upsert(
            df,
            "stock_name_history",
            cols,
            pk_columns=pk_columns,
        )

    async def get_name_as_of(self, ts_code: str, as_of) -> str | None:
        """按历史时点还原股票名称（as-of 查询）。

        ``start_date <= as_of AND (end_date IS NULL OR end_date > as_of)`` 定位该时点
        生效的名称（含 ST/*ST 前缀）。无记录或该时点无生效区间时返回 None。
        """
        if not ts_code:
            return None
        try:
            df = await self._read_db(
                """
                SELECT name
                FROM stock_name_history
                WHERE ts_code = $1
                  AND start_date <= $2
                  AND (end_date IS NULL OR end_date > $2)
                ORDER BY start_date DESC
                LIMIT 1
                """,
                (ts_code, self._to_db_date(as_of)),
            )
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            logger.warning(
                "[StockNameHistoryDao] Failed to get name as_of: %s",
                DataSanitizer.sanitize_error(e),
            )
            return None

        if df is None or df.empty:
            return None
        return str(df["name"].iloc[0])

    async def get_name_ranges(self, ts_code: str) -> list[tuple]:
        """返回该股全部名称生效区间 ``(start_date, end_date, name)`` 列表（start_date 升序）。

        P3/DS-02：供单只股票的内存映射逐日解析「某日是否 ST」（as-of 名称涨跌停判定）。
        一次性批量读取整股区间，避免逐交易日 DB 查询。无记录/空 ts_code 时返回 ``[]``。
        """
        if not ts_code:
            return []
        try:
            df = await self._read_db(
                """
                SELECT start_date, end_date, name
                FROM stock_name_history
                WHERE ts_code = $1
                ORDER BY start_date
                """,
                (ts_code,),
            )
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            logger.warning(
                "[StockNameHistoryDao] Failed to get name ranges: %s",
                DataSanitizer.sanitize_error(e),
            )
            return []

        if df is None or df.empty:
            return []
        return list(df.itertuples(index=False, name=None))

    async def get_name_history_coverage_summary(self) -> dict:
        """返回 ``stock_name_history`` 覆盖度汇总 ``{total_rows, st_rows}``（P4/DS-02 健康检查）。"""
        try:
            df = await self._read_db(
                """
                SELECT COUNT(*) AS total_rows,
                       COUNT(*) FILTER (WHERE UPPER(name) LIKE '%ST%') AS st_rows
                FROM stock_name_history
                """
            )
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            logger.warning(
                "[StockNameHistoryDao] Failed to get name history coverage: %s",
                DataSanitizer.sanitize_error(e),
            )
            return {"total_rows": 0, "st_rows": 0}

        if df is None or df.empty:
            return {"total_rows": 0, "st_rows": 0}
        row = df.iloc[0]
        return {
            "total_rows": int(row.get("total_rows") or 0),
            "st_rows": int(row.get("st_rows") or 0),
        }
