"""回测引擎核心"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from bisect import bisect_right
from collections.abc import Callable
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING

import polars as pl

from utils.log_decorators import PerfThreshold, log_async_operation
from utils.qfq import QFQ_UNKNOWN_COL, qfq_ratio_expr, qfq_unknown_expr
from utils.sanitizers import DataSanitizer
from utils.time_utils import get_now
from core.i18n import Message
from data.domain_services.trade_calendar_service import TradeCalendarService
from data.domain_services.transaction_cost import TransactionCostModel
from strategies.backtest.adapter import BacktestStrategyAdapter
from strategies.backtest.config import BacktestConfig, BacktestResult, BacktestStatus, DataWarning, WarningCategory
from strategies.backtest.data_provider import BacktestDataProvider
from strategies.backtest.metrics import BacktestMetrics
from strategies.backtest.portfolio import PortfolioSimulator

if TYPE_CHECKING:
    from data.cache.cache_manager import CacheManager
    from data.data_processor import DataProcessor
    from strategies.base_strategy import BaseStrategy

logger = logging.getLogger(__name__)


# 005-D05-12：``_simulate_trades`` 的哨兵值——区分「调用方未传停牌键集合（直测/旧调用，
# 回退实例镜像）」与「显式传入 None（本轮停牌信息不可得）」。
class _UnsetType:
    """``_UNSET`` 的哨兵类型（仅用于类型标注，不承载状态）。"""


_UNSET = _UnsetType()


# A 股相邻交易日最大自然日间隔：历史最长连休（2023/2024 年春节、国庆中秋连休
# 8 天叠加前后周末）实测 gap 达 11 天（如 2024-02-08 → 2024-02-19）。取 12 天
# 为容差：端点缩进或相邻间隔不超此窗口视为休市正常形态（请求端点落在周末/
# 节假日），超过才判定日历覆盖不足（真实缺失），避免周末回测必误报 unreliable。
_MAX_HOLIDAY_GAP_DAYS = 12

# D4-04①：回测区间起点前的成交量预热交易日数。avg_daily_volume 为 20 日滚动均值
# （shift(1) + window=20 + min_samples=5），若仅加载回测区间，起点首 5 个交易日的
# 均量为 null → 滑点静默退化为 fixed_bps。加载起点前 20 个交易日的行情用于预热，
# 使首个交易日的均量即可基于完整滚动窗口计算。
_WARMUP_TRADING_DAYS = 20


def _range_preload_warning_meta(w: str) -> tuple[str, str]:
    """MAJOR-01 决策③：将 range_preload_warnings 字符串映射为 (warning_type, category)。

    - ``[range_quality_gaps]``（区间缺口）→ data_quality（unreliable）。
    - ``[range_quality_coverage_unverified]``（UIR-F11-005：区间覆盖未核实，质量未知）
      → data_quality：未知不等于「无缺口」，不得降级为 performance_path 提示。
    - ``[aux_table_fetch_failed]``（005-D05-05：区间预载失败后逐日兜底查询也失败，辅助表
      整段不可用）→ data_quality：缺失该维度数据的回测结果已知不可信，不得按慢路径
      提示渲染为「无问题」（R21 BT-03）。
    - 其余（preload_range_too_wide / range_preload_failed / range_preload_error，慢路径）
      → performance_path（仅提示，不升级级别）。
    """
    if w.startswith("[range_quality_gaps]"):
        return "range_quality_gaps", WarningCategory.DATA_QUALITY
    if w.startswith("[range_quality_coverage_unverified]"):
        return "range_quality_coverage_unverified", WarningCategory.DATA_QUALITY
    if w.startswith("[aux_table_fetch_failed]"):
        return "aux_table_fetch_failed", WarningCategory.DATA_QUALITY
    if w.startswith("range_preload_failed"):
        return "range_preload_failed", WarningCategory.PERFORMANCE_PATH
    if w.startswith("range_preload_error"):
        return "range_preload_error", WarningCategory.PERFORMANCE_PATH
    if w.startswith("preload_range_too_wide:"):
        return "preload_range_too_wide", WarningCategory.PERFORMANCE_PATH
    # 未知前缀防御（RANGE-01 / R21 fail-closed）：无法判定为慢路径还是数据质量缺陷时，
    # 按「覆盖未核实」归入 data_quality（unreliable），不得默认降级为 performance_path
    # ——否则同一份未知告警经 _category_of_str 与本入口会得到不同可信度。
    return "range_quality_coverage_unverified", WarningCategory.DATA_QUALITY


def _compute_real_score_ratio(signals: pl.DataFrame, ic_dates: list[date]) -> float:
    """MINOR-02/BT-01: 计算 IC 观测中「来自独立打分」的比例（0.0~1.0）。

    同一信号日的信号是否携带独立打分由适配器统一置入 ``has_real_score``
    （同日同值，见 ``BacktestStrategyAdapter._normalize_signal_output``）。本函数以
    **IC 观测日**（``ic_dates``）为分母统计占比，因为 IC 均值/IR 由这些观测派生；
    无 IC 观测时退化为按全部信号日统计（仍反映信号口径）。

    返回值语义（R21：部分口径不得伪装成纯真实口径）：
    - ``1.0``：区间内全部 IC 观测均来自独立打分 → 纯真实 IC；
    - ``0.0``：无独立打分（或信号为空/缺列）→ 纯排序 IC；
    - ``0 < r < 1``：混合口径（部分交易日降级缺打分列）。

    无信号、缺 ``has_real_score`` / ``signal_date`` 列时返回 ``0.0``（与旧行为
    「无真实打分」一致）。
    """
    if signals.is_empty() or "has_real_score" not in signals.columns or "signal_date" not in signals.columns:
        return 0.0

    per_date = signals.group_by("signal_date").agg(pl.col("has_real_score").first()).to_dicts()
    flags_by_date = {row["signal_date"]: bool(row["has_real_score"]) for row in per_date}

    if ic_dates:
        flags = [flags_by_date[d] for d in ic_dates if d in flags_by_date]
    else:
        flags = list(flags_by_date.values())

    if not flags:
        return 0.0
    return sum(1 for f in flags if f) / len(flags)


class VectorBacktestEngine:
    """
    基于 Polars 的向量化回测引擎。

    核心设计原则：
    1. T 日信号 → T+1 开盘成交（未来函数防护）
    2. 使用复权价格计算收益
    3. 信号/撮合允许按交易日滚动，净值与指标尽量批量化计算
    """

    def __init__(
        self,
        cache: CacheManager,
        config: BacktestConfig,
        data_processor: DataProcessor | None = None,
    ):
        self.cache = cache
        self.config = config
        self.cost_model = TransactionCostModel(config.get_cost_config())
        self.data_provider = BacktestDataProvider(cache, data_processor, preload_max_days=config.preload_max_days)
        self.strategy_adapter = BacktestStrategyAdapter()
        # BT-03 MAJOR-02: 区间内 (ts_code, trade_date) 停牌键集合，由 _enrich_suspend_status
        # 构建并透传给 PortfolioSimulator，供无行情估值时区分「正常停牌」与「本地数据缺口」。
        # None 表示停牌信息不可得（查询失败/无数据），simulator 退化为统一按停牌处理。
        # 005-D05-12: run() 不再读写该属性（运行态经 run_state 局部字典透传，避免同一引擎
        # 实例顺序/并发复用时上一轮停牌集合串台）；属性仅保留为直测/旧调用的兼容镜像。
        self._suspended_keys: set[tuple[str, date]] | None = None
        # D4-8：优先复用策略层同一 TradeCalendarService（DB → API → 离线三级降级），
        # 消除回测层直接查 DB 的第二套日历通路；UIR-F11-001：无 data_processor 时
        # provider 已用 cache 组装无网络（DB + 离线）的默认日历，直接复用避免重复构造。
        self.trade_calendar = getattr(self.data_provider.history_context, "trade_calendar", None)

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def run(
        self,
        strategy: BaseStrategy,
        params: dict | None = None,
        progress_callback: Callable[[float, Message], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> BacktestResult:
        start_time = time.perf_counter()
        run_id = uuid.uuid4().hex[:16]

        # 005-D05-12: 本次运行的可变运行态（停牌键集合 / 仓位分配统计）只存在于局部
        # run_state，经参数显式透传给下游方法；不兑现实例属性——同一引擎实例被顺序或
        # 并发复用时，上一轮的停牌集合与分配统计不会残留到下一轮。
        run_state: dict[str, object] = {}

        errors = self.config.validate()
        if errors:
            raise ValueError(f"Invalid backtest config: {errors}")

        # D12-005: 取消是显式终态，不是「正常完成」。无进展取消直接在取数前短路，
        # 避免继续加载行情/撮合并把空信号结果伪装成一次成功的回测。
        if cancel_check is not None and cancel_check():
            logger.info("[VectorBacktestEngine] Backtest cancelled before run (run_id=%s)", run_id)
            return self._cancelled_result(strategy, params, run_id, start_time)

        # UIR-F11-001: 运行前校验历史数据上下文能力（cache / trade_calendar）。
        # 缺失时明确拒绝，而非让策略在历史窗口取数前抛 AttributeError 或静默空信号。
        self.data_provider.validate_history_capabilities()

        if progress_callback:
            progress_callback(0.0, Message("backtest_progress_loading"))

        trade_dates = await self._get_trade_dates()
        # M-STRAT-04: 交易日历覆盖检测（M-DATA-12 D2-7 消费点核实）。日历序列可能
        # 缺失交易日（数据源覆盖不足 / 离线日历可信区间截断），静默接受会让
        # BacktestResult.config 展示区间与实际模拟区间不一致（R21：已知缩窄伪装成
        # 完整区间）；端点休市缩进属预期形态不告警，真实缺失产出
        # trade_dates_truncated 告警（data_quality → unreliable）。
        trade_dates_warning = self._check_trade_dates_coverage(trade_dates)

        if progress_callback:
            progress_callback(0.1, Message("backtest_progress_running_strategy"))

        failed_signal_dates: list[dict] = []

        # D4-9: 先生成信号以收集标的集合，再用 ts_code_list 裁剪行情加载，
        # 避免把区间内全市场标的的行情一次载入内存（按信号标的裁剪）。
        benchmark_df = await self._load_benchmark(trade_dates)

        signals = await self._generate_signals(
            strategy,
            params,
            trade_dates,
            progress_callback,
            failed_signal_dates,
            cancel_check,
        )

        # D12-005: _generate_signals 在检测到取消时仅 break（协程需正常返回以完成
        # 清理），此处再次确认取消标志：已取消的运行必须返回 CANCELLED 终态，
        # 不得继续进入行情加载/撮合，更不能被服务层当作完整结果持久化。
        if cancel_check is not None and cancel_check():
            logger.info(
                "[VectorBacktestEngine] Backtest cancelled after signal generation (run_id=%s, signals=%s)",
                run_id,
                signals.height,
            )
            return self._cancelled_result(strategy, params, run_id, start_time, failed_signal_dates)

        # D4-9: 信号非空时仅加载信号涉及标的；空信号回退全市场（等价旧行为，兼容无信号路径）。
        target_codes = signals["ts_code"].unique().to_list() if not signals.is_empty() else None
        quotes_df, quote_warnings = await self._load_quotes(trade_dates, target_codes, run_state=run_state)

        if progress_callback:
            progress_callback(0.5, Message("backtest_progress_simulating"))

        # BT-002: 加载 stock_meta（含 delist_date）用于区分退市与临时停牌
        stock_meta = await self.data_provider.get_stock_meta()

        delist_stats: dict[str, float | int] = {
            "delist_liquidation_count": 0,
            "delist_loss_amount": 0.0,
        }
        sim_sizing_stats: dict[str, int] = {}
        trades, positions, skipped_orders, sim_warnings, empty_signal_days = self._simulate_trades(
            signals,
            quotes_df,
            trade_dates,
            stock_meta=stock_meta,
            delist_stats=delist_stats,
            # 005-D05-12：本次运行的停牌键集合与分配统计经显式参数/out-param 传递。
            suspended_keys=run_state.get("suspended_keys"),
            sizing_stats=sim_sizing_stats,
        )

        if progress_callback:
            progress_callback(0.7, Message("backtest_progress_calc_returns"))

        nav_curve = BacktestMetrics.calc_nav_curve(
            positions,
            self.config.initial_capital,
            trade_dates,
        )
        daily_returns = BacktestMetrics.calc_daily_returns(nav_curve)

        if progress_callback:
            progress_callback(0.8, Message("backtest_progress_calc_metrics"))

        ic_series, ic_dates, ic_sample_sizes = self._calc_ic_series(signals, quotes_df, trade_dates)

        benchmark_returns, benchmark_warning = self._calc_benchmark_returns(benchmark_df, trade_dates)

        metrics = BacktestMetrics.calc_all_metrics(
            nav_curve,
            daily_returns,
            benchmark_returns,
            trades,
            ic_series,
            self.config.risk_free_rate,
            pl.Series(ic_sample_sizes, dtype=pl.Int64) if ic_sample_sizes else None,
        )

        # BT-03: 仓位可见性指标并入 metrics，让「信号稀疏 → 资金闲置」可见
        # 005-D05-08: 空持仓快照（信号全空）时现金拖累天数 = 区间总天数，需透传 trade_dates 长度
        metrics = {
            **metrics,
            **BacktestMetrics.calc_investment_metrics(positions, total_days=len(trade_dates)),
        }
        # MAJOR-01 决策⑦: empty_signal_days 作为计数指标注入 metrics（VM 只做次级提示，
        # 不独立驱动 degraded 判定）。
        metrics["empty_signal_days"] = empty_signal_days

        period_stats = self._calc_period_stats(
            nav_curve,
            daily_returns,
            benchmark_returns,
            trade_dates,
        )

        duration_ms = int((time.perf_counter() - start_time) * 1000)

        # MAJOR-01: data_warnings 类型化组装（决策③）。
        # 按来源显式归类，常规撮合事件已不在 sim_warnings 中（portfolio 层移除），
        # 剩余 sim_warnings 为真实异常（stale-estimate）→ data_quality。
        all_warnings: list[str | DataWarning] = list(quote_warnings)
        if trade_dates_warning is not None:
            all_warnings.append(trade_dates_warning)
        for w in sim_warnings:
            # D4-07 / R21：仓位分配降级有独立类型，不得混入 stale_estimate。
            if w.startswith("[position_sizing_degraded]"):
                all_warnings.append(
                    DataWarning(
                        warning_type="position_sizing_degraded",
                        start_date=str(trade_dates[0]),
                        end_date=str(trade_dates[-1]),
                        affected_stock_count=0,
                        error_message=w,
                        category=WarningCategory.DATA_QUALITY,
                    )
                )
                continue
            all_warnings.append(
                DataWarning(
                    warning_type="stale_estimate",
                    start_date=str(trade_dates[0]),
                    end_date=str(trade_dates[-1]),
                    affected_stock_count=0,
                    error_message=w,
                    category=WarningCategory.DATA_QUALITY,
                )
            )
        # D05-06 / R21：成交量滑点模型在实际成交时因均量缺失/非正而退化 → 结果级告警。
        slippage_warning = self._slippage_degraded_warning(trades, quotes_df, trade_dates)
        if slippage_warning is not None:
            all_warnings.append(slippage_warning)
        # D1-M1: 基准缺失/部分缺失告警接入 all_warnings，自动进入
        # backtest_view_model 的 `unreliable` 判定，让相对指标降级在 UI 可见。
        if benchmark_warning is not None:
            all_warnings.append(benchmark_warning)
        # D3-M4 + MAJOR-01 决策③ + UIR-F11-005: 区间预载降级按前缀拆分——
        # [range_quality_gaps]（区间缺口）/[range_quality_coverage_unverified]（覆盖未核实，
        # 质量未知）/[aux_table_fetch_failed]（005-D05-05：逐日兜底也失败，辅助表整段不可用）
        # → data_quality（unreliable）；
        # preload_range_too_wide/range_preload_failed/range_preload_error（慢路径）→
        # performance_path（仅提示，不升级级别）。经 str(w) 落库时保留原 [type] 前缀。
        for w in self.data_provider.range_preload_warnings:
            wtype, category = _range_preload_warning_meta(w)
            all_warnings.append(
                DataWarning(
                    warning_type=wtype,
                    start_date=str(trade_dates[0]),
                    end_date=str(trade_dates[-1]),
                    affected_stock_count=0,
                    error_message=w,
                    category=category,
                )
            )

        # 005-D05-12 / R21 BT-03：is_tradable 缺失（None/NA）按「未命中停牌表=可交易」放行，
        # 属「已知不可信」信号——必须随结果披露，不得只停留在 provider 日志，否则疑似停牌股
        # 可能按陈旧价成交并被美化而结果零痕迹。isinstance(int) 守卫兼容既有 MagicMock 替身
        # （替身属性为 MagicMock，不产告警，避免污染既有用例的告警集合）。
        unknown_tradable_rows = getattr(self.data_provider, "unknown_tradable_rows", 0)
        if isinstance(unknown_tradable_rows, int) and unknown_tradable_rows > 0:
            all_warnings.append(
                DataWarning(
                    warning_type="tradable_flag_unknown",
                    start_date=str(trade_dates[0]),
                    end_date=str(trade_dates[-1]),
                    affected_stock_count=unknown_tradable_rows,
                    error_message=(
                        f"[tradable_flag_unknown] {unknown_tradable_rows} 行 is_tradable 缺失"
                        "（None/NA），已按「未命中停牌表=可交易」放行；疑似停牌股可能按陈旧价"
                        "成交，结果可信度下降。"
                    ),
                    category=WarningCategory.DATA_QUALITY,
                )
            )

        # R24 当期近似（报告模式）：本回测票池内出现退市整理期标记标的时，退市排除口径
        # （screener_dao._delisting_flag_expr）以**当前**名称/delist_date 快照参与历史区间
        # 计算，name-history 缺覆盖时可能前视/幸存者偏差。按 R24「显式声明并在结果中标注」，
        # 在回测结果中显式标注该口径近似（category=asof_approximation，不升级可信度级别，
        # VM 经 caveat 通道呈现；全程无退市标记标的时不产生噪音）。
        if self.data_provider.delisting_flag_seen:
            all_warnings.append(
                DataWarning(
                    warning_type="delisting_asof_approximation",
                    start_date=str(trade_dates[0]),
                    end_date=str(trade_dates[-1]),
                    affected_stock_count=0,
                    error_message=(
                        "退市整理期排除口径为「当期近似」（R24）：区间回放的 is_delisting "
                        "以当前名称/当前 delist_date 快照参与历史计算，name-history 缺覆盖时该 "
                        "标的可能在全部历史日期被判退市整理而整体移出票池，可能造成前视/幸存者偏差。"
                    ),
                    category=WarningCategory.ASOF_APPROXIMATION,
                )
            )

        # D12-002 / R21+R24：票池内存在 as-of ST 状态未知的标的（name-history 无覆盖，
        # st_name_source='current_snapshot'，is_st=NULL 而非回退当前名称的布尔值）时，ST 排除
        # 口径对这批标的不可判定，必须在结果中显式标注为「当期近似」，不得让「未知」被静默
        # 当作非 ST 或 ST 处理。category=asof_approximation（方法学声明，不升级可信度级别）。
        if self.data_provider.st_name_fallback_seen:
            all_warnings.append(
                DataWarning(
                    warning_type="st_asof_approximation",
                    start_date=str(trade_dates[0]),
                    end_date=str(trade_dates[-1]),
                    affected_stock_count=0,
                    error_message=(
                        "ST 排除口径为「当期近似」（R24）：区间回放中部分标的的 as-of 名称无 "
                        "name-history 覆盖，其历史 ST 状态未知（is_st 保持未知，不以当前名称冒充）。"
                        "这些标的未被 ST 过滤剔除，是否属风险警示股无法按当时信息判定。"
                    ),
                    category=WarningCategory.ASOF_APPROXIMATION,
                )
            )

        # D5-M2: 净值归零（爆仓）检测——不是数值噪声，必须让爆仓在 UI 可见。
        # daily_returns 已把爆仓日转为 null（无定义）供 drop_nulls 剔除，此处显式追加
        # DataWarning 进入 unreliable 判定，避免波动率低估/夏普被高估被静默掩盖。
        if bool((nav_curve <= 0).any()):
            all_warnings.append(
                DataWarning(
                    warning_type="portfolio_wiped_out",
                    start_date=str(self.config.start_date),
                    end_date=str(self.config.end_date),
                    affected_stock_count=1,
                    error_message="组合净值归零（爆仓）：爆仓日收益无定义被剔除，"
                    "volatility/sharpe 已相应修正，请以 total_return/max_drawdown 的 -100% 为准。",
                    category=WarningCategory.TERMINATION,
                )
            )

        # BT-01/MINOR-02: 汇总信号层的独立打分口径。以 IC 观测日的「独立打分占比」
        # real_score_ratio 为准，仅当占比 == 1.0（区间内全部 IC 观测均来自独立打分）
        # 时才视为纯真实口径 has_real_score=True；部分交易日缺打分列（占比介于 0~1）
        # 时为「混合口径」，不得冒充纯真实口径（R21）。全无真实打分时为排序口径。
        real_score_ratio = _compute_real_score_ratio(signals, ic_dates)
        has_real_score = real_score_ratio == 1.0

        # D4-07 / R21：标注实际生效加权方式，避免配置快照宣称市场加权、实际等权。
        # 005-D05-12：统计优先取本次运行的 out-param；为空时回退实例镜像，兼容以实例属性
        # 发布统计的测试替身/旧调用（真实 _simulate_trades 恒写入本次运行的字典，故生产
        # 路径不读实例镜像）。
        # NOTE(lazy): 保留实例镜像回退仅为兼容旧替身契约. ceiling: 替身不写 out-param 且实例
        # 残留旧统计时仍会串台（生产路径恒写 out-param，不触发该分支）. upgrade: 全部替身与
        # 调用方改用 out-param（配合移除 _store_suspended_keys/_publish_sizing_stats 的实例写通道）.
        effective_position_sizing = self._effective_position_sizing(
            sim_sizing_stats or getattr(self, "_last_sizing_stats", None)
        )

        return BacktestResult(
            config=self.config,
            strategy_name=strategy.name,
            params_snapshot=params or {},
            nav_curve=pl.DataFrame(
                {
                    "trade_date": trade_dates,
                    "nav": nav_curve,
                }
            ),
            daily_returns=daily_returns,
            benchmark_returns=benchmark_returns,
            trades=trades,
            positions=positions,
            skipped_orders=skipped_orders,
            metrics=metrics,
            ic_series=ic_series,
            ic_dates=pl.Series(ic_dates, dtype=pl.Date),
            period_stats=period_stats,
            run_id=run_id,
            executed_at=get_now(),
            duration_ms=duration_ms,
            data_warnings=tuple(all_warnings),
            failed_signal_dates=tuple(failed_signal_dates),
            delist_liquidation_count=delist_stats["delist_liquidation_count"],
            delist_loss_amount=delist_stats["delist_loss_amount"],
            has_real_score=has_real_score,
            real_score_ratio=real_score_ratio,
            status=BacktestStatus.COMPLETED,
            effective_position_sizing=effective_position_sizing,
        )

    def _cancelled_result(
        self,
        strategy: BaseStrategy,
        params: dict | None,
        run_id: str,
        start_time: float,
        failed_signal_dates: list[dict] | None = None,
    ) -> BacktestResult:
        """构造显式取消终态结果（D12-005，不进入完成保存路径）。

        取消时只保留运行身份与已发生的失败交易日摘要，净值/指标/持仓等完成态
        字段一律为空：这些字段在没有完整模拟时没有业务含义，填充任何数值都会
        被下游误读为「一次完成的回测」。状态由 ``status=CANCELLED`` 承载。
        """
        return BacktestResult(
            config=self.config,
            strategy_name=strategy.name,
            params_snapshot=params or {},
            nav_curve=pl.DataFrame(),
            daily_returns=pl.Series([], dtype=pl.Float64),
            benchmark_returns=pl.Series([], dtype=pl.Float64),
            trades=pl.DataFrame(),
            positions=pl.DataFrame(),
            skipped_orders=pl.DataFrame(),
            metrics={},
            ic_series=pl.Series([], dtype=pl.Float64),
            period_stats=pl.DataFrame(),
            data_warnings=(),
            failed_signal_dates=tuple(failed_signal_dates or ()),
            run_id=run_id,
            executed_at=get_now(),
            duration_ms=int((time.perf_counter() - start_time) * 1000),
            status=BacktestStatus.CANCELLED,
        )

    def _effective_position_sizing(self, stats: dict | None = None) -> str:
        """D4-07：根据调仓日实际分配统计推导生效加权方式。

        - 非市值加权配置：原样返回配置值（配置与实际一致）。
        - 市值加权且全部调仓日成功：market_cap_weight。
        - 市值加权但全部调仓日降级：equal_weight（配置未生效）。
        - 部分调仓日降级：market_cap_weight_partial（混合口径，不得冒充纯市值加权）。
        - 无调仓日（attempts=0）：无实际分配，按配置值返回。

        005-D05-12：统计由调用方显式传入（run 的局部运行态），本方法不再读实例属性，
        避免上一轮统计影响本轮生效口径。
        """
        requested = self.config.position_sizing
        if requested != "market_cap_weight":
            return requested
        attempts = int((stats or {}).get("attempts", 0))
        degraded = int((stats or {}).get("degraded", 0))
        if attempts == 0 or degraded == 0:
            return requested
        if degraded >= attempts:
            return "equal_weight"
        return "market_cap_weight_partial"

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _get_trade_dates(self) -> list[date]:
        # D4-8：统一走 TradeCalendarService 的三级降级链（DB → API → 离线），
        # 消除回测层直接查 stock_dao 的第二套日历通路。DB 缺失/不完整时由
        # service 负责 API 补齐/离线兜底与降级告警，而非回测层得到残缺序列。
        trade_calendar = self.trade_calendar
        if trade_calendar is None:
            # 无 data_processor（测试/独立回测）时以缓存构造：仅 DB + 离线兜底，
            # 不引入 live API（回测确定性诉求）；生产恒走 data_processor.trade_calendar 全链。
            trade_calendar = TradeCalendarService(self.cache, None)
            self.trade_calendar = trade_calendar

        trade_dates = await trade_calendar.get_trade_dates(
            self.config.start_date,
            self.config.end_date,
        )
        if not trade_dates:
            raise ValueError("No trade dates found in the specified range")
        return trade_dates

    def _check_trade_dates_coverage(self, trade_dates: list[date]) -> DataWarning | None:
        """交易日历返回序列与请求区间的一致性校验（M-STRAT-04 检视，M-DATA-12 D2-7 消费点）。

        TradeCalendarService 的日历序列可能因数据源覆盖不足（DB 未同步到近期 /
        API 补齐失败）或离线日历可信区间截断（D2-7）而缺失交易日。判定区分两类
        形态（ROUND3-05 复核：端点容差防误报）：
        - 预期内缩进：请求端点落在周末/节假日（如 DatePicker 默认 end=today 的
          周末形态），首个/末个交易日与请求端点的缩进不超最长连休窗口 → 不告警；
        - 真实覆盖不足：端点缩进超窗口，或相邻交易日间隔超窗口（中间整段缺失；
          无外部参照时小缺口与连休不可区分，由 evaluate_range_quality 的行情
          缺口评估互补）→ 产出 ``trade_dates_truncated`` 告警。
        静默接受真实缺失会让 BacktestResult.config 展示区间与实际模拟区间不一致
        （R21：已知缩窄伪装成完整区间），按告警降级继续回测（无需显式失败）。
        """
        start, end = self.config.start_date, self.config.end_date
        first, last = trade_dates[0], trade_dates[-1]
        tolerance = timedelta(days=_MAX_HOLIDAY_GAP_DAYS)
        # first/last 早于请求端点（覆盖更宽）时差值为负，自然不触发
        start_truncated = first - start > tolerance
        end_truncated = end - last > tolerance
        # 相邻交易日最大间隔（自然日）：单元素序列无间隔（default=0）
        max_gap = max(((b - a).days for a, b in pairwise(trade_dates)), default=0)
        middle_gap = max_gap > _MAX_HOLIDAY_GAP_DAYS

        if not (start_truncated or end_truncated or middle_gap):
            return None

        reasons: list[str] = []
        if start_truncated:
            reasons.append(
                f"起端缺失：首个交易日 {first.isoformat()} 距请求起点 {start.isoformat()} "
                f"超过 {_MAX_HOLIDAY_GAP_DAYS} 天容差"
            )
        if end_truncated:
            reasons.append(
                f"末端缺失：最后交易日 {last.isoformat()} 距请求终点 {end.isoformat()} "
                f"超过 {_MAX_HOLIDAY_GAP_DAYS} 天容差"
            )
        if middle_gap:
            reasons.append(f"中间缺口：相邻交易日最大间隔 {max_gap} 天超过 {_MAX_HOLIDAY_GAP_DAYS} 天容差")

        return DataWarning(
            warning_type="trade_dates_truncated",
            start_date=first.strftime("%Y%m%d"),
            end_date=last.strftime("%Y%m%d"),
            affected_stock_count=0,
            error_message=(
                "；".join(reasons) + f"。回测实际模拟区间 {first.isoformat()}~{last.isoformat()}，以告警内区间为准"
                "（日历数据源覆盖不足或离线可信区间截断）。"
            ),
        )

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _load_quotes(
        self,
        trade_dates: list[date],
        ts_codes: list[str] | None = None,
        *,
        run_state: dict[str, object] | None = None,
    ) -> tuple[pl.DataFrame, list[DataWarning]]:
        first_date = trade_dates[0]
        start_str = first_date.strftime("%Y%m%d")
        end_str = trade_dates[-1].strftime("%Y%m%d")

        # D4-04① / D05-06：仅成交量滑点模型且在启用滑点（slippage_bps>0）时才读取
        # avg_daily_volume，需要加载预热区。fixed_bps 或零滑点不读该列，无条件回溯预热
        # 会多加载 20 日行情 IO，并对次新股产出无业务含义的「预热不足」告警
        # （误报 → UI 误判 unreliable）。
        needs_volume_warmup = self.config.slippage_model != "fixed_bps" and self.config.slippage_bps > 0
        if needs_volume_warmup:
            # 多加载回测起点前若干交易日的行情用于预热 avg_daily_volume，避免起点
            # 首几日均量为 null 导致滑点静默退化为 fixed_bps。日历不可得或回溯失败时
            # 退回回测起点（等价旧行为，不伪造自然日起点）。
            warmup_start = await self._resolve_warmup_start(first_date)
            load_start_str = warmup_start.strftime("%Y%m%d") if warmup_start is not None else start_str
        else:
            load_start_str = start_str

        # D4-9: 传 ts_code_list 裁剪为信号涉及标的，避免全市场行情一次入内存；
        # None/空时由 DAO 判定为不带 ts_code_list 条件（等价全市场旧行为）。
        quotes_pd = await self.cache.quote_dao.get_daily_quotes(
            start_date=load_start_str,
            end_date=end_str,
            ts_code_list=ts_codes,
        )

        if quotes_pd is None or quotes_pd.empty:
            raise ValueError("No quotes data found")

        quotes_df = pl.from_pandas(quotes_pd)

        data_warnings: list[DataWarning] = []

        # D1-m1 / D4-04①: 先按 ts_code/trade_date 排序，再在「预热区 + 回测区间」的连续
        # 序列上计算 avg_daily_volume，使回测首日即可基于完整滚动窗口，而不受上游输入
        # 行序影响（rolling_mean(over ts_code) 需每股连续历史）。
        quotes_df = quotes_df.sort(["ts_code", "trade_date"])
        quotes_df = self._compute_avg_daily_volume(quotes_df)

        # D4-04①：过滤掉预热区，仅保留回测区间行情参与 enrichment / 复权 / 撮合 / IC。
        # 预热区只用于均量计算，不得进入结果（否则净值/IC 的区间被污染）。
        quotes_df = self._filter_quotes_to_backtest_range(quotes_df, start_str)
        if quotes_df.is_empty():
            raise ValueError("No quotes data found")

        # D4-04① / D05-06：仅成交量滑点模型需要该告警；fixed_bps 的滑点与均量无关，
        # 对次新股告警属误报。
        if needs_volume_warmup:
            # 即使已预热，新股/长期停牌等仍可能首日均量为 null → 显式告警，
            # 不得让滑点静默退化为 fixed_bps（R21：已知不可信不得伪装成无信息）。
            warmup_warning = self._warmup_insufficient_warning(quotes_df, start_str, end_str)
            if warmup_warning:
                data_warnings.append(warmup_warning)

        # 005-D05-12：只有 run() 传入运行态时才走 run_state 通道；无 run_state 的直测/旧
        # 调用保持原调用形态（三个位置参数），兼容既有替身方法签名。
        if run_state is None:
            quotes_df, suspend_warning = await self._enrich_suspend_status(quotes_df, start_str, end_str)
        else:
            quotes_df, suspend_warning = await self._enrich_suspend_status(
                quotes_df, start_str, end_str, run_state=run_state
            )
        if suspend_warning:
            data_warnings.append(suspend_warning)

        quotes_df, limit_warning = await self._enrich_limit_status(quotes_df, start_str, end_str)
        if limit_warning:
            data_warnings.append(limit_warning)

        # D4-04①：_apply_qfq 以 ref="first" 取每股首行 adj_factor 为基准，必须在过滤掉
        # 预热区之后调用，否则复权基准会错到预热首日，历史绝对价格口径被污染。
        quotes_df = self._apply_qfq(quotes_df)

        # UIR-X01-105：复权因子未知须成为**结果级**告警（data_quality → UI unreliable），
        # 否则回测结论在未知复权因子的标的上静默失真（R21/R24）。
        qfq_warning = self._qfq_unknown_warning(quotes_df, start_str, end_str)
        if qfq_warning:
            data_warnings.append(qfq_warning)

        return quotes_df, data_warnings

    async def _resolve_warmup_start(self, first_date: date) -> date | None:
        """解析行情预热起点（回测首个交易日前 _WARMUP_TRADING_DAYS 个交易日，D4-04①）。

        以交易日历精确回溯（绝不使用自然日估算）；日历不可得、回溯失败或无有效结果时
        返回 None，由调用方退回回测起点（保持旧行为，不伪造自然日起点）。返回值经
        :meth:`_coerce_warmup_start` 归一为**标量 date**——部分日历实现（如 engine 回退
        构造的 TradeCalendarService 经 stock_dao stub / 返回结果集的日历）会返回
        DataFrame/Series，直接对其调用 ``strftime`` 会抛 AttributeError。
        """
        calendar = getattr(self, "trade_calendar", None)
        if calendar is None:
            return None
        try:
            # 以回测首日的前一自然日为回溯终点，避免把首日本身计入预热窗口。
            raw = await calendar.get_start_date_by_trade_days(first_date - timedelta(days=1), _WARMUP_TRADING_DAYS)
        except asyncio.CancelledError:
            raise
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 交易日历回溯异常. upgrade: 统一走 classify_error.
        except Exception as e:
            logger.warning("[VectorBacktestEngine] 预热起点解析失败，退回回测起点: %s", DataSanitizer.sanitize_error(e))
            return None
        return self._coerce_warmup_start(raw)

    @staticmethod
    def _coerce_warmup_start(value: object) -> date | None:
        """把交易日历回溯结果归一为单个 date；空结果/无法解析返回 None。

        生产路径 ``stock_dao.get_start_date_by_trade_days`` 返回标量 ``cal_date``；但部分
        日历实现/离线 stub 可能返回仅含 ``cal_date`` 的 DataFrame/Series 或空结果集。
        此处统一取「``cal_date`` 列（无则最后一列）的最后一个标量」并转为 ``date``，
        避免对结果集直接 ``strftime`` 抛 AttributeError。
        """
        if value is None:
            return None

        # polars 结果集：取 cal_date（无则最后一列）的最后一个标量
        if isinstance(value, pl.DataFrame):
            if value.is_empty():
                return None
            series = value["cal_date"] if "cal_date" in value.columns else value[value.columns[-1]]
            value = series[-1]
        elif isinstance(value, pl.Series):
            if value.is_empty():
                return None
            value = value[-1]
        else:
            import pandas as pd

            if isinstance(value, pd.DataFrame):
                if value.empty:
                    return None
                column = value["cal_date"] if "cal_date" in value.columns else value.iloc[:, -1]
                value = column.iloc[-1]
            elif isinstance(value, pd.Series):
                if value.empty:
                    return None
                value = value.iloc[-1]

        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value

        # numpy.datetime64 / 其它可被 pandas 解析的日期标量
        try:
            import pandas as pd

            return pd.Timestamp(value).date()  # type: ignore[arg-type]  # 运行时兜底：任意可转换的日期标量
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _filter_quotes_to_backtest_range(quotes_df: pl.DataFrame, start_str: str) -> pl.DataFrame:
        """过滤掉预热区行情，仅保留 trade_date >= start_str（回测区间，D4-04①）。

        预热区只用于计算 avg_daily_volume，不参与 enrichment / 复权 / 撮合 / IC。
        trade_date 兼容 Date/Datetime/Utf8 三种类型：统一归一为 YYYYMMDD 字符串比较。
        """
        if "trade_date" not in quotes_df.columns:
            return quotes_df
        trade_date_key = pl.col("trade_date").cast(pl.Utf8).str.replace_all("-", "").str.slice(0, 8)
        return quotes_df.filter(trade_date_key >= start_str)

    def _warmup_insufficient_warning(
        self,
        quotes_df: pl.DataFrame,
        start_date: str,
        end_date: str,
    ) -> DataWarning | None:
        """回测首日 avg_daily_volume 仍为 null 的标的 → 预热不足告警（D4-04①）。

        预热区不足以覆盖 rolling 窗口（新股 / 长期停牌 / 日历回溯失败）时，这些标的
        首个交易日的均量为 null，滑点会退化为 fixed_bps；必须显式告警而非静默。
        """
        if "avg_daily_volume" not in quotes_df.columns or "trade_date" not in quotes_df.columns:
            return None
        trade_date_key = pl.col("trade_date").cast(pl.Utf8).str.replace_all("-", "").str.slice(0, 8)
        first_day = quotes_df.filter(trade_date_key == start_date)
        if first_day.is_empty():
            return None
        null_rows = first_day.filter(pl.col("avg_daily_volume").is_null())
        codes = sorted(null_rows["ts_code"].unique().to_list())
        if not codes:
            return None
        sample = "、".join(codes[:5])
        more = f" 等共 {len(codes)} 只" if len(codes) > 5 else ""
        return DataWarning(
            warning_type="avg_daily_volume_warmup_insufficient",
            start_date=start_date,
            end_date=end_date,
            affected_stock_count=len(codes),
            error_message=(
                f"回测首日成交量预热不足：{sample}{more} 的平均成交量（avg_daily_volume）为空，"
                "这些标的的滑点退化为固定 bps（未计入成交量冲击）。"
                "常见于新上市 / 长期停牌或交易日历回溯不足，请补齐历史行情后重跑。"
            ),
        )

    def _slippage_degraded_warning(
        self,
        trades: pl.DataFrame,
        quotes_df: pl.DataFrame,
        trade_dates: list[date],
    ) -> DataWarning | None:
        """成交量滑点模型在实际成交时因均量不可用而退化 → 结果级告警（D05-06 / R21）。

        volume_ratio / sqrt_volume 读取 ``avg_daily_volume``；该值为 null / 非有限 /
        <=0 时 ``TransactionCostModel`` 会静默退回 fixed_bps。首日检查
        （:meth:`_warmup_insufficient_warning`）只覆盖回测首日，无法发现首日后上市的
        次新股，或 vol 缺失使均量为 0 的标的——这些成交的冲击成本被静默低估。此处按
        实际成交逐笔核对均量，把已知退化如实披露（R21：已知不可信不得伪装成无信息）。

        退市清算（``exit_reason=DELISTED``）按设计无成交量，显式传
        ``avg_daily_volume=None`` 退化为固定滑点，属假设而非数据缺陷，排除以免误报。
        """
        # slippage_bps=0 时两种模型均为零滑点，均量退化不改变结果，告警只会误报。
        if self.config.slippage_model == "fixed_bps" or self.config.slippage_bps <= 0 or trades.is_empty():
            return None
        if "ts_code" not in trades.columns or "trade_date" not in trades.columns:
            return None

        date_key = pl.col("trade_date").cast(pl.Utf8).str.replace_all("-", "").str.slice(0, 8)
        selected = [pl.col("ts_code"), date_key.alias("date_key")]
        if "exit_reason" in trades.columns:
            selected.append(pl.col("exit_reason"))
        trade_keys = trades.select(selected)
        if "exit_reason" in trade_keys.columns:
            trade_keys = trade_keys.filter(
                pl.col("exit_reason").is_null() | (pl.col("exit_reason") != "DELISTED")
            ).drop("exit_reason")

        if "avg_daily_volume" in quotes_df.columns:
            avg = quotes_df.select(
                pl.col("ts_code"),
                date_key.alias("date_key"),
                pl.col("avg_daily_volume").cast(pl.Float64, strict=False).alias("avg_daily_volume"),
            ).unique(subset=["ts_code", "date_key"], keep="first")
            joined = trade_keys.join(avg, on=["ts_code", "date_key"], how="left")
            avg_ok = (
                pl.col("avg_daily_volume").is_not_null()
                & pl.col("avg_daily_volume").is_finite()
                & (pl.col("avg_daily_volume") > 0)
            ).fill_null(False)
            degraded = joined.filter(~avg_ok)
        else:
            # 无均量列时成本模型对每笔成交都拿不到 avg_daily_volume → 全部退化。
            degraded = trade_keys
        if degraded.is_empty():
            return None

        codes = sorted(degraded["ts_code"].unique().to_list())
        sample = "、".join(codes[:5])
        more = f" 等共 {len(codes)} 只" if len(codes) > 5 else ""
        return DataWarning(
            warning_type="slippage_cost_degraded",
            start_date=trade_dates[0].strftime("%Y%m%d"),
            end_date=trade_dates[-1].strftime("%Y%m%d"),
            affected_stock_count=len(codes),
            error_message=(
                f"成交量滑点模型（{self.config.slippage_model}）在 {degraded.height} 笔成交中"
                f"因平均成交量（avg_daily_volume）缺失、非有限或非正而退化为固定 bps 滑点：{sample}{more}。"
                "这些成交的冲击成本未计入成交量，常见于首日后上市、长期停牌或 vol 缺失的标的，"
                "请补齐历史行情后重跑。"
            ),
            category=WarningCategory.DATA_QUALITY,
        )

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _enrich_suspend_status(
        self,
        quotes_df: pl.DataFrame,
        start_date: str,
        end_date: str,
        *,
        run_state: dict[str, object] | None = None,
    ) -> tuple[pl.DataFrame, DataWarning | None]:
        """
        为行情数据增加停牌状态 (is_tradable)。

        is_tradable 值：
        - True: 可交易（无 suspend_d 停牌记录；复牌（R）记录不算停牌）
        - False: 停牌（存在 suspend_type='S' 或 suspend_type 未知的记录）

        失败时乐观降级策略：
        - 所有股票标记为可交易 (is_tradable=True)
        - 停牌股票可能在撮合时因无成交价被自然跳过
        - 返回 DataWarning 记录失败详情

        设计说明：
        ========
        005-D05-12：停牌键集合经 ``run_state``（run() 内的局部字典）回传，不写实例属性，
        使同一引擎实例顺序/并发复用时不会把上一轮停牌集合带给下一轮；未传 ``run_state``
        的直测/旧调用仍写 ``self._suspended_keys``（向后兼容镜像）。

        本方法与 ScreenerDao.get_screening_data() 中的 is_tradable 来源相同（suspend_d 表），
        但服务于不同的数据流：

        1. 策略筛选路径：
           - 使用 BacktestDataProvider._get_screening_data()
           - 调用 ScreenerDao.get_screening_data()
           - is_tradable 已在 SQL 中通过 LEFT JOIN suspend_d 获取

        2. 撮合执行路径（本方法）：
           - 使用 get_daily_quotes() 获取基础行情
           - get_daily_quotes() 不含 is_tradable 字段
           - 需要单独 enrich 以支持撮合层的停牌判断

        两条路径的数据来源一致（suspend_d 表），但查询时机和方式不同。
        这是为了避免在撮合层重复加载完整的 screening_data（包含大量不需要的字段）。
        """
        try:
            suspend_pd = await self.cache.quote_dao.get_suspend_d(
                start_date=start_date,
                end_date=end_date,
            )

            if suspend_pd is None or suspend_pd.empty:
                # DATA-03：区分「查询失败（enrich 异常已告警）」与「查询成功但区间内无停牌数据」。
                # 后者多为用户未同步 suspend_d 表，静默乐观降级会让回测在停牌股上成交，结果被美化，
                # 故必须显式告警（逐区间一次）。
                # BT-03 MAJOR-02: 无停牌信息 → 置空停牌键集合，simulator 无法区分停牌/数据缺口，
                # 退化为统一按停牌处理（不误报数据缺口）。
                self._store_suspended_keys(run_state, None)
                warning = DataWarning(
                    warning_type="suspend_data_absent",
                    start_date=start_date,
                    end_date=end_date,
                    affected_stock_count=quotes_df.height,
                    error_message=(
                        "suspend_d 表在该区间无数据，停牌保护未生效，回测默认全市场可交易。"
                        "若从未同步停牌数据，回测可能在停牌股票上成交，实盘不可执行。"
                    ),
                )
                return quotes_df.with_columns(pl.lit(True).alias("is_tradable")), warning

            suspend_df = pl.from_pandas(suspend_pd)
            # D05-11：suspend_d 同时含停牌（S）与复牌（R）行，复牌日行情仍可交易；
            # 历史旧库/外部导入可能未按 suspend_type 预过滤，故此处显式只认 S
            # （与 QuoteDao.get_suspend_flags 同口径，NULL 视为未知并保守按停牌处理）。
            if "suspend_type" in suspend_df.columns:
                suspend_type = pl.col("suspend_type")
                suspend_df = suspend_df.filter(suspend_type.is_null() | (suspend_type.cast(pl.String) == "S"))

            if suspend_df.is_empty():
                # 原表非空但过滤后为空 ⇒ 区间内确有停牌表记录、只是没有停牌（全为 R），
                # 不属于数据缺失，不得误报 suspend_data_absent；空集合表示「已知无停牌」。
                self._store_suspended_keys(run_state, set())
                return quotes_df.with_columns(pl.lit(True).alias("is_tradable")), None

            suspend_df = (
                suspend_df.select(["ts_code", "trade_date"])
                .unique(subset=["ts_code", "trade_date"])
                .with_columns(pl.lit(False).alias("is_tradable"))
            )
            # BT-03 MAJOR-02: 构建区间内停牌键集合，供 PortfolioSimulator 在无行情估值时
            # 区分「正常停牌」（命中）与「本地数据缺口」（未命中，首日即告警）。
            self._store_suspended_keys(run_state, self._build_suspended_keys(suspend_df))

            quotes_df = quotes_df.join(suspend_df, on=["ts_code", "trade_date"], how="left")

            return quotes_df.with_columns(pl.col("is_tradable").fill_null(True)), None
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出停牌状态补充异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            sanitized_msg = DataSanitizer.sanitize_error(e)
            logger.warning("[VectorBacktestEngine] Failed to enrich suspend_status: %s", sanitized_msg)
            # BT-03 MAJOR-02: 停牌信息不可得 → 置空停牌键集合，simulator 退化为统一按停牌处理。
            self._store_suspended_keys(run_state, None)
            warning = DataWarning(
                warning_type="suspend_enrich_failed",
                start_date=start_date,
                end_date=end_date,
                affected_stock_count=quotes_df.height,
                error_message=sanitized_msg,
            )
            # 乐观降级：标记为可交易，避免查询失败导致全市场零交易
            # 停牌股票可能在撮合时因无成交价被自然跳过
            return quotes_df.with_columns(pl.lit(True).alias("is_tradable")), warning

    def _store_suspended_keys(
        self,
        run_state: dict[str, object] | None,
        keys: set[tuple[str, date]] | None,
    ) -> None:
        """005-D05-12: 停牌键集合的回传通道。

        ``run()`` 传入本次运行独有的 ``run_state``，键集合只存在于该局部字典（不写实例
        属性），因此同一引擎实例顺序/并发复用时不会把上一轮停牌集合带给下一轮；
        未传 ``run_state`` 的直测/旧调用仍写 ``self._suspended_keys``，保持向后兼容。
        """
        if run_state is None:
            self._suspended_keys = keys
        else:
            run_state["suspended_keys"] = keys

    def _publish_sizing_stats(
        self,
        sizing_stats: dict[str, int] | None,
        *,
        attempts: int,
        degraded: int,
    ) -> None:
        """005-D05-12: 仓位分配统计的回传通道（语义同 ``_store_suspended_keys``）。

        ``run()`` 传入本次运行的 out-param 字典；未传的直测/旧调用仍写
        ``self._last_sizing_stats``（旧契约，向后兼容）。
        """
        stats = {"attempts": attempts, "degraded": degraded}
        if sizing_stats is None:
            self._last_sizing_stats = stats
        else:
            sizing_stats.update(stats)

    @staticmethod
    def _build_suspended_keys(suspend_df: pl.DataFrame) -> set[tuple[str, date]]:
        """从 suspend_d 区间数据构建 (ts_code, trade_date) 停牌键集合（BT-03 MAJOR-02）。

        trade_date 归一化为 datetime.date（兼容 date/datetime/Timestamp/str 混型）。
        """
        keys: set[tuple[str, date]] = set()
        for ts_code, trade_date in suspend_df.select(["ts_code", "trade_date"]).iter_rows():
            if ts_code is None:
                continue
            d = VectorBacktestEngine._coerce_trade_date(trade_date)
            if d is not None:
                keys.add((str(ts_code), d))
        return keys

    @staticmethod
    def _coerce_trade_date(value: object) -> date | None:
        """将 trade_date 值归一化为 datetime.date；无法解析返回 None。"""
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            try:
                return datetime.strptime(value.replace("-", "").strip(), "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
            except ValueError:
                return None
        return None

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _enrich_limit_status(
        self,
        quotes_df: pl.DataFrame,
        start_date: str,
        end_date: str,
    ) -> tuple[pl.DataFrame, DataWarning | None]:
        """
        为行情数据增加当日涨跌停价格（limit_up_price/limit_down_price）。

        涨跌停价格列来自 stk_limit 表（每日 up_limit/down_limit，名义价），
        与 raw_open/raw_close 同口径，供 PortfolioSimulator 撮合层将名义执行价
        （raw_open/raw_close）与涨跌停价格直接比较，判定涨停买入/跌停卖出是否可执行。

        失败时策略：
        - limit_up_price/limit_down_price 保持 None（无涨跌停限制）
        - 但返回 DataWarning 让用户知晓数据质量问题
        - 撮合层行为不变（允许买卖），但报告中有记录

        005-D05-04 / R21：命中行但限价为 ``NaN``/``±inf`` 或 ``<= 0``（停牌占位价、负值）
        时清洗为 NULL 并计入 ``limit_coverage_unverified`` 告警——这类值不是「未涨停」，
        而是「未知」，不得以 0 或 NaN 形态进入撮合比较。
        """
        try:
            stk_limit_pd = await self.cache.stk_limit_dao.get_stk_limit_range(
                start_date=start_date,
                end_date=end_date,
            )

            if stk_limit_pd is None or stk_limit_pd.empty:
                # DATA-03：与 suspend 同理，查询成功但区间内无涨跌停价格数据必须显式告警，
                # 否则默认无涨跌停限制会让回测在涨停板上买入/跌停板上卖出，收益被高估。
                warning = DataWarning(
                    warning_type="limit_data_absent",
                    start_date=start_date,
                    end_date=end_date,
                    affected_stock_count=quotes_df.height,
                    error_message=(
                        "stk_limit 表在该区间无数据，涨跌停撮合保护未生效。"
                        "回测允许了涨停买入/跌停卖出，实盘不可执行，收益被高估。"
                    ),
                )
                return quotes_df.with_columns(
                    [
                        pl.lit(None).alias("limit_up_price"),
                        pl.lit(None).alias("limit_down_price"),
                    ]
                ), warning

            limit_df = pl.from_pandas(stk_limit_pd)
            limit_df = limit_df.select(["ts_code", "trade_date", "up_limit", "down_limit"]).rename(
                {"up_limit": "limit_up_price", "down_limit": "limit_down_price"}
            )
            limit_df = limit_df.with_columns(
                [
                    pl.col("limit_up_price").cast(pl.Float64),
                    pl.col("limit_down_price").cast(pl.Float64),
                ]
            )

            quotes_df = quotes_df.join(limit_df, on=["ts_code", "trade_date"], how="left")
            # 005-D05-04 / R21：NaN/±inf 与非正限价（停牌占位 0、负值）不是「未涨停」而是
            # 「未知」。NaN 参与大小比较恒为 False，会让撮合层把未知行静默判为未封板并成交；
            # 占位 0 则会让任意正价被判涨停。故先统一清洗为 NULL，再走下方覆盖未核实告警，
            # 与「字段缺失 = 未知」同一口径。
            quotes_df = quotes_df.with_columns(
                [
                    pl.when(
                        pl.col(name).is_not_null()
                        & pl.col(name).is_finite().fill_null(False)
                        & (pl.col(name) > 0).fill_null(False)
                    )
                    .then(pl.col(name))
                    .otherwise(None)
                    .alias(name)
                    for name in ("limit_up_price", "limit_down_price")
                ]
            )
            # ENGINE-01 / R21：整表为空是「区间内确认无限价」（limit_data_absent），但表非空
            # 却缺键或缺字段只是「覆盖未核实（未知）」——左连接后的 NULL 不得被静默当作
            # 「已确认当日无限价」。存在缺失行时产出结果级告警；完整覆盖仍返回 None，
            # 不改变撮合行为与返回结构。
            unverified = quotes_df.filter(pl.col("limit_up_price").is_null() | pl.col("limit_down_price").is_null())
            if unverified.is_empty():
                return quotes_df, None

            codes = sorted(unverified["ts_code"].unique().to_list())
            sample = "、".join(codes[:5])
            more = f" 等共 {len(codes)} 只" if len(codes) > 5 else ""
            warning = DataWarning(
                warning_type="limit_coverage_unverified",
                category=WarningCategory.DATA_QUALITY,
                start_date=start_date,
                end_date=end_date,
                affected_stock_count=len(codes),
                error_message=(
                    f"stk_limit 表在该区间覆盖不完整或数值缺失：{sample}{more} 的涨跌停价格为空，"
                    "涨跌停撮合保护对这些行是否生效未核实（未知）。"
                    "缺失字段无法参与涨停买入/跌停卖出判定，但这不代表已确认其当日未涨停/未跌停或成交可执行；"
                    "请补齐 stk_limit 覆盖后重跑。"
                ),
            )
            return quotes_df, warning
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出涨跌停价格补充异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            sanitized_msg = DataSanitizer.sanitize_error(e)
            logger.warning("[VectorBacktestEngine] Failed to enrich limit_status: %s", sanitized_msg)
            warning = DataWarning(
                warning_type="limit_enrich_failed",
                start_date=start_date,
                end_date=end_date,
                affected_stock_count=quotes_df.height,
                error_message=sanitized_msg,
            )
            return quotes_df.with_columns(
                [
                    pl.lit(None).alias("limit_up_price"),
                    pl.lit(None).alias("limit_down_price"),
                ]
            ), warning

    def _apply_qfq(self, quotes_df: pl.DataFrame) -> pl.DataFrame:
        """
        计算前复权价格，同时保留原始价格列。

        关键设计：
        1. 原始 open/high/low/close 重命名为 raw_open/raw_high/raw_low/raw_close
        2. 复权价格存储为 qfq_open/qfq_high/qfq_low/qfq_close
        3. 成交金额计算使用 raw_open/raw_close
        4. 收益计算和技术指标使用 qfq_close

        复权公式：
        adjusted_price = raw_price * adj_factor / base_adj_factor

        前视偏差防护（PIT）：
        回测以**回测区间第一交易日**的 adj_factor 为基准（base="first"），
        使历史绝对价格只依赖该时点及之前可得信息，不依赖期末（未来）除权信息，结果可复现。
        活体/技术分析展示仍用 latest-base；两者收益率与归一化绩效口径一致，仅绝对量纲不同。

        UIR-X01-105 / R21：因子**未知**（adj_factor 全空或基准为 0）时逐行输出
        ``qfq_ratio = null`` 与标记列 ``qfq_adjustment_unknown = True``：
        - 撮合层见 ratio 为 null 即拒绝成交（``portfolio._qfq_ratio`` →
          ``missing_qfq_ratio``），不会把未复权价当复权价成交；
        - ``_qfq_unknown_warning`` 在结果级产出 DataWarning（data_quality → UI unreliable）；
        - ``_calc_ic_series`` 排除被标记标的，避免未复权收益污染 IC。
        ``qfq_*`` 价格列在被标记行回退为 raw 值（保持价格序列数值连续，供净值/清算兜底），
        未知语义由 ratio=null 与标记列承载，consumer 必须以此判据消费。
        """
        if "adj_factor" not in quotes_df.columns:
            # R21：整列因子缺失同为「未知」，不得静默按恒等使用。
            # 与全空/基准为 0 分支保持同一消费契约：ratio=null 拒绝撮合，
            # 标记列驱动结果级 DataWarning 与 IC 排除。
            return quotes_df.with_columns(
                [
                    pl.col("open").alias("raw_open"),
                    pl.col("high").alias("raw_high"),
                    pl.col("low").alias("raw_low"),
                    pl.col("close").alias("raw_close"),
                    pl.col("open").alias("qfq_open"),
                    pl.col("high").alias("qfq_high"),
                    pl.col("low").alias("qfq_low"),
                    pl.col("close").alias("qfq_close"),
                    pl.lit(None, dtype=pl.Float64).alias("qfq_ratio"),
                    pl.lit(True).alias(QFQ_UNKNOWN_COL),
                ]
            )

        # Ensure sorted by ts_code and trade_date to guarantee stock contiguous rows and correctness of the first value in expression
        quotes_df = quotes_df.sort(["ts_code", "trade_date"])
        qfq_ratio = qfq_ratio_expr("adj_factor", "ts_code", ref="first")
        qfq_unknown = qfq_unknown_expr("adj_factor", "ts_code", ref="first")

        def _qfq_price(price_col: str) -> pl.Expr:
            # 未知行回退 raw：ratio 为 null 时 ``price * ratio`` 已是 null，
            # 直接置 null 会让净值/清算估值整列缺值；此处保留 raw 数值并由
            # ``qfq_ratio=null`` + 标记列表达「不可信」，成交层据此拒绝撮合。
            return (
                pl.when(pl.col(QFQ_UNKNOWN_COL))
                .then(pl.col(price_col))
                .otherwise(pl.col(price_col) * pl.col("qfq_ratio"))
                .alias(f"qfq_{price_col}")
            )

        return quotes_df.with_columns(
            [
                pl.col("open").alias("raw_open"),
                pl.col("high").alias("raw_high"),
                pl.col("low").alias("raw_low"),
                pl.col("close").alias("raw_close"),
                qfq_ratio,
                qfq_unknown,
            ]
        ).with_columns(
            [
                _qfq_price("open"),
                _qfq_price("high"),
                _qfq_price("low"),
                _qfq_price("close"),
            ]
        )

    def _qfq_unknown_warning(
        self,
        quotes_df: pl.DataFrame,
        start_date: str,
        end_date: str,
    ) -> DataWarning | None:
        """复权因子未知（全空 / 基准为 0）→ 结果级数据质量告警（UIR-X01-105）。

        「复权因子不可得」与「合法的恒等复权」是两件事（R21）。此前未知被静默当作
        恒等 1.0，回测把未复权价当复权价使用且无任何结果级提示；现在由
        ``_apply_qfq`` 的标记列在此汇成 DataWarning（category=data_quality），
        使 UI 可信度判定（unreliable）与用户可见的告警能够取得该事实。
        """
        if QFQ_UNKNOWN_COL not in quotes_df.columns:
            return None

        flagged = quotes_df.filter(pl.col(QFQ_UNKNOWN_COL).fill_null(False))
        if flagged.is_empty():
            return None

        codes = sorted(flagged["ts_code"].unique().to_list())
        sample = "、".join(codes[:5])
        more = f" 等共 {len(codes)} 只" if len(codes) > 5 else ""
        return DataWarning(
            warning_type="qfq_adjustment_unknown",
            start_date=start_date,
            end_date=end_date,
            affected_stock_count=len(codes),
            error_message=(
                f"复权因子（adj_factor）缺失或基准因子为 0：{sample}{more}。"
                "这些标的的复权价不可信，撮合层已拒绝成交、IC 已排除其未复权收益；"
                "回测结论不含这些标的，请补齐复权因子后重跑。"
            ),
        )

    def _compute_avg_daily_volume(self, quotes_df: pl.DataFrame) -> pl.DataFrame:
        """
        计算每只股票的前20日平均成交量。

        avg_daily_volume 用于滑点模型计算交易冲击成本：
        - participation = trade_volume / avg_daily_volume
        - slippage_bps * (1 + participation * factor)

        使用 rolling_mean 窗口计算，min_samples=5 允许部分窗口。
        vol 列的 null/NaN（数据缺失）填 0 后再计算，避免污染窗口均值。

        BT-06：Tushare daily_quotes.vol 单位为「手」（1 手 = 100 股）。此处统一换算为
        「股」，使 avg_daily_volume 与订单股数（shares，单位「股」）口径一致，
        否则 participation 被放大 100 倍，滑点被系统性高估一两个数量级。
        换算因子与 data.constants.DAILY_QUOTES_VOL_UNIT（"lot"）对应：1 lot = 100 股。
        """
        if "vol" not in quotes_df.columns:
            return quotes_df

        # 1 手 = 100 股（BT-06，与 data.constants.DAILY_QUOTES_VOL_UNIT 一致）
        _LOT_TO_SHARE = 100

        avg_vol_expr = (
            pl.col("vol")
            .cast(pl.Float64)
            .fill_null(0.0)
            .fill_nan(0.0)
            .mul(_LOT_TO_SHARE)
            .shift(1)
            .rolling_mean(window_size=20, min_samples=5)
            .over("ts_code")
            .alias("avg_daily_volume")
        )

        return quotes_df.with_columns(avg_vol_expr)

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _load_benchmark(self, trade_dates: list[date]) -> pl.DataFrame:
        start_str = trade_dates[0].strftime("%Y%m%d")
        end_str = trade_dates[-1].strftime("%Y%m%d")

        benchmark_pd = await self.cache.get_index_daily_range(
            ts_code_list=[self.config.benchmark_code],
            start_date=start_str,
            end_date=end_str,
        )

        if benchmark_pd is None or benchmark_pd.empty:
            return pl.DataFrame()

        return pl.from_pandas(benchmark_pd)

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _generate_signals(
        self,
        strategy: BaseStrategy,
        params: dict | None,
        trade_dates: list[date],
        progress_callback: Callable[[float, Message], None] | None = None,
        failed_signal_dates: list[dict] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> pl.DataFrame:
        signals_list = []
        # D05-09：weekly/monthly 的撮合（_simulate_trades）与 IC（_calc_ic_series）只消费
        # _build_rebalance_plan 推导的执行日；信号层必须同口径。逐日跑策略会让非调仓日的
        # 标的污染 target_codes 行情裁剪（limit_coverage/qfq/预热告警误判为数据不可信），
        # 其策略失败还会进入 failed_signal_dates / fail_fast，并产生成倍冗余开销。
        # daily 频率逐日不变；signal 频率的调仓日依赖实际信号，无法静态预判，同样保持逐日。
        if self.config.rebalance_freq in ("weekly", "monthly"):
            # signals_by_date 对周/月频不参与判定（仅 signal 频率需要），传 None 即可。
            rebalance_set = set(self._build_rebalance_plan(trade_dates, None, self.config.rebalance_freq))
            signal_indices = [i for i in range(len(trade_dates) - 1) if trade_dates[i + 1] in rebalance_set]
        else:
            signal_indices = list(range(len(trade_dates) - 1))

        # D05-13: 预载缓存仅在信号生成阶段被 build_context 消费；后续 get_stock_meta/
        # 行情加载/撮合/绩效均不再读取。无论正常返回、策略异常还是取消（CancelledError），
        # 退出本方法前都立即释放，避免大区间预载与全区间 quotes/positions 同驻内存
        # 直至引擎实例回收。
        try:
            if trade_dates:
                # Preload all required tables for the backtest date range
                await self.data_provider.preload_range(trade_dates[0], trade_dates[-1])

            total_tasks = len(signal_indices)
            for seq, i in enumerate(signal_indices):
                signal_date = trade_dates[i]
                if cancel_check and cancel_check():
                    logger.warning("[VectorBacktestEngine] Cancelled during signal generation at %s", signal_date)
                    break

                try:
                    context = await self.data_provider.build_context(
                        signal_date,
                        disable_ai=self.config.disable_ai,
                    )
                    context["params"] = params or {}

                    execution_date = trade_dates[i + 1]
                    signal_df = await self.strategy_adapter.generate_signal(
                        strategy=strategy,
                        context=context,
                        signal_date=signal_date,
                        execution_date=execution_date,
                        position_sizing=self.config.position_sizing,
                    )

                    if signal_df is not None and not signal_df.is_empty():
                        signals_list.append(signal_df)
                except asyncio.CancelledError:
                    raise
                # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出信号生成异常. upgrade: 策略层重构时统一走 classify_error.
                except Exception as e:
                    sanitized_msg = DataSanitizer.sanitize_error(e)
                    logger.warning("[Backtest] Strategy failed on %s: %s", signal_date, sanitized_msg)
                    if failed_signal_dates is not None:
                        failed_signal_dates.append({"date": signal_date, "error": sanitized_msg})
                    if self.config.fail_fast:
                        raise

                if progress_callback and seq % 10 == 0:
                    progress = 0.1 + 0.4 * (seq / total_tasks)
                    progress_callback(
                        progress, Message("backtest_progress_processing", {"date": signal_date.isoformat()})
                    )

            if not signals_list:
                return pl.DataFrame()

            return pl.concat(signals_list)
        finally:
            self.data_provider.clear_preloaded()

    def _is_rebalance_day(
        self,
        exec_date: date,
        trade_dates: list[date],
        signals_by_date: dict[tuple[date, ...], pl.DataFrame],
        rebalance_freq: str,
    ) -> bool:
        if rebalance_freq == "daily":
            # D4-02: T0 只在收盘生成信号，最早于 T1 成交，故 T0 不是可执行调仓日（也不得
            # 计入 empty_signal_days）；T1 起每日调仓，与修复前 idx >= 1 的判定等价，
            # 且保持 O(1)/日（无需在交易日历上做线性查找）。
            return not trade_dates or exec_date != trade_dates[0]

        if rebalance_freq == "signal":
            # D4-3: 复用 _simulate_trades 预构建的按日分区结构，O(1) 判定。
            # 契约不变：有信号即再平衡，无信号不调仓。
            return (exec_date,) in signals_by_date

        try:
            idx = trade_dates.index(exec_date)
        except ValueError:
            return False

        # D4-02: 周/月周期下 T0 只在收盘生成信号，该信号最早于 T1 成交；T1 是首个可
        # 执行交易日，必须无条件建仓。否则 T0/T1 同周或同月时，周期边界判定会让首批
        # 信号整周/整月无法执行（100% 空仓踏空）。
        if rebalance_freq in ("weekly", "monthly"):
            if idx == 0:
                return False
            if idx == 1:
                return True

        if idx == 0:
            return True  # 未知频率沿用原行为

        prev_date = trade_dates[idx - 1]

        if rebalance_freq == "weekly":
            return exec_date.isocalendar()[1] != prev_date.isocalendar()[1]

        if rebalance_freq == "monthly":
            return exec_date.month != prev_date.month

        return True

    def _simulate_trades(
        self,
        signals: pl.DataFrame,
        quotes_df: pl.DataFrame,
        trade_dates: list[date],
        stock_meta: dict[str, dict] | None = None,
        delist_stats: dict[str, float | int] | None = None,
        *,
        suspended_keys: set[tuple[str, date]] | _UnsetType | None = _UNSET,
        sizing_stats: dict[str, int] | None = None,
    ) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame, list[str], int]:
        """撮合整段回测。

        005-D05-12：停牌键集合与仓位分配统计改为显式参数/out-param——``run()`` 传入
        本次运行的局部值，不再依赖实例属性，避免同一引擎实例复用时状态串台。
        未传参的直测/旧调用回退旧契约（读 ``self._suspended_keys`` / 写
        ``self._last_sizing_stats``），保持向后兼容。
        """
        if signals.is_empty():
            # D4-02: 与有信号路径的统计口径一致——固定周期下每个调仓执行日都因无信号
            # 计入 empty_signal_days（T0 不是调仓日，绝不计数）；signal 频率无信号即无
            # 调仓日，计数为 0。
            empty_rebalance_days = self._build_rebalance_plan(trade_dates, {}, self.config.rebalance_freq)
            self._publish_sizing_stats(sizing_stats, attempts=0, degraded=0)
            return (
                pl.DataFrame(),
                pl.DataFrame(),
                pl.DataFrame(),
                [],
                len(empty_rebalance_days),
            )

        if suspended_keys is _UNSET:
            suspended_keys = getattr(self, "_suspended_keys", None)

        # BT-03 MAJOR-02: 透传区间停牌键，供 simulator 区分停牌/数据缺口。
        simulator = PortfolioSimulator(
            self.config,
            self.cost_model,
            stock_meta=stock_meta,
            suspended_keys=suspended_keys,
        )

        # PERF-C1: Pre-group by date via partition_by to avoid O(N*M) loop filters.
        # partition_by(as_dict=True) returns tuple keys like (date,), so we look up with (exec_date,).
        # Use df.clear() as default to preserve schema (matches original filter behavior on no match).
        signals_by_date = dict(signals.partition_by("execution_date", as_dict=True)) if not signals.is_empty() else {}
        quotes_by_date = dict(quotes_df.partition_by("trade_date", as_dict=True)) if not quotes_df.is_empty() else {}

        # D12-006: 调仓日集合由唯一调仓计划推导，与 IC 持有期退出日同源。
        rebalance_days = set(self._build_rebalance_plan(trade_dates, signals_by_date, self.config.rebalance_freq))

        for exec_date in trade_dates:
            day_signals = signals_by_date.get((exec_date,), signals.clear())
            day_quotes = quotes_by_date.get((exec_date,), quotes_df.clear())
            simulator.process_day(exec_date, day_signals, day_quotes, exec_date in rebalance_days)

        if delist_stats is not None:
            delist_stats["delist_liquidation_count"] = simulator.delist_liquidation_count
            delist_stats["delist_loss_amount"] = simulator.delist_loss_amount

        # D4-07 / R21：记录仓位分配实际生效统计，供结果元数据标注真实加权方式。
        self._publish_sizing_stats(
            sizing_stats,
            attempts=simulator.position_sizing_attempts,
            degraded=simulator.position_sizing_degraded_attempts,
        )

        return simulator.get_results()

    def _calc_ic_series(
        self,
        signals: pl.DataFrame,
        quotes_df: pl.DataFrame,
        trade_dates: list[date],
    ) -> tuple[pl.Series, list[date], list[int]]:
        """
        计算 IC 序列（持有期对齐版本）。

        关键设计：
        1. 根据 rebalance_freq 确定持有期
        2. forward_return = 执行价到下一次调仓执行价的收益
        3. 使用复权价格计算收益（qfq_close）
        4. 下一次调仓日由与撮合层同一调仓计划（``_build_rebalance_plan``）推导：
           ``signal`` 频率只取实际有信号的执行日，不再退化为「次交易日」；
           区间内无后续调仓日的信号按截尾跳过。
        5. 只有调仓计划内的执行日才构成 IC 样本（D4-06）：周/月频下非调仓计划日
           不发生交易，其「入场」是虚拟样本，不得进入 IC 序列。

        返回 ``(ic_values, ic_dates, ic_sample_sizes)``，``ic_dates[i]`` 为
        ``ic_values[i]`` 对应的信号日期（即 ``trade_dates[i]``，非执行日期），
        供 IC 图横轴显示日期。
        """
        if signals.is_empty():
            return pl.Series([], dtype=pl.Float64), [], []

        # UIR-X01-105：复权因子未知的标的其 qfq 价格是未复权口径，其「收益率」会污染
        # IC 估计（未知 ≠ 恒等，R21），显式排除；结果级 DataWarning 已在 _load_quotes 产出。
        if QFQ_UNKNOWN_COL in quotes_df.columns:
            quotes_df = quotes_df.filter(~pl.col(QFQ_UNKNOWN_COL).fill_null(False))

        # PERF-C2: Pre-group by date via partition_by to avoid O(N*M) loop filters.
        # Unpack tuple keys (k[0]) to plain date values for direct .get(date) lookup.
        quotes_by_date = (
            {k[0]: v for k, v in quotes_df.partition_by("trade_date", as_dict=True).items()}
            if not quotes_df.is_empty()
            else {}
        )
        signals_by_date = (
            {k[0]: v for k, v in signals.partition_by("signal_date", as_dict=True).items()}
            if not signals.is_empty()
            else {}
        )
        # D12-006: 执行日分区与撮合层一致（signal 频率的调仓日集合即实际有信号的执行日）。
        signals_by_exec_date = dict(signals.partition_by("execution_date", as_dict=True))
        rebalance_plan = self._build_rebalance_plan(
            trade_dates,
            signals_by_exec_date,
            self.config.rebalance_freq,
        )
        # D4-06: 撮合层只在调仓计划日交易（portfolio 以 is_rebalance 控制调仓）。周/月频下
        # 非计划执行日的「入场」从未发生，且调仓前一日信号只剩 1 天持有期、调仓首日为完整
        # 周期，混入不等长窗口会扭曲 IC 均值与 IR；仅保留计划内执行日，使每期 IC 严格对应
        # execution_date → next_rebalance_date 的真实持有窗口。
        rebalance_set = set(rebalance_plan)

        ic_values = []
        ic_dates = []
        ic_sample_sizes = []

        for i, signal_date in enumerate(trade_dates[:-1]):
            execution_date = trade_dates[i + 1]

            if execution_date not in rebalance_set:
                continue

            day_signals = signals_by_date.get(signal_date, pl.DataFrame())

            if day_signals.is_empty():
                continue

            execution_quotes = quotes_by_date.get(execution_date)
            if execution_quotes is None:
                continue

            next_rebalance_date = self._next_rebalance_date_in_plan(rebalance_plan, execution_date)

            if next_rebalance_date is None:
                continue

            next_rebalance_quotes = quotes_by_date.get(next_rebalance_date)
            if next_rebalance_quotes is None:
                continue

            signal_quotes = day_signals.join(execution_quotes, on="ts_code", how="inner").join(
                next_rebalance_quotes, on="ts_code", how="inner", suffix="_exit"
            )

            # D1-m2: 入场价与出场价均按 execution_price 对称选择列，避免
            # next_open 时「开盘买→收盘卖」的隔夜混合口径与撮合层（portfolio.py 变更同口径）
            # 不一致；next_close 时仍为「收盘买→收盘卖」，行为与修复前一致。
            use_open = self.config.execution_price != "next_close"
            entry_price_col = "qfq_open" if use_open else "qfq_close"
            exit_price_col = "qfq_open_exit" if use_open else "qfq_close_exit"

            # D4-01: 先按「有效可交易样本」掩码过滤，再判样本量。join 后总行数包含
            # 价格缺失/非正值、signal_rank 非有限、停牌（is_tradable=False）等无效行；
            # 直接以总行数比较 min_ic_sample_size 会把无效样本计入统计门槛，并让
            # 零方差/全等秩的 Spearman 返回 NaN 污染 ic_series。
            # 入场/出场价须有限且为正（非正值收益无经济含义）；行情带 is_tradable
            # 时（停牌 enrich 结果）入场与出场均须可交易，缺列（历史测试/无 enrich）
            # 视为可交易，与撮合层乐观降级口径一致。
            # 显式 cast(Float64, strict=False)：价格列在因子全缺分支可能为 Decimal，
            # 直接 is_finite 会抛 InvalidOperationError；cast 后统一按浮点判定。
            entry_price = pl.col(entry_price_col).cast(pl.Float64, strict=False)
            exit_price = pl.col(exit_price_col).cast(pl.Float64, strict=False)
            valid_mask = (
                entry_price.is_not_null()
                & entry_price.is_finite()
                & (entry_price > 0)
                & exit_price.is_not_null()
                & exit_price.is_finite()
                & (exit_price > 0)
                & pl.col("signal_rank").is_not_null()
                & pl.col("signal_rank").cast(pl.Float64, strict=False).is_finite()
            )
            if "is_tradable" in signal_quotes.columns:
                valid_mask = valid_mask & pl.col("is_tradable").fill_null(True)
            if "is_tradable_exit" in signal_quotes.columns:
                valid_mask = valid_mask & pl.col("is_tradable_exit").fill_null(True)
            signal_quotes = signal_quotes.filter(valid_mask)
            n_valid = len(signal_quotes)

            # BT-07 / D4-01: 有效样本数低于 max(3, min_ic_sample_size) 时该期 IC 无统计意义
            # （Spearman 秩相关在 n<3 无定义；n<10 只能取少量离散值，是纯噪声而非弱信号），剔除。
            if n_valid < max(3, self.config.min_ic_sample_size):
                continue

            forward_return = signal_quotes.select(
                [
                    "ts_code",
                    "signal_rank",
                    ((exit_price / entry_price - 1) * 100).alias("fwd_ret"),
                ]
            )

            ic = BacktestMetrics.calc_ic(
                forward_return["signal_rank"],
                forward_return["fwd_ret"],
            )
            # D4-01: 相关系数非有限（零方差/全等秩）时 calc_ic 返回 None，该期 IC 属
            # 「未测量」，不得以 0.0/NaN 占位（R21）。三列共用同一有效掩码，仅在可测量
            # 时同步追加，保证 ic_series / ic_dates / ic_sample_sizes 严格对齐。
            if ic is None:
                continue
            ic_values.append(ic)
            ic_dates.append(signal_date)  # 与 ic 同步记录信号日期（trade_dates[i]）
            # BT-07: 记录该期有效样本数，供 ic_mean 按样本数加权与 ic_median_n 统计。
            ic_sample_sizes.append(n_valid)

        assert len(ic_values) == len(ic_dates) == len(ic_sample_sizes)
        return pl.Series(ic_values, dtype=pl.Float64), ic_dates, ic_sample_sizes

    def _build_rebalance_plan(
        self,
        trade_dates: list[date],
        signals_by_date: dict[tuple[date, ...], pl.DataFrame] | None,
        rebalance_freq: str,
    ) -> list[date]:
        """按与撮合层相同的判定口径（``_is_rebalance_day``）生成调仓执行日序列。

        D12-006：调仓日集合是唯一来源——撮合层按该集合判定 ``is_rebalance``，
        IC 持有期退出日也在同一集合上取「下一个」，避免二者各自推导导致口径漂移。
        ``signal`` 频率必须传入按 ``execution_date`` 分区的信号：该频率只在
        **实际有信号的执行日**调仓，无信号日不构成调仓日。
        """
        by_date = signals_by_date or {}
        return [
            exec_date
            for exec_date in trade_dates
            if self._is_rebalance_day(exec_date, trade_dates, by_date, rebalance_freq)
        ]

    @staticmethod
    def _next_rebalance_date_in_plan(rebalance_plan: list[date], execution_date: date) -> date | None:
        """返回调仓计划中严格晚于 ``execution_date`` 的第一个调仓日；无后续返回 None（截尾）。"""
        idx = bisect_right(rebalance_plan, execution_date)
        return rebalance_plan[idx] if idx < len(rebalance_plan) else None

    def _get_next_rebalance_date(
        self,
        execution_date: date,
        trade_dates: list[date],
        rebalance_freq: str,
        signals_by_date: dict[tuple[date, ...], pl.DataFrame] | None = None,
    ) -> date | None:
        """返回 ``execution_date`` 之后的下一个实际调仓执行日。

        ``signal`` 频率需传入按 ``execution_date`` 分区的信号；未传时该频率没有
        可判定的调仓日（返回 None），不得退化为「次交易日」近似。
        """
        plan = self._build_rebalance_plan(trade_dates, signals_by_date, rebalance_freq)
        return self._next_rebalance_date_in_plan(plan, execution_date)

    def _calc_benchmark_returns(
        self,
        benchmark_df: pl.DataFrame,
        trade_dates: list[date],
    ) -> tuple[pl.Series, DataWarning | None]:
        """
        计算 Benchmark 日收益序列。

        注意：IndexDaily.pct_chg 字段单位是"百分比"（如 1.5 表示 1.5%），
        需要除以 100 转换为小数形式（如 0.015）。

        这与 DailyQuotes.pct_chg 字段一致，都是百分比单位。

        D1-M1：基准缺失的交易日保留 null（禁止用 0.0 伪装成"基准零涨跌"），
        否则相对指标（信息比率/跟踪误差/月度超额）会把策略自身收益误判为超额收益。
        缺失情况通过返回的 DataWarning 上报，由调用方接入 all_warnings，
        最终驱动 backtest_view_model 的 `unreliable` 判定。

        005-D05-10：`trade_date` 先归一为 Date（Utf8/Datetime/Date 均可），同日期去重；
        `pct_chg` 的非有限值（NaN/±inf）与无法解析的日期一并按「缺失」计（null +
        benchmark_data_partial），不再透传为有效涨跌。
        """
        if benchmark_df.is_empty():
            return (
                pl.Series([None] * len(trade_dates), dtype=pl.Float64),
                DataWarning(
                    warning_type="benchmark_data_absent",
                    start_date=trade_dates[0].strftime("%Y%m%d"),
                    end_date=trade_dates[-1].strftime("%Y%m%d"),
                    affected_stock_count=0,
                    error_message=f"基准 {self.config.benchmark_code} 在该区间无数据，超额收益类指标不可用。",
                ),
            )

        # 005-D05-10: 基准 trade_date 统一归一为 pl.Date，覆盖实际可能出现的三种输入——
        # Utf8（"20240102" / "2024-01-02"）、Datetime（含带时区，取其日历时区的日历日）、
        # 已是 Date。此前只处理 Utf8，Datetime/Date 输入会与 date 型净值曲线 join 时因
        # dtype 不一致抛 SchemaError；解析失败的行置 null（按缺失上报），不得中断回测。
        td_dtype = benchmark_df["trade_date"].dtype
        if isinstance(td_dtype, pl.Datetime):
            date_expr = pl.col("trade_date").dt.date()
        elif td_dtype == pl.Date:
            date_expr = pl.col("trade_date")
        else:
            # str.replace 只替换首个匹配（"2024-01-05"→"202401-05"），必须用 replace_all；
            # strict=False：无法解析的日期转 null（缺失），而非抛错。
            date_expr = (
                pl.col("trade_date").cast(pl.String).str.replace_all("-", "").str.to_date("%Y%m%d", strict=False)
            )
        bm = benchmark_df.with_columns(date_expr.alias("trade_date"))

        # 005-D05-10 / R21: pct_chg 统一为 Float64，非有限值（NaN/±inf）置 null——NaN 既不是
        # 「零涨跌」也不是有效观测，透传会让信息比率与月度统计的 fill_nan(0.0) 把「已知不可信」
        # 渲染成「基准零涨跌」，并使 partial 告警漏报（null_count 不计 NaN）。
        pct_chg = pl.col("pct_chg").cast(pl.Float64, strict=False)
        bm = bm.with_columns(
            pl.when(pct_chg.is_finite()).then(pct_chg).otherwise(None).alias("pct_chg"),
        )

        # 005-D05-10: 基准同一 trade_date 重复（多源合并/回补）会让 join 行数膨胀，破坏
        # 「返回序列按行位置与 trade_dates 对齐」的契约，故去重保留最后一条；排序让有效值
        # 排在后面，避免「最后一条缺失」覆盖同日期已有有效涨跌而伪造 partial 缺失。
        bm = bm.sort(pl.col("pct_chg").is_null(), descending=True, maintain_order=True).unique(
            subset=["trade_date"],
            keep="last",
            maintain_order=True,
        )

        # 构建 trade_dates DataFrame 并 join；缺失日产生 null，不填充
        # D4.2: 返回值按行位置与 trade_dates 对齐（下游 _calc_period_stats 按位置拼接），
        # Polars 2.x 起 join 不再默认保证左表行序，故显式 maintain_order="left" 固化该契约。
        trade_dates_df = pl.DataFrame({"trade_date": trade_dates})
        joined = trade_dates_df.join(bm, on="trade_date", how="left", maintain_order="left")
        returns = joined["pct_chg"] / 100

        # 005-D05-10: pct_chg 已在 join 前归零为非有限→null，故此处 null 数即「基准缺失
        # （含无法解析日期、NaN/±inf）」交易日数，保证 NaN 也能触发 benchmark_data_partial。
        missing = int(returns.null_count())
        warning = None
        if missing:
            warning = DataWarning(
                warning_type="benchmark_data_partial",
                start_date=trade_dates[0].strftime("%Y%m%d"),
                end_date=trade_dates[-1].strftime("%Y%m%d"),
                affected_stock_count=missing,
                error_message=f"基准在 {missing} 个交易日缺失，相对指标按有效交易日子集计算。",
            )

        return returns, warning

    def _calc_period_stats(
        self,
        nav_curve: pl.Series,
        daily_returns: pl.Series,
        benchmark_returns: pl.Series,
        trade_dates: list[date],
    ) -> pl.DataFrame:
        year_months = [f"{d.year}-{d.month:02d}" for d in trade_dates]

        # D4-02: 对齐 calc_information_ratio / _calc_benchmark_returns 口径。T0 是净值
        # 锚点（daily_return[0] 恒为 null，见 BacktestMetrics.calc_daily_returns），而
        # benchmark_return[0] 来自 T0 当日 pct_chg 且非空；若参与首月乘积，基准会比策略
        # 多算 T0 一天涨跌，使月度超额错位。此处显式排除 T0 基准收益——它是锚点而非
        # 「基准缺失日」（缺失告警仍由 _calc_benchmark_returns 依据原始数据产出）。
        if len(benchmark_returns) > 0:
            benchmark_returns = pl.concat(
                [pl.Series([None], dtype=pl.Float64), benchmark_returns[1:]],
            )

        # D4-05: 策略侧有效收益日计数同样排除 T0 锚点，与基准侧（上面已置 None）口径一致。
        # 生产环境 daily_return[0] 按契约恒为 null，此处主要为显式契约对齐。
        if len(daily_returns) > 0:
            strat_returns_for_count = pl.concat(
                [pl.Series([None], dtype=pl.Float64), daily_returns[1:]],
            )
        else:
            strat_returns_for_count = daily_returns

        df = pl.DataFrame(
            {
                "trade_date": trade_dates,
                "year_month": year_months,
                "nav": nav_curve,
                "daily_return": daily_returns,
                "benchmark_return": benchmark_returns,
                "_strat_return_for_count": strat_returns_for_count,
            }
        )

        # BT-04: 月度聚合必须区分「基准该月完全无数据」与「基准该月确实涨了 0%」。
        # polars `count()` 不计 null，`product()` 会跳过 null（空积为 1.0，减 1 得 0.0），
        # 若直接用 product 会把「基准缺失」伪装成「基准零涨跌」，使月度超额等于策略自身收益。
        # 故将有效样本数 `_bm_valid_days` 与乘积 `_bm_raw` 分开算。
        # D4-05: 部分缺失同样不可比——monthly_return 复利全月策略收益，若基准只覆盖其中
        # 若干天，两者相减即为伪造超额（R21）。因此只有两侧有效交易日数完全一致且基准
        # 至少有一天时才给出基准收益，否则显式置 None（缺失不伪造）。
        # 005-D05-03：分组前必须按交易日排序并预置「上一交易日净值」——`group_by` 默认不保证
        # 组内行序，而 `first()/last()` 依赖行序；非首月基期须取上月末净值，否则
        # `end_nav / start_nav - 1 != monthly_return`（基期错位）。
        monthly = (
            df.sort("trade_date")
            .with_columns(pl.col("nav").shift(1).alias("_prev_nav"))
            .group_by("year_month", maintain_order=True)
            .agg(
                [
                    # 005-D05-03：连乘结果、有效收益日数、是否爆仓、基期净值分开算，由下方 when 链统一裁决。
                    # 单靠 product 会把爆仓日（收益为 null）跳过，把 -100% 伪装成正收益（R21）。
                    ((pl.col("daily_return").fill_nan(0.0) + 1).product() - pl.lit(1.0)).alias("_compound"),
                    pl.col("daily_return").is_not_null().sum().alias("_valid_return_days"),
                    (pl.col("nav") <= 0).fill_null(False).any().alias("_has_bust"),
                    pl.col("_prev_nav").first().fill_null(pl.col("nav").first()).alias("start_nav"),
                    pl.col("nav").last().alias("end_nav"),
                    pl.col("benchmark_return").count().alias("_bm_valid_days"),
                    pl.col("_strat_return_for_count").count().alias("_strat_valid_days"),
                    ((pl.col("benchmark_return").fill_nan(0.0) + 1).product() - pl.lit(1.0)).alias("_bm_raw"),
                ]
            )
            .sort("year_month")
            .with_columns(
                # 005-D05-03：三态裁决（R21 不伪造），顺序不可交换——
                #   ① 基期净值缺失/非正（爆仓后续月，已无本金可复利）→ None，必须排最前；
                #   ② 组内出现 nav <= 0（爆仓）→ -1.0。爆仓日及之后的收益按 `calc_daily_returns`
                #      一律为 null，若爆仓发生在该月首个交易日则整月收益全 null——此时若先判
                #      「无有效收益日」会把「本金归零」降级为 None，故爆仓判定必须先于空值判定；
                #      口径：本金归零按 -100% 记账（非零负净值的月度收益无定义，仍按爆仓分支处理，
                #      本函数不扩围引入负净值专属口径）；
                #   ③ 组内无有效收益日（单日首月、收益全缺且未爆仓）→ None；
                #   ④ 其余按日收益连乘。
                pl.when(pl.col("start_nav").is_null() | (pl.col("start_nav") <= 0))
                .then(None)
                .when(pl.col("_has_bust"))
                .then(pl.lit(-1.0))
                .when(pl.col("_valid_return_days") == 0)
                .then(None)
                .otherwise(pl.col("_compound"))
                .alias("monthly_return"),
            )
            .with_columns(
                # 两侧有效交易日数任一方向不一致（基准缺日或策略缺日）都不给月度基准，
                # excess_return 随 benchmark_return 为 null 而 null。
                pl.when(
                    (pl.col("_bm_valid_days") > 0) & (pl.col("_bm_valid_days") == pl.col("_strat_valid_days")),
                )
                .then(pl.col("_bm_raw"))
                .otherwise(None)
                .alias("benchmark_return"),
            )
            .with_columns((pl.col("monthly_return") - pl.col("benchmark_return")).alias("excess_return"))
            # 005-D05-03：丢弃临时列并固定输出列顺序，保持列集与原实现一致
            # （year_month/monthly_return/benchmark_return/excess_return/start_nav/end_nav）
            .select(
                ["year_month", "monthly_return", "benchmark_return", "excess_return", "start_nav", "end_nav"],
            )
        )

        return monthly
