import datetime
import logging
import math
import typing

import numpy as np
import pandas as pd
import polars as pl

from data.constants import SENTIMENT_INDEX_NAMES, SENTIMENT_INDICES
from data.persistence.quality_gate import QualityGateError, QualityTier, require_quality
from strategies.ai_context.common import _finite_float
from strategies.ai_mixin import AIStrategyMixin, PreFetchedContext
from strategies.base_strategy import BaseStrategy, register_strategy
from strategies.utils import StrategyContext, filter_exclude_delisting, filter_exclude_st
from core.i18n import I18n, Message
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.prompt_guard import neutralize_external_text
from utils.qfq import qfq_ratio_expr, qfq_ratio_series, qfq_series_status
from utils.sanitizers import DataSanitizer
from utils.technical_analysis import TechnicalAnalysis
from utils.thread_pool import TaskType, ThreadPoolManager
from utils.time_utils import to_date

logger = logging.getLogger(__name__)

# MAJOR-02: 取数窗口须与过滤门槛 day_count >= rsi_period * 5 保持一致，否则高周期档位
# （rsi_period >= 25，滑块 max=30）恒返回空集。窗口 = max(基线下限, period*5 + 停牌缓冲)。
_RSI_HISTORY_BUFFER_DAYS = 10


#: 行业名称展示上限（申万二级行业名通常远短于此）；外部文本中和后仍限长。
_SECTOR_INDUSTRY_MAX_LEN = 64


def _normalize_industry(value: typing.Any) -> str:
    """将申万行业值归一为展示文本；``None`` / ``NaN`` / 空白串统一为「未知」(D04-08/R21)。"""
    if value is None:
        return "未知"
    try:
        if pd.isna(value):
            return "未知"
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return text or "未知"


def _positive_finite(value: typing.Any) -> float | None:
    """归一为有限正数；缺失 / 非有限（NaN、±inf）/ 非正一律返回 ``None``（R21）。

    支撑位文本以「距离 xx%」呈现，任何非有限或非正的参照价继续参与计算都会输出
    ``+nan%`` / ``+inf%`` 这类把已知不可信伪装成数值的结果，故先收敛为 ``None``
    让调用方走「无有效数据」分支，而非回填 0 等业务上合法的值。
    """
    numeric = _finite_float(value)
    return numeric if numeric is not None and numeric > 0 else None


def _positive_finite_series(series: pd.Series) -> pd.Series:
    """把非有限（NaN、±inf）与 <= 0 的比率置 NaN（R21：不可信比率不得参与缩放）。

    ``Series.where`` 的缺省 ``other`` 即 NaN，故无效行显式缺失，不回退原值或 1.0。
    """
    return series.where(np.isfinite(series) & (series > 0))


def _format_max_vol_support(
    recent_60: pd.DataFrame,
    vol_col: str,
    close_col: str,
    current_qfq_close: float,
) -> str | None:
    """近 60 日最大放量柱支撑文本；无可用量柱时返回 ``None``（不注入该条）。

    D04-06：前导 NaN/非有限量会让数组 ``max()`` 返回 NaN 而静默丢失该支撑（R21 反向：
    存在有效最大量柱却当成「无信息」）。故先 ``dropna`` 再按行标签 ``idxmax`` 定位，
    保证收盘价与最大量柱行索引对齐；参照价经 ``_positive_finite`` 守卫，无效即不注入。
    """
    if len(recent_60) < 5 or vol_col not in recent_60.columns or close_col not in recent_60.columns:
        return None
    vol_series = recent_60[vol_col].dropna()
    if len(vol_series) == 0 or vol_series.max() <= 0:
        return None
    # 行标签 → 位置（同帧内必然命中）；按位置取收盘价可避免索引重复时取到整列。
    peak_pos = int(recent_60.index.get_indexer(pd.Index([vol_series.idxmax()]))[0])
    peak = _positive_finite(recent_60[close_col].iloc[peak_pos])
    if peak is None:
        return None
    dist = (current_qfq_close - peak) / peak * 100
    return f"近60日最大放量柱支撑: {peak:.2f} (距离 {dist:+.2f}%)"


def _qfq_vol_expr() -> pl.Expr:
    """前复权成交量表达式：``qfq_ratio`` 或 ``vol`` 为空/非有限、比率非正时置 null。

    R21 / D04-01：复权因子未知（整组无有效值、基准行无效、前导缺口）时 ``qfq_ratio``
    为 null，此时原始 ``vol`` 同样不是复权口径；回退成未复权量会让量比在「复权不可信」
    的标的上显得正常，与 ``_build_support_context`` 的失败关闭口径不一致。此处显式置
    null，使下游 ``vol_ratio_5d`` 随之为 null，由量比门槛排除该标的。

    ``is_finite()`` 是必要项：Polars 中 ``NaN > 0`` 为 True，仅比较 ``> 0`` 会让 NaN
    比率进入除法，产出 NaN 成交量。

    D04-05（R21）：``vol`` 自身非有限（±inf / NaN）时同样置 null——``inf`` 除有限比率
    仍为 ``inf``，而 Polars 中 ``inf >= 阈值`` 为 True，脏量数据会直接穿透下游量比门槛。
    """
    ratio = pl.col("qfq_ratio")
    vol = pl.col("vol").cast(pl.Float64)
    return (
        pl.when(ratio.is_finite() & (ratio > 0) & vol.is_finite())
        .then(vol / ratio)
        .otherwise(pl.lit(None, dtype=pl.Float64))
        .alias("qfq_vol")
    )


