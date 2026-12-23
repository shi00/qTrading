"""持仓管理模块

负责持仓状态追踪、仓位分配、交易执行模拟。
从 VectorBacktestEngine 中提取，使逻辑可独立测试和复用。
"""

from __future__ import annotations

import logging
import math
from datetime import date

import polars as pl

from data.domain_services.transaction_cost import TransactionCost, TransactionCostModel
from strategies.backtest.config import BacktestConfig
from utils.limit_status import is_at_limit_down, is_at_limit_up

logger = logging.getLogger(__name__)

# D4-04②：A 股各板块申报股数规则。
# - 主板：买入须为 100 股整数倍；卖出可整手，持仓不足 100 股的零股须一次性全卖。
# - 科创板（688/689）：买入 200 股起、200 股以上可 1 股递增（单笔上限 100 万股）；
#   卖出可 1 股递增，持仓不足 200 股的零股须一次性全卖。
_MAIN_BOARD_LOT = 100
_STAR_BOARD_MIN_LOT = 200
_STAR_BOARD_PREFIXES = ("688", "689")
_STAR_BOARD_MAX_BUY = 1_000_000
# 复权换算后的名义股数可能带小数（如 1000 复权单位 × ratio 1.0325 = 1032.5）。
# 判定「减持量已覆盖全部持仓」时用该容差吸收浮点误差，避免 int 截断永久残留碎股。
_SHARE_EPS = 1e-9

# 005-D05-04：撮合层涨跌停列 → 单边判定正本 helper（唯一口径，禁止在此重写比较逻辑）。
_LIMIT_SIDE_CHECKS = {
    "limit_up_price": is_at_limit_up,
    "limit_down_price": is_at_limit_down,
}


def _is_blocked_by_limit(quote: pl.DataFrame, column: str, price: float) -> bool:
    """判定撮合是否应被涨跌停拦截（005-D05-04）。

    仅当**确定封板**时返回 ``True``：限价列缺失/NULL、``NaN``/``±inf``、``<= 0``（停牌占位
    价）与类型不可转数值一律按「无法判定」放行（返回 ``False``）。未知行不在此静默改判
    「未封板」——覆盖不可信由 ``VectorBacktestEngine._enrich_limit_status`` 统一产出
    ``limit_coverage_unverified`` 告警（R21：不猜，也不冒充已核实）。

    Args:
        quote: 单行行情切片（含可选的 ``limit_up_price`` / ``limit_down_price``）。
        column: 限价列名（``limit_up_price`` 买侧 / ``limit_down_price`` 卖侧）。
        price: 参与比较的名义执行价（已校验有限正数）。
    """
    if column not in quote.columns:
        return False
    try:
        return _LIMIT_SIDE_CHECKS[column](price, quote.select(column).item()) is True
    except (TypeError, ValueError):
        return False


def is_star_board(ts_code: str) -> bool:
    """科创板判定（688/689 开头）。"""
    return ts_code[:3] in _STAR_BOARD_PREFIXES


def min_buy_shares(ts_code: str) -> int:
    """该标的买入的最小申报股数（主板一手 100 股 / 科创板 200 股起）。"""
    return _STAR_BOARD_MIN_LOT if is_star_board(ts_code) else _MAIN_BOARD_LOT


def round_buy_volume(ts_code: str, raw_volume: float) -> int:
    """按板块规则将目标买入股数向下取整为可申报数量（D4-04②）。

    - 科创板：不足 200 股返回 0，否则按 1 股取整（上限 100 万股）。
    - 主板：向下取整为 100 股整数倍。
    """
    raw = int(raw_volume)
    if is_star_board(ts_code):
        if raw < _STAR_BOARD_MIN_LOT:
            return 0
        return min(raw, _STAR_BOARD_MAX_BUY)
    return raw // _MAIN_BOARD_LOT * _MAIN_BOARD_LOT


def round_partial_sell_volume(ts_code: str, desired: float, holding: float) -> int:
    """按板块规则计算部分减持的可申报股数（D4-04②）。

    - ``desired >= holding - 1e-9``：全部卖出（含零股一次性卖出）。
    - 科创板：持仓不足 200 股（纯零股）无法部分减持 → 0；减持量不足 200 股 → 0；
      否则按 1 股取整。
    - 主板：持仓不足 100 股（纯零股）无法部分减持 → 0；否则向下取整为 100 股整数倍。

    D05-04：``holding`` 可能是复权换算产生的非整数名义股数（如 1032.5），此分支返回
    ``int(holding)`` 仍会残留碎股。调用方须在进入本函数前用同一容差判定「目标减持量
    覆盖全部持仓」并路由到 ``_sell_position``，按完整名义股数全额清仓。
    """
    if desired >= holding - _SHARE_EPS:
        return int(holding)
    desired_int = int(desired)
    if is_star_board(ts_code):
        if holding < _STAR_BOARD_MIN_LOT or desired_int < _STAR_BOARD_MIN_LOT:
            return 0
        return desired_int
    if holding < _MAIN_BOARD_LOT:
        return 0
    return desired_int // _MAIN_BOARD_LOT * _MAIN_BOARD_LOT


