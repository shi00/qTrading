"""回测结果持久化 DAO"""

from __future__ import annotations

import asyncio
import datetime
import logging
import math
from typing import Any

import pandas as pd
import sqlalchemy as sa

from data.persistence.daos.base_dao import BaseDao, EngineDisposedError
from data.persistence.models import BacktestResultModel, get_model_columns
from data.sync.base import safe_error
from utils.log_decorators import PerfThreshold, log_async_operation

logger = logging.getLogger(__name__)


def _sanitize_non_finite(value: Any) -> Any:
    """D4-01: 非有限浮点（NaN/±inf）统一归一为 None（缺失，R21 不伪装）。

    非有限值无法写入 Finite 数值列，也会让 JSONB 序列化产出非标准 JSON；
    只在 ``float`` 上判定，int/bool/str/None 原样返回。
    """
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _serialize_jsonb_value(value: Any) -> Any:
    """递归将 date/datetime 转为 ISO 字符串并清洗非有限浮点，确保 JSONB 列可序列化。

    datetime.datetime 是 datetime.date 的子类，必须先判断 datetime。
    D4-01: 载荷中的 NaN/±inf 统一转 None（缺失，R21），避免非标准 JSON 落库失败。
    """
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _serialize_jsonb_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_serialize_jsonb_value(v) for v in value]
    return _sanitize_non_finite(value)


def _quality_has_warnings(quality: Any) -> bool:
    """判断 quality_json（JSONB）是否携带可信度告警。

    JSONB 列在边界上不保证为 dict：存量脏数据可能是 list/str/bool，空值或
    NaN 经 pandas 读回也可能出现非 dict 形态。非 dict 一律视为「无告警信号可读」，
    不得对其调用 ``.get()``（D05-10）。
    """
    if not isinstance(quality, dict):
        return False
    return bool(quality.get("data_warnings") or quality.get("failed_signal_dates"))


