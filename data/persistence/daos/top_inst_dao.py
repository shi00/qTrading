"""DAO for top_inst (LHB Institutional Seat Transaction Detail).

Phase 2E §3.2.7：top_inst 已封装 API 激活，仅数据层。
"""

import logging

import pandas as pd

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
        """批量查询股票的龙虎榜机构席位数据。

        Args:
            ts_codes: 股票代码列表
            as_of_date: 截止日期（YYYYMMDD 或 date），仅返回 trade_date <= as_of_date 的记录；
                None 时不过滤日期。

        Returns:
            DataFrame，每个 ts_code 返回其最近一个 trade_date 的**全部席位行**
            （不再以 DISTINCT ON 只取单条：同日买卖席位都必须保留，供上层聚合机构
            买卖总额，避免把单个席位误读为机构整体行为）。
        """

        def sql_fn(as_of):
            if as_of is not None:
                return (
                    lambda placeholders, chunk_len, start_idx: (
                        f"""
                        SELECT ts_code, trade_date, exalter, side, buy, buy_rate,
                               sell, sell_rate, net_buy, reason
                        FROM (
                            SELECT ts_code, trade_date, exalter, side, buy, buy_rate,
                                   sell, sell_rate, net_buy, reason,
                                   MAX(trade_date) OVER (PARTITION BY ts_code) AS latest_trade_date
                            FROM top_inst
                            WHERE ts_code IN ({placeholders})
                              AND trade_date <= ${start_idx + chunk_len}
                        ) AS ranked
                        WHERE trade_date = latest_trade_date
                        ORDER BY ts_code, trade_date DESC, reason, side, exalter
                        """
                    ),
                    lambda chunk: [as_of],
                )
            return (
                """
                SELECT ts_code, trade_date, exalter, side, buy, buy_rate,
                       sell, sell_rate, net_buy, reason
                FROM (
                    SELECT ts_code, trade_date, exalter, side, buy, buy_rate,
                           sell, sell_rate, net_buy, reason,
                           MAX(trade_date) OVER (PARTITION BY ts_code) AS latest_trade_date
                    FROM top_inst
                    WHERE ts_code IN ({placeholders})
                ) AS ranked
                WHERE trade_date = latest_trade_date
                ORDER BY ts_code, trade_date DESC, reason, side, exalter
                """,
                None,
            )

        return await self._batch_get_with_as_of_date(sql_fn, ts_codes, as_of_date, "Failed to get top_inst batch")
