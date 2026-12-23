"""策略适配层

将现有 BaseStrategy.filter(context) 输出规范化为回测信号。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import TYPE_CHECKING

import pandas as pd
import polars as pl

from utils.log_decorators import PerfThreshold, log_async_operation

if TYPE_CHECKING:
    from strategies.base_strategy import BaseStrategy
    from strategies.utils import StrategyContext

logger = logging.getLogger(__name__)


def _finite_total_mv_expr() -> pl.Expr:
    """005-D05-09 / R21：total_mv 统一为 Float64，并把 NaN / ±inf 落为 null。

    ``total_mv`` 是市值加权的分母输入：±inf 不是「测得的大市值」而是未知值，原样透传会让
    分母变成 inf、权重变成 NaN；填 0 又会把「未知」伪装成「测得为零」。故只保留有限值，
    其余置 null，交由 ``MarketCapWeightSizer`` 显式兜底并披露。
    """
    mv = pl.col("total_mv").cast(pl.Float64, strict=False)
    return pl.when(mv.is_finite()).then(mv).otherwise(None)


class BacktestRequiredDataError(RuntimeError):
    """回测必需数据取数失败/缺失（D12-001）。

    ``fail_fast=False`` 时由 engine 记入 ``BacktestResult.failed_signal_dates``（既有失败日
    通道），``fail_fast=True`` 时直接中止——不得折叠成「正常无匹配」空信号（R21）。
    """


class BacktestStrategyAdapter:
    """
    将现有 BaseStrategy.filter(context) 输出规范化为回测信号。

    关键设计：
    1. 调用 strategy.check_dependencies(context) 检查依赖
    2. 处理 unready/degraded 状态
    3. 规范化输出为标准信号 schema
    """

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def generate_signal(
        self,
        strategy: BaseStrategy,
        context: StrategyContext,
        signal_date: date,
        execution_date: date,
        position_sizing: str | None = None,
    ) -> pl.DataFrame:
        """
        生成回测信号。

        步骤：
        1. 检查策略依赖：dep_result = strategy.check_dependencies(context)
        2. 必需数据取数失败（diagnostics.required_failures / 必需辅助表 failed）→ 抛
           BacktestRequiredDataError（D12-001，进入 engine 失败日通道）
        3. 如果 unready：记录警告，返回空 DataFrame
        4. 如果 degraded：记录信息，继续执行（合法稀疏空日不升级）
        5. 调用 strategy.filter(context)
        6. 空结果且 _empty_reason 指示必需数据缺失 → 抛 BacktestRequiredDataError
        7. 规范化输出为标准信号 schema

        Args:
            strategy: 策略实例
            context: 策略上下文
            signal_date: 信号日期
            execution_date: 执行日期（T+1）
            position_sizing: 仓位分配方式（market_cap_weight 时从信号日快照补齐 total_mv）

        Returns:
            标准信号 DataFrame，包含以下列：
            - signal_date: date
            - execution_date: date
            - ts_code: str
            - score: float | None
            - rank: int
            - reason: str | None
        """
        dep_result = strategy.check_dependencies(context)

        # D12-001 / R21：必需数据取数失败必须显式报错，不得退化成空信号。
        # 合法稀疏空日（如当日龙虎榜无数据）不进入 diagnostics["required_failures"]，
        # 仍按 degraded（仅日志）继续执行，不升级为质量告警。
        required_failure = self._collect_required_data_failure(strategy, context)
        if required_failure is not None:
            message = (
                f"[BacktestAdapter] Required data unavailable for {strategy.name} on {signal_date}: {required_failure}"
            )
            logger.error(message)
            raise BacktestRequiredDataError(message)

        if dep_result["status"] == "unready":
            logger.warning(
                "[BacktestAdapter] Strategy %s dependencies unready: missing_keys=%s, missing_tables=%s",
                strategy.name,
                dep_result["missing_keys"],
                dep_result["missing_tables"],
            )
            return pl.DataFrame()

        if dep_result["status"] == "degraded":
            logger.info(
                "[BacktestAdapter] Strategy %s running in degraded mode: empty_keys=%s",
                strategy.name,
                dep_result["empty_keys"],
            )

        context["_dependency_status"] = dep_result

        result_df = await strategy.filter(context)

        # D12-001：策略因「必需数据缺失」而空返回（如财报低覆盖守卫）时，
        # `_empty_reason` 与 warnings 已给出原因；该空结果不是「无匹配」，
        # 必须走失败日通道，避免 hold/清仓被当成正常空信号。
        missing_reason = self._empty_result_missing_reason(context, result_df)
        if missing_reason is not None:
            warning_keys = [getattr(w, "key", str(w)) for w in (context.get("warnings") or [])]
            message = (
                f"[BacktestAdapter] Strategy {strategy.name} returned empty on {signal_date} "
                f"because required data is missing: reason={missing_reason}, warnings={warning_keys}"
            )
            logger.error(message)
            raise BacktestRequiredDataError(message)

        normalized = self._normalize_signal_output(
            result_df,
            signal_date,
            execution_date,
        )
        # D4-07 / R24：市值加权所需 total_mv 必须取信号日（T）快照（screening_data 的
        # daily_indicators 分量），不得使用执行日（T+1）收盘后市值。信号未自带时在此补齐。
        if position_sizing == "market_cap_weight":
            normalized = self._attach_signal_date_total_mv(normalized, context)
        return normalized

    @staticmethod
    def _attach_signal_date_total_mv(signal_df: pl.DataFrame, context: StrategyContext) -> pl.DataFrame:
        """从信号日 screening_data 快照按 ts_code 补齐 total_mv（D4-07）。

        screening_data 由 data_provider 以 ``signal_date`` 为口径构建（daily_indicators
        as-of T），属时点正确数据。仅补齐缺失值，不覆盖策略自身已给出的非空 total_mv；
        无法补齐时保留 null，由 sizer 降级并显式披露（R21），不使用执行日行情冒充。

        005-D05-09 / R21：``total_mv`` 的 NaN / ±inf 一并视为缺失（见
        :func:`_finite_total_mv_expr`）——非有限值既不是有效市值，也不得原样透传给 sizer。
        """
        if signal_df.is_empty():
            return signal_df

        # 005-D05-09：信号侧自带 total_mv 先规范化。即便下方因无快照可补而提前返回，
        # 也不得把 ±inf 原样透传给 sizer。
        if "total_mv" in signal_df.columns:
            signal_df = signal_df.with_columns(_finite_total_mv_expr().alias("total_mv"))

        screening = context.get("screening_data")
        if screening is None or bool(getattr(screening, "empty", True)):
            return signal_df
        if "ts_code" not in screening.columns or "total_mv" not in screening.columns:
            return signal_df

        snapshot = (
            pl.from_pandas(screening[["ts_code", "total_mv"]])
            .with_columns(_finite_total_mv_expr().alias("total_mv"))
            .unique(subset=["ts_code"])
        )
        if "total_mv" in signal_df.columns:
            # 策略已输出 total_mv：仅用信号日快照补齐缺失（null），不覆盖非空值。
            merged = signal_df.join(snapshot.rename({"total_mv": "_snapshot_total_mv"}), on="ts_code", how="left")
            return merged.with_columns(
                pl.coalesce([pl.col("total_mv"), pl.col("_snapshot_total_mv")]).alias("total_mv")
            ).drop("_snapshot_total_mv")
        return signal_df.join(snapshot, on="ts_code", how="left")

    @staticmethod
    def _collect_required_data_failure(strategy: BaseStrategy, context: StrategyContext) -> str | None:
        """D12-001：从 provider 的逐表失败身份中筛出「本策略必需」的失败。

        仅当失败表属于策略声明依赖（``required_context_keys`` / ``required_tables``，
        或基本面策略的 ``requires_fundamental_coverage``）时才升级为显式错误；
        策略未声明的可选表失败只由 provider 记为降级告警，不阻断当日信号。
        """
        diagnostics = context.get("_diagnostics") or {}
        table_map = getattr(strategy, "CONTEXT_KEY_TABLE_MAP", {}) or {}
        required_keys = tuple(getattr(strategy, "required_context_keys", ()) or ())
        required_tables = tuple(getattr(strategy, "required_tables", ()) or ())
        requires_fundamental = bool(getattr(strategy, "requires_fundamental_coverage", False))

        def _is_required(key: str) -> bool:
            if key in required_keys:
                return True
            table = table_map.get(key)
            if table is not None and table in required_tables:
                return True
            return key == "fundamental_screening_data" and requires_fundamental

        def _describe(key: str, error: str) -> str:
            return f"{key} ({table_map.get(key) or 'unknown table'}): {error}"

        for key, error in (diagnostics.get("required_failures") or {}).items():
            if _is_required(key):
                return _describe(key, str(error))

        for key, status in (diagnostics.get("table_status") or {}).items():
            if isinstance(status, dict) and status.get("failed") and _is_required(key):
                return _describe(key, str(status.get("error") or "fetch failed"))
        return None

    @staticmethod
    def _empty_result_missing_reason(context: StrategyContext, result_df) -> str | None:
        """空结果是否由必需数据缺失导致（而非合法「无匹配」）。

        仅认 ``_empty_reason == "fundamental_data_missing"``（PolarsBase 覆盖率守卫与
        空表守卫的既有原因通道）；``no_match`` 等正常空结果保持原样。
        """
        if result_df is None:
            is_empty = True
        elif isinstance(result_df, pl.DataFrame):
            is_empty = result_df.is_empty()
        else:
            is_empty = bool(getattr(result_df, "empty", False))
        if not is_empty:
            return None
        reason = context.get("_empty_reason")
        return reason if reason == "fundamental_data_missing" else None

    def _normalize_signal_output(
        self,
        result_df,
        signal_date: date,
        execution_date: date,
    ) -> pl.DataFrame:
        """
        规范化策略输出为标准信号 schema。

        标准信号输出 schema：
        - signal_date: date
        - execution_date: date
        - ts_code: str
        - score: float | None
        - rank: int
        - reason: str | None
        """
        if result_df is None or (hasattr(result_df, "empty") and result_df.empty):
            return pl.DataFrame()

        if isinstance(result_df, pd.DataFrame):
            if "ts_code" not in result_df.columns:
                logger.warning("[BacktestAdapter] Strategy result missing 'ts_code' column, returning empty DataFrame")
                return pl.DataFrame()

            df = pl.from_pandas(result_df)
        elif isinstance(result_df, pl.DataFrame):
            df = result_df
            if "ts_code" not in df.columns:
                logger.warning("[BacktestAdapter] Strategy result missing 'ts_code' column, returning empty DataFrame")
                return pl.DataFrame()
        else:
            logger.warning(
                "[BacktestAdapter] Strategy returned unexpected type: %s, returning empty DataFrame",
                type(result_df),
            )
            return pl.DataFrame()

        num_rows = len(df)

        # M10-001/M10-002 修复：统一 signal_rank 语义为 "rank 大 = 信号强"。
        # 若存在 score 列，按 score 降序排序后赋 rank，消除"策略返回 DataFrame 已排序"的隐式假设。
        score_col_name = None
        for score_name in ["score", "signal_score", "rank_score", "ai_score"]:
            if score_name in df.columns:
                score_col_name = score_name
                break

        if score_col_name is not None:
            # D1-C2：空分数 = 该股未产出有效信号强度（AI 失败/未评分），不得参与排名。
            # Polars sort 默认 nulls_last=False 会把 null 顶到最强位，必须显式 nulls_last=True；
            # 同时直接剔除空分行，避免"最弱信号"仍被建仓。
            # 005-D05-02 / R21：必须先统一转 Float64 并剔除「非有限值」，NULL 过滤不足以拦截。
            #   - Polars 中 NaN 满足 is_not_null()，且 sort(descending=True) 把 NaN 排在所有
            #     数值（含 +inf）之前 → 未产出有效打分的标的会拿到最大 signal_rank
            #     （rank 大 = 信号强）被优先建仓，并在 RankWeightedSizer 中获最大权重，
            #     等同把「无信息」伪装成「最强信号」；±inf 同理（+inf 伪造最强、-inf 占用名额）。
            #   - 「值不可解析」与「类型不可转换」是两件事：strict=False 只把不可解析的值转为
            #     null（如 "abc"），不放宽类型不可转换——Categorical / Enum 直接 cast Float64 会抛
            #     ComputeError（cannot cast categorical types to Float64），使该日整日信号失败。
            #     故非数值且非 Boolean 的列先经 Utf8 中转再解析数值（pandas 的 category 列经
            #     pl.from_pandas 会保留为 Categorical）；数字字符串按数值参与排序，不再按字典序。
            #   - Boolean 可直接无损数值化（True→1.0 / False→0.0），不经 Utf8 中转，否则
            #     "true"/"false" 无法解析为数值会全被剔除（不必要的信号丢失）。
            #   - nulls_last=True 保留为二次防护（本步已保证无 null）。
            # 注：ts_code 去重与 total_mv 有限性处理由 005-D05-09 承接，不在本步范围。
            score_dtype = df.schema[score_col_name]
            score_numeric_expr = (
                pl.col(score_col_name).cast(pl.Utf8, strict=False).cast(pl.Float64, strict=False)
                if not score_dtype.is_numeric() and score_dtype != pl.Boolean
                else pl.col(score_col_name).cast(pl.Float64, strict=False)
            )
            df = (
                df.with_columns(score_numeric_expr)
                .filter(pl.col(score_col_name).is_not_null() & pl.col(score_col_name).is_finite())
                .sort(score_col_name, descending=True, nulls_last=True)
            )
            num_rows = len(df)
            if num_rows == 0:
                return pl.DataFrame()

        # 005-D05-09：策略输出可能含重复 ts_code（多因子并行 / 多来源合并 / join 未收敛），
        # 同一标的会占据多个持仓槽位（挤掉其它候选）。下游三重失真：
        #   ① portfolio 以 ts_code 为键做字典推导，弱信号行覆写强信号行的权重；
        #   ② engine 的 ic_sample_sizes 按行计数，重复行使同期 IC 样本量虚增；
        #   ③ head(max_position_count) 截取时同一标的重复占位。
        # 去重时机须在「剔除非有限分数 + 按分数降序排序」之后：keep="first" 才是最强信号
        # （无打分列时保留策略自身顺序的首行）；maintain_order=True 保住既有顺序，使下方
        # rank（rank 大 = 信号强）语义不变。
        # 005-D05-09（R2）：去重会静默改变候选集，策略侧重复输出的数据质量缺陷必须可观测
        # ——记录丢弃条数与前 5 个 ts_code（仅日志，不改变去重结果与排序）。
        rows_before_dedupe = df.height
        deduped = df.unique(subset=["ts_code"], keep="first", maintain_order=True)
        dropped_rows = rows_before_dedupe - deduped.height
        if dropped_rows > 0:
            dup_codes = df.filter(pl.col("ts_code").is_duplicated()).get_column("ts_code").unique(maintain_order=True)
            logger.warning(
                "[BacktestAdapter] Dropped %d duplicate signal row(s) across %d ts_code(s), keep strongest/first: %s",
                dropped_rows,
                dup_codes.len(),
                dup_codes.to_list()[:5],
            )
        df = deduped
        num_rows = len(df)

        ts_codes = df["ts_code"].to_list()
        score_col = df[score_col_name].to_list() if score_col_name else None

        # BT-01: has_real_score 指示信号是否来自独立打分。存在打分列时为 True；
        # 否则 score 为 None，signal_rank 仅表达策略自身的排序偏好（如按股息率/ROE/市值排序），
        # 不代表信号强度 —— 此时 IC 应被解读为「排序 IC」而非独立打分的信息系数。
        has_real_score = score_col_name is not None

        reason_col = None
        for reason_name in ["reason", "signal_reason", "note"]:
            if reason_name in df.columns:
                reason_col = df[reason_name].to_list()
                break

        # rank 语义：rank 大 = 信号强（第一行 rank=N 最大，按 score 降序后即最强信号）
        ranks = list(range(num_rows, 0, -1))

        signal_data = {
            "signal_date": [signal_date] * num_rows,
            "execution_date": [execution_date] * num_rows,
            "ts_code": ts_codes,
            "score": score_col if score_col else [None] * num_rows,
            "signal_rank": ranks,
            "has_real_score": [has_real_score] * num_rows,
            "reason": reason_col if reason_col else [None] * num_rows,
        }

        # D1-M2：透传信号日（T）快照的 total_mv，供市值加权 sizer 使用，
        # 避免其回退到执行日(T+1)收盘后才确定的市值（前视）。缺失时不参与。
        if "total_mv" in df.columns:
            signal_data["total_mv"] = df["total_mv"].to_list()

        return pl.DataFrame(signal_data)