def _compute_rsi_filter(
    history_pdf: pd.DataFrame,
    snapshot_df: pd.DataFrame,
    end_date_obj: datetime.date,
    rsi_period: int,
    rsi_threshold: float,
    vol_ratio_threshold: float,
    *,
    diagnostics: dict | None = None,
) -> pd.DataFrame:
    """Synchronous CPU-only RSI filter pipeline.

    Runs inside ThreadPoolManager CPU pool to avoid blocking the Flet event loop (R16).
    Combines pl.from_pandas / lazy graph build / collect / to_pandas / merge / sort_values
    into a single offloaded callable.

    ``diagnostics``（可选）用于空集归因：结果为空时写入 ``max_day_count``（窗口内各标的
    复权口径可用 K 线根数上限，口径见 ``day_count`` 列），供调用方判断 day_count 门槛是否
    单独把候选池砍到 0（MAJOR-02）。
    """
    history_pdf = history_pdf.copy()

    # D04-10 / R21：缺复权因子列即无复权证据，与 _build_support_context 同口径失败关闭；
    # 不得回退未复权 close/vol 计算 RSI/量比（除权跳空会被误判为极端超跌）。
    if "adj_factor" not in history_pdf.columns:
        logger.warning("[OversoldStrategy] RSI filter skipped: adj_factor column missing, qfq status unknown")
        return pd.DataFrame()

    for col in history_pdf.select_dtypes(include=["Int64"]).columns:
        history_pdf[col] = history_pdf[col].astype("float64")

    df = pl.from_pandas(history_pdf)

    # CRITICAL: Must sort chronologically BEFORE any window operations like .last()
    # because the underlying SQL query (get_daily_quotes) does not guarantee ORDER BY.
    df_lazy = df.lazy().sort(["ts_code", "trade_date"])

    if df["trade_date"].dtype == pl.Date:
        end_date_value = end_date_obj
    elif df["trade_date"].dtype == pl.Datetime:
        end_date_value = datetime.datetime.combine(end_date_obj, datetime.time())
    else:
        end_date_value = end_date_obj.strftime("%Y%m%d")

    # Calculate QFQ Close (前复权收盘价)
    # UIR-X01-105：复权因子未知（全空 / 基准为 0）时 qfq_ratio 为 null → qfq_close 为 null
    # → RSI 无法计算 → 下方 R21 过滤显式排除该标的（不再用未复权价算出「看似正常」的 RSI）。
    qfq_ratio = qfq_ratio_expr("adj_factor", "ts_code")
    qfq_close_expr = (pl.col("close") * pl.col("qfq_ratio")).alias("qfq_close")
    df_lazy = df_lazy.with_columns([qfq_ratio]).with_columns([qfq_close_expr, _qfq_vol_expr()])

    # Calculate Dynamic RSI
    rsi_col_name = f"rsi_{rsi_period}"
    rsi_expr = TechnicalAnalysis.get_rsi_expr(
        col_name="qfq_close",
        period=rsi_period,
        alias=rsi_col_name,
    )
    # D2-m1: 分母用前 5 日均量（shift(1) 排除当日），与回测引擎
    # _compute_avg_daily_volume 的 shift(1) 口径一致；避免当日量混入分母
    # 压缩量比动态范围（真实放量 3 倍此前仅算约 1.9）。
    #
    # D04-05（R21）：① ``min_samples=5`` 显式声明「窗口内任一根缺失即整体不可信」——
    # rolling_mean 不会用部分窗口算出看似正常的量比（缺失即 null，由门槛显式排除）；
    # ② 分子与分母都要求 ``is_finite()``：Polars 中 ``inf >= 阈值`` 为 True，
    # 仅比较 ``> 0`` 会让 inf 分母/分子产出 inf 量比并穿透量比门槛。
    prev_5d_avg_vol = pl.col("qfq_vol").shift(1).rolling_mean(5, min_samples=5).over("ts_code")
    vol_ratio_expr = (
        pl.when(prev_5d_avg_vol.is_finite() & (prev_5d_avg_vol > 0) & pl.col("qfq_vol").is_finite())
        .then(pl.col("qfq_vol") / prev_5d_avg_vol)
        .otherwise(None)
        .alias("vol_ratio_5d")
    )

    base_lf = df_lazy.with_columns(
        [
            rsi_expr.over("ts_code"),
            vol_ratio_expr,
            # D04-05（R21）：day_count 必须按**复权口径的可用 K 线根数**计数，不能用未复权
            # ``close.count()``——前导 adj_factor 缺口（``qfq_close`` 为 null）与脏 close
            # （±inf）本就不计入 RSI，若仍按未复权根数计满门槛，会让 EWM 种子未收敛的 RSI
            # 通过 ``day_count >= rsi_period * 5`` 并被当作超跌信号。
            pl.col("qfq_close").cast(pl.Float64).is_finite().sum().over("ts_code").alias("day_count"),
        ],
    ).filter(pl.col("trade_date") == end_date_value)

    result_lf = (
        base_lf
        # SC-05: day_count 门槛从 period*2 提到 period*5——EWM 种子残留权重约 ((1-1/period)^(n-1))，
        # 降到 1% 以下需约 4.6×period 根 K 线，取 period*5 为工程惯例；配合 get_rsi_expr 预热期
        # min_samples=period，消除新上市/次新股 RSI 被首根 K 线主导的系统性偏差。
        .filter(pl.col("day_count") >= rsi_period * 5)
        # R21: 无法计算 RSI 的标的（全平盘导致 0/0、历史不足）RSI 为 null——业务上
        # 既不算超跌也不算中性，显式按缺失排除（不依赖 null 比较被隐式丢弃），
        # 且不得在此填充 50 等业务合法值。
        # D04-05: 同时要求有限——Polars 中 ``-inf < 阈值`` 为 True，非有限 RSI 会绕过阈值判断。
        .filter(pl.col(rsi_col_name).is_not_null() & pl.col(rsi_col_name).is_finite())
        .filter(pl.col(rsi_col_name) < rsi_threshold)
        # D04-05（R21）：量比缺失或非有限即「量能不可信」，显式排除（不依赖 null 比较被丢弃，
        # 也不让 ``inf >= 阈值`` 放行）；同样不得填 1.0 等业务合法值伪装成「量能平稳」。
        .filter(pl.col("vol_ratio_5d").is_not_null() & pl.col("vol_ratio_5d").is_finite())
        .filter(pl.col("vol_ratio_5d") >= float(vol_ratio_threshold))
    )

    result_df = result_lf.collect()

    if result_df.height == 0:
        if diagnostics is not None:
            # MAJOR-02: 空集归因——窗口内各标的实际 K 线根数上限，供调用方区分
            # 「历史长度不足」与「RSI/量比不满足」两类空集（后者不应误报历史不足）。
            diagnostics["max_day_count"] = base_lf.select(pl.col("day_count").max()).collect().item()
        return pd.DataFrame()

    # Join with snapshot
    rsi_pdf = result_df.select(["ts_code", rsi_col_name, "vol_ratio_5d"]).to_pandas()
    final_df = pd.merge(snapshot_df, rsi_pdf, on="ts_code", how="inner")

    # Sort by RSI ascending (most oversold first)
    return final_df.sort_values(rsi_col_name, ascending=True)


