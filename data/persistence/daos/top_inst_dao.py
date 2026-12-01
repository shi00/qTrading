"""DAO for top_inst (LHB Institutional Seat Transaction Detail).

Phase 2E §3.2.7：top_inst 已封装 API 激活，仅数据层。
"""

import logging

import pandas as pd

from data.constants import attach_top_inst_column_units
from data.persistence.models import TopInst, get_model_columns, get_model_pk_columns

from .base_dao import BaseDao

logger = logging.getLogger(__name__)


class TopInstDao(BaseDao):
    """DAO for top_inst table (龙虎榜机构席位交易明细)."""

    async def save_top_inst(self, df: pd.DataFrame):
        """UPSERT top_inst rows. R8: 使用 _save_upsert 而非 _write_db(is_many=True)。"""
        if df is None or df.empty:
            return 0
        cols = get_model_columns(TopInst)
        pk_columns = get_model_pk_columns(TopInst)
        return await self._save_upsert(
            df,
            "top_inst",
            cols,
            pk_columns=pk_columns,
        )

    async def get_top_inst_batch(self, ts_codes: list[str], as_of_date=None) -> pd.DataFrame:
        """批量查询股票在指定交易日的龙虎榜机构席位明细。

        Args:
            ts_codes: 股票代码列表
            as_of_date: 目标交易日（YYYYMMDD 或 date）。非 None 时**精确定位当日**
                （``trade_date = as_of_date``），不得回退到更早的历史旧榜，避免把跨日旧
                记录当作当日席位；None 时不过滤日期（调用方须自行处理历史日期标注）。

        Returns:
            DataFrame，返回当日全部机构席位明细（买方/卖方席位、buy/sell/net_buy 全量），
            按 ``ts_code, reason, side, exalter`` 确定性排序。不再做 ``DISTINCT ON`` 单条
            择取，避免丢弃卖方机构席位（复核关键点：同席位跨多个上榜 reason 会重复出现，
            调用方不得跨 reason 直接求和，只能分组展示）。
        """

        def sql_fn(as_of):
            if as_of is not None:
                return (
                    lambda placeholders, chunk_len, start_idx: (
                        f"""
                        SELECT ts_code, trade_date, exalter, side, buy, buy_rate,
                               sell, sell_rate, net_buy, reason
                        FROM top_inst
                        WHERE ts_code IN ({placeholders})
                          AND trade_date = ${start_idx + chunk_len}
                        ORDER BY ts_code, reason, side, exalter
                        """
                    ),
                    lambda chunk: [as_of],
                )
            return (
                """
                SELECT ts_code, trade_date, exalter, side, buy, buy_rate,
                       sell, sell_rate, net_buy, reason
                FROM top_inst
                WHERE ts_code IN ({placeholders})
                ORDER BY ts_code, trade_date DESC, reason, side, exalter
                """,
                None,
            )

        return await self._batch_get_with_as_of_date(
            sql_fn,
            ts_codes,
            as_of_date,
            "Failed to get top_inst batch",
            post_process=attach_top_inst_column_units,
        )