class BacktestDAO(BaseDao):
    """回测结果数据访问对象"""

    def __init__(self, engine=None):
        super().__init__(engine)

    async def save_result(self, result: dict) -> int:
        """
        保存回测结果到数据库。

        Args:
            result: 回测结果字典，由调用方从 BacktestResult 转换而来

        Returns:
            插入的记录 ID
        """
        nav_curve_data = []
        nav_curve = result.get("nav_curve")
        if nav_curve is not None and not nav_curve.is_empty():
            nav_curve_data = [_serialize_jsonb_value(row) for row in nav_curve.to_dicts()]

        trades_data = []
        trades = result.get("trades")
        if trades is not None and not trades.is_empty():
            trades_data = [_serialize_jsonb_value(row) for row in trades.to_dicts()]

        period_stats_data = []
        period_stats = result.get("period_stats")
        if period_stats is not None and not period_stats.is_empty():
            period_stats_data = [_serialize_jsonb_value(row) for row in period_stats.to_dicts()]

        config = result.get("config")
        # D4-01: 所有数值指标列统一清洗非有限浮点（原实现仅 profit_factor），
        # NaN/±inf 归一为 None（缺失，R21），避免整批 UPSERT 因 Finite 列写入失败。
        metrics = {key: _sanitize_non_finite(value) for key, value in result.get("metrics", {}).items()}

        # BT-03: 完整配置与可信度元数据快照，JSONB 列。含 date/datetime 对象，
        # 经 _serialize_jsonb_value 递归转 ISO 字符串并清洗非有限浮点后再写入 df。
        params_snapshot = _serialize_jsonb_value(result.get("params_snapshot"))
        config_json = _serialize_jsonb_value(result.get("config_json"))
        quality_json = _serialize_jsonb_value(result.get("quality_json"))

        profit_factor = metrics.get("profit_factor")
        if profit_factor is not None and not isinstance(profit_factor, (int, float)):
            profit_factor = None

        df = pd.DataFrame(
            [
                {
                    "run_id": result.get("run_id"),
                    "strategy_name": result.get("strategy_name"),
                    "params_snapshot": params_snapshot,
                    "start_date": result.get("start_date") or (config.start_date if config else None),
                    "end_date": result.get("end_date") or (config.end_date if config else None),
                    "initial_capital": result.get("initial_capital") or (config.initial_capital if config else None),
                    "total_return": metrics.get("total_return"),
                    "annualized_return": metrics.get("annualized_return"),
                    "sharpe_ratio": metrics.get("sharpe_ratio"),
                    "max_drawdown": metrics.get("max_drawdown"),
                    "calmar_ratio": metrics.get("calmar_ratio"),
                    "ic_mean": metrics.get("ic_mean"),
                    "ic_ir": metrics.get("ic_ir"),
                    "win_rate": metrics.get("win_rate"),
                    "profit_factor": profit_factor,
                    "total_trades": metrics.get("total_trades"),
                    "volatility": metrics.get("volatility"),
                    "information_ratio": metrics.get("information_ratio"),
                    "tracking_error": metrics.get("tracking_error"),
                    "nav_curve_json": nav_curve_data,
                    "trades_json": trades_data,
                    "period_stats_json": period_stats_data,
                    "execution_price": result.get("execution_price"),
                    "allow_limit_up_buy": result.get("allow_limit_up_buy"),
                    "allow_limit_down_sell": result.get("allow_limit_down_sell"),
                    "slippage_model": result.get("slippage_model"),
                    "app_version": result.get("app_version"),
                    "duration_ms": result.get("duration_ms"),
                    "config_json": config_json,
                    "quality_json": quality_json,
                }
            ]
        )

        # 排除 id (由 DB autoincrement 生成)、executed_at 与 executed_at_utc
        # (均由 DB server_default 生成), 避免 _save_upsert 显式传 None 覆盖 DB 默认值。
        # executed_at_utc 若被写 None 会让新记录退化为「时区不可证」（P1-04）。
        # 注意: get_model_columns 的 exclude 是替换默认值而非合并, 故须显式包含 updated_at/created_at
        # (BacktestResultModel 当前无这两列, 但为防御未来模型扩展导致误传 None).
        return await self._save_upsert(
            df,
            "backtest_results",
            get_model_columns(
                BacktestResultModel,
                exclude={"id", "executed_at", "executed_at_utc", "updated_at", "created_at"},
            ),
            pk_columns=["run_id"],
        )

    async def get_result(self, run_id: str, *, suppress_errors: bool = True) -> dict | None:
        """
        根据 run_id 获取回测结果。

        Args:
            run_id: 回测运行 ID
            suppress_errors: 查询失败时是否吞错返回 None（默认 True，保持旧调用
                行为不变）。§9.13（C-01 配套严格读）：Agent 新调用必须显式传
                ``suppress_errors=False``——成功查询确无行才是不存在，数据库失败
                须分类/传播（DatabaseQueryError），不能据 None 构造
                「报告不存在/已读/已核验」。

        Returns:
            回测结果字典，如果不存在返回 None（仅限查询成功确无行）。
        """
        stmt = sa.select(BacktestResultModel).where(BacktestResultModel.run_id == run_id).limit(1)
        results = await self._read_db_select(stmt, suppress_errors=suppress_errors)
        if results is None or results.empty:
            return None
        return results.iloc[0].to_dict()

    async def list_results(
        self,
        strategy_name: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """
        列出回测结果。

        Args:
            strategy_name: 策略名称过滤（可选）
            limit: 返回数量限制

        Returns:
            回测结果摘要列表
        """
        stmt = sa.select(
            BacktestResultModel.run_id,
            BacktestResultModel.strategy_name,
            BacktestResultModel.start_date,
            BacktestResultModel.end_date,
            BacktestResultModel.sharpe_ratio,
            BacktestResultModel.max_drawdown,
            BacktestResultModel.executed_at,
            BacktestResultModel.quality_json,
        )
        if strategy_name:
            stmt = stmt.where(BacktestResultModel.strategy_name == strategy_name)
        stmt = stmt.order_by(BacktestResultModel.executed_at.desc()).limit(limit)
        results = await self._read_db_select(stmt)
        if results is None or results.empty:
            return []

        return [
            {
                "run_id": r["run_id"],
                "strategy_name": r["strategy_name"],
                "start_date": r["start_date"],
                "end_date": r["end_date"],
                "sharpe_ratio": r["sharpe_ratio"],
                "max_drawdown": r["max_drawdown"],
                "executed_at": r["executed_at"],
                # BT-03: 可信度标记。quality_json 为 NULL（存量记录）或 quality 信号为空 → 无警告。
                # 覆盖 data_warnings（数据质量告警）与 failed_signal_dates（策略运行失败日）。
                # D05-10: 显式校验 dict 形态，避免非 dict JSONB（list/str/bool/NaN）触发 AttributeError。
                "has_warnings": _quality_has_warnings(r.get("quality_json")),
            }
            for r in results.to_dict("records")
        ]

    @log_async_operation(
        operation_name="BacktestDAO.get_latest_data_fingerprint_for_range",
        threshold_ms=PerfThreshold.DB_SINGLE_QUERY,
    )
    async def get_latest_data_fingerprint_for_range(
        self,
        strategy_name: str,
        start_date: datetime.date,
        end_date: datetime.date,
        exclude_run_id: str | None = None,
    ) -> dict | None:
        """取同策略同区间「紧邻上一次运行」的数据指纹（BT-03 MINOR-03 重跑比对基线）。

        以 ``executed_at`` 降序取最近一条同 ``strategy_name`` + 同 ``start_date`` /
        ``end_date`` 的历史记录，返回其 ``quality_json.data_fingerprint``。严格以
        「上一次运行」为基线——若其无指纹（存量旧记录 / 指纹查询失败），返回 ``None``，
        调用方据此判定「无基线」而不做「未变化」结论（R21：未知不伪装为未变）。

        Args:
            strategy_name: 策略名
            start_date: 回测区间起点
            end_date: 回测区间终点
            exclude_run_id: 需排除的 run_id（当前运行，防自比对）

        Returns:
            上一版指纹 dict；无基线时返回 ``None``。
        """
        try:
            self._check_engine(context="read")
        except EngineDisposedError:
            raise

        stmt = sa.select(BacktestResultModel.quality_json).where(
            BacktestResultModel.strategy_name == strategy_name,
            BacktestResultModel.start_date == start_date,
            BacktestResultModel.end_date == end_date,
        )
        if exclude_run_id:
            stmt = stmt.where(BacktestResultModel.run_id != exclude_run_id)
        stmt = stmt.order_by(BacktestResultModel.executed_at.desc()).limit(1)

        try:
            df = await self._read_db_select(stmt, suppress_errors=False)
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            logger.warning("[BacktestDAO] get_latest_data_fingerprint_for_range failed: %s", safe_error(e))
            return None

        if df is None or df.empty:
            return None
        quality = df.iloc[0]["quality_json"]
        if not isinstance(quality, dict):
            return None
        fingerprint = quality.get("data_fingerprint")
        return fingerprint if isinstance(fingerprint, dict) else None

    @log_async_operation(
        operation_name="BacktestDAO.delete_result",
        threshold_ms=PerfThreshold.DB_SINGLE_QUERY,
    )
    async def delete_result(self, run_id: str) -> bool:
        """
        删除回测结果。

        Args:
            run_id: 回测运行 ID

        Returns:
            是否删除成功
        """
        try:
            self._check_engine()
        except EngineDisposedError:
            logger.warning("[BacktestDAO] Engine disposed, skipping delete for %s", run_id)
            raise

        stmt = sa.delete(BacktestResultModel).where(BacktestResultModel.run_id == run_id)
        try:
            async with self._guarded_begin() as conn:
                await conn.execute(stmt)
                return True
        except EngineDisposedError:
            logger.warning("[BacktestDAO] Engine disposed during delete_result for %s", run_id)
            raise
        except Exception as e:
            logger.error("[BacktestDAO] delete_result failed for %s: %s", run_id, safe_error(e))
            return False