@register_strategy("oversold")
class OversoldStrategy(BaseStrategy, AIStrategyMixin):
    """
    RSI Oversold Rebound Strategy (AI-Enhanced)

    Level 1 (Math):  Filter stocks with RSI(N) < threshold (both configurable via UI).
    Level 2 (AI):    Parallel AI analysis on top candidates to distinguish
                     "golden pit" rebounds from "falling knife" traps.
    """

    required_context_keys: tuple[str, ...] = ("screening_data",)
    required_tables: tuple[str, ...] = ("daily_quotes",)

    # SC-01: 基类统一排除 ST/风险警示股（非 Polars 路径，见 _math_filter）。
    # context["exclude_st"] 可运行时覆盖（UI 开关），缺省回退本类属性。
    exclude_st: bool = True

    @property
    def required_history_days(self):
        return 120

    def __init__(self):
        super().__init__("strategy_oversold_name", "strategy_oversold_desc")

        self.register_context_builder("turnover", self._build_turnover_context)
        self.register_context_builder("sector", self._build_sector_context)
        self.register_context_builder("market", self._build_market_context)
        self.register_context_builder("support", self._build_support_context)

    def should_include_global_context(self) -> bool:
        """超跌反弹优先关注个股自身修复信号，避免被美股噪音干扰。"""
        return False

    def should_include_learning_context(self) -> bool:
        """超跌反弹避免注入 few-shot 复盘样例，降低命令式偏置。"""
        return False

    # ============================================================
    # Dynamic Parameters — exposed to UI as a slider
    # ============================================================
    def get_parameters(self):
        return [
            {
                "name": "rsi_period",
                "label_key": "param_rsi_period",
                "type": "slider",
                "group": "core_signal",
                "min": 2,
                "max": 30,
                "default": 14,
                "step": 1,
            },
            {
                "name": "rsi_threshold",
                "label_key": "param_rsi_threshold_oversold",
                "type": "slider",
                "group": "core_signal",
                # SC-07: RSI 取值域为 [0, 100]，阈值 0 使「RSI < 0」恒假（必然空集），
                # 下限改 1 移除无解取值点。
                "min": 1,
                "max": 100,
                "default": 30,
                "step": 1,
            },
            {
                "name": "vol_ratio_threshold",
                "label_key": "param_vol_ratio_threshold",
                "type": "slider",
                "group": "volume_confirm",
                "min": 0.8,
                "max": 3.0,
                "default": 1.7,
                "step": 0.1,
            },
        ]

    def get_dynamic_description(self, current_params: dict) -> Message:
        """Return description Message matching current slider params.

        Returns ``Message("strategy_oversold_dynamic_desc", {"period": period, "threshold": threshold})``
        so View renders via ``I18n.get(msg.key, **msg.params)`` (CLAUDE.md §3.2: VM 不感知 locale).
        """
        period = current_params.get("rsi_period", 14)
        threshold = current_params.get("rsi_threshold", 30)
        return Message(
            "strategy_oversold_dynamic_desc",
            {"period": period, "threshold": threshold},
        )

    def _sort_for_ai(self, df: pd.DataFrame) -> pd.DataFrame:
        if df.empty:
            return df
        rsi_col = None
        for c in df.columns:
            if c.startswith("rsi_"):
                rsi_col = c
                break
        sort_cols = []
        if rsi_col:
            sort_cols.append((rsi_col, True))
        if "amount" in df.columns:
            sort_cols.append(("amount", False))
        elif "vol" in df.columns:
            sort_cols.append(("vol", False))
        if "total_mv" in df.columns:
            sort_cols.append(("total_mv", False))
        if not sort_cols:
            return df
        return df.sort_values(
            [c for c, _ in sort_cols],
            ascending=[a for _, a in sort_cols],
        )

    # ============================================================
    # AI Context Hook — tells the LLM WHY this stock was selected
    # ============================================================
    def get_ai_context(self, row: dict) -> str:
        period = row.get("_rsi_period", 14)
        rsi = row.get(f"rsi_{period}", "N/A")
        threshold = row.get("_rsi_threshold", 30)
        vol_ratio_threshold = row.get("_vol_ratio_threshold", 1.7)
        rsi_feature = row.get("_rsi_feature_text", "")

        context_parts = [
            "该股票由 RSI 超跌反弹策略筛选。",
            (f"当前策略参数: RSI周期={period}, 超卖阈值={threshold}, 量能判定阈值={vol_ratio_threshold}"),
            f"当前 RSI({period}) = {rsi}（阈值 < {threshold}），表明处于极端超卖状态。",
        ]

        if rsi_feature and "暂不解读" not in rsi_feature and "历史数据不足" not in rsi_feature:
            context_parts.append(f"{I18n.get('ai_pattern_feedback')}{rsi_feature}")

        context_parts.append("请评估：这是「黄金坑」反弹机会（如恐慌急跌/钝化），还是基本面恶化导致的「无底洞」下跌？")

        return "\n".join(context_parts)

    # ============================================================
    # Main Filter Logic
    # ============================================================
    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE)
    @require_quality(QualityTier.SILVER, require_continuous_window=True)
    async def filter(self, context: StrategyContext):
        """
        Two-phase filtering:
        Phase 1: RSI math filter (Polars) → top N oversold candidates
        Phase 2: AI analysis (via Mixin) → scored and ranked results
        """
        # D04-09 / R21: 入口统一初始化执行上下文通道（与 PolarsBaseStrategy / NorthboundFlowStrategy
        # 同源）。干净运行（确实无告警）时上层必须读到 []（=「已记录且无告警」）而非缺失的
        # None——后者落库为 SQL NULL，历史回看被渲染成「未记录执行上下文」，把「确实无告警」
        # 伪装成「未记录」；同时避免复用同一 context 运行多个策略时残留上一策略的原因与告警。
        context["_empty_reason"] = "no_match"
        context["warnings"] = []

        dep_result = self.check_dependencies(context)
        # unready / degraded 两条路径都必须留下依赖状态证据，否则上层无法区分
        # 「依赖缺失导致的空结果」与「无匹配」。
        context["_dependency_status"] = dep_result
        if dep_result["status"] == "unready":
            logger.warning(
                "[Strategy] %s: dependencies unready, missing_keys=%s, missing_tables=%s",
                self.name,
                dep_result["missing_keys"],
                dep_result["missing_tables"],
            )
            return pd.DataFrame()
        elif dep_result["status"] == "degraded":
            logger.info(
                "[Strategy] %s: running in degraded mode, empty_keys=%s",
                self.name,
                dep_result["empty_keys"],
            )

        # --- Read dynamic params from UI (with fallback) ---
        params = context.get("params", {})
        rsi_period = params.get("rsi_period", 14)
        rsi_threshold = params.get("rsi_threshold", 30)
        vol_ratio_threshold = params.get("vol_ratio_threshold", 1.7)

        # --- Phase 1: Math Filter ---
        candidates = await self._math_filter(context, rsi_period, rsi_threshold, vol_ratio_threshold)

        if candidates is None or candidates.empty:
            return pd.DataFrame()

        # Inject thresholds into each row so get_ai_context() can use them
        candidates["_rsi_period"] = rsi_period
        candidates["_rsi_threshold"] = rsi_threshold
        candidates["_vol_ratio_threshold"] = vol_ratio_threshold

        logger.info(
            "[OversoldStrategy] Phase 1 complete: %s candidates (RSI < %s)",
            len(candidates),
            rsi_threshold,
        )

        # --- Phase 2: AI Analysis (via Mixin) ---
        candidates = self._sort_for_ai(candidates)
        return await self.run_ai_analysis(candidates, context)  # type: ignore[arg-type]

    async def _math_filter(
        self,
        context: StrategyContext,
        rsi_period: int,
        rsi_threshold: float,
        vol_ratio_threshold: float,
    ):
        """
        Phase 1: Pure mathematical RSI filtering using Polars.
        Returns a Pandas DataFrame of candidates sorted by RSI ascending.
        """
        snapshot_df = context.get("screening_data")
        dp = context.get("data_processor")

        if snapshot_df is None or snapshot_df.empty:
            logger.warning("[OversoldStrategy] No snapshot data available.")
            return pd.DataFrame()

        # SC-01: 与 PolarsBaseStrategy 一致，从筛选数据统一排除 ST/风险警示股。
        snapshot_df, excluded_st = filter_exclude_st(snapshot_df, context, self.exclude_st)
        if excluded_st:
            context.setdefault("warnings", []).append(Message("strategy_excluded_st", {"count": excluded_st}))

        # G1（review09-24-dim01-major01）: 与 PolarsBaseStrategy._apply_exclude_delisting 同源，
        # 无条件排除退市整理期股票（正确性问题，无 UI 开关）；排除数由助手经 warnings 通道上报。
        snapshot_df, _ = filter_exclude_delisting(snapshot_df, context)

        if dp is None:
            logger.error("[OversoldStrategy] DataProcessor not found in context.")
            return pd.DataFrame()

        context_trade_date = context.get("trade_date")
        if context_trade_date:
            # D04-10: 统一归一为 datetime.date——datetime.datetime 是 date 子类且可能带时间部分，
            # 直接透传后与 pl.Date 列比较会静默返回 0 行；解析失败按 R21 失败关闭。
            try:
                end_date_obj = to_date(context_trade_date)
            except ValueError:
                logger.warning("[OversoldStrategy] Cannot parse trade_date: %s", context_trade_date)
                return pd.DataFrame()
        else:
            end_date_obj = await dp.trade_calendar.get_latest_trade_date()
        if not end_date_obj:
            logger.warning(
                "[OversoldStrategy] No trade date found. Is the calendar service initialized?",
            )
            return pd.DataFrame()

        # Use trading days instead of calendar days for accurate RSI calculation.
        # MAJOR-02: 窗口随 rsi_period 驱动，保证 day_count 门槛（rsi_period * 5）对滑块
        # 全档位（max=30 → 150）都可满足；缓冲吸收个股停牌缺 bar。基线下限取
        # required_history_days（避免与属性定义两处独立演进而失去一致性约束）。
        window_days = max(self.required_history_days, rsi_period * 5 + _RSI_HISTORY_BUFFER_DAYS)
        start_date_obj = await dp.trade_calendar.get_start_date_by_trade_days(end_date_obj, window_days)
        if not start_date_obj:
            logger.warning(
                "[OversoldStrategy] Failed to get start date by trade days, falling back to calendar days.",
            )
            # Fallback: 交易日 → 日历日（原 120 → 200 日，含周末/节假日缓冲），随窗口线性放大
            start_date_obj = end_date_obj - datetime.timedelta(days=window_days * 5 // 3)
            context.setdefault("_metadata", {})["calendar_fallback"] = True

        logger.info(
            "[OversoldStrategy] Fetching history %s → %s for RSI calculation...",
            start_date_obj,
            end_date_obj,
        )

        try:
            valid_codes = snapshot_df["ts_code"].tolist()
            history_pdf = await dp.cache.quote_dao.get_daily_quotes(
                start_date=start_date_obj,
                end_date=end_date_obj,
                ts_code_list=valid_codes,
                suppress_errors=False,
            )

            if history_pdf is None or history_pdf.empty:
                logger.warning("[OversoldStrategy] No historical data found.")
                return pd.DataFrame()

            # Offload CPU-intensive Polars pipeline (from_pandas + lazy graph + collect +
            # to_pandas + merge + sort_values) to the CPU thread pool as a single sync
            # callable to avoid blocking the Flet event loop (R16).
            diagnostics: dict = {}
            final_df = await ThreadPoolManager().run_async(
                TaskType.CPU,
                _compute_rsi_filter,
                history_pdf,
                snapshot_df,
                end_date_obj,
                rsi_period,
                rsi_threshold,
                vol_ratio_threshold,
                diagnostics=diagnostics,
            )

            if final_df.empty:
                # MAJOR-02: day_count 门槛把候选池砍到 0 时给出明确归因，
                # 避免与「市场确实无超跌股」不可区分（R21：不得静默伪装）。
                max_day_count = diagnostics.get("max_day_count")
                if max_day_count is not None and max_day_count < rsi_period * 5:
                    context.setdefault("warnings", []).append(
                        Message(
                            "strategy_oversold_insufficient_history",
                            {
                                "period": rsi_period,
                                "required": rsi_period * 5,
                                "max": int(max_day_count),
                            },
                        )
                    )
                logger.info("[OversoldStrategy] No stocks found matching RSI criteria.")
                return pd.DataFrame()

            return final_df

        except QualityGateError:
            raise
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出数学过滤异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.error(
                "[OversoldStrategy] Error during execution: %s",
                e,
                exc_info=True,
            )
            raise RuntimeError(f"Strategy internal error: {DataSanitizer.sanitize_error(e)}") from e

    # ============================================================
    # Context Builders — Strategy-specific enhancements
    # ============================================================

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _prefetch_strategy_specific(
        self, candidates_df: pd.DataFrame, context: dict, prefetched: PreFetchedContext
    ) -> PreFetchedContext:
        """
        预取超跌反弹策略特定的数据：
        1. 换手率指标数据 (daily_indicators)
        2. 行业统计
        3. 大盘指数数据
        """
        dp = context.get("data_processor")
        if dp is None:
            return prefetched

        ts_codes = candidates_df["ts_code"].tolist() if not candidates_df.empty else []

        try:
            if hasattr(dp.cache, "get_daily_indicators_bulk"):
                end_date = prefetched.trade_date
                if end_date:
                    start_date = await dp.trade_calendar.get_start_date_by_trade_days(end_date, 30)
                    if not start_date:
                        # Fallback: 30 trading days ≈ 50 calendar days (conservative buffer for holidays/weekends)
                        # D04-03: end_date 恒为 YYYYMMDD 字符串，须先归一为 date 再减日历日；
                        # 解析失败时 to_date 抛 ValueError，由外层 except 记录 warning（不静默吞没）。
                        start_date = to_date(end_date) - datetime.timedelta(days=50)
                        context.setdefault("_metadata", {})["calendar_fallback"] = True
                    prefetched.indicators = await dp.cache.get_daily_indicators_bulk(
                        ts_code_list=ts_codes,
                        start_date=start_date,
                        end_date=end_date,
                    )
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出策略预取异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.warning("[OversoldStrategy] Failed to prefetch indicators: %s", DataSanitizer.sanitize_error(e))

        try:
            screening_data = context.get("screening_data")
            if screening_data is not None and not screening_data.empty:
                prefetched.sector_stats = self._compute_sector_stats(screening_data)
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出策略预取异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.warning("[OversoldStrategy] Failed to compute sector stats: %s", DataSanitizer.sanitize_error(e))

        try:
            if hasattr(dp.cache, "get_index_daily_range"):
                trade_date = prefetched.trade_date
                if trade_date:
                    start_date = await dp.trade_calendar.get_start_date_by_trade_days(trade_date, 30)
                    if not start_date:
                        # Fallback: 30 trading days ≈ 50 calendar days (conservative buffer for holidays/weekends)
                        # D04-03: 同换手率分支，trade_date 恒为 YYYYMMDD 字符串，须先归一为 date。
                        start_date = to_date(trade_date) - datetime.timedelta(days=50)
                        context.setdefault("_metadata", {})["calendar_fallback"] = True

                    indices = SENTIMENT_INDICES
                    idx_df = await dp.cache.get_index_daily_range(
                        ts_code_list=list(indices),
                        start_date=start_date,
                        end_date=trade_date,
                    )

                    if idx_df is not None and not idx_df.empty:
                        market_context = {}
                        for idx_code in indices:
                            idx_data = idx_df[idx_df["ts_code"] == idx_code].copy()
                            if idx_data.empty:
                                continue

                            idx_data = idx_data.sort_values("trade_date", ascending=True)

                            # 日期口径统一为 date：prefetched.trade_date 经 _normalize_trade_date_for_cache
                            # 恒为 YYYYMMDD 字符串，与其 str/datetime.date 归一后与 index_daily 的
                            # date 列比较（DAO 边界按 DAT-26 返回 datetime.date）。旧逻辑用
                            # strftime 比较，与 date 列恒假，靠 tail(1) 取区间末行兜底掩盖——
                            # 区间端点变化或当天缺行时会写入错误日期的大盘行情。
                            target_date = to_date(trade_date)
                            current_row = idx_data[idx_data["trade_date"] == target_date]
                            if current_row.empty:
                                logger.warning(
                                    "[OversoldStrategy] Index %s has no quote on %s; market context skipped",
                                    idx_code,
                                    target_date,
                                )
                                continue

                            pct_chg = current_row["pct_chg"].iloc[0] if "pct_chg" in current_row.columns else None

                            ma20 = None
                            trend = "未知"
                            if len(idx_data) >= 20 and "close" in idx_data.columns:
                                ma20 = idx_data["close"].tail(20).mean()
                                current_close = current_row["close"].iloc[0] if "close" in current_row.columns else 0
                                if ma20 and current_close:
                                    if current_close > ma20 * 1.02:
                                        trend = "多头趋势"
                                    elif current_close < ma20 * 0.98:
                                        trend = "空头趋势"
                                    else:
                                        trend = "震荡整理"

                            market_context[idx_code] = {
                                # D04-08(R21)：缺失/非有限涨跌幅保留 None，渲染阶段输出 N/A，
                                # 不回填 0（否则伪装成「平盘」）。
                                "pct_chg": _finite_float(pct_chg),
                                "ma20": ma20,
                                "trend": trend,
                            }
                        prefetched.market_context = market_context
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出策略预取异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.warning("[OversoldStrategy] Failed to prefetch market data: %s", DataSanitizer.sanitize_error(e))

        return prefetched

    def _compute_sector_stats(self, screening_data: pd.DataFrame) -> dict:
        """
        计算各行业的涨跌统计。
        """
        # R24 证据锚点：industry_sw_l2 由 ScreenerDao._SCREENING_SQL_TEMPLATE /
        # _SCREENING_SQL_RANGE_TEMPLATE 的 LATERAL join 输出，取数条件为
        # sw_industry_member.in_date <= as_of AND (out_date IS NULL OR out_date > as_of)，
        # as_of 分别是 $5（单日模板恒等于 trade_date）与 cal.cal_date（区间模板逐交易日），
        # 故该列本身即「被决策交易日的截面」，不是「今天所知」的当前快照。
        # screening_data 亦只由 DataProcessor.prepare_screening_context 与
        # BacktestDataProvider._build_historical_screening_context 经该查询产出。
        if "industry_sw_l2" not in screening_data.columns or "pct_chg" not in screening_data.columns:  # noqa: R24 industry_sw_l2 由 screener_dao 的 as-of LATERAL join（in_date/out_date，$5=trade_date）产出，非当前快照
            return {}

        stats = {}
        for industry, group in screening_data.groupby("industry_sw_l2", dropna=False):  # noqa: R24 同源 as-of 截面列：分组仅统计决策日当日行业涨跌，供当日 prompt 上下文，不参与跨期计算
            # D2-m2: groupby 默认 dropna=True 会静默丢弃 industry_sw_l2 为 NULL 的样本
            # （LATERAL join 无申万归属时返回 NULL），使行业计数口径偏小；
            # dropna=False 保留后归入「未知」，计数口径完整。
            if pd.isna(industry):
                industry = "未知"
            stats[industry] = {
                "count": len(group),
                "up_count": (group["pct_chg"] > 0).sum(),
                "down_count": (group["pct_chg"] < 0).sum(),
                "avg_pct_chg": group["pct_chg"].mean(),
            }
        return stats

    def _build_turnover_context(self, row: dict, prefetched: PreFetchedContext) -> tuple[str, bool]:
        """
        构建换手率趋势上下文。
        分析换手率变化趋势，判断是缩量下跌还是放量下跌。

        Returns:
            (text, is_valid)：is_valid=False 表示数据不可用/无效，调用方应跳过注入。
        """
        ts_code = row.get("ts_code", "")
        indicators_df = prefetched.indicators

        if indicators_df is None or indicators_df.empty:
            return ("换手率数据: 暂不可用", False)

        stock_indicators = indicators_df[indicators_df["ts_code"] == ts_code]
        if stock_indicators.empty:
            return ("换手率数据: 当日无记录", False)

        parts = []
        turnover_col = "turnover_rate"

        if turnover_col in stock_indicators.columns:
            sorted_df = stock_indicators.sort_values("trade_date", ascending=False)  # type: ignore[union-attr]
            recent_5 = sorted_df.head(5)
            recent_20 = sorted_df.head(20)

            if len(recent_5) >= 3:
                current_turnover = recent_5[turnover_col].iloc[0]
                avg_5d = recent_5[turnover_col].mean()
                avg_20d = recent_20[turnover_col].mean() if len(recent_20) >= 20 else None

                if pd.isna(current_turnover) or pd.isna(avg_5d):  # type: ignore[union-attr]
                    return ("换手率数据: 包含无效值", False)

                parts.append(f"当前换手率: {current_turnover:.2f}%")
                parts.append(f"5日均值: {avg_5d:.2f}%")

                if avg_20d is not None and not pd.isna(avg_20d):  # type: ignore[union-attr]
                    parts.append(f"20日均值: {avg_20d:.2f}%")
                    ratio_5_20 = avg_5d / avg_20d if avg_20d > 0 else 1
                    if ratio_5_20 < 0.7:
                        parts.append("趋势: 持续缩量 (5日均值低于20日均值的70%)")
                    elif ratio_5_20 > 1.3:
                        parts.append("趋势: 近期放量 (5日均值高于20日均值的130%)")

                if current_turnover < avg_5d * 0.7:
                    parts.append("当日: 缩量下跌 (换手率低于5日均值的70%)")
                elif current_turnover > avg_5d * 1.3:
                    parts.append("当日: 放量下跌 (换手率高于5日均值的130%)")
                else:
                    parts.append("当日: 换手率相对平稳")

        if parts:
            return ("\n".join(parts), True)
        return ("换手率数据: 无有效数据", False)

    def _build_sector_context(self, row: dict, prefetched: PreFetchedContext) -> tuple[str, bool]:
        """
        构建行业统计上下文。
        显示同行业其他股票的涨跌分布。

        Returns:
            (text, is_valid)：始终返回 is_valid=True，因为即使无数据也展示行业信息。
        """
        sector_stats = prefetched.sector_stats
        # D04-08(R21)：None/NaN/空白串统一归一为「未知」，避免输出 "行业统计: nan"。
        industry = _normalize_industry(row.get("industry_sw_l2"))  # noqa: R24 同一 as-of 截面列：此处只读决策日当行行业名注入 prompt，与 _compute_sector_stats 的同日键匹配
        # SEC-001 / D04-04：industry_sw_l2 为外部行业分类文本，会拼入 Prompt 最高权重的
        # <strategy_context>；展示前按外部文本中和（查找仍用未中和原值匹配 sector_stats 键）。
        industry_display = neutralize_external_text(industry, max_len=_SECTOR_INDUSTRY_MAX_LEN)

        if not sector_stats or industry not in sector_stats:
            return (f"行业统计: {industry_display} (暂无数据)", True)

        stats = sector_stats[industry]
        parts = [f"行业: {industry_display}"]
        parts.append(f"行业内股票数: {stats.get('count', 0)}")
        parts.append(f"上涨家数: {stats.get('up_count', 0)}")
        parts.append(f"下跌家数: {stats.get('down_count', 0)}")
        # D04-08(R21)：平均涨跌幅缺失/非有限保留 None，渲染为 N/A，不回填 0.00%。
        avg_pct = _finite_float(stats.get("avg_pct_chg"))
        parts.append(f"平均涨跌幅: {avg_pct:.2f}%" if avg_pct is not None else "平均涨跌幅: N/A")

        return ("\n".join(parts), True)

    def _build_market_context(self, row: dict, prefetched: PreFetchedContext) -> tuple[str, bool]:
        """
        构建大盘环境上下文。
        显示上证指数、深证成指、创业板指的表现及 MA20 趋势。

        Returns:
            (text, is_valid)：is_valid=False 表示数据不可用，调用方应跳过注入。
        """
        market_context_str = prefetched.market_context_str
        if market_context_str:
            return (market_context_str, True)

        market_data = prefetched.market_context
        if not market_data:
            return ("大盘环境: 数据暂不可用", False)

        index_names = SENTIMENT_INDEX_NAMES

        parts = ["大盘环境"]
        for idx_code, data in market_data.items():
            if not isinstance(data, dict):
                continue

            name = index_names.get(idx_code, idx_code)
            pct_chg = _finite_float(data.get("pct_chg"))
            trend = data.get("trend", "未知")

            if pct_chg is None:
                # D04-08(R21)：涨跌幅缺失/非有限时输出 N/A，不得伪装成「+0.00% (平盘)」。
                parts.append(f"{name}: N/A ({trend})")
                continue
            direction = "上涨" if pct_chg > 0 else "下跌" if pct_chg < 0 else "平盘"
            parts.append(f"{name}: {pct_chg:+.2f}% ({direction}, {trend})")

        return ("\n".join(parts), True)

    def _build_support_context(self, row: dict, prefetched: PreFetchedContext) -> tuple[str, bool]:
        """
        构建多维量化支撑位分析上下文。
        包含：布林带下轨(动态支撑)、VWAC(筹码支撑)、最大放量柱支撑、价值区下沿(结构支撑)。

        P1-18 fix: 使用复权后的价格和成交量进行计算，确保与 _math_filter 中的 RSI 计算口径一致。
        跨除权除息日时，原始 close 会有跳变，导致 VWAC 失真。

        UIR-X01-105 / R21：``qfq_ratio_series`` 的 None 同时表示「未知」与「恒等」，
        消费方必须先用 ``qfq_series_status`` 判定三态：
        - ``unknown``（因子全空 / 基准为 0）→ 复权价不可计算，返回 is_valid=False，
          调用方跳过注入；不得按 1.0 用原始价伪装成复权支撑。
        - ``identity``（因子有效但整段相同）→ 与未复权等价，直接使用原始 close/vol。
        - ``adjusted`` → 按原始 ``qfq_ratio_series`` 缩放。
        列缺失视为 ``unknown``：``get_daily_quotes`` 契约固定返回 adj_factor 列
        （quote_dao.py），缺列即无任何复权证据，按失败关闭处理而不是默认恒等。
        非有限因子（inf/-inf/不可转数值）同样按 unknown 处理，避免把异常因子当有效缩放。

        Returns:
            (text, is_valid)：is_valid=False 表示数据不可用/无效，调用方应跳过注入。
        """
        ts_code = row.get("ts_code", "")
        history_dict = prefetched.history

        if not history_dict or ts_code not in history_dict:
            return ("支撑位分析: 历史数据暂不可用", False)

        history_df = history_dict[ts_code]
        if history_df is None or history_df.empty or len(history_df) < 20:
            return ("支撑位分析: 数据不足", False)

        parts = []
        current_close = row.get("close")

        if current_close is None or current_close <= 0:
            return ("支撑位分析: 当前价格数据无效", False)

        if "trade_date" in history_df.columns:
            history_df = history_df.sort_values("trade_date", ascending=True)

        qfq_close_col = "close"
        qfq_vol_col = "vol"

        if "adj_factor" not in history_df.columns:
            logger.warning(
                "[OversoldStrategy] Support context skipped: adj_factor column missing, qfq status unknown (ts_code=%s)",
                ts_code,
            )
            return ("支撑位分析: 复权因子缺失，无法判定复权口径", False)

        factor = pd.Series(pd.to_numeric(history_df["adj_factor"], errors="coerce"))
        qfq_status = qfq_series_status(factor)
        if qfq_status != "unknown" and not factor.dropna().map(math.isfinite).all():
            # inf/-inf 会让 qfq_series_status 的比较误判为 identity/adjusted，局部收紧为 unknown；
            # 不改变 utils/qfq.py 对其他消费者的既有语义。
            qfq_status = "unknown"

        if qfq_status == "unknown":
            logger.warning(
                "[OversoldStrategy] Support context skipped: qfq factor unknown (ts_code=%s)",
                ts_code,
            )
            return ("支撑位分析: 复权因子未知，无法计算可信支撑", False)

        if qfq_status == "adjusted":
            qfq_ratio = qfq_ratio_series(factor)
            if qfq_ratio is None:
                # status == adjusted 时契约保证非 None；保留兜底以防 utils 语义变更。
                return ("支撑位分析: 复权因子不可用", False)
            qfq_close_col = "qfq_close"
            qfq_vol_col = "qfq_vol"
            history_df = history_df.copy()
            history_df["qfq_close"] = history_df["close"] * qfq_ratio
            # D04-06 / R21：ratio 缺失（前导因子缺口）或非有限/<=0 的行，复权量不可计算 →
            # 显式 NaN；不得把 0 因子替换成 1.0、也不得回退未复权 vol，否则同一标的出现
            # 「价格复权、量未复权」的混合口径，均量与 VWAC 随之失真却看起来正常。
            safe_qfq = _positive_finite_series(qfq_ratio)
            qfq_vol = history_df["vol"].astype("float64") / safe_qfq
            history_df["qfq_vol"] = qfq_vol.where(np.isfinite(qfq_vol))
        # identity：因子有效但整段相同，原始 close/vol 与复权口径等价，保持原始列。

        recent_60 = history_df.tail(60) if len(history_df) >= 60 else history_df

        current_qfq_close = current_close
        if qfq_close_col == "qfq_close" and qfq_close_col in history_df.columns:
            current_qfq_close = history_df[qfq_close_col].iloc[-1] if len(history_df) > 0 else current_close

        # D04-06 / R21：末行复权价缺失 / 非有限 / 非正时，所有「距离」类指标都无参照，继续
        # 计算只会输出「距离 +nan%」——把已知不可信伪装成数值，故整段早退（与末尾无可用
        # 指标同为「无有效数据」语义），不注入任何支撑位。
        current_qfq_close = _positive_finite(current_qfq_close)
        if current_qfq_close is None:
            logger.warning(
                "[OversoldStrategy] Support context skipped: last qfq close not finite (ts_code=%s)",
                ts_code,
            )
            return ("支撑位分析: 无有效数据", False)

        if len(history_df) >= 20:
            close_20 = history_df[qfq_close_col].tail(20)
            ma20 = close_20.mean()
            std20 = close_20.std()
            if pd.notna(ma20) and pd.notna(std20) and std20 > 0:
                boll_lower = ma20 - 2 * std20
                if pd.notna(boll_lower) and boll_lower > 0:
                    dist_boll = (current_qfq_close - boll_lower) / boll_lower * 100
                    parts.append(f"布林下轨(动态支撑): {boll_lower:.2f} (距离 {dist_boll:+.2f}%)")

        if len(recent_60) >= 20 and qfq_vol_col in recent_60.columns and qfq_close_col in recent_60.columns:
            vol_sum = recent_60[qfq_vol_col].sum()
            if vol_sum > 0:
                vwac_60 = (recent_60[qfq_close_col] * recent_60[qfq_vol_col]).sum() / vol_sum
                if pd.notna(vwac_60) and vwac_60 > 0:
                    dist_vwac = (current_qfq_close - vwac_60) / vwac_60 * 100
                    parts.append(f"60日量价均价(VWAC): {vwac_60:.2f} (距离 {dist_vwac:+.2f}%)")

        max_vol_line = _format_max_vol_support(recent_60, qfq_vol_col, qfq_close_col, current_qfq_close)
        if max_vol_line:
            parts.append(max_vol_line)

        if len(history_df) >= 120:
            close_120 = history_df[qfq_close_col].tail(120)
            val_120 = close_120.quantile(0.1)
            if pd.notna(val_120) and val_120 > 0:
                dist_val = (current_qfq_close - val_120) / val_120 * 100
                parts.append(f"120日价值区下沿(前低集群): {val_120:.2f} (距离 {dist_val:+.2f}%)")

        if parts:
            return ("\n".join(parts), True)
        return ("支撑位分析: 无有效数据", False)
