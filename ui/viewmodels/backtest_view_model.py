"""回测 ViewModel

遵循项目 MVVM 模式（V1 声明式范式）：
- frozen dataclass BacktestState + subscribe/_notify
- 调用 BacktestService 运行回测
- 通过 TaskManager.submit_task() 异步执行
- 回测结果拆解为渲染就绪字段放入 state (D11, L771 合规, 无 dual-track version + property)
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from data.constants import DEFAULT_BENCHMARK_INDEX
from data.cache.cache_manager import CacheManager
from services.backtest_service import BacktestService
from services.task_manager import TERMINAL_STATUSES, AppTask, TaskManager, TaskStatus
from strategies.backtest.config import BacktestConfig, BacktestResult, BacktestStatus, DataWarning, WarningCategory
from strategies.base_strategy import get_strategy_registry
from ui.viewmodels import Message
from ui.viewmodels.observable_mixin import ObservableViewModelMixin
from utils.error_classifier import log_classified
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

TASK_NAME_PREFIX = "backtest"

# UX-01 细化: 「查看详情」展开的明细上限 (仅展示前 N 条失败交易日, 其余以溢出文案计数).
_FAILED_DETAIL_CAP = 20
# UX-01 细化: 被跳过订单的 reason 列值 → i18n key (VM 只产出 i18n key, 不感知 locale).
_SKIP_REASON_I18N = {
    "no_quote": "backtest_skip_no_quote",
    "suspended": "backtest_skip_suspended",
    "down_limit": "backtest_skip_down_limit",
    "up_limit": "backtest_skip_up_limit",
    "insufficient_cash": "backtest_skip_insufficient_cash",
    "invalid_price": "backtest_skip_invalid_price",
    # 前复权比例缺失：portfolio 拒绝成交（避免未复权价被误当复权价），与价格无效区分归因
    "missing_qfq_ratio": "backtest_skip_missing_qfq_ratio",
    # BT-05: 单笔预算不足一手（与现金余额无关），与 insufficient_cash 区分归因
    "lot_size_indivisible": "backtest_skip_lot_size_indivisible",
    # D4-03: 可动用现金已低于现金预留线（含停牌/跌停冻结旧仓场景），不击穿预留垫
    "cash_reserve_floor": "backtest_skip_cash_reserve_floor",
    # D4-03: 新开仓槽位已耗尽（冻结旧仓占用 max_position_count），跳过新标的
    "position_slots_exhausted": "backtest_skip_position_slots_exhausted",
}
_SKIP_REASON_UNKNOWN = "backtest_skip_unknown"

# Task 8.3: 选股→回测参数透传 — 模块级 pending prefill stash.
# 选股页跳转前写入, 回测页 mount 时 consume_pending_prefill() 读取并清空.
# 单次消费语义, 无持久化 (YAGNI: 跨视图临时传递, 不引入全局状态服务).
_pending_prefill: dict[str, object] = {}


def set_pending_prefill(strategy_key: str, params: dict | None = None) -> None:
    """选股页调用: 暂存待透传的 strategy_key + params (Task 8.3)."""
    _pending_prefill.clear()
    _pending_prefill["strategy_key"] = strategy_key
    _pending_prefill["params"] = dict(params) if params else {}


def consume_pending_prefill() -> dict[str, object] | None:
    """回测页 mount 时调用: 读取并清空 pending prefill (单次消费).

    Returns:
        含 strategy_key/params 的 dict, 或 None 表示无待消费 prefill.
    """
    if not _pending_prefill:
        return None
    data = dict(_pending_prefill)
    _pending_prefill.clear()
    return data


@dataclass(frozen=True)
class TradeRow:
    """回测成交记录行 (D11: 渲染就绪, 与 engine trades DataFrame 列对齐).

    列对应 portfolio.py trades_list: trade_date / ts_code / action /
    price / volume / realized_pnl (buy 记录 realized_pnl=0).
    """

    trade_date: str
    ts_code: str
    action: str
    price: float
    volume: float
    realized_pnl: float


def _to_trade_rows(trades_df: Any) -> tuple[TradeRow, ...]:
    """BacktestResult.trades (pl.DataFrame) → tuple[TradeRow, ...] (D11 拆解)."""
    if trades_df is None or trades_df.is_empty():
        return ()
    return tuple(
        TradeRow(
            trade_date=str(r.get("trade_date", "")),
            ts_code=r.get("ts_code", "") or "",
            action=r.get("action", "") or "",
            price=float(r.get("price", 0) or 0),
            volume=float(r.get("volume", 0) or 0),
            realized_pnl=float(r.get("realized_pnl", 0) or 0),
        )
        for r in trades_df.iter_rows(named=True)
    )


def _optional_ratio(value: Any) -> float | None:
    """月表收益映射：缺失（None / NaN / inf）保持 None，有效 0.0 保持 0.0。

    R21: 引擎在基准整月缺失时显式置 None（BT-04），此处不得回填 0 —— 否则
    「未测量」会被渲染成「恰好零收益」，与真实 0 无法区分。旧历史数据缺列
    （``r.get`` 得 None）或携带 NaN 的快照同样按缺失处理。
    """
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _to_period_stats_rows(
    period_df: Any,
) -> tuple[tuple[str, float | None, float | None, float | None], ...]:
    """BacktestResult.period_stats (pl.DataFrame) → 渲染行 (D11 拆解).

    行 = (year_month, monthly_return, benchmark_return, excess_return), 均为原始值,
    View 渲染时格式化百分比. 收益三项缺失时保持 None（R21），由 View 渲染 N/A.
    """
    if period_df is None or period_df.is_empty():
        return ()
    return tuple(
        (
            str(r.get("year_month", "") or ""),
            _optional_ratio(r.get("monthly_return")),
            _optional_ratio(r.get("benchmark_return")),
            _optional_ratio(r.get("excess_return")),
        )
        for r in period_df.iter_rows(named=True)
    )


def _to_date_strings(dates: Sequence[date | str] | None) -> tuple[str, ...]:
    """统一 date/str 为 ``%Y-%m-%d`` 字符串元组 (回测图表横轴日期)。

    处理对象: polars Date 列 ``.to_list()`` 产出的 ``datetime.date``、原生 ``date``、
    以及已是 ``%Y-%m-%d`` 或透明裸串的 ``str`` (str 输入直接透传, 不二次格式化)。
    空/None 输入返回空元组。
    """
    if not dates:
        return ()
    out: list[str] = []
    for d in dates:
        if d is None:
            continue
        out.append(d if isinstance(d, str) else d.strftime("%Y-%m-%d"))
    return tuple(out)


def _build_benchmark_curve(nav0: float, returns: Sequence[float | None]) -> tuple[float, ...]:
    """递推构造基准相对净值曲线 (基准对比系列, 与净值曲线同起点对齐)。

    bench[0] = nav0 (与策略净值首点显式对齐锚点);
    bench[i] = bench[i-1] * (1 + returns[i]) (i >= 1)。

    ``returns`` 为基准日收益序列, 与净值曲线等长 (索引相互对齐交易日);
    空输入返回空元组。返回长度恒等于 ``len(returns)``。
    D1-M1: 基准缺失日收益为 None，无当日数据，曲线沿用上一净值（平坦段），
    避免 ``1.0 + None`` 崩溃；缺失日被基准告警 (benchmark_data_partial/absent) 提示。
    """
    if not returns:
        return ()
    curve = [nav0]
    for r in returns[1:]:
        if r is None:
            curve.append(curve[-1])
        else:
            curve.append(curve[-1] * (1.0 + r))
    return tuple(curve)


def _assess_credibility(
    result: BacktestResult,
) -> tuple[Literal["ok", "degraded", "unreliable"], tuple[Message, ...], int, int]:
    """评估回测结果可信度，产出 (level, warnings, skipped_count, failed_count)。

    UX-01: 将回测引擎的三类可信度信号汇总为可渲染的告警状态，供 View 在结果区
    顶部展示。VM 只产出 i18n key (Message)，不感知 locale (CLAUDE.md §3.2 MVVM)。

    严重性分级（MAJOR-01 决策⑤，对应真实数据结构按 category）：
    - data_warnings 中任一 DataWarning 的 category 为 data_quality 或 termination →
      unreliable（enrich 失败 / suspend|limit_data_absent / benchmark_data_absent|partial /
      range_quality_gaps / range_quality_coverage_unverified（区间覆盖未核实） /
      stale-estimate / portfolio_wiped_out 爆仓）。
    - failed_signal_dates 非空 → unreliable：策略在某交易日执行失败，曲线存在平坦段。
    - 仅 skipped_orders 非空（且无 data_quality/termination）→ degraded。
    - system（如持久化失败）→ 不升级级别，仅产出提示（结果正确性未受影响，
      但用户须知晓本次结果未落库）。
    - performance_path / 无 category 的历史旧撮合噪音 → 不升级级别，仅统计入提示。
    - asof_approximation（R24 当期近似）→ 不计入可信度分级，由 caveats 通道单独
      标注「退市排除口径为当期近似，name-history 缺覆盖时可能前视」。
    - empty_signal_days > 0 → 次级提示，不独立驱动 degraded（决策⑦）。
    - range_quality_coverage_unverified → 除计入 data_quality 汇总外，另产出专门提示
      （UIR-F11-005：区间覆盖未知不得被通用汇总掩盖为「已检查通过」）。

    Returns:
        (credibility_level, warnings, skipped_order_count, failed_date_count)。
    """
    msgs: list[Message] = []
    level: Literal["ok", "degraded", "unreliable"] = "ok"
    cat_counts: dict[str, int] = {"data_quality": 0, "termination": 0, "performance_path": 0, "system": 0}

    # 归一化：DataWarning 取 .category；str 经 WarningCategory.category_of 解析
    # （含 fail-closed 白名单）；结果为 None（旧撮合噪音）视为非 unreliable。
    for w in result.data_warnings:
        cat = WarningCategory.category_of(w)
        # R24 当期近似属方法学声明，经 caveats 通道单独呈现，不计入可信度分级。
        if cat == WarningCategory.ASOF_APPROXIMATION:
            continue
        if cat is not None:
            cat_counts[cat] += 1

    if cat_counts["data_quality"]:
        msgs.append(Message("backtest_warn_data_quality", {"count": cat_counts["data_quality"]}))
        level = "unreliable"
    # UIR-F11-005 / R21: 区间覆盖「未核实」是质量未知，不是性能提示，也不是「无缺口」；
    # 除 data_quality 汇总外单独给出原因提示，避免用户把「没查到缺口」误读为「已检查通过」。
    if _has_range_quality_unverified(result.data_warnings):
        msgs.append(Message("backtest_warn_range_quality_unverified"))
    if cat_counts["termination"]:
        msgs.append(Message("backtest_warn_termination", {"count": cat_counts["termination"]}))
        level = "unreliable"
    # 系统级告警（如持久化失败）：不影响结果正确性分级，但必须显式告知用户
    # （R21 BT-03：已知信号不得静默 —— 结果未落库却渲染为「无问题」即违规）。
    if cat_counts["system"]:
        msgs.append(Message("backtest_warn_persist_failed", {"count": cat_counts["system"]}))
    if cat_counts["performance_path"]:
        msgs.append(Message("backtest_warn_perf_path", {"count": cat_counts["performance_path"]}))

    if result.failed_signal_dates:
        total = len(result.failed_signal_dates)
        msgs.append(Message("backtest_warn_failed_dates", {"count": total}))
        level = "unreliable"
        if total > _FAILED_DETAIL_CAP:
            msgs.append(Message("backtest_warn_more_days", {"count": total - _FAILED_DETAIL_CAP}))

    if not result.skipped_orders.is_empty():
        msgs.append(Message("backtest_warn_skipped_orders", {"count": len(result.skipped_orders)}))
        if level == "ok":
            level = "degraded"

    # MAJOR-01 决策⑦: empty_signal_days 计数指标 + 次级提示（不独立驱动 degraded，
    # 亦不区分 liquidate/hold 两模式，模式差异由用户配置可见）。
    if empty_days := (result.metrics.get("empty_signal_days") if result.metrics else 0):
        msgs.append(Message("backtest_warn_empty_signal_days", {"count": int(empty_days)}))

    return level, tuple(msgs), len(result.skipped_orders), len(result.failed_signal_dates)


# R24 当期近似的告警类型（与 strategies.backtest.config.DataWarning.warning_type 一致）。
_DELISTING_ASOF_WARNING_TYPE = "delisting_asof_approximation"


def _has_delisting_asof_approximation(data_warnings: Sequence[str | DataWarning]) -> bool:
    """R24：判定回测结果是否标注了退市排除口径的「当期近似」。

    兼容结构化 ``DataWarning``（引擎实时产出）与经持久化 round-trip 的无类型字符串
    ``"[delisting_asof_approximation] ..."``（``DataWarning.__str__`` 前缀），二者等价。
    命中时 VM 以 caveat 通道在结果区显式标注该口径近似（不升级可信度级别）。
    """
    prefix = f"[{_DELISTING_ASOF_WARNING_TYPE}]"
    for w in data_warnings or ():
        if isinstance(w, DataWarning):
            if w.warning_type == _DELISTING_ASOF_WARNING_TYPE:
                return True
        elif isinstance(w, str) and w.startswith(prefix):
            return True
    return False


# D12-002 / R24 当期近似的告警类型（与 strategies.backtest.config.DataWarning.warning_type 一致）。
_ST_ASOF_WARNING_TYPE = "st_asof_approximation"


def _has_st_asof_approximation(data_warnings: Sequence[str | DataWarning]) -> bool:
    """R24/D12-002：判定回测结果是否标注了 ST 排除口径的「当期近似」。

    兼容结构化 ``DataWarning``（引擎实时产出）与经持久化 round-trip 的无类型字符串
    ``"[st_asof_approximation] ..."``（``DataWarning.__str__`` 前缀），二者等价。
    命中时 VM 以 caveat 通道在结果区显式标注「部分标的历史 ST 状态未知」，不升级可信度级别。
    """
    prefix = f"[{_ST_ASOF_WARNING_TYPE}]"
    for w in data_warnings or ():
        if isinstance(w, DataWarning):
            if w.warning_type == _ST_ASOF_WARNING_TYPE:
                return True
        elif isinstance(w, str) and w.startswith(prefix):
            return True
    return False


# UIR-F11-005 / R21：区间覆盖未核实（质量未知）的告警类型（与
# strategies.backtest.config.DataWarning.warning_type 一致）。
_RANGE_QUALITY_UNVERIFIED_WARNING_TYPE = "range_quality_coverage_unverified"


def _has_range_quality_unverified(data_warnings: Sequence[str | DataWarning]) -> bool:
    """判定回测结果的区间覆盖是否**未核实**（UIR-F11-005，质量未知）。

    兼容结构化 ``DataWarning``（引擎实时产出）与经持久化 round-trip 的字符串
    ``"[range_quality_coverage_unverified] ..."``；命中时 VM 在结果横幅产出专门提示，
    避免「未知」被通用 data_quality 汇总掩盖（R21：已知不可信不得伪装为无信息）。
    存量旧结果无该记录时不伪造任何「当时已检查通过」的结论。
    """
    prefix = f"[{_RANGE_QUALITY_UNVERIFIED_WARNING_TYPE}]"
    for w in data_warnings or ():
        if isinstance(w, DataWarning):
            if w.warning_type == _RANGE_QUALITY_UNVERIFIED_WARNING_TYPE:
                return True
        elif isinstance(w, str) and w.startswith(prefix):
            return True
    return False


def _extract_failed_details(result: BacktestResult) -> tuple[tuple[str, str], ...]:
    """UX-01 细化: 提取策略执行失败的交易日明细 ``(date_str, sanitized_error)``。

    支持 ``date`` 或 ``str`` 类型的日期 (engine 产 ``date``, 既有测试用字符串),
    上限为 ``_FAILED_DETAIL_CAP``; 溢出部分由 ``backtest_warn_more_days`` 计数提示。
    error 文本在回测引擎已由 ``DataSanitizer.sanitize_error`` 脱敏, 此处仅透传。
    """
    if not result.failed_signal_dates:
        return ()
    out: list[tuple[str, str]] = []
    for entry in result.failed_signal_dates:
        if len(out) >= _FAILED_DETAIL_CAP:
            break
        out.append((str(entry.get("date", "")), str(entry.get("error", ""))))
    return tuple(out)


def _extract_skipped_reasons(result: BacktestResult) -> tuple[tuple[str, int], ...]:
    """UX-01 细化: 按原因汇总被跳过的订单, 产出 ``(i18n key, 笔数)``。

    仅依赖 ``reason`` 列; 缺列或空表返回 ``()`` 以兼容最小构造的测试表。
    未知/缺失原因归并到 ``_SKIP_REASON_UNKNOWN``, 避免产生多个无归属 key。
    VM 只产出 i18n key, 不感知 locale (CLAUDE.md §3.2 MVVM)。
    """
    skipped = result.skipped_orders
    if skipped is None or skipped.is_empty() or "reason" not in skipped.columns:
        return ()
    counts = {
        str(row["reason"]): int(row["n"]) for row in skipped["reason"].value_counts(name="n").iter_rows(named=True)
    }
    out: list[tuple[str, int]] = []
    for raw, count in counts.items():
        key = _SKIP_REASON_I18N.get(raw, _SKIP_REASON_UNKNOWN)
        existing = next((i for i, (k, _) in enumerate(out) if k == key), None)
        if existing is not None:
            out[existing] = (key, out[existing][1] + count)
        else:
            out.append((key, count))
    return tuple(out)


@dataclass(frozen=True)
class LastRunSnapshot:
    """上次回测提交的不可变快照 (UIV-BT-01).

    View 的 ``_prefilled_params`` 是可变透传草稿 (手工切策略会清空), 不能作为重试
    参数来源。提交成功进入 VM 时把 strategy/config/params 一并冻结: params 以
    ``tuple[tuple[str, Any], ...]`` 存储 (顶层不可变; 嵌套值仍按引用持有),
    ``None`` 表示未携带参数, ``()`` 表示显式空参数, 二者语义不同 (R21)。
    """

    strategy_key: str
    config: BacktestConfig
    params: tuple[tuple[str, Any], ...] | None = None


@dataclass(frozen=True)
class BacktestState:
    """BacktestViewModel 的不可变状态快照 (L771 合规, 无 dual-track).

    D11: result (BacktestResult 领域对象, 含 pl.DataFrame/pl.Series) 拆解为
    渲染就绪字段, 全部 frozen + 可哈希 → 使用 dataclass 默认 __eq__/__hash__
    (Flet use_state setter 同值跳过安全).
    D2: strategies/selected_strategy/last_run 业务状态下沉 VM (对齐 Screener R.2.2),
    View 不再持 use_state 业务状态.
    """

    # D2: 可用策略 (key, name_key) 序列 + 选中策略 key (VM 初始化时装配, 不感知 locale)
    available_strategies: tuple[tuple[str, str], ...] = ()
    selected_strategy_key: str | None = None
    # D2: 上次回测提交 (strategy_key, config, params 快照), 供 ErrorState on_retry 复用
    last_run_summary: LastRunSnapshot | None = None

    is_running: bool = False
    progress: float = 0.0
    progress_message: Message | None = None
    status_message: Message | None = None
    status_color: str = ""
    # 回测结果 (渲染就绪, 源自 BacktestResult):
    # - metrics: (key, value) 键值对序列 (result.metrics 为 dict[str, float])
    # - trades: 成交记录 (分页渲染)
    # - nav_curve / ic_series: 图表点序列
    # - period_stats: 月收益表行 (year_month, monthly_return, benchmark_return, excess_return);
    #   收益三项可为 None（该月基准缺失/未测量，R21：不得回填 0），View 渲染 N/A
    metrics: tuple[tuple[str, float], ...] = ()
    trades: tuple[TradeRow, ...] = ()
    # UIR-F11-004: 当前展示结果的稳定身份（BacktestResult.run_id）。
    # 结果替换/清空时变化，供结果面板在身份变化时重置翻页；不得用条数相同推断同一次运行。
    run_id: str | None = None
    nav_curve: tuple[float, ...] = ()
    ic_series: tuple[float, ...] = ()
    period_stats: tuple[tuple[str, float | None, float | None, float | None], ...] = ()
    # 已脱敏的错误详情 (Task 11.4): run_backtest 失败时由 DataSanitizer.sanitize_error 产出
    error_detail: str | None = None
    # 净值曲线横轴日期 (``%Y-%m-%d`` 字符串) / 基准相对净值曲线 / IC 横轴日期
    nav_dates: tuple[str, ...] = ()
    benchmark_curve: tuple[float, ...] = ()
    ic_dates: tuple[str, ...] = ()
    # 回测文本摘要的数据来源 (策略名 / 基准代码), 供可复制摘要行
    strategy_name: str | None = None
    benchmark_name: str | None = None
    # UX-01: 回测结果可信度告警 (仅引擎产生告警时非默认值)
    credibility_level: Literal["ok", "degraded", "unreliable"] = "ok"
    warnings: tuple[Message, ...] = ()
    skipped_order_count: int = 0
    failed_date_count: int = 0
    # BIZ-04: 回测能力边界声明 (仅策略支持 AI 且本次回测禁用 AI 时非空)
    caveats: tuple[Message, ...] = ()
    # UX-01 细化: 「查看详情」展开明细 (仅告警且可展示时非空)
    # - failed_details: (日期字符串, 已脱敏错误) 序列, 上限 _FAILED_DETAIL_CAP
    # - skipped_reasons: (i18n key, 笔数) 序列, 按原因汇总 (VM 只产 i18n key)
    failed_details: tuple[tuple[str, str], ...] = ()
    skipped_reasons: tuple[tuple[str, int], ...] = ()
    # BT-01/MINOR-02: IC 观测中来自独立打分的比例 (0~1)。1.0=纯真实口径；0.0=纯排序口径；
    # 0<r<1=混合口径。IC 卡片据此呈三态（真实 / 混合 / 排序）并附相应 tooltip。
    real_score_ratio: float = 1.0
    # BT-02: 退市清算分项统计（呈现用, 源自 BacktestResult）。
    # count>0 时 UI 展示退市影响提示条, 说明收益中有多少来自退市假设（回收率经验估计）。
    delist_liquidation_count: int = 0
    delist_loss_amount: float = 0.0
    # D1-m3: 退市清算回收率假设透传（result.config.delist_recovery_rate），
    # 与 delist_* 统计一并展示，便于评估退市假设对收益的权重。
    delist_recovery_rate: float = 0.3


class BacktestViewModel(ObservableViewModelMixin[BacktestState]):
    """
    回测 ViewModel（V1 声明式范式）。

    职责：
    1. 管理回测配置状态（frozen BacktestState snapshot）
    2. 调用 BacktestService 运行回测
    3. 通过 TaskManager 异步执行
    4. 回测结果拆解为渲染就绪字段放入 state（D11, L771 合规, 无 dual-track）
    """

    def __init__(
        self,
        cache: CacheManager | None = None,
        service: BacktestService | None = None,
    ):
        self.cache = cache or CacheManager()  # noqa: R16 - 持有注册单例引用（幂等工厂返回唯一实例），首次构造为轻量建仓
        if service is None:
            # 装配默认工厂：ui 层可导入 strategies（CLAUDE.md §4.1 允许 strategies ← ui），
            # 通过依赖注入传给 BacktestService，避免 services 层运行时依赖 strategies（R1 红线）。

            def _default_engine_factory(cache, config, data_processor):
                from strategies.backtest.engine import VectorBacktestEngine

                # UIR-F11-001: 默认路径 data_processor 为 None 时，由 BacktestDataProvider
                # 以已初始化的 cache + TradeCalendarService(cache, None) 组装最小历史数据
                # 上下文（无网络/无外部客户端），供 oversold 等可选策略取历史窗口。
                return VectorBacktestEngine(cache, config, data_processor=data_processor)

            def _default_strategy_lookup(strategy_key):
                return get_strategy_registry().get(strategy_key)

            service = BacktestService(
                cache=self.cache,
                engine_factory=_default_engine_factory,
                strategy_lookup=_default_strategy_lookup,
            )
        self.service = service

        self._task_id: str | None = None
        # BT-02: 最后一次 VM 提交的运行标识（终态后保留，用于 TaskCenter 重试结果归属）。
        self._last_run_id: str | None = None
        # BT-02: 已被 VM 同步宣告取消的运行标识（禁止其迟到回调复活结果，R21）。
        self._cancelled_run_id: str | None = None
        # BT-02: 全局任务订阅句柄 (manager, callback)，dispose 时精确注销。
        self._task_subscription: tuple[TaskManager, Callable[[list[AppTask]], None]] | None = None
        self._task_manager_ref: TaskManager | None = None
        # D2: 初始化时从 StrategyManager 装配可用策略 + 默认选中首个策略
        # (View 不再持 use_state 业务状态; 装配是内存读, 非 IO, 可同步在 __init__).
        _strategies = self._load_strategies()
        self._state: BacktestState = BacktestState(
            available_strategies=_strategies,
            selected_strategy_key=next((k for k, _ in _strategies), None),
        )
        # P2-1: 跟踪 fire-and-forget task 生命周期，dispose 时取消避免孤儿 (对齐 ScreenerViewModel)
        self._background_tasks: set = set()
        self._init_mixin_fields()  # F3-08: 初始化 mixin 字段 (锁/loop/disposed flag)

    @property
    def _task_manager(self) -> TaskManager:
        """缓存注册单例引用（M12-022），避免每实例重复进入 TaskManager.__new__。

        单例为进程级资源、生命周期由 singleton registry 管理（VM dispose 不释放），
        故每实例仅惰性获取一次即可（惰性而非 ``__init__`` 构造，保持既有测试 patch 时点语义）。

        BT-02: 首次解析时一并注册全局任务订阅（外部取消/失败的终态兜底）。该时点
        不晚于任何一次 ``submit_task``（``run_backtest`` 先取 manager 再提交），
        因此既不破坏 M12-022「每实例仅构造一次」契约，也能观测到外部取消终态。
        """
        manager = self._task_manager_ref
        if manager is None:
            manager = TaskManager()
            self._task_manager_ref = manager
            if not getattr(self, "_disposed", False):
                callback = self._on_task_update
                manager.subscribe(callback)
                self._task_subscription = (manager, callback)
        return manager

    def _on_task_update(self, tasks: list[AppTask]) -> None:
        """TaskManager 订阅入口：回调不得抛异常（R2 仅约束 asyncio.CancelledError）。"""
        try:
            self._handle_task_update(tasks)
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[BacktestVM] Task update handler failed (%s): %s",
                exc_info=True,
            )

    def _handle_task_update(self, tasks: list[AppTask]) -> None:
        """仅当当前 run 的任务进入终态时兜底复位运行态（不影响新 run）。"""
        if self._disposed:
            return
        task_id = self._task_id
        if task_id is None:
            return
        task = next((t for t in tasks if t.id == task_id), None)
        if task is None or task.status not in TERMINAL_STATUSES:
            return
        if not self._is_active_run(task_id):
            return
        self._task_id = None
        if task.status == TaskStatus.CANCELLED:
            # 外部取消的运行不得被迟到成功回调复活（R21）；取消任务不可重试。
            self._cancelled_run_id = task_id
            self._set_state(
                is_running=False,
                progress=0.0,
                progress_message=None,
                status_message=Message("backtest_cancelled"),
                status_color="warning",
            )
            return
        # COMPLETED/FAILED/INTERRUPTED 但协程未回调（如 runner 早退）：只复位运行态，
        # 不伪造成功结果（R21）。
        self._set_state(
            is_running=False,
            progress=0.0,
            progress_message=None,
            status_message=Message("backtest_failed"),
            status_color="error",
        )

    def dispose(self):
        """清理资源：先注销全局订阅、取消运行中任务，再调 super().dispose() 统一清理。"""
        self._disposed = True  # F3-07: 业务短路（对齐 ScreenerVM），防 cancel_backtest 回调写状态
        subscription = self._task_subscription
        if subscription is not None:
            manager, callback = subscription
            manager.unsubscribe(callback)
            self._task_subscription = None
        self.cancel_backtest()
        self._task_id = None
        for t in list(self._background_tasks):
            if not t.done():
                t.cancel()
        # NOTE(lazy): 不立即 clear _background_tasks — done_callback (_on_background_task_done)
        # 会在任务完成时移除并读取 exception(), 避免 'Task exception was never retrieved'.
        # ceiling: 事件循环关闭导致 callback 不触发时, 任务随 VM 一起被 GC.
        # upgrade: 引入 async_dispose() 显式 await drain (本任务范围内不引入以保持微创).
        super().dispose()  # F3-07: mixin 统一清理 _disposed=True + clear subscribers(锁内) + cancel handle + 置 loop=None
        # F3-07: 重置 state 到默认终态（UI 残留 is_running=True/progress=0.5 会导致 dispose 后仍渲染运行态）
        self._state = BacktestState()

    def _on_background_task_done(self, task: asyncio.Task) -> None:
        """Done callback: 移除已完成任务并记录非取消异常.

        - 丢弃任务引用前读取 task.exception() 标记异常已 retrieved,
          避免 'Task exception was never retrieved' 警告.
        - CancelledError 不记录为 error, 取消正常传播 (R2).
        """
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("[BacktestVM] Background task failed: %s", DataSanitizer.sanitize_error(exc), exc_info=exc)

    def get_splitter_width(self, config_key: str, default_width: int) -> int:
        """读取持久化的 splitter 宽度 (P1-1: 经 VM 读取, View 不再直接 import ConfigHandler).

        ConfigHandler._config_cache 命中是纯内存读 (非 IO); 首次未命中触发小 JSON
        文件读 (单次 < 5ms), 在 use_effect 上下文中可接受。返回值由 ResizableSplitter
        内部 clamp 到 [min_width, max_width]。
        """
        from utils.config_handler import ConfigHandler

        return ConfigHandler.get_typed(config_key, int, default_width)

    def persist_splitter_width(self, config_key: str, width: int) -> None:
        """持久化 splitter 宽度 (P1-1/P2-1: 异步写盘, R16 合规). fire-and-forget.

        同步签名以满足 ResizableSplitter ``on_persist_width`` 回调契约; 内部经
        ThreadPoolManager.run_async 提交 IO 写盘, 不阻塞 Flet 事件处理器。
        复用 _background_tasks + _on_background_task_done 跟踪 task 生命周期。
        """
        from utils.config_handler import ConfigHandler
        from utils.thread_pool import TaskType, ThreadPoolManager

        async def _persist() -> None:
            try:
                await ThreadPoolManager().run_async(TaskType.IO, ConfigHandler.set_typed, config_key, width)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(
                    "[BacktestVM] persist_splitter_width failed: %s", DataSanitizer.sanitize_error(e), exc_info=True
                )

        loop = self._get_loop_or_none()  # F3-13: 统一 loop 获取（disposed 后返回 None，避免孤儿 task）
        if loop is None:
            return  # 无事件循环或已 disposed, 静默跳过
        task = loop.create_task(_persist())
        self._background_tasks.add(task)
        task.add_done_callback(self._on_background_task_done)

    def _load_strategies(self) -> tuple[tuple[str, str], ...]:
        """内部加载可用策略 (D2: 装配进 state, 不感知 locale).

        name_key 是策略 i18n key (raw), View 每次渲染按当前 locale 翻译
        (D16: VM 不调 I18n.get, 避免 stale 翻译).
        """
        from strategies.all_strategies import StrategyManager

        return tuple((key, getattr(s, "name_key", key) or key) for key, s in StrategyManager().strategies.items())

    def select_strategy(self, key: str | None) -> None:
        """选择策略 command (D2: 选中策略关键状态下沉 VM, 对齐 Screener R.2.2)."""
        self._set_state(selected_strategy_key=key)

    def report_prefill_rejected(self) -> None:
        """F13: 选股→回测透传的策略在当前可用策略中不存在 → 明确反馈.

        透传请求被明确拒绝 (而非静默), 由 View 经 status_message 通道渲染;
        不写入透传参数, 避免留下「旧策略 + 新参数」的混合状态。
        """
        self._set_state(
            status_message=Message("backtest_prefill_strategy_missing"),
            status_color="warning",
        )

    def record_last_run(self, strategy_key: str, config: BacktestConfig, params: dict | None = None) -> None:
        """记录上次回测提交 (含参数快照), 供 ErrorState on_retry 复用 (D2: last_run 下沉 VM).

        由 View 提交回测时调用 (_on_run_backtest), 与既有一致 (提交即记录, retry 复用)。
        UIV-BT-01: params 必须在此冻结 —— View 的重试只消费该快照, 不再读取可变透传草稿,
        避免 A 失败后切到 B 再重试时混用 A 的配置与 B/None 的参数。
        """
        params_snapshot = tuple(params.items()) if params is not None else None
        self._set_state(last_run_summary=LastRunSnapshot(strategy_key, config, params_snapshot))

    def _is_active_run(self, task_id: str) -> bool:
        """BT-02: 是否为当前活跃执行（progress 与同步取消判定使用 task_id）。"""
        return self._task_id is not None and self._task_id == task_id

    def _owns_run(self, run_token: str) -> bool:
        """BT-02: 判定回调是否归属本次运行（只读，不修改归属状态）。

        - 活跃期：归属由 ``_task_id`` 判定（同一 run 的原始执行）。
        - 空闲期：仅接受「最后一次 VM 提交」的 ``run_token``。TaskCenter 重试会复用原
          coroutine factory 但分配新 task_id，因此回调需以提交时捕获的 run_token 归属；
          一旦有新提交 ``_last_run_id`` 更新，旧回调被丢弃；被 VM 同步取消的运行不得复活
          （``_cancelled_run_id``，R21）。
        """
        if self._task_id is not None:
            return self._task_id == run_token
        return run_token == self._last_run_id and run_token != self._cancelled_run_id

    def _claim_run_terminal(self, run_token: str) -> bool:
        """BT-02: 终态写入前的归属判定与归属清理。

        Returns:
            True 表示本次终态可写 state；活跃执行同时清空 ``_task_id``。
        """
        if not self._owns_run(run_token):
            return False
        if self._task_id == run_token:
            self._task_id = None
        return True

    def create_config(
        self,
        start_date: date,
        end_date: date,
        initial_capital: float = 1_000_000.0,
        commission_rate: float = 3e-4,
        commission_min: float = 5.0,
        stamp_duty_rate: float | None = None,
        slippage_bps: float = 5.0,
        rebalance_freq: str = "signal",
        max_position_count: int = 50,
        benchmark_code: str = DEFAULT_BENCHMARK_INDEX,
        risk_free_rate: float = 0.02,
        on_empty_signal: str = "hold",
    ) -> BacktestConfig:
        """创建回测配置。

        stamp_duty_rate 为 None 时按交易日自动分段（含 2023-08-28 减半），
        避免未显式传参的编程式调用固化千一税率。
        """
        return BacktestConfig(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            commission_rate=commission_rate,
            commission_min=commission_min,
            stamp_duty_rate=stamp_duty_rate,
            slippage_bps=slippage_bps,
            rebalance_freq=rebalance_freq,  # type: ignore[arg-type]
            max_position_count=max_position_count,
            benchmark_code=benchmark_code,
            risk_free_rate=risk_free_rate,
            on_empty_signal=on_empty_signal,  # type: ignore[arg-type]
        )

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def run_backtest(
        self,
        strategy_key: str,
        config: BacktestConfig,
        params: dict | None = None,
        persist: bool = True,
    ):
        """
        运行回测（通过 TaskManager 异步执行）。
        """
        from utils.correlation import ensure_correlation_id

        ensure_correlation_id()

        if self.state.is_running:
            self._set_state(
                status_message=Message("backtest_already_running"),
                status_color="warning",
            )
            return

        self._task_id = None
        # BT-02: 新提交即更新运行归属快照，旧的 last_run/cancelled 归属同时失效，
        # 旧运行（含其 TaskCenter 重试）的迟到回调将被丢弃。
        self._last_run_id = None
        self._cancelled_run_id = None
        self._set_state(
            is_running=True,
            progress=0.0,
            progress_message=Message("backtest_initializing"),
            status_message=Message("backtest_starting"),
            status_color="info",
            metrics=(),
            trades=(),
            run_id=None,
            nav_curve=(),
            ic_series=(),
            period_stats=(),
            error_detail=None,
            nav_dates=(),
            benchmark_curve=(),
            ic_dates=(),
            strategy_name=None,
            benchmark_name=None,
            credibility_level="ok",
            warnings=(),
            skipped_order_count=0,
            failed_date_count=0,
            caveats=(),
            delist_liquidation_count=0,
            delist_loss_amount=0.0,
            delist_recovery_rate=0.3,
        )

        # BT-02: 提交后回填本次运行的 token。TaskCenter 重试会复用同一 coroutine 闭包，
        # 但分配新 task_id，回调仍以该 token 归属（见 _owns_run）。
        run_token_ref: dict[str, str | None] = {"id": None}

        async def _execute_backtest(task_id: str, **kwargs):
            run_token = run_token_ref["id"] or task_id
            try:

                def _progress_callback(progress: float, message: Message):
                    # BT-02: 归属判定先于写入 —— 取消后重提时，旧任务的迟到进度
                    # 不得写入新任务的运行态（is_running 会被新任务置回 True）。
                    if not self._is_active_run(task_id) or not self.state.is_running:
                        return
                    self._set_state(
                        progress=progress,
                        progress_message=message,
                    )
                    self._task_manager.update_progress(task_id, progress, message)

                def _cancel_check() -> bool:
                    return self._task_manager.is_cancelled(task_id)

                result = await self.service.run_backtest(
                    strategy_key=strategy_key,
                    config=config,
                    params=params,
                    progress_callback=_progress_callback,
                    persist=persist,
                    cancel_check=_cancel_check,
                )

                # BT-02: 归属判定 —— 旧任务（已取消/已被新运行取代）的迟到结果
                # 不得写入当前 state（不做「前面已算完所以照写」的例外）。
                if not self._owns_run(run_token):
                    return None

                # D12-005: 引擎/服务返回显式取消终态时，不得映射为「已完成」
                # （不写 metrics/run_id，也不伪造成功文案）；与 CancelledError 路径
                # 一致落取消状态，并标记该运行不得被迟到回调复活（R21）。
                if result.status == BacktestStatus.CANCELLED:
                    if self._claim_run_terminal(run_token):
                        self._cancelled_run_id = run_token
                        self._set_state(
                            is_running=False,
                            progress=0.0,
                            progress_message=None,
                            status_message=Message("backtest_cancelled"),
                            status_color="warning",
                            nav_dates=(),
                            benchmark_curve=(),
                            ic_dates=(),
                            strategy_name=None,
                            benchmark_name=None,
                            credibility_level="ok",
                            warnings=(),
                            skipped_order_count=0,
                            failed_date_count=0,
                            caveats=(),
                        )
                    return None

                # 透传净值横轴日期与 IC 横轴日期; 构造基准相对净值曲线 (同起点锚定)
                nav_ns = result.nav_curve
                nav_dates = _to_date_strings(nav_ns["trade_date"].to_list() if not nav_ns.is_empty() else None)
                nav_values = nav_ns["nav"].to_list()
                bench_returns = result.benchmark_returns.to_list() if result.benchmark_returns is not None else []
                benchmark_curve: tuple[float, ...] = ()
                if nav_values and len(bench_returns) == len(nav_values):
                    benchmark_curve = _build_benchmark_curve(float(nav_values[0]), bench_returns)
                # D4-01: IC 序列与日期按同一有效掩码对齐过滤——None/NaN/±inf 属
                # 「该期未测量」，既不能 float(None) 崩溃，也不能占位成 0（R21）。
                # 逐索引配对，保证过滤后 ic_series 与 ic_dates 仍一一对应。
                _raw_ic = result.ic_series.to_list()
                _raw_ic_dates = result.ic_dates.to_list() if result.ic_dates is not None else []
                _ic_pairs = [
                    (raw_date, value)
                    for raw_date, value in zip(_raw_ic_dates, _raw_ic, strict=False)
                    if raw_date is not None and value is not None and math.isfinite(value)
                ]
                ic_series_values = tuple(float(value) for _, value in _ic_pairs)
                ic_dates = _to_date_strings([raw_date for raw_date, _ in _ic_pairs])

                # UX-01: 汇总回测可信度告警 (data_warnings / skipped_orders / failed_signal_dates)
                credibility_level, warnings, skipped_order_count, failed_date_count = _assess_credibility(result)
                # UX-01 细化: 「查看详情」展开明细 (失败交易日 + 跳过订单原因汇总)
                failed_details = _extract_failed_details(result)
                skipped_reasons = _extract_skipped_reasons(result)

                # BIZ-04: 能力边界声明 — 策略可能触发 AI 分析 (supports_ai) 但本次回测
                # 禁用 AI (config.disable_ai) 时, 结果不含 AI 分析环节, 显式声明能力边界,
                # 避免「回测证明了 AI 有效」的误读 (01-requirement-closure §2.4)。
                caveats: tuple[Message, ...] = ()
                caveat_msgs: list[Message] = []
                if strategy_uses_ai and result.config.disable_ai:
                    caveat_msgs.append(Message("backtest_caveat_ai_disabled"))
                # R24 当期近似: 退市排除口径（is_delisting）在区间回放以当前名称/delist_date
                # 快照参与历史计算，name-history 缺覆盖时可能前视。引擎在票池内出现退市标记
                # 标的时产出 delisting_asof_approximation 告警，此处显式在结果中标注该口径近似。
                if _has_delisting_asof_approximation(result.data_warnings):
                    caveat_msgs.append(Message("backtest_caveat_delisting_asof_approximation"))
                # D12-002 / R21+R24: ST 排除口径（is_st）在 name-history 无覆盖时为未知（不回退
                # 当前名称冒充历史取值），引擎产出 st_asof_approximation 告警，此处显式标注
                # 「部分标的历史 ST 状态未知、未参与 ST 过滤」。
                if _has_st_asof_approximation(result.data_warnings):
                    caveat_msgs.append(Message("backtest_caveat_st_asof_approximation"))
                caveats = tuple(caveat_msgs)

                # 成功终态: 复位运行归属 + is_running=False + progress=1.0 + 拆解后渲染字段 (D11)
                # BT-02: 先清 _task_id 再写 state，避免 _set_state 触发的订阅者
                # 立即发起新回测时归属被旧 run 回写覆盖。
                if not self._claim_run_terminal(run_token):
                    return None
                self._set_state(
                    metrics=tuple(result.metrics.items()),
                    trades=_to_trade_rows(result.trades),
                    run_id=result.run_id,
                    nav_curve=tuple(float(v) for v in nav_values),
                    ic_series=ic_series_values,
                    period_stats=_to_period_stats_rows(result.period_stats),
                    nav_dates=nav_dates,
                    benchmark_curve=benchmark_curve,
                    ic_dates=ic_dates,
                    strategy_name=result.strategy_name,
                    benchmark_name=result.config.benchmark_code,
                    real_score_ratio=result.real_score_ratio,
                    delist_liquidation_count=result.delist_liquidation_count,
                    delist_loss_amount=result.delist_loss_amount,
                    delist_recovery_rate=result.config.delist_recovery_rate,
                    is_running=False,
                    progress=1.0,
                    progress_message=Message("backtest_done"),
                    status_message=Message(
                        "backtest_completed",
                        {"duration": result.duration_ms},
                    ),
                    status_color="success",
                    error_detail=None,
                    credibility_level=credibility_level,
                    warnings=warnings,
                    skipped_order_count=skipped_order_count,
                    failed_date_count=failed_date_count,
                    caveats=caveats,
                    failed_details=failed_details,
                    skipped_reasons=skipped_reasons,
                )

                _sharpe = result.metrics.get("sharpe_ratio")
                return Message(
                    "backtest_success",
                    {"sharpe": "N/A" if _sharpe is None else f"{_sharpe:.2f}"},
                )

            except asyncio.CancelledError:
                # F3-11: 取消路径显式终态（progress 清空避免 UI 残留文案）
                # BT-02: 仅为当前 run 落终态；旧 run 的取消不得覆盖新 run（R21）。
                if self._claim_run_terminal(run_token):
                    self._set_state(
                        is_running=False,
                        progress=0.0,
                        progress_message=None,
                        status_message=Message("backtest_cancelled"),
                        status_color="warning",
                        nav_dates=(),
                        benchmark_curve=(),
                        ic_dates=(),
                        strategy_name=None,
                        benchmark_name=None,
                        credibility_level="ok",
                        warnings=(),
                        skipped_order_count=0,
                        failed_date_count=0,
                        caveats=(),
                    )
                raise
            except Exception as e:
                # F3-09: 分级日志收口到 log_classified
                log_classified(
                    logger,
                    e,
                    "general",
                    "[BacktestVM] Backtest failed (%s): %s",
                    exc_info=True,
                )
                # F3-11: 失败路径显式终态（progress 清空避免 UI 残留文案）
                # BT-02: 仅为当前 run 落终态；旧 run 的迟到异常不得改写新 run。
                if self._claim_run_terminal(run_token):
                    self._set_state(
                        is_running=False,
                        progress=0.0,
                        progress_message=None,
                        status_message=Message("backtest_failed"),
                        status_color="error",
                        error_detail=DataSanitizer.sanitize_error(e),
                        nav_dates=(),
                        benchmark_curve=(),
                        ic_dates=(),
                        strategy_name=None,
                        benchmark_name=None,
                        credibility_level="ok",
                        warnings=(),
                        skipped_order_count=0,
                        failed_date_count=0,
                        caveats=(),
                    )
                raise

        strategy_obj = get_strategy_registry().get(strategy_key)
        name_key = getattr(strategy_obj, "name_key", None) if strategy_obj else None
        # BIZ-04: 提交时快照策略 AI 能力 (supports_ai), 成功终态据此组装能力边界声明
        strategy_uses_ai = bool(getattr(strategy_obj, "supports_ai", False)) if strategy_obj else False
        # Task 3.1: VM 不调 I18n.get; task name 改为 Message, View 渲染时翻译.
        # name_key 是 i18n key (策略名), 用 *_key params 约定传给 View.
        # 若 strategy_obj 不存在或缺 name_key, 回退到 strategy_key 字面值 (无翻译).
        task_id = self._task_manager.submit_task(
            name=Message(
                "task_name_backtest",
                {"name_key": name_key or strategy_key, "fallback": strategy_key},
            ),
            task_type=Message("task_type_backtest"),
            coroutine_factory=_execute_backtest,
            cancellable=True,
        )

        self._task_id = task_id
        if task_id is not None:
            # BT-02: 记录本次提交的归属 token（供 TaskCenter 重试回调归属，见 _owns_run）。
            run_token_ref["id"] = task_id
            self._last_run_id = task_id

        if task_id is None:
            # BT-02: submit 未登记任务（task_not_found）时必须复位运行态，
            # 不得停留在「回测中」（协程不会启动，也就没有终态回调）。
            self._set_state(
                is_running=False,
                progress=0.0,
                progress_message=None,
                status_message=Message("backtest_task_rejected"),
                status_color="warning",
            )

    def cancel_backtest(self) -> None:
        """用户取消回测（BT-02：仅对 QUEUED 任务同步落取消终态）。

        TaskManager 取消是 ``call_soon_threadsafe`` 排程的：若任务处于 QUEUED，
        ``_register_and_run`` 会跳过协程启动，协程永不执行、无法走终态回调，因此
        必须在命令返回时同步复位 ``is_running``/``_task_id``。

        但 RUNNING 或已 COMPLETED 的任务不得乐观宣告取消：前者由 CancelledError
        终态回调决定，后者应保留已完成的结果，避免「已显示取消但实际已算完」。
        外部（TaskCenter）取消/失败由全局任务订阅兜底（见 _handle_task_update）。
        """
        task_id = self._task_id
        if task_id is None:
            return
        task = self._task_manager.get_task(task_id)
        self._task_manager.cancel_task(task_id)
        if task is None or task.status != TaskStatus.QUEUED:
            return
        if not self._is_active_run(task_id):
            return
        self._task_id = None
        # 该运行已被同步宣告取消：即使协程因竞态仍然跑完，也不得复活结果（R21）。
        self._cancelled_run_id = task_id
        self._set_state(
            is_running=False,
            progress=0.0,
            progress_message=None,
            status_message=Message("backtest_cancelled"),
            status_color="warning",
        )

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def get_historical_results(
        self,
        strategy_name: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """获取历史回测结果列表。"""
        return await self.service.list_results(strategy_name=strategy_name, limit=limit)

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def load_historical_result(self, run_id: str) -> dict | None:
        """加载历史回测结果。"""
        result = await self.service.get_result(run_id)
        return result