class PortfolioSimulator:
    """
    持仓模拟器。

    职责：
    1. 持仓状态追踪（现金、持仓字典、总市值）
    2. 仓位分配（equal_weight）
    3. 交易执行（含涨跌停/停牌/资金不足检查）
    4. 持仓市值按日更新（使用 qfq_close）
    """

    def __init__(
        self,
        config: BacktestConfig,
        cost_model: TransactionCostModel,
        stock_meta: dict[str, dict] | None = None,
        suspended_keys: set[tuple[str, date]] | None = None,
    ):
        self.config = config
        self.cost_model = cost_model
        self.cash = config.initial_capital
        self.positions: dict[str, dict] = {}
        self.trades_list: list[dict] = []
        self.skipped_list: list[dict] = []
        self.positions_list: list[dict] = []
        self.warnings: list[str] = []
        self._last_known_prices: dict[str, float] = {}
        # BT-002: stock_meta 提供 delist_date 字段，用于区分退市与临时停牌
        # 结构: {ts_code: {"delist_date": date | None}}
        self.stock_meta: dict[str, dict] = stock_meta or {}
        # BT-03 MAJOR-02: 区间内 (ts_code, trade_date) 停牌键集合，供无行情估值时区分
        # 「正常停牌」与「本地数据缺口」。None 表示调用方未提供停牌信息（历史行为，
        # 统一按停牌处理）。engine 在 _enrich_suspend_status 中构建并透传。
        self._suspended_keys: set[tuple[str, date]] | None = suspended_keys
        # BT-02: 退市清算分项统计（供 engine 透传到 BacktestResult 评估影响权重）
        self.delist_liquidation_count: int = 0
        self.delist_loss_amount: float = 0.0
        # D1-C1: 长停（临时停牌）穿越回测区间被 `estimated=True` 按最后已知价估值。
        # 累计每只持仓被 estimated 估值的连续交易天数，超阈值后向 warnings 告警，
        # warnings 会沿线汇入 data_warnings，触发 UI 可信度（unreliable）判定。
        self._stale_estimate_days: dict[str, int] = {}
        self._stale_estimate_warned: set[str] = set()
        # 005-D05-01: 既无当日行情、又无最后已知价、也无可用建仓价的持仓会被排除出
        # total_value；按标的去重告警，避免逐日重复告警洪泛（R21 fail-closed 可见性）。
        self._unpriced_warned: set[str] = set()
        # MAJOR-01: 调仓日无信号天数（决策②⑦，empty_signal_days）。仅计数，不写
        # data_warnings —— 信号稀疏是策略/数据特征而非数据质量缺陷，由计数指标 + 次级
        # 提示承载，避免对信号稀疏策略大面积降级。
        self.empty_signal_days: int = 0
        # D4-07 / R21：仓位分配方式实际生效统计。attempts=成功进入 sizer 的调仓日数；
        # degraded_attempts=其中降级为等权（如信号日市值缺失）的调仓日数。供 engine
        # 汇总为 data_warnings 并在结果元数据标注实际生效加权方式。
        # 005-D05-09：部分标的缺市值（以候选均值近似，仍按市值加权）不计入
        # degraded_attempts——它只产出 [position_sizing_degraded] 告警，不改加权方式。
        self.position_sizing_attempts: int = 0
        self.position_sizing_degraded_attempts: int = 0
        self._sizing_degraded_reasons: set[str] = set()

    def reset(self) -> None:
        self.cash = self.config.initial_capital
        self.positions = {}
        self.trades_list = []
        self.skipped_list = []
        self.positions_list = []
        self.warnings = []
        self._last_known_prices = {}
        self.delist_liquidation_count = 0
        self.delist_loss_amount = 0.0
        self._stale_estimate_days = {}
        self._stale_estimate_warned = set()
        self._unpriced_warned = set()
        self.empty_signal_days = 0
        self.position_sizing_attempts = 0
        self.position_sizing_degraded_attempts = 0
        self._sizing_degraded_reasons = set()

    def process_day(
        self,
        exec_date: date,
        day_signals: pl.DataFrame,
        day_quotes: pl.DataFrame,
        is_rebalance: bool,
    ) -> None:
        # BT-02 补全（D1-C1）：退市清算不依赖再平衡节奏，每个交易日先结清已退市持仓，
        # 否则 rebalance_freq=signal/monthly 时退市持仓会按最后已知价长期计入 NAV。
        self._liquidate_delisted_on(exec_date, day_quotes)
        if is_rebalance:
            self._rebalance_diff(exec_date, day_signals, day_quotes)

        self._record_daily_positions(exec_date, day_quotes)

    def _rebalance_diff(
        self,
        exec_date: date,
        day_signals: pl.DataFrame,
        day_quotes: pl.DataFrame,
    ) -> None:
        """按目标权重差额调仓（D4-4）。

        修复前：再平衡日无条件全清全买，即使新旧信号高度重叠，
        重叠部分也被卖出再买回，产生约 0.25% 的单次往返成本，月度再平衡
        年化虚假拖累约 3%（收益率失真）。

        修复后：只交易集合差与权重差超过阈值的部分——
          1. 不在目标中的持仓 → 全额清仓；
          2. 在目标中且权重差小于 min_rebalance_delta_pct → 保留不动，避免噪声换手；
          3. 新增或需增持/减持到目标权重的标的 → 差额调仓。
        """
        if day_signals.is_empty():
            self._handle_empty_signal(exec_date, day_quotes)
            return

        from strategies.backtest.position_sizer import (
            PARTIAL_MARKET_CAP_FALLBACK_REASON,
            apply_max_weight_constraint,
            get_sizer,
        )

        signals_sorted = day_signals.sort("signal_rank", descending=True).head(self.config.max_position_count)
        sizer = get_sizer(self.config.position_sizing)
        weights_df = sizer.compute_weights(signals_sorted, day_quotes, self.config)
        # D4-07 / R21：市值加权因信号日市值缺失而降级为等权时，不得静默——
        # 记录统计并按原因去重产出告警，engine 汇入 BacktestResult.data_warnings。
        self.position_sizing_attempts += 1
        degraded_reason = getattr(sizer, "degraded_reason", None)
        # 005-D05-09 / R21 BT-03：部分标的缺可用市值 → 权重仍按市值加权，只是含「候选均值
        # 近似」的合成市值。它同样必须进 data_warnings，但不得计入 equal-weight 降级计数：
        # 否则 effective_position_sizing 会被误标为 equal_weight（把「近似市值加权」说成
        # 「配置未生效」）。
        is_partial_fallback = degraded_reason == PARTIAL_MARKET_CAP_FALLBACK_REASON
        if isinstance(degraded_reason, str) and not is_partial_fallback:
            self.position_sizing_degraded_attempts += 1
        if isinstance(degraded_reason, str) and degraded_reason not in self._sizing_degraded_reasons:
            self._sizing_degraded_reasons.add(degraded_reason)
            if is_partial_fallback:
                partial_count = int(getattr(sizer, "partial_fallback_count", 0) or 0)
                self.warnings.append(
                    f"[position_sizing_degraded] {exec_date}: position_sizing="
                    f"{self.config.position_sizing} 部分标的缺可用信号日市值（{degraded_reason}，"
                    f"{partial_count} 只），已用候选均值市值近似，权重仍按市值加权"
                )
            else:
                self.warnings.append(
                    f"[position_sizing_degraded] {exec_date}: position_sizing="
                    f"{self.config.position_sizing} 无法按信号日市值执行（{degraded_reason}），"
                    "本次调仓已降级为等权"
                )
        weights_df = apply_max_weight_constraint(
            weights_df, self.config.max_single_weight, renormalize=self.config.renormalize_after_cap
        )
        # 决策②: sparse-signal 提示从 data_warnings 移除（保留在 engine 日志/可审计处）。
        # 信号稀疏是配置选择导致的特征，非数据质量缺陷。
        n_candidates = weights_df.height
        cap_max = self.config.max_single_weight
        if n_candidates > 0 and n_candidates * cap_max < 1.0:
            logger.info(
                "[PortfolioSimulator] Sparse signals: n=%d < 1/max_single_weight=%.2f, "
                "effective position ceiling = %d×%.2f = %.4f",
                n_candidates,
                1.0 / cap_max,
                n_candidates,
                cap_max,
                n_candidates * cap_max,
            )
        target_weights = {r["ts_code"]: float(r["weight"]) for r in weights_df.iter_rows(named=True)}
        if not target_weights or sum(target_weights.values()) <= 0:
            self._handle_empty_signal(exec_date, day_quotes)
            return

        # 当前各持仓在调仓时的估值口径价值（qfq，与 NAV 一致；无当日报价用最后已知价/成本兜底）
        quotes_by_code = (
            {k[0]: v for k, v in day_quotes.partition_by("ts_code", as_dict=True).items()}
            if not day_quotes.is_empty()
            else {}
        )
        current_values: dict[str, float] = {}
        for ts_code, pos in self.positions.items():
            quote = quotes_by_code.get(ts_code)
            # PORTFOLIO-01: 执行价 NULL/NaN/±inf → None，退回最后已知价/成本兜底，
            # 不得在调仓估值支路抛 TypeError 中断回测（与买卖护栏同源）。
            px = self._safe_exec_price(quote) if quote is not None and not quote.is_empty() else None
            if px is None:
                # 账面单位是复权单位，兜底价必须同口径（qfq），不能用名义入场价 entry_price
                px = self._last_known_prices.get(
                    ts_code, float(pos.get("qfq_entry_price", pos.get("entry_price", 0.0)))
                )
            current_values[ts_code] = pos["volume"] * px

        total_assets = self.cash + sum(current_values.values())
        # D05-05: 微额卖出的最低佣金（真实业务规则）可使净收入为负，现金被截断到 0
        # 后 total_assets 仍可能 <= 0（持仓市值亦为 0）。除零会抛 ZeroDivisionError，
        # 负分母还会反转「漂移是否超阈值」的符号（越跌越买）。此时不开新仓、不做
        # 阈值比较；清仓分支同样依赖该分母，故整体跳过。
        if total_assets <= 0:
            logger.warning(
                "%s: 组合总资产 %.4f <= 0（现金 %.4f），跳过本轮再平衡，不开新仓",
                exec_date,
                total_assets,
                self.cash,
            )
            return
        investable = total_assets * (1 - self.config.cash_reserve_pct)
        threshold = self.config.min_rebalance_delta_pct

        # 1) 卖出：不在目标中的持仓全额清仓
        exit_codes = {c for c in self.positions if c not in target_weights}
        self._sell_positions(exec_date, day_quotes, ts_codes=exit_codes)

        # 2) 减持/清仓目标中权重差超过阈值的持仓（向目标市值靠拢）
        for ts_code in list(self.positions):
            # 005-D05-06: 退出标的已在步骤 1 尝试全额清仓，未成交（跌停/停牌/坏报价）
            # 属其自身原因，本轮不得再按 target_weight=0 卖一次——否则同一标的同一
            # 调仓日写入第二条跳过记录，skipped_orders 双倍虚增（R21：审计统计与
            # UI 跳单归因失真）。exit_codes 与 target_weights 互斥，此判断不影响减持。
            if ts_code in exit_codes:
                continue
            target_value = investable * target_weights.get(ts_code, 0.0)
            current_value = current_values.get(ts_code, 0.0)
            delta = target_value - current_value
            if delta < 0 and abs(delta) / total_assets >= threshold:
                self._sell_position_to_value(exec_date, ts_code, quotes_by_code.get(ts_code), target_value)

        # 3) 建仓/加仓：新增或需增持超过阈值的目标标的（只交易集合差与权重差）
        to_buy: dict[str, float] = {}
        for ts_code, w in target_weights.items():
            current_value = current_values.get(ts_code, 0.0)
            delta = investable * w - current_value
            # 统一阈值：与报告 _rebalance 一致，任何标的漂移低于阈值均不交易，避免噪声换手
            if delta <= 0 or abs(delta) / total_assets < threshold:
                continue
            to_buy[ts_code] = delta

        if to_buy:
            # item1：以「真实可用现金」与「目标仓位上限」取小作为买入预算。
            # D4-03：可用现金必须显式扣除现金预留垫——旧仓因停牌/跌停无法卖出时
            # self.cash 未回收，但其市值仍计入 total_assets，使 investable 大于真实
            # 可动用现金；若直接取 min(investable, self.cash)，会把预留垫一并花掉，
            # 现金比例可跌到 0%。spendable_cash 为 0 时本方法内一笔买入都不会发生。
            spendable_cash = max(0.0, self.cash - total_assets * self.config.cash_reserve_pct)
            budget = min(investable, spendable_cash)
            # BT-05: 信号强度降序序列（signal_rank 大 = 信号强，D1-M3 语义），
            # 供 _buy_to_target 补分配优先消费给信号强的标的；无 signal_rank 列时
            # 退化为 weights_df 行序（sizer 已按 signals_sorted 传入，同为降序兜底）。
            # 仅保留 to_buy 覆盖的 ts_code（order 必须与 buy_targets 键一致）。
            if "signal_rank" in weights_df.columns:
                order_full = [
                    r["ts_code"] for r in weights_df.sort("signal_rank", descending=True).iter_rows(named=True)
                ]
            else:
                order_full = [r["ts_code"] for r in weights_df.iter_rows(named=True)]
            signal_order = [c for c in order_full if c in to_buy]
            # D05-03：补分配的可投空间必须以「单股硬上限」而非第一遍的目标差额为基准——
            # 真实路径下 sum(to_buy) <= budget，第一遍每个标的的 target 差额都已被买到
            # 不足一手以内（或高价股 target < 1 手），按 target 计算的缺口恒不足以再买
            # 一手，补分配会退化为 NO-OP。
            max_single_value = investable * self.config.max_single_weight
            self._buy_to_target(
                exec_date,
                to_buy,
                quotes_by_code,
                budget,
                signal_order=signal_order,
                current_values=current_values,
                max_single_value=max_single_value,
            )

    def _handle_empty_signal(
        self,
        exec_date: date,
        day_quotes: pl.DataFrame,
    ) -> None:
        """再平衡日无信号时的持仓处理（D1-M5）。

        旧实现无条件全清仓（静默）。修复后按 ``on_empty_signal`` 处理：
        - hold：保持现有持仓不动；
        - liquidate：全清仓（沿用旧语义）。

        MAJOR-01: 不再向 warnings 告警（空信号是策略/数据特征非数据质量缺陷）——
        仅累计 ``empty_signal_days`` 计数，引擎汇入 metrics 供 UI 次级提示，
        避免对信号稀疏策略大面积判 unreliable。
        """
        mode = self.config.on_empty_signal
        if mode == "liquidate":
            self._sell_all_positions(exec_date, day_quotes)
        self.empty_signal_days += 1

    def _sell_all_positions(
        self,
        exec_date: date,
        day_quotes: pl.DataFrame,
    ) -> None:
        self._sell_positions(exec_date, day_quotes)

    def _sell_positions(
        self,
        exec_date: date,
        day_quotes: pl.DataFrame,
        ts_codes: set[str] | None = None,
    ) -> None:
        # PERF-C3: Pre-group by ts_code via partition_by to avoid O(N*M) loop filters.
        quotes_by_code = (
            {k[0]: v for k, v in day_quotes.partition_by("ts_code", as_dict=True).items()}
            if not day_quotes.is_empty()
            else {}
        )

        for ts_code, pos in list(self.positions.items()):
            if ts_codes is not None and ts_code not in ts_codes:
                continue
            quote = quotes_by_code.get(ts_code)
            self._sell_position(exec_date, ts_code, pos, quote)

    def _sell_position(
        self,
        exec_date: date,
        ts_code: str,
        pos: dict,
        quote: pl.DataFrame | None,
    ) -> None:
        if quote is None or quote.is_empty():
            # BT-002: 区分退市与临时停牌
            # 退市标的（exec_date >= delist_date）按最后已知价强制清算；
            # 临时停牌保留持仓，由 _record_daily_positions 用最后已知价估算市值。
            if self._is_delisted(ts_code, exec_date):
                self._liquidate_delisted_position(ts_code, pos, exec_date)
                return

            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "no_quote",
                    "intended_volume": self._reported_volume(pos),
                }
            )
            return

        is_tradable = quote.select("is_tradable").item() if "is_tradable" in quote.columns else True
        if is_tradable is False:
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "suspended",
                    "intended_volume": self._reported_volume(pos, quote),
                }
            )
            return

        # 数据损坏防护（PORTFOLIO-01）：先读取并校验名义卖出价，再参与跌停比较。
        # 旧实现先做跌停比较、后做价格守卫，NULL 报价会在 float(None) 处抛 TypeError，
        # 中断整次调仓（NaN/±inf 也会先进入比较）。与买入侧统一：非法价记
        # invalid_price 并跳过该笔卖出（R21：不按未知价成交，也不让单只坏报价拖垮回测）。
        try:
            exit_price = self._exec_nominal_price(quote)
        except (TypeError, ValueError):
            exit_price = None
        if exit_price is None or exit_price <= 0 or not math.isfinite(exit_price):
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "invalid_price",
                    "intended_volume": self._reported_volume(pos, quote),
                }
            )
            return

        # 005-D05-04：改走单边判定（容差 0.005 元）；NaN/±inf/占位限价属「未知」→ 放行，
        # 由引擎 limit_coverage_unverified 告警，不再让 NaN 比较恒 False 静默成交。
        if not self.config.allow_limit_down_sell and _is_blocked_by_limit(quote, "limit_down_price", exit_price):
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "down_limit",
                    "intended_volume": self._reported_volume(pos, quote),
                }
            )
            return

        # UIR-F11-002: 账面 volume 是复权单位，成交与参与率必须换算为名义股数，
        # 成交价用名义价（raw），二者乘积与复权口径金额一致。
        ratio = self._qfq_ratio(quote)
        nominal_shares = self._nominal_shares(pos["volume"], ratio)
        if nominal_shares is None:
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "missing_qfq_ratio",
                    "intended_volume": None,
                }
            )
            return

        volume = nominal_shares

        cost = self._calculate_cost(
            price=exit_price,
            volume=volume,
            is_buy=False,
            avg_daily_volume=self._get_avg_daily_volume(quote),
            trade_date=exec_date,
        )
        if cost is None:
            # D12-004: 滑点使调整后卖价非正（含配置 10000bps 的极端场景）时显式跳过，
            # 不回退原价成交却按模型负数入账。
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "invalid_price",
                    "intended_volume": self._reported_volume(pos, quote),
                }
            )
            return

        # D12-004: trades.price 与 gross/net 必须使用同一校验后的成交价（不再回退原价）。
        actual_exit_price = cost.slippage_adjusted_price

        realized_pnl = cost.net_amount - pos["cost_basis"]

        self.trades_list.append(
            {
                "trade_date": exec_date,
                "ts_code": ts_code,
                "action": "sell",
                "exit_reason": "REBALANCE",
                "price": actual_exit_price,
                "volume": volume,
                "gross_amount": cost.gross_amount,
                "total_cost": cost.total_cost,
                "net_amount": cost.net_amount,
                "realized_pnl": realized_pnl,
                "hold_days": (exec_date - pos["entry_date"]).days,
            }
        )

        self._apply_sell_proceeds(cost.net_amount, exec_date, ts_code)
        self._forget_position_state(ts_code)

    def _forget_position_state(self, ts_code: str) -> None:
        """005-D05-01: 持仓关闭时清除该标的的全部按标的维护状态。

        只清 ``_last_known_prices`` 会让重建仓继承上一期的停牌估值计数
        （``_stale_estimate_days`` 偏大使「for >=N trading days」文案失真）与告警
        去重集合（``_stale_estimate_warned`` / ``_unpriced_warned`` 残留会让新持仓
        的新一轮停牌不再产生任何告警，R21 可见性缺口）。三者统一在此复位，
        避免逐处关闭路径漏改。
        """
        del self.positions[ts_code]
        self._last_known_prices.pop(ts_code, None)
        self._stale_estimate_days.pop(ts_code, None)
        self._stale_estimate_warned.discard(ts_code)
        self._unpriced_warned.discard(ts_code)

    def _sell_position_to_value(
        self,
        exec_date: date,
        ts_code: str,
        quote: pl.DataFrame | None,
        target_value: float,
    ) -> None:
        """将持仓减持至目标市值（部分卖出）。

        跳过检查与 _sell_position 对齐（无报价/停牌/跌停），避免减持恰好落到
        无法成交的标的。部分卖出按平均成本摊销 cost_basis 并记录 sell 交易，
        保证剩余持仓的成本与已实现损益记账准确。
        """
        if ts_code not in self.positions:
            return
        pos = self.positions[ts_code]

        # 无法取得有效行情：退市→清算，临时停牌/无报价→跳过
        if quote is None or quote.is_empty():
            if self._is_delisted(ts_code, exec_date):
                self._liquidate_delisted_position(ts_code, pos, exec_date)
                return
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "no_quote",
                    "intended_volume": self._reported_volume(pos),
                }
            )
            return

        is_tradable = quote.select("is_tradable").item() if "is_tradable" in quote.columns else True
        if is_tradable is False:
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "suspended",
                    "intended_volume": self._reported_volume(pos, quote),
                }
            )
            return

        # 数据损坏防护（PORTFOLIO-01）：先读取并校验名义卖出价，再参与跌停比较。
        # 否则 NULL 报价会在 float(None) 处抛 TypeError 中断整轮回测；非法价同时
        # 不能进入 ``sell_value / exit_price``（0/0 会抛 ZeroDivisionError）。
        try:
            exit_price = self._exec_nominal_price(quote)
        except (TypeError, ValueError):
            exit_price = None
        if exit_price is None or exit_price <= 0 or not math.isfinite(exit_price):
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "invalid_price",
                    "intended_volume": self._reported_volume(pos, quote),
                }
            )
            return

        # 005-D05-04：与 _sell_position 同一单边判定口径（容差 0.005 元，未知放行）。
        if not self.config.allow_limit_down_sell and _is_blocked_by_limit(quote, "limit_down_price", exit_price):
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "down_limit",
                    "intended_volume": self._reported_volume(pos, quote),
                }
            )
            return

        ratio = self._qfq_ratio(quote)
        nominal_total = self._nominal_shares(pos["volume"], ratio)
        if nominal_total is None:
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "missing_qfq_ratio",
                    "intended_volume": None,
                }
            )
            return

        current_value = pos["volume"] * self._exec_price(quote)
        sell_value = max(current_value - target_value, 0.0)

        # D4-04②：按板块申报规则计算部分减持股数——主板须为 100 股整数倍（持仓不足
        # 100 股的零股只能一次性全卖）；科创板 200 股起、1 股递增（持仓不足 200 股的
        # 零股只能一次性全卖）。desired >= 持仓时直接全卖（含零股一次性卖出）。
        # 旧 BT-08 允许主板减持任意零股（如 1000→卖 60），不符合申报规则，已收紧。
        # UIR-F11-002: 减持量按名义股数（真实可卖股数）取整。
        desired_volume = sell_value / exit_price
        # D05-04：qfq_ratio 非整数时名义持仓带小数（如 1032.5），目标减持量覆盖全部
        # 持仓时须按完整名义股数全额清仓，否则整手取整会把不足一手的碎股永久留在
        # 仓位里占槽位。容差判定后路由到 _sell_position（含记账与零股一次性卖出）。
        if desired_volume >= nominal_total - _SHARE_EPS:
            self._sell_position(exec_date, ts_code, pos, quote)
            return
        volume = round_partial_sell_volume(ts_code, desired_volume, nominal_total)

        if volume <= 0:
            return  # 无需减持、减持不足一手，或持仓为纯零股无法部分减持，不做任何动作

        # 减持量达到/超过现有持仓 → 复用 _sell_position 全额清仓（含记账）
        if volume >= nominal_total:
            self._sell_position(exec_date, ts_code, pos, quote)
            return

        # 部分减持：记录 sell 交易 + 按平均成本摊销剩余 cost_basis
        cost = self._calculate_cost(
            price=exit_price,
            volume=volume,
            is_buy=False,
            avg_daily_volume=self._get_avg_daily_volume(quote),
            trade_date=exec_date,
        )
        if cost is None:
            # D12-004: 与全额卖出同一护栏——非法滑点/价格不改动持仓与账务。
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "invalid_price",
                    "intended_volume": self._reported_volume(pos, quote),
                }
            )
            return
        actual_exit_price = cost.slippage_adjusted_price
        # 名义股数占比与复权单位占比相同（同一 ratio），可直接用于摊销
        sell_fraction = volume / nominal_total
        allocated_cost = pos["cost_basis"] * sell_fraction
        realized_pnl = cost.net_amount - allocated_cost

        self.trades_list.append(
            {
                "trade_date": exec_date,
                "ts_code": ts_code,
                "action": "sell",
                "exit_reason": "REBALANCE",
                "price": actual_exit_price,
                "volume": volume,
                "gross_amount": cost.gross_amount,
                "total_cost": cost.total_cost,
                "net_amount": cost.net_amount,
                "realized_pnl": realized_pnl,
                "hold_days": (exec_date - pos["entry_date"]).days,
            }
        )

        pos["volume"] *= 1.0 - sell_fraction
        pos["cost_basis"] -= allocated_cost
        # 005-D05-07: 与全额卖出（_sell_position / 退市清算）同走负现金守卫。微额减持
        # 的成交额低于最低佣金 5 元时净额为负，直接记账会把现金击穿为负数，负现金
        # 僵尸组合会让 total_assets 非正并导致再平衡除零/净值符号反转。
        self._apply_sell_proceeds(cost.net_amount, exec_date, ts_code)

    def _buy_execution_status(self, quote: pl.DataFrame | None) -> tuple[str | None, float, float, float | None]:
        """无状态判定买入候选在执行时是否可成交（D05-02 预筛）。

        返回 ``(skip_reason, raw_price, qfq_price, ratio)``：``skip_reason`` 为 None
        表示可进入撮合，否则为与主遍一致的跳过归因（``no_quote`` / ``suspended`` /
        ``invalid_price`` / ``up_limit`` / ``missing_qfq_ratio``）。价格无法取得时
        返回 0.0（调用方不会使用）；``missing_qfq_ratio`` 仍返回有效名义价供提示
        ``min_lot_cost``。

        该判定只读行情、无副作用，供「缩放分母」与「实际撮合」共用，避免两遍判定
        漂移；缩放时据此排除必然不可成交的候选，从而保留涨停/停牌顺延语义。
        """
        if quote is None or quote.is_empty():
            return "no_quote", 0.0, 0.0, None

        is_tradable = quote.select("is_tradable").item() if "is_tradable" in quote.columns else True
        if is_tradable is False:
            return "suspended", 0.0, 0.0, None

        # 数据损坏防护：NULL 报价会让 float(None) 抛 TypeError；NaN/±inf 能绕过
        # ``<= 0`` 校验并在后续 ``int(target / NaN / 100)`` 抛 ValueError，中断整次
        # 调仓。统一在此拦截为 invalid_price，保证一只坏报价不拖垮其余标的。
        try:
            raw_entry_price = self._exec_nominal_price(quote)
            qfq_entry_price = self._exec_price(quote)
        except (TypeError, ValueError):
            return "invalid_price", 0.0, 0.0, None

        if (
            not math.isfinite(raw_entry_price)
            or not math.isfinite(qfq_entry_price)
            or raw_entry_price <= 0
            or qfq_entry_price <= 0
        ):
            return "invalid_price", 0.0, 0.0, None

        # 005-D05-04：单边涨停判定（容差 0.005 元）。NaN/±inf/占位 0/非数值限价属「未知」，
        # 不在此中断整轮预筛（D05-02 目标），也不静默改判「未封板」——未知按放行处理，
        # 覆盖不可信由引擎 limit_coverage_unverified 告警承担（R21）。
        if not self.config.allow_limit_up_buy and _is_blocked_by_limit(quote, "limit_up_price", raw_entry_price):
            return "up_limit", 0.0, 0.0, None

        ratio = self._qfq_ratio(quote)
        if ratio is None:
            return "missing_qfq_ratio", raw_entry_price, qfq_entry_price, None
        return None, raw_entry_price, qfq_entry_price, ratio

    def _buy_to_target(
        self,
        exec_date: date,
        buy_targets: dict[str, float],
        quotes_by_code: dict[str, pl.DataFrame],
        budget: float,
        signal_order: list[str] | None = None,
        current_values: dict[str, float] | None = None,
        max_single_value: float | None = None,
    ) -> None:
        """对指定标的按目标买入金额建仓/加仓。

        买入总额超出预算时按比例缩减各标的金额，避免超额建仓；
        逐单按 ts_code 稳定排序遍历，确保现金不足而被跳过/部分成交的取舍
        与调用方传入的 dict 顺序无关（消除与策略无关的随机性）；
        各标的判定逻辑：无报价/停牌/涨停跳过、价格<=0 跳过、
        100 股取整、滑点、现金余额检查。

        BT-05: 整手取整失败的归因与预算回收——
        - `volume <= 0`（单笔预算不足一手）归因为 `lot_size_indivisible` 而非
          `insufficient_cash`（与现金余额无关，避免误导用户调初始资金）；
        - `reallocate_unfilled=True` 时把「买不起一手」释放的预算按信号强度降序
          （`signal_order`，缺省按目标金额降序保证确定性）补分配，消除闲置现金。

        BT-06: 遍历顺序的去板块偏好——
        - `signal_order`（信号强度降序）优先：现金不足时淘汰信号最弱的标的；
        - 无 `signal_order` 时按「目标金额降序 + ts_code 升序」兜底（原 ts_code
          字母序会让上海/科创板/北交所板块被系统性优先淘汰——A 股代码首位编码板块）。
          金额排序仍是确定性排序（满足「消除与策略无关的随机性」），但淘汰落在
          「目标金额最小」而非「代码靠后」的标的上。

        D05-02: 缩放分母按可执行集合计算——
        - 缩放前按 ``order`` 做无状态可执行预筛（无报价/停牌/坏价/涨停/缺复权因子的
          候选先排除，保留涨停/停牌顺延语义）；
        - 分母只计入「全部已有持仓加仓标的 + 前 ``available_slots`` 个可新开仓标的」，
          ``scale = min(1.0, budget / 可执行目标合计)``；超槽位候选仍按
          ``position_slots_exhausted`` 留痕并计入 ``slot_blocked``。

        Args:
            exec_date: 执行日。
            buy_targets: {ts_code: 目标买入金额}。
            quotes_by_code: {ts_code: 行情 DataFrame}。
            budget: 买入总预算上限。
            signal_order: 信号从强到弱的 ts_code 序列，供补分配按信号强度降序
                消费释放预算；缺省 None 时按目标金额降序（确定性兜底）。
            current_values: {ts_code: 调仓前持仓市值}，供补分配按单股硬上限计算可投空间；
                缺省 None 视为无既有持仓（向后兼容直测调用）。
            max_single_value: 单股硬上限（investable × max_single_weight）；缺省 None 时
                补分配退化为按第一遍目标差额续投（旧语义），避免直调方语义漂移。
        """
        # D4-03：新开仓槽位——冻结未卖出的旧仓已占用 positions 计数，只有剩余空位才能开新仓；
        # 已有持仓加仓不消耗槽位。每次新开仓成交后实时扣减。
        # D05-02：槽位须在缩放前确定，用于把「必然超槽位」的候选排除出缩放分母。
        available_slots = max(0, self.config.max_position_count - len(self.positions))
        # 遍历顺序：``signal_order``（信号强度降序）优先，否则「目标金额降序 + ts_code
        # 升序」兜底。等比缩放对所有标的乘同一正比例，不改变顺序，故可提前计算。
        order = signal_order if signal_order else sorted(buy_targets.keys(), key=lambda c: (-buy_targets[c], c))
        # D05-02：无状态可执行预筛（无副作用），缩放分母与主遍共用同一判定，避免漂移。
        exec_status = {code: self._buy_execution_status(quotes_by_code.get(code)) for code in buy_targets}
        if budget > 0:
            # D05-02：缩放分母只计入可执行标的——全部已有持仓加仓 + 前 ``available_slots``
            # 个可新开仓标的。旧仓因停牌/跌停冻结时，超出槽位的候选本就不可能成交，若仍
            # 计入分母会把其余标的等比腰斩、造成资金闲置。超槽位候选仍会在主遍记
            # ``position_slots_exhausted`` 并入 ``slot_blocked``，顺延与补分配语义不变。
            exec_target_sum = 0.0
            exec_new_slots = 0
            for ts_code in order:
                if exec_status[ts_code][0] is not None:
                    continue
                if ts_code in self.positions:
                    exec_target_sum += buy_targets[ts_code]
                elif exec_new_slots < available_slots:
                    exec_target_sum += buy_targets[ts_code]
                    exec_new_slots += 1
            if exec_target_sum > 0:
                scale = min(1.0, budget / exec_target_sum)
                if scale < 1.0:
                    buy_targets = {code: v * scale for code, v in buy_targets.items()}

        # BT-05: 统计整手取整失败（买不起一手）释放的预算与笔数，供补分配/提示。
        lot_indivisible_budget: float = 0.0
        lot_indivisible_count: int = 0
        # 第一遍实际为各标的完成的投入金额（补分配按缺口续投，不突破目标与 max_single_weight）。
        spent_by_code: dict[str, float] = {code: 0.0 for code in buy_targets}
        # D4-03：本轮剩余可动用现金（已扣现金预留垫）。主买入与补分配共同消耗该额度，
        # 且消耗的是含佣金/过户费/印花税/滑点的 net_amount，杜绝费用把现金击穿预留线。
        remaining_budget = max(0.0, budget)
        # 主遍因槽位耗尽被拒绝的新开仓标的，补分配不得重复尝试（避免绕过槽位上限）。
        slot_blocked: set[str] = set()

        def _record_skip(
            ts_code: str,
            reason: str,
            volume: float,
            extra: dict | None = None,
        ) -> None:
            entry: dict = {
                "trade_date": exec_date,
                "ts_code": ts_code,
                "direction": "buy",
                "reason": reason,
                "intended_volume": volume,
            }
            if extra:
                entry.update(extra)
            # MAJOR-01: 常规撮合 skip 仅进 skipped_list（结构化明细通道），不再写
            # self.warnings —— 涨跌停/停牌/资金不足是市场常规事件，非数据质量缺陷，
            # 由 UI 的 skipped_orders 明细（degraded）呈现，避免大面积判 unreliable。
            self.skipped_list.append(entry)

        if remaining_budget <= 0:
            # D4-03：可动用现金已低于预留线（如组合市值下跌或旧仓冻结未变现）——
            # 不得开新仓或加仓；每个目标都进 skipped_list 留痕（R21：不静默丢弃）。
            for code in order:
                _record_skip(code, "cash_reserve_floor", 0, {"target_value": buy_targets[code]})
            return

        for ts_code in order:
            delta_value = buy_targets[ts_code]
            # D05-02：槽位判定先于预算判定——超槽位的新开仓标的本就不可能成交，
            # 统一记 position_slots_exhausted 并进 slot_blocked，不被预算耗尽掩盖归因。
            is_new_position = ts_code not in self.positions
            if is_new_position and available_slots <= 0:
                _record_skip(ts_code, "position_slots_exhausted", 0, {"target_value": delta_value})
                slot_blocked.add(ts_code)
                continue
            if remaining_budget <= 0:
                _record_skip(ts_code, "cash_reserve_floor", 0, {"target_value": delta_value})
                continue
            # D05-02：复用预筛判定（无报价/停牌/坏价/涨停/缺复权因子），与缩放
            # 分母同源，避免两遍判定漂移。D4-1 / UIR-F11-002 的执行价口径见 helper。
            status_reason, raw_entry_price, qfq_entry_price, ratio = exec_status[ts_code]
            if status_reason is not None:
                extra = None
                if status_reason == "missing_qfq_ratio":
                    # 不伪造 ratio=1（R21）：复权因子不可得与未除权是两件事。
                    extra = {
                        "target_value": delta_value,
                        "min_lot_cost": raw_entry_price * min_buy_shares(ts_code),
                    }
                _record_skip(ts_code, status_reason, 0, extra)
                continue

            # 预筛 status_reason 为 None → 行情存在且可执行，直接取用（无 None）。
            quote = quotes_by_code[ts_code]
            target_value = delta_value
            min_lot_cost = raw_entry_price * min_buy_shares(ts_code)
            if ratio is None:
                # 预筛已排除缺失复权因子的标的；此分支仅用于类型收窄与防御，
                # 归因与主遍一致（不伪造 ratio=1，R21）。
                _record_skip(
                    ts_code,
                    "missing_qfq_ratio",
                    0,
                    {"target_value": target_value, "min_lot_cost": min_lot_cost},
                )
                continue

            # D4-04②：按板块申报规则取整——科创板 200 股起、1 股递增；主板 100 股整数倍。
            volume = round_buy_volume(ts_code, target_value / raw_entry_price)
            if volume <= 0:
                # BT-05: 归因改对——单笔预算不足一手，与现金余额无关。
                # min_lot_cost 让用户一眼看出差多少（target_value / min_lot_cost 不足一手）。
                _record_skip(
                    ts_code,
                    "lot_size_indivisible",
                    0,
                    {"target_value": target_value, "min_lot_cost": min_lot_cost},
                )
                lot_indivisible_budget += target_value
                lot_indivisible_count += 1
                continue

            cost = self._calculate_cost(
                price=raw_entry_price,
                volume=volume,
                is_buy=True,
                avg_daily_volume=self._get_avg_daily_volume(quote),
                trade_date=exec_date,
            )
            if cost is None:
                _record_skip(ts_code, "invalid_price", volume)
                continue
            # 名义申报量按「目标金额/名义价」取整后，费用可能把总支出顶过现金余额
            # 或本轮可动用现金（尤其 cash_reserve=0 的全仓场景）；此时缩量而不是整笔跳过。
            # D4-03：可用额度取「现金余额」与「扣除预留垫后的剩余预算」的较小值。
            # D05-07：先按可用额度比例缩放，再按板块步长（科创板 1 股、主板 100 股）
            # 向下试探可成交档位——避免科创板 200~299 股因 `volume - 100 < 200` 被
            # 归零误拒、volume >= 300 时白砍近 100 股，以及主板高滑点下单次减一手仍
            # 超预算而整笔拒单。循环内重算费用，命中首个可负担档位即成交；若始终无法
            # 收敛（含科创板不足 200 股起点的情形），保留原成本交由下方
            # insufficient_cash / cash_reserve_floor 准确归因，不静默吞掉。
            avail = min(self.cash, remaining_budget)
            if cost.net_amount > avail and avail > 0:
                step = 1 if is_star_board(ts_code) else _MAIN_BOARD_LOT
                reduced = round_buy_volume(ts_code, volume * (avail / cost.net_amount))
                while reduced > 0:
                    candidate = self._calculate_cost(
                        price=raw_entry_price,
                        volume=reduced,
                        is_buy=True,
                        avg_daily_volume=self._get_avg_daily_volume(quote),
                        trade_date=exec_date,
                    )
                    if candidate is not None and candidate.net_amount <= avail + 1e-9:
                        volume = reduced
                        cost = candidate
                        break
                    reduced = round_buy_volume(ts_code, reduced - step)
            # D12-004: 成交记录与账务统一使用模型校验后的成交价（不再回退原价）。
            actual_price = cost.slippage_adjusted_price

            if cost.net_amount > self.cash:
                _record_skip(ts_code, "insufficient_cash", volume)
                continue
            if cost.net_amount > remaining_budget + 1e-9:
                # D4-03：现金余额仍够，但含费用支出会击穿现金预留垫 → 拒绝并留痕，
                # 避免把预留现金一并花掉（R21：不静默丢弃目标）。
                _record_skip(
                    ts_code,
                    "cash_reserve_floor",
                    volume,
                    {"target_value": target_value, "remaining_budget": remaining_budget},
                )
                continue

            self._apply_buy(
                exec_date,
                ts_code,
                actual_price,
                qfq_entry_price,
                volume / ratio,
                cost,
                nominal_shares=volume,
            )
            spent_by_code[ts_code] += cost.net_amount
            remaining_budget -= cost.net_amount
            if is_new_position:
                available_slots -= 1

        # 决策②: 整手取整失败的可执行建议（BT-05 建议3）不再写 data_warnings ——
        # 是配置侧优化建议，非数据质量缺陷；降为 engine 日志留存可审计。
        if len(buy_targets) > 0 and lot_indivisible_count / len(buy_targets) > 0.1:
            per_candidate = sum(buy_targets.values()) / len(buy_targets)
            logger.info(
                "[PortfolioSimulator] %d/%d candidates skipped (lot_size_indivisible): "
                "单笔预算约 %.0f 元，股价高于 %.0f 元的标的无法买入一手。建议降低 "
                "max_position_count 或提高初始资金（辅助建议，不改变本次成交）。",
                lot_indivisible_count,
                len(buy_targets),
                per_candidate,
                per_candidate / 100,
            )

        # BT-05 建议2：预算回收——把「买不起一手」释放的预算按信号强度降序补分配。
        # 仅当 reallocate_unfilled 开启、确有释放预算且仍有可动用现金时才执行（数值向后兼容）。
        # D4-03：补分配与主买入共享剩余可动用现金与剩余槽位，不得击穿现金预留垫或持仓上限。
        if self.config.reallocate_unfilled and lot_indivisible_budget > 0 and remaining_budget > 0:
            self._reallocate_unfilled_budget(
                exec_date,
                buy_targets,
                quotes_by_code,
                order,
                lot_indivisible_budget,
                spent_by_code,
                spendable_remaining=remaining_budget,
                available_slots=available_slots,
                slot_blocked=slot_blocked,
                current_values=current_values,
                max_single_value=max_single_value,
            )

    def _apply_buy(
        self,
        exec_date: date,
        ts_code: str,
        actual_price: float,
        qfq_entry_price: float,
        volume: float,
        cost,
        nominal_shares: float,
    ) -> None:
        """将一笔买入记入 trades_list 与 positions，并扣减现金（BT-05 抽取，供两遍分配复用）。

        Args:
            actual_price: 滑点调整后的名义（raw）执行价（trades 记录用）。
            qfq_entry_price: qfq 复权买入价（持仓估值口径用，D4-1 与 BT-01 语义）。
            volume: 复权单位（adjusted_units），内部持仓账本口径。
            nominal_shares: 实际成交名义股数（真实可交易股数），trades 对外口径。
        """
        self.trades_list.append(
            {
                "trade_date": exec_date,
                "ts_code": ts_code,
                "action": "buy",
                "exit_reason": None,
                "price": actual_price,
                "volume": nominal_shares,
                "gross_amount": cost.gross_amount,
                "total_cost": cost.total_cost,
                "net_amount": cost.net_amount,
                "realized_pnl": 0.0,
                "hold_days": 0,
            }
        )

        existing = self.positions.get(ts_code)
        if existing is None:
            existing = {
                "volume": volume,
                "cost_basis": cost.net_amount,
                "entry_date": exec_date,
                "entry_price": actual_price,
                "qfq_entry_price": qfq_entry_price,
            }
            self.positions[ts_code] = existing
        else:
            new_volume = existing["volume"] + volume
            # 按量加权平均入场价：最新批次价直接覆盖会使
            # qfq_cost_basis（volume × qfq_entry_price）与持仓 pnl 展示在多批次加仓后失真
            existing["entry_price"] = (
                existing["entry_price"] * existing["volume"] + actual_price * volume
            ) / new_volume
            existing["qfq_entry_price"] = (
                existing["qfq_entry_price"] * existing["volume"] + qfq_entry_price * volume
            ) / new_volume
            existing["volume"] = new_volume
            existing["cost_basis"] += cost.net_amount

        # 005-D05-01: 记录本批次复权换算系数，供停牌/退市时上报名义股数与退市清算复用
        # （此前仅由 _record_daily_positions 在有当日行情时写入，建仓当日缺价则恒缺失）。
        # volume ≤ 0 或比值非有限/非正一律不写——不伪造 ratio（R21）。
        if volume > 0:
            batch_ratio = nominal_shares / volume
            if math.isfinite(batch_ratio) and batch_ratio > 0:
                existing["last_ratio"] = batch_ratio

        # 005-D05-01: 建仓/加仓后立即建立最后已知价兜底，否则建仓当日（T+1 开盘建仓、
        # 清仓后重建仓）若 qfq_close 缺失或为坏值，_record_daily_positions 会因缓存为空
        # 把整个持仓排除出 total_value，单日 NAV 跌到残余现金，回撤/波动率/夏普全部失真。
        # 只在缓存为空时写入：既有最后已知价来自更早的真实收盘价，优先级更高。
        if ts_code not in self._last_known_prices:
            entry_price = self._usable_price(qfq_entry_price)
            if entry_price is not None:
                self._last_known_prices[ts_code] = entry_price

        self.cash -= cost.net_amount

    def _reallocate_unfilled_budget(
        self,
        exec_date: date,
        buy_targets: dict[str, float],
        quotes_by_code: dict[str, pl.DataFrame],
        order: list[str],
        released_budget: float,
        spent_by_code: dict[str, float],
        spendable_remaining: float,
        available_slots: int,
        slot_blocked: set[str],
        current_values: dict[str, float] | None = None,
        max_single_value: float | None = None,
    ) -> None:
        """BT-05 建议2：把整手取整释放的预算按信号强度降序补分配。

        对第一遍已部分成交/现金被占的候选，按可投空间续投，累计新增投入不超过
        released_budget，且与主买入共享现金预留垫与剩余槽位约束。

        D05-03：可投空间由「单股硬上限」而非第一遍目标差额决定——
        ``cap_value = max_single_value if max_single_value is not None else buy_targets[ts_code]``，
        ``headroom = cap_value - current_values[ts_code] - spent_by_code[ts_code]``。
        真实 ``_rebalance_diff`` 路径下 ``sum(buy_targets) <= budget``，第一遍每个标的
        离目标差额均不足一手（或高价股 target < 1 手），按目标差额计算的缺口恒不足以
        再买一手，补分配会退化为 NO-OP；改为按硬上限余量续投后，释放预算才能真正
        用出，同时单股总持仓仍不超过 ``investable × max_single_weight``。
        ``max_single_value`` 缺省 None 时回退到目标差额（旧语义，兼容直测调用）。

        D4-03：补分配与主买入共享同一预算约束——累计含费用支出同时受
        ``released_budget`` 与 ``spendable_remaining``（已扣现金预留垫）限制；
        新开仓标的仍受剩余槽位约束，主遍因槽位耗尽被拒绝的标的
        （``slot_blocked``）不再补投。

        补分配会改变收益数值（闲置预算被用出），与默认配置结果不可比，
        故开启时在 engine 日志留存提示（MAJOR-01：配置侧补分配，非数据质量缺陷，
        不写入 data_warnings，避免误升级 UI 可信度级别）。
        """
        reallocated_count = 0
        reallocated_amount = 0.0
        # 005-D05-12：缩量后仍无法在预算/单股上限/现金内成交的笔数（留痕用）。
        budget_skipped = 0
        remaining_budget = released_budget
        remaining_cash = max(0.0, spendable_remaining)

        for ts_code in order:
            if remaining_budget <= 0 or remaining_cash <= 0:
                break
            # 主遍已因槽位耗尽拒绝的新开仓标的，补分配不得绕过持仓上限。
            if ts_code in slot_blocked:
                continue
            # D4-03：新开仓需有剩余槽位；已有持仓加仓不消耗新槽位。
            is_new_position = ts_code not in self.positions
            if is_new_position and available_slots <= 0:
                continue
            quote = quotes_by_code.get(ts_code)
            if quote is None or quote.is_empty():
                continue
            is_tradable = quote.select("is_tradable").item() if "is_tradable" in quote.columns else True
            if is_tradable is False:
                continue
            # 与主遍对齐：NULL/NaN/±inf/非正执行价不得进入补分配，否则
            # ``int(... / raw_entry_price / 100)`` 会抛 TypeError/ValueError 中断整轮补分配。
            # 补分配无用户可见明细，直接跳过。
            try:
                qfq_entry_price = self._exec_price(quote)
                raw_entry_price = self._exec_nominal_price(quote)
            except (TypeError, ValueError):
                continue

            if (
                not math.isfinite(raw_entry_price)
                or not math.isfinite(qfq_entry_price)
                or raw_entry_price <= 0
                or qfq_entry_price <= 0
            ):
                continue

            # 005-D05-04：与主遍同一单边判定（容差 0.005 元）；未知限价不中断补分配。
            if not self.config.allow_limit_up_buy and _is_blocked_by_limit(quote, "limit_up_price", raw_entry_price):
                continue

            # D05-03：可投空间按单股硬上限余量计算（见方法 docstring）；
            # max_single_value 缺省时回退到第一遍目标差额，保持直测调用旧语义。
            cap_value = max_single_value if max_single_value is not None else buy_targets[ts_code]
            position_value = (current_values or {}).get(ts_code, 0.0)
            headroom = cap_value - position_value - spent_by_code.get(ts_code, 0.0)
            if headroom <= 0:
                continue

            # UIR-F11-002: 整手按名义价/名义股数计算，记账再换算回复权单位。
            ratio = self._qfq_ratio(quote)
            if ratio is None:
                continue
            # D4-04②：按板块申报规则取整（科创板 200 股起、1 股递增；主板 100 股整数倍）。
            # D4-03：可用额度同时受释放预算、剩余可动用现金（含预留垫约束）与单股硬上限余量限制。
            # 005-D05-12：定量只按「价格 × 股数」估算，滑点与最低佣金会把实际 net_amount 顶过
            # 该额度（隐性透支）→ 成交前按整手缩量重算；缩到 0 手则跳过并留痕。
            allowed = min(headroom, remaining_budget, remaining_cash, self.cash)
            volume = round_buy_volume(ts_code, allowed / raw_entry_price)
            cost, volume = self._fit_buy_cost_to_budget(
                ts_code,
                volume,
                allowed,
                raw_entry_price,
                self._get_avg_daily_volume(quote),
                exec_date,
            )
            if cost is None:
                # 补分配无用户可见明细，与主遍 invalid_price 同语义：跳过并计入留痕计数。
                budget_skipped += 1
                continue
            # D12-004: 成交记录与账务统一使用模型校验后的成交价（不再回退原价）。
            actual_price = cost.slippage_adjusted_price

            self._apply_buy(
                exec_date,
                ts_code,
                actual_price,
                qfq_entry_price,
                volume / ratio,
                cost,
                nominal_shares=volume,
            )
            spent_by_code[ts_code] += cost.net_amount
            remaining_budget -= cost.net_amount
            remaining_cash -= cost.net_amount
            if is_new_position:
                available_slots -= 1
            reallocated_count += 1
            reallocated_amount += cost.net_amount

        if reallocated_count > 0:
            # 决策②: reallocate 提示不再写 data_warnings（配置侧补分配，非数据质量缺陷）——
            # 降为 engine 日志留存可审计；数值与默认配置不可比由 report 侧配置快照体现。
            logger.info(
                "[PortfolioSimulator] reallocate_unfilled 补分配 %d 笔，释放预算 %.0f 元中实际投入 %.0f 元",
                reallocated_count,
                released_budget,
                reallocated_amount,
            )
        if budget_skipped > 0:
            # 005-D05-12：缩量后仍无法在释放预算/单股上限/现金内成交（含不足一手、缩量至
            # 0 手、成本模型拒绝）→ 留痕说明「预算没用出」的原因，不静默透支、不伪造成交。
            logger.info(
                "[PortfolioSimulator] reallocate_unfilled 补分配 %d 笔因预算/单股上限/现金不足"
                "（含缩量至 0 手或成本模型拒绝）跳过",
                budget_skipped,
            )

    def _fit_buy_cost_to_budget(
        self,
        ts_code: str,
        volume: int,
        allowed: float,
        price: float,
        avg_daily_volume: float | None,
        exec_date: date,
    ) -> tuple[TransactionCost | None, int]:
        """005-D05-12：把定量后的申报股数按板块步长缩到 ``allowed`` 之内，并返回最终成本。

        补分配定量用 ``min(headroom, remaining_budget, remaining_cash) / price`` 取整，未计入
        滑点与最低佣金，实际 ``net_amount`` 可能越过预算/单股上限（隐性透支）。此处与主买入
        同型：先按额度比例缩放，再按板块步长（科创板 1 股 / 主板 100 股）向下试探，循环内重算
        成本，命中首个可负担档位即返回；始终无法收敛（含不足一手、最低佣金使一手也超限）时
        返回 ``(None, 0)``，由调用方跳过并留痕——不得静默超支，也不得伪造 0 成本成交。

        Returns:
            (可负担的成交成本, 最终申报股数)；无法在额度内成交时为 ``(None, 0)``。
        """
        step = 1 if is_star_board(ts_code) else _MAIN_BOARD_LOT
        candidate_volume = volume
        while candidate_volume > 0:
            candidate = self._calculate_cost(
                price=price,
                volume=candidate_volume,
                is_buy=True,
                avg_daily_volume=avg_daily_volume,
                trade_date=exec_date,
            )
            if candidate is None:
                # 非法价格/滑点：与主遍 invalid_price 同语义，整笔跳过（不中断同批其余标的）。
                return None, 0
            if candidate.net_amount <= allowed + _SHARE_EPS:
                return candidate, candidate_volume
            # 首轮按额度比例估算可负担档位（大步数场景避免逐档回退），再按步长兜底递减。
            scaled = (
                round_buy_volume(ts_code, candidate_volume * (allowed / candidate.net_amount))
                if candidate.net_amount > 0
                else 0
            )
            # 005-D05-12/D1：兜底递减必须同样过 ``round_buy_volume`` 归一——科创板最小申报
            # 200 股、1 股递增，直接减 1 会产出 199 股等不可申报数量；归一后为 0 即终止循环
            # （与主买入 ``_buy_to_target`` 的 ``round_buy_volume(ts_code, reduced - step)`` 同口径）。
            candidate_volume = (
                scaled if 0 < scaled < candidate_volume else round_buy_volume(ts_code, candidate_volume - step)
            )
        return None, 0

    def _is_delisted(self, ts_code: str, exec_date: date) -> bool:
        """BT-002: 判断标的在 exec_date 是否已退市。

        依据 stock_meta 中的 delist_date 字段：exec_date >= delist_date 视为已退市。
        """
        meta = self.stock_meta.get(ts_code)
        if meta is None:
            return False
        delist_date = meta.get("delist_date")
        return delist_date is not None and exec_date >= delist_date

    def _liquidate_delisted_on(self, exec_date: date, day_quotes: pl.DataFrame) -> None:
        """D1-C1: 每个交易日先结清已退市持仓（不依赖再平衡节奏）。

        退市整理期仍有报价时跳过强制清算，走正常撮合路径；
        无报价的已退市持仓按《最后已知价 × delist_recovery_rate》清算。
        """
        quotes_by_code = (
            {k[0]: v for k, v in day_quotes.partition_by("ts_code", as_dict=True).items()}
            if not day_quotes.is_empty()
            else {}
        )
        for ts_code, pos in list(self.positions.items()):
            if not self._is_delisted(ts_code, exec_date):
                continue
            quote = quotes_by_code.get(ts_code)
            if quote is not None and not quote.is_empty():
                continue  # 退市整理期仍有报价，走正常撮合路径
            self._liquidate_delisted_position(ts_code, pos, exec_date)

    def _liquidate_delisted_position(self, ts_code: str, pos: dict, exec_date: date) -> None:
        """BT-02: 退市标的按「最后已知价 × 回收率」清算，并计交易成本。

        - 清算价 = _last_known_prices 中的最后已知价 × config.delist_recovery_rate
          （A 股退市整理期普遍连续跌停，全额变现会系统性高估收益，见 config 字段说明）
        - 经 cost_model 计算卖出成本（退市无成交量，avg_daily_volume 传 None，
          滑点退化为固定 base_bps），现金流 = cost.net_amount
        - cash += net_amount；从 positions 移除（MAJOR-01：退市清算以 sell 交易
          exit_reason=DELISTED 承载，不再写 data_warnings，避免误报数据质量）
        - 累计 delist_liquidation_count 与 delist_loss_amount（相对全额变现的折扣额），
          供 engine 透传到 BacktestResult 供用户评估退市假设的影响权重
        """
        last_price = self._last_known_prices.get(ts_code)
        if last_price is None:
            # 无最后已知价兜底：保留持仓，按临时停牌处理
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "no_quote",
                    "intended_volume": self._reported_volume(pos),
                }
            )
            return

        recovery = self.config.delist_recovery_rate
        recover_price_qfq = last_price * recovery
        full_proceeds = last_price * pos["volume"]  # 全额变现所得（对比基准，仅用于损失统计）

        # UIR-F11-002: 有 last_ratio 时按名义价 × 名义股数结算与上报；无 ratio 时
        # 退回复权口径（价格 × 复权单位，金额等价），不伪造 ratio=1。
        last_ratio = pos.get("last_ratio")
        if last_ratio is not None and last_ratio > 0:
            volume = pos["volume"] * last_ratio
            recover_price = recover_price_qfq / last_ratio
        else:
            volume = pos["volume"]
            recover_price = recover_price_qfq

        cost = self._calculate_cost(
            price=recover_price,
            volume=volume,
            is_buy=False,
            avg_daily_volume=None,
            trade_date=exec_date,
        )
        if cost is None:
            # D12-004: 最后已知价/回收价非正或滑点使成交价非正 → 显式跳过并保留持仓，
            # 不得以非法价清算或按模型负数入账。
            self.skipped_list.append(
                {
                    "trade_date": exec_date,
                    "ts_code": ts_code,
                    "direction": "sell",
                    "reason": "invalid_price",
                    "intended_volume": self._reported_volume(pos),
                }
            )
            return
        realized_pnl = cost.net_amount - pos["cost_basis"]

        # 退市假设导致相对全额变现被扣减的账面金额
        self.delist_liquidation_count += 1
        self.delist_loss_amount += full_proceeds - cost.net_amount

        self.trades_list.append(
            {
                "trade_date": exec_date,
                "ts_code": ts_code,
                "action": "sell",
                "exit_reason": "DELISTED",
                # D12-004: 记录与 gross/net 同一校验后的滑点成交价（原记录 recover_price，
                # 与滑点调整后的账务金额不一致）。
                "price": cost.slippage_adjusted_price,
                "volume": volume,
                "gross_amount": cost.gross_amount,
                "total_cost": cost.total_cost,
                "net_amount": cost.net_amount,
                "realized_pnl": realized_pnl,
                "hold_days": (exec_date - pos["entry_date"]).days,
            }
        )

        self._apply_sell_proceeds(cost.net_amount, exec_date, ts_code)
        self._forget_position_state(ts_code)

    def _apply_sell_proceeds(self, net_amount: float, exec_date: date, ts_code: str) -> None:
        """卖出现金入账，并守住现金下限（D05-05）。

        最低佣金 5 元是真实业务规则：微额卖出（gross_amount < 最低佣金）的
        ``net_amount`` 为负。若该笔负净额把现金击穿为负值，负现金僵尸组合会让
        ``total_assets`` 变为非正，使后续再平衡除零或净值指标符号反转。
        仅在此边界把现金截断到 0.0 并记录清算亏损；正常卖出（净额非负，或净额
        为负但现金仍充足）账务完全不变。
        """
        new_cash = self.cash + net_amount
        if net_amount < 0 and new_cash < 0:
            logger.warning(
                "%s: 微额卖出净额 %.4f 击穿现金下限，现金 %.4f → 0.0（清算亏损 %.4f）",
                ts_code,
                net_amount,
                self.cash,
                -new_cash,
            )
            new_cash = 0.0
        self.cash = new_cash

    def _calculate_cost(
        self,
        *,
        price: float,
        volume: float,
        is_buy: bool,
        avg_daily_volume: float | None,
        trade_date: date,
    ) -> TransactionCost | None:
        """调用成本模型；非法价格/成交量或滑点使成交价非正时返回 ``None``。

        D12-004: 成本模型会拒绝非有限/非正的成交价、成交量与滑点，并对调整后成交价
        做非正校验。调用方必须把 ``None`` 记为 ``invalid_price`` 跳过（可观测），
        禁止回退原价成交却按模型金额入账——成交价（trades.price）与账务
        （gross/net_amount）必须来自同一校验后的 ``cost.slippage_adjusted_price``。
        """
        try:
            return self.cost_model.calculate(
                price=price,
                volume=volume,
                is_buy=is_buy,
                avg_daily_volume=avg_daily_volume,
                trade_date=trade_date,
            )
        except ValueError as exc:
            # 非法价格/滑点是数据/配置问题而非程序缺陷：单笔跳过，不中断整轮回测。
            logger.warning(
                "跳过无效成交（%s）: price=%r volume=%r is_buy=%s; %s", trade_date, price, volume, is_buy, exc
            )
            return None

    def _record_daily_positions(
        self,
        exec_date: date,
        day_quotes: pl.DataFrame,
    ) -> None:
        """
        记录每日持仓状态。

        NAV 口径统一使用 qfq（复权总收益）：
        - cash 为 qfq 口径余额（D4-1：买入/卖出均按复权价结算，与市值计价单位一致）
        - 持仓市值使用 qfq_close 计算
        - 除权日 NAV 不跳变（qfq 价格连续）

        交易成本和 realized_pnl 也保持 qfq 口径，NAV 代表复权总收益。

        UIR-F11-002: 账面持仓 volume 是复权单位（adjusted_units），对外上报的
        ``volume`` 为名义股数（adjusted_units × ratio，真实可交易股数），
        ``raw_market_value`` = 名义股数 × raw_close（真实人民币市值，与 qfq 市值等价）；
        内部复权单位单独以 ``adjusted_units`` 暴露，避免两种口径混用。
        """
        total_value = self.cash
        positions_detail: dict[str, dict] = {}
        # PERF-C3: Pre-group by ts_code via partition_by to avoid O(N*M) loop filters.
        quotes_by_code = (
            {k[0]: v for k, v in day_quotes.partition_by("ts_code", as_dict=True).items()}
            if not day_quotes.is_empty()
            else {}
        )
        for ts_code, pos in self.positions.items():
            quote = quotes_by_code.get(ts_code)
            has_quote = quote is not None and not quote.is_empty()
            # PORTFOLIO-01: 行情存在但 qfq_close/raw_close NULL/NaN/±inf → 视同无有效
            # 行情，走「最后已知价估值」分支（fail-closed 计缺口告警）。既不得抛
            # TypeError 中断回测，也不得把 NaN 写入 _last_known_prices 污染停牌估值
            # 与退市清算（与买卖护栏同源，R21）。
            qfq_close = self._safe_quote_price(quote, "qfq_close") if has_quote else None
            raw_close = self._safe_quote_price(quote, "raw_close") if has_quote else None
            if qfq_close is not None and raw_close is not None:
                self._last_known_prices[ts_code] = qfq_close
                # D1-C1: 恢复交易则复位连续估值天数计数（仅统计连续停牌段）
                self._stale_estimate_days[ts_code] = 0
                ratio = self._qfq_ratio(quote)
                if ratio is not None:
                    pos["last_ratio"] = ratio
                nominal_shares = self._nominal_shares(pos["volume"], ratio)
                qfq_market_value = pos["volume"] * qfq_close
                raw_market_value = nominal_shares * raw_close if nominal_shares is not None else None
                total_value += qfq_market_value
                qfq_entry_price = pos.get("qfq_entry_price", pos["entry_price"])
                qfq_cost_basis = pos["volume"] * qfq_entry_price
                positions_detail[ts_code] = {
                    "volume": nominal_shares,
                    "adjusted_units": pos["volume"],
                    "market_value": qfq_market_value,
                    "raw_market_value": raw_market_value,
                    "pnl": qfq_market_value - qfq_cost_basis,
                }
            else:
                # 005-D05-01: 当日无有效行情时，缓存缺失或为坏值则回退到 qfq 建仓价。
                # 新仓当日（T+1 开盘建仓、清仓后重建仓）缓存尚为空，旧逻辑会把该持仓
                # 整段排除出 total_value，使单日 NAV 跌到残余现金，最大回撤/波动率/
                # 夏普被系统性摧毁。建仓价是成交当日已发生的真实价格，不构成未来函数
                # （R24）；坏缓存（NaN/±inf/非正）视同缺失，不得把坏值乘进 NAV。
                last_price = self._usable_price(self._last_known_prices.get(ts_code))
                if last_price is None:
                    last_price = self._usable_price(pos.get("qfq_entry_price"))
                if last_price is not None:
                    estimated_value = pos["volume"] * last_price
                    total_value += estimated_value
                    qfq_entry_price = pos.get("qfq_entry_price", pos["entry_price"])
                    qfq_cost_basis = pos["volume"] * qfq_entry_price
                    positions_detail[ts_code] = {
                        "volume": self._reported_volume(pos),
                        "adjusted_units": pos["volume"],
                        "market_value": estimated_value,
                        "raw_market_value": None,
                        "pnl": estimated_value - qfq_cost_basis,
                        "estimated": True,
                    }
                    # D1-C1: 长停（临时停牌）可见性护栏——累计连续估值天数，超阈值向 warnings
                    # 告警。warnings 沿线汇入 data_warnings，触发 UI 可信度（unreliable）判定，
                    # 避免长期按最后已知价估值被掩盖。
                    # BT-03 MAJOR-02: 区分原因，避免把本地数据缺口伪装成合法停牌（R21）：
                    #   - 该股当日在 suspend_d 中（_suspended_keys 命中）或调用方未提供停牌信息
                    #     （_suspended_keys is None，历史行为）→ 正常停牌，维持 30 天阈值；
                    #   - 不在 suspend_d 中却无当日行情 → 本地数据缺口，首日即告警（fail-closed）。
                    #   进入本分支即「当日无该股行情」；每日 record 无行情即计一日。
                    self._stale_estimate_days[ts_code] = self._stale_estimate_days.get(ts_code, 0) + 1
                    stale_days = self._stale_estimate_days[ts_code]
                    is_suspension = self._suspended_keys is None or (ts_code, exec_date) in self._suspended_keys
                    threshold = 30 if is_suspension else 1
                    reason = "suspension" if is_suspension else "data_gap"
                    if stale_days >= threshold and ts_code not in self._stale_estimate_warned:
                        self._stale_estimate_warned.add(ts_code)
                        self.warnings.append(
                            f"{exec_date}: {ts_code} valued at last known price for "
                            f">={stale_days} trading days ({reason})"
                        )
                else:
                    # 005-D05-01 / R21：无当日行情、无可用最后已知价、也无可用建仓价——
                    # 该持仓无法估值，等价于从 total_value 中消失。不得静默按 0 处理
                    # （把「已知不可信」伪装成「无信息」），按标的去重产出数据质量告警。
                    if ts_code not in self._unpriced_warned:
                        self._unpriced_warned.add(ts_code)
                        self.warnings.append(
                            f"{exec_date}: {ts_code} excluded from total_value "
                            "(no quote, no last known price, no usable qfq entry price)"
                        )

        self.positions_list.append(
            {
                "trade_date": exec_date,
                "cash": self.cash,
                "positions": positions_detail,
                "total_value": total_value,
            }
        )

    def get_results(
        self,
    ) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame, list[str], int]:
        """返回 (trades, positions, skipped_orders, warnings, empty_signal_days)。

        UIR-F11-002 口径标记：trades 的 ``volume`` 是名义股数（真实可交易股数），
        以常量列 ``volume_unit='nominal_shares'`` 显式标注；历史落库结果无该列，
        其 ``volume`` 为复权单位，不得当作真实股数重解释。
        """
        trades_df = (
            pl.DataFrame(self.trades_list).with_columns(pl.lit("nominal_shares").alias("volume_unit"))
            if self.trades_list
            else pl.DataFrame()
        )
        return (
            trades_df,
            pl.DataFrame(self.positions_list),
            pl.DataFrame(self.skipped_list) if self.skipped_list else pl.DataFrame(),
            self.warnings,
            self.empty_signal_days,
        )

    @staticmethod
    def _safe_quote_price(quote: pl.DataFrame, column: str) -> float | None:
        """读取单值价格列；缺列/NULL/非数值/NaN/±inf/非正价格统一返回 None。

        PORTFOLIO-01 / D12-004: 与买卖护栏同源：坏报价不得让估值/调仓支路抛
        TypeError 中断回测，也不得把 NaN 或 0/负价写入 ``_last_known_prices`` 污染
        停牌估值与退市清算（R21：未知不伪装成实测值；非正价格在股票行情中无业务
        含义，按缺失处理）。
        """
        if column not in quote.columns:
            return None
        val = quote.select(column).item()
        if val is None:
            return None
        try:
            num = float(val)
        except (TypeError, ValueError):
            return None
        return num if math.isfinite(num) and num > 0 else None

    def _safe_exec_price(self, quote: pl.DataFrame) -> float | None:
        """``_exec_price`` 的安全版：执行价 NULL/NaN/±inf 返回 None，调用方兜底。"""
        column = "qfq_close" if self.config.execution_price == "next_close" else "qfq_open"
        return self._safe_quote_price(quote, column)

    def _exec_price(self, quote: pl.DataFrame) -> float:
        """按 execution_price 返回单个标的价格口径的复权价（qfq）。

        quote 是单标的的单行 pl.DataFrame。next_open → qfq_open，
        next_close → qfq_close。买卖执行与估值统一走此单一出口（BT-01），
        避免执行价按 execution_price 分支而估值硬编码收盘价造成未来函数。
        """
        if self.config.execution_price == "next_close":
            return float(quote.select("qfq_close").item())
        return float(quote.select("qfq_open").item())

    def _exec_nominal_price(self, quote: pl.DataFrame) -> float:
        """按 execution_price 返回单个标的价格口径的名义价（raw），涨跌停判据与 stk_limit 价格同口径。"""
        if self.config.execution_price == "next_close":
            return float(quote.select("raw_close").item())
        return float(quote.select("raw_open").item())

    def _qfq_ratio(self, quote: pl.DataFrame) -> float | None:
        """返回行情行的复权换算系数 ratio（qfq_price = raw_price × ratio）。

        UIR-F11-002：复权价不是真实成交价。名义股数（真实可交易股数）与复权单位
        （adjusted_units，账面持仓/NAV 口径）通过 ratio 互换：``adjusted_units = nominal_shares / ratio``。
        整手取整、费用、滑点参与率一律用名义股数，账面市值仍用复权单位，二者靠本方法换算。

        数据来源优先级：
        1. ``qfq_ratio`` 列（``engine._apply_qfq`` 在 adj_factor 可用时逐行输出）；
        2. 缺列时按 qfq/raw 执行价推导（调用方手工构造行情时两列同基准）。

        ratio 缺失/非正/非有限时返回 None：调用方必须跳过撮合，**不得伪造 1**
        ——「复权因子不可得」与「未除权」是两件事（R21）。
        """
        if "qfq_ratio" in quote.columns:
            ratio_val = quote.select("qfq_ratio").item()
            if ratio_val is None:
                return None
            try:
                ratio = float(ratio_val)
            except (TypeError, ValueError):
                return None
            return ratio if math.isfinite(ratio) and ratio > 0 else None

        raw_price = self._exec_nominal_price(quote)
        qfq_price = self._exec_price(quote)
        if raw_price <= 0 or qfq_price <= 0:
            return None
        ratio = qfq_price / raw_price
        return ratio if math.isfinite(ratio) and ratio > 0 else None

    @staticmethod
    def _usable_price(value: float | None) -> float | None:
        """005-D05-01: 可参与估值的价格（有限正数）返回 ``float``，否则返回 ``None``。

        与 ``_safe_quote_price`` 同源的缺失值语义：NaN/±inf/非正价格在 A 股行情中无业务
        含义，按缺失处理（R21：未知不得伪装成实测值，也不得让 NaN 乘进 total_value）。
        """
        if value is None:
            return None
        price = float(value)
        return price if math.isfinite(price) and price > 0 else None

    @staticmethod
    def _nominal_shares(adjusted_units: float, ratio: float | None) -> float | None:
        """复权单位 → 名义股数；ratio 不可得时返回 None（不伪造 1）。"""
        if ratio is None:
            return None
        return adjusted_units * ratio

    def _reported_volume(self, pos: dict, quote: pl.DataFrame | None = None) -> float | None:
        """持仓对外上报的股数（名义股数）。

        有当日报价时用当日 ratio；无报价（停牌/退市）退回持仓最近记录的 ratio
        （``_record_daily_positions`` 每日写入 ``last_ratio``）。两者都不可得时返回 None，
        不以复权单位冒充名义股数（R21）。
        """
        if quote is not None and not quote.is_empty():
            try:
                ratio = self._qfq_ratio(quote)
            except (TypeError, ValueError):
                # PORTFOLIO-01: 坏报价（如 NULL 执行价）不得让「上报股数」这条审计
                # 支路再次抛错中断回测；退回持仓最近记录的比例，仍不可得则报 None。
                ratio = pos.get("last_ratio")
        else:
            ratio = pos.get("last_ratio")
        return self._nominal_shares(pos["volume"], ratio)

    @staticmethod
    def _get_avg_daily_volume(quote: pl.DataFrame) -> float | None:
        """从行情数据中提取平均成交量"""
        if "avg_daily_volume" not in quote.columns:
            return None
        avg_vol_val = quote.select("avg_daily_volume").item()
        if avg_vol_val is None:
            return None
        try:
            return float(avg_vol_val)
        except (TypeError, ValueError):
            return None
