"""回测指标计算模块"""

from __future__ import annotations

import enum
import math
from typing import cast

import polars as pl


# 盈亏分类阈值：realized_pnl > PROFIT_THRESHOLD 为盈利（WIN），
# < PROFIT_THRESHOLD 为亏损（LOSS），== PROFIT_THRESHOLD 为平局（DRAW）。
# report.py 与 calc_win_rate 共享此常量，确保 0 归类一致。
PROFIT_THRESHOLD: float = 0.0

# 现金拖累判定阈值：投资比例 < CASH_DRAG_THRESHOLD 的天数计入 cash_drag_days。
# 「< 80% 视为现金拖累」是量纲专用阈值（D5-m1），集中为命名常量避免裸数值。
CASH_DRAG_THRESHOLD: float = 0.8

# A 股每年交易日数口径（MINOR-01）：近年实际约 242~244 天（法定节假日调休导致逐年浮动），
# 取中枢 243。此前沿用的 252 是美股惯例（每年约 252 个交易日）：以 243 个交易日构成的一年
# 样本为例，252 口径把区间折算为 243/252 = 0.964 年，年化收益被系统性高估，波动率/夏普/
# 跟踪误差的年化系数（√252 vs √243）偏大约 1.8%。凡「交易日数 → 年数」的换算一律走本常量，
# 避免同一函数内出现两个口径（如 calc_ir 的 num_days 默认值与年化分母）。
# NOTE(lazy): 年化一律取固定 A 股口径常量，未按回测区间实际交易日数动态推导.
#   ceiling: 单年区间残差 ≤ ±0.4%（242~244 之差），多年区间残差相互抵消.
#   upgrade: 需支持非 A 股市场，或年化需精确到区间实际交易日数时，改由 TradeCalendarService 推导并透传.
TRADING_DAYS_PER_YEAR: int = 243

# D05-01: 日频收益/超额收益的零波动判定阈值。理论上恒定的序列，浮点 std 未必精确
# 等于 0（可为 ~1e-20 的舍入残差），`== 0` 判零会漏判，随后 均值/std 被放大成
# ±1e13 量级——数值有限因而绕过 _sanitize_non_finite，写入 Numeric(12, 6)
# （上限 999999.999999）触发 NumericValueOutOfRangeError，UI 亦展示荒谬值。
# 低于此阈值视为零波动（指标无定义，R21 返回 None）。
_ZERO_STD_EPS: float = 1e-10


# D4-01: IC 序列的有效值掩码——null 与 NaN/±inf 同属「该期 IC 未测量」。NaN 由
# 零方差/全等秩的 Spearman 相关产生，drop_nulls 不会剔除，若不显式过滤会把
# ic_mean / ic_ir 一起污染成 NaN。
def _finite_ic_mask(ic_series: pl.Series) -> pl.Series:
    """返回与 IC 序列等长的布尔掩码：True 表示该期 IC 为有限值（可参与统计）。"""
    casted = ic_series.cast(pl.Float64)
    return casted.is_not_null() & casted.is_finite()


# 005-D05-08: IC 的「可靠性权重」= 该期候选样本数。ic_mean 与 ic_ir 必须共用同一加权
# 口径，否则「样本更充分的日期权重更高」只作用于均值而无作用于标准差，两者可给出异号
# 结论（用户读到「IC 均值为正、IR 为负」）。null/NaN/负样本数按 0 权重处理。
def _reliability_weights(sample_sizes: pl.Series | None, valid_mask: pl.Series) -> pl.Series | None:
    """返回与有效 IC 等长的可靠性权重；样本数缺省或长度不对齐时返回 None（退化为等权）。"""
    if sample_sizes is None or len(sample_sizes) != len(valid_mask):
        return None
    return sample_sizes.cast(pl.Float64).filter(valid_mask).fill_null(0.0).fill_nan(0.0).clip(lower_bound=0.0)


# 005-D05-08: 非有限值（±inf / NaN）不是合法的「缺失」表示，统计量必须统一归一为 None
# （R21）。NaN 会经 quality_json.extra_metrics 与 UI 传播，把「未测量」伪装成具体数值。
def _finite_or_none(value: float | None) -> float | None:
    """有限值原样返回；None/NaN/±inf 归一为 None。"""
    if value is None or not math.isfinite(value):
        return None
    return value


def _ic_moments(values: pl.Series, weights: pl.Series | None) -> tuple[float | None, float | None]:
    """返回 IC 序列的 (均值, 标准差)；``weights`` 为 None 时退化为等权。

    005-D05-08: 加权标准差使用无偏权重校正 ``Σw − Σw²/Σw``——权重全等时恰好退化
    为 ``(n-1)`` 分母，与 ``pl.Series.std()``（ddof=1）一致，故「样本数全等」不会引入
    口径漂移。权重总和为 0、自由度非正、样本不足或统计量溢出为非有限值时对应量返回
    None（R21：无定义不填 0）。``ic_mean`` 与 ``ic_ir`` 共用本函数，故两者的有限性
    归一只在此处实现，避免两处口径漂移。
    """
    if len(values) == 0:
        return None, None
    if weights is None:
        mean_raw = values.mean()
        mean = float(cast(float, mean_raw)) if mean_raw is not None else None
        if len(values) < 2:
            return _finite_or_none(mean), None
        std_raw = values.std()
        return _finite_or_none(mean), (_finite_or_none(float(cast(float, std_raw))) if std_raw is not None else None)
    weight_sum_raw = weights.sum()
    weight_sum = float(cast(float, weight_sum_raw)) if weight_sum_raw is not None else 0.0
    if weight_sum <= 0:
        return None, None
    mean_w = float((values * weights).sum()) / weight_sum
    if len(values) < 2:
        return _finite_or_none(mean_w), None
    dof = weight_sum - float((weights * weights).sum()) / weight_sum
    if dof <= 0:
        return _finite_or_none(mean_w), None
    variance = float((((values - mean_w) ** 2) * weights).sum()) / dof
    # 方差 NaN（极值溢出）/负值（精度残差）→ 标准差无定义（None），不得退化为「零波动 0.0」：
    # 零波动是具体业务含义，方差不可算只是未测量（R21）。
    if variance > 0:
        std_w: float | None = math.sqrt(variance)
    elif variance == 0:
        std_w = 0.0
    else:
        std_w = None
    return _finite_or_none(mean_w), _finite_or_none(std_w)


class ExitReason(enum.StrEnum):
    """平仓原因（D4-6）。

    区分主动决策交易（计入胜率等交易指标）与非策略决策交易（排除）：

    - SIGNAL：策略信号触发的主动平仓（当前 engine 由再平衡剥离后未直接产生）。
    - REBALANCE：再平衡调仓触发的主动平仓（正常卖出/部分减持）。
    - DELISTED：退市强制清算（非策略决策，亏损属强制簿记），不计入胜率分母。

    存于 trades 的 exit_reason 列为字符串值（enum 成员原值）。
    """

    SIGNAL = "SIGNAL"
    REBALANCE = "REBALANCE"
    DELISTED = "DELISTED"


class BacktestMetrics:
    """回测指标计算器"""

    # D1-M4: 年化外推的最短区间阈值（约一个季度）。低于此不做年化外推——
    # 20 个交易日的回测 years≈0.082，指数高达 12.2，区间收益 ±8% 会被外推成
    # +155% / −64%，高次方放大不可信。其余统计量（波动率/胜率/盈亏比等）均有
    # 样本量守卫，年化此前唯独缺失，此为对齐内部标准。
    _MIN_ANNUALIZE_DAYS = 60

    # D5-M1: 主动决策平仓的退出原因白名单。胜率与盈亏比共用同一口径——退市强平
    # （DELISTED）是非策略决策的强制簿记，计入会系统性恶化指标并使策略间不可比
    # （D4-6）；两个指标若口径不同，用户会把口径差异误读为「小赢大亏」之类的
    # 策略特征。退市损失已由 delist_liquidation_count / delist_loss_amount 单独呈现。
    _DECISION_EXIT_REASONS: tuple[str, ...] = (
        ExitReason.SIGNAL.value,
        ExitReason.REBALANCE.value,
    )

    @staticmethod
    def calc_nav_curve(
        positions: pl.DataFrame,
        initial_capital: float,
        trade_dates: list,
    ) -> pl.Series:
        if positions.is_empty():
            return pl.Series([initial_capital] * len(trade_dates))
        return positions["total_value"]

    @staticmethod
    def calc_daily_returns(nav_curve: pl.Series) -> pl.Series:
        """净值归零（pct_change 产生 inf/nan）不是数值噪声而是爆仓事件。

        抹成 0.0 会让 volatility 低估、sharpe 被高估，与 total_return / max_drawdown
        呈现的 -100% 自相矛盾。此处把爆仓日保留为 null（无定义），由调用方的
        drop_nulls 自然剔除，并由 engine 追加 DataWarning(portfolio_wiped_out)
        让爆仓在 UI 可见（D5-M2）。非正净值（含负净值）日的收益同样无定义，一并
        置 null（D05-05，R21）。"""
        if len(nav_curve) <= 1:
            return pl.Series([0.0] * len(nav_curve))
        # D05-05: 当前日或前一日净值 <= 0 时该日收益无定义——负→负的 pct_change 会
        # 「负负得正」产出 +100% 之类的伪收益，污染波动率/夏普。统一置 null（R21），
        # 由调用方 drop_nulls 剔除；爆仓日（inf/nan）同样转 null 而非 0.0。
        returns = (
            nav_curve.cast(pl.Float64)
            .to_frame("_nav")
            .select(
                pl.when((pl.col("_nav") <= 0) | (pl.col("_nav").shift(1) <= 0))
                .then(pl.lit(None, dtype=pl.Float64))
                .otherwise(pl.col("_nav").pct_change())
                .alias("_r")
            )
            .to_series()
        )
        return (
            returns.to_frame("_r")
            .select(
                pl.when(pl.col("_r").is_infinite() | pl.col("_r").is_nan())
                .then(pl.lit(None, dtype=pl.Float64))
                .otherwise(pl.col("_r"))
            )
            .to_series()
        )

    @staticmethod
    def calc_total_return(nav_curve: pl.Series) -> float:
        if len(nav_curve) == 0:
            return 0.0
        return float((nav_curve[-1] / nav_curve[0]) - 1)

    @staticmethod
    def calc_annualized_return(
        total_return: float,
        num_days: int,
        trading_days_per_year: int = TRADING_DAYS_PER_YEAR,
    ) -> float | None:
        # D1-M4: 短区间不年化（返回 None，经 report/UI 渲染 N/A），避免高次方外推失真。
        # 与 calc_win_rate / calc_profit_factor 的 None 语义对齐（R21：无定义用 None 哨兵，
        # 不伪装为合法值）。
        if num_days < BacktestMetrics._MIN_ANNUALIZE_DAYS:
            return None
        if 1 + total_return <= 0:
            return -1.0  # 本金归零
        years = num_days / trading_days_per_year
        return float((1 + total_return) ** (1 / years) - 1)

    @staticmethod
    def calc_volatility(
        daily_returns: pl.Series,
        trading_days_per_year: int = TRADING_DAYS_PER_YEAR,
    ) -> float | None:
        """有效样本不足 2 时波动率无定义，返回 None（R21：不可返回 0.0——
        「零波动」是具体业务含义，且会低估爆仓后的真实波动）。"""
        # 排除首项 null（pct_change 产生的伪样本）
        valid_returns = daily_returns.drop_nulls()
        if len(valid_returns) < 2:
            return None
        std_val = valid_returns.std()
        if std_val is None or not isinstance(std_val, (int, float)):
            return None
        return float(std_val) * math.sqrt(trading_days_per_year)

    @staticmethod
    def calc_sharpe_ratio(
        daily_returns: pl.Series,
        risk_free_rate: float = 0.02,
        trading_days_per_year: int = TRADING_DAYS_PER_YEAR,
    ) -> float | None:
        """夏普比率：有效样本不足、或超额收益零波动/异常时无定义，返回 None
        （R21：不可返回 0.0——「风险调整后收益恰好等于无风险利率」是具体业务含义，
        会掩盖样本不足或恒定收益的真实状态）。"""
        # 排除首项 null（pct_change 产生的伪样本）
        valid_returns = daily_returns.drop_nulls()
        if len(valid_returns) < 2:
            return None

        daily_rf = risk_free_rate / trading_days_per_year
        excess_returns = valid_returns - daily_rf

        excess_std = excess_returns.std()
        if excess_std is None or not isinstance(excess_std, (int, float)):
            return None
        excess_std_float = float(excess_std)
        if not math.isfinite(excess_std_float) or excess_std_float < _ZERO_STD_EPS:
            return None

        excess_mean = excess_returns.mean()
        if excess_mean is None or not isinstance(excess_mean, (int, float)):
            return None

        return float(excess_mean) / excess_std_float * math.sqrt(trading_days_per_year)

    @staticmethod
    def calc_max_drawdown(nav_curve: pl.Series) -> tuple[float, int, int]:
        """最大回撤及其峰值/谷底索引（Polars 向量化，D5-m2）。

        经累计最大值 cum_max 求 drawdown = (cum_max - nav) / cum_max，用 arg_max
        定位谷底 index，再回溯谷底前最近峰值，避免逐元素 Python 循环。初值一致：
        空 nav 返回 (0, 0, 0)；单调递增（无回撤）时 drawdown 全 0，arg_max 返回
        首元素 → (0, 0, 0)。首项为 0 时 0/0 产生 nan，fill_nan(0.0) 收敛（原
        Python 版此处会除零崩溃）。

        BM-01：峰值不能用 cum_max 前缀的 arg_max 定位——cum_max 会把低于峰值的日子
        （含谷底自身）复制成同峰值，前缀 argmax 会选中被复印的平台首日甚至谷底当天，
        把回撤区间拉长。改在谷底前（含谷底）的**真实 nav** 中取等于峰值
        （cum_max[trough_idx]）的最后一个索引，即谷底前最近一次达到峰值的交易日。
        回撤数值口径（(cum_max - nav) / cum_max 的最大值）不变。
        """
        if len(nav_curve) == 0:
            return 0.0, 0, 0
        cumulative_max = nav_curve.cum_max()
        # D05-05: 负净值会让 (cum_max - nav) / cum_max 超过 1（或为负），回撤被虚增。
        # 回撤语义上界为 1.0（本金全损），下界为 0（无回撤），超出部分截断；
        # 0/0 与负分母产生的 nan 仍收敛为 0.0。
        drawdown = ((cumulative_max - nav_curve) / cumulative_max).clip(lower_bound=0.0, upper_bound=1.0).fill_nan(0.0)
        max_dd = float(cast(float, drawdown.max() or 0.0))
        # 无回撤统一收敛为 (0, 0, 0)：全 0 净值（爆仓后 NAV 恒 0）整段 0/0 经 fill_nan
        # 后会被 Polars 打上 SORTED_ASC 标记，arg_max 在并列 0 上可能返回末位，此短路
        # 避免把「无回撤」误报为覆盖全序列的零幅度区间。
        if max_dd <= 0:
            return max_dd, 0, 0
        trough_idx = int(cast(float, drawdown.arg_max() or 0.0))
        peak_value = cumulative_max[trough_idx]
        peak_candidates = nav_curve[: trough_idx + 1].eq(peak_value).arg_true()
        peak_idx = int(cast(int, peak_candidates[-1])) if len(peak_candidates) > 0 else trough_idx
        return max_dd, peak_idx, trough_idx

    @staticmethod
    def calc_calmar_ratio(
        annualized_return: float | None,
        max_drawdown: float,
    ) -> float | None:
        # D1-M4: 年化为 None（区间过短不年化）时 Calmar 亦无定义，返回 None 经
        # report/UI 渲染 N/A，避免用 0.0 伪装真实比值。
        if annualized_return is None:
            return None
        # R21: max_drawdown == 0（全程无回撤）时 Calmar 数学上为 +∞，是最优状态而非
        # 「单位回撤收益为零」。记为 0.0 会让最好的结果显示为最差，被排序/寻优系统性淘汰。
        if max_drawdown <= 0:
            return None
        return annualized_return / max_drawdown

    @staticmethod
    def decision_sells(trades: pl.DataFrame) -> pl.DataFrame | None:
        """主动决策平仓样本：胜率、盈亏比与报告交易统计必须共用同一口径。

        退市强平（DELISTED）是非策略决策的强制簿记，计入会系统性恶化指标并
        使策略间不可比（D4-6）；各指标若口径不同，用户会把口径差异误读为
        「小赢大亏」之类的策略特征。无主动决策平仓或空 trades 时返回 None
        （指标无定义）。"""
        if len(trades) == 0 or "exit_reason" not in trades.columns:
            return None
        sells = trades.filter(
            (pl.col("action") == "sell") & pl.col("exit_reason").is_in(list(BacktestMetrics._DECISION_EXIT_REASONS))
        )
        return sells if len(sells) > 0 else None

    @staticmethod
    def calc_win_rate(trades: pl.DataFrame) -> float | None:
        """计算胜率，仅统计卖出/平仓交易中由策略主动决策的平仓。

        买入交易 realized_pnl=0.0 不计入分母；退市强平等非策略决策平仓
        （exit_reason == DELISTED）也不计入分母——退市标的通常必然亏损，
        计入会系统性拉低胜率、使策略间不可比、掩盖退市风险（D4-6）。

        无主动决策平仓或空 trades 时返回 None（指标无定义），与 calc_profit_factor
        语义一致，report 层渲染 N/A。盈亏阈值由 PROFIT_THRESHOLD 共享常量定义，
        与 report.py 保持一致。
        """
        decision_sells = BacktestMetrics.decision_sells(trades)
        if decision_sells is None:
            return None
        profitable = decision_sells.filter(pl.col("realized_pnl") > PROFIT_THRESHOLD)
        return len(profitable) / len(decision_sells)

    @staticmethod
    def calc_profit_factor(trades: pl.DataFrame) -> float | None:
        """计算盈亏比，仅统计主动决策平仓（与胜率共用口径，D5-M1）。

        退市强平（DELISTED）等非策略决策平仓不参与盈亏统计——与 calc_win_rate
        保持一致，避免退市损失整额计入分子分母之比、系统性恶化指标并使策略间不可比。
        退市损失由 delist_liquidation_count / delist_loss_amount 单独呈现。

        无亏损交易（gross_loss <= 0）或无主动决策平仓时返回 None（指标无定义），
        不返回 inf —— inf 无法 JSON 序列化，且写入 numeric 列会被 PostgreSQL 拒绝
        （D4-5）。
        """
        decision_sells = BacktestMetrics.decision_sells(trades)
        if decision_sells is None:
            return None
        gross_profit_raw = decision_sells.filter(pl.col("realized_pnl") > 0)["realized_pnl"].sum()
        gross_loss_raw = decision_sells.filter(pl.col("realized_pnl") < 0)["realized_pnl"].sum()
        gross_profit = float(gross_profit_raw) if gross_profit_raw is not None else 0.0
        gross_loss = abs(float(gross_loss_raw)) if gross_loss_raw is not None else 0.0
        if gross_loss <= 0:
            return None
        return gross_profit / gross_loss

    @staticmethod
    def calc_ic(
        signal_rank: pl.Series,
        forward_return: pl.Series,
    ) -> float | None:
        """样本不足或相关不可算时 IC 无定义，返回 None（R21：不可返回 0.0——
        IC=0 的业务含义是「信号无预测力」，与「候选股不足无法计算」是完全不同的结论，
        后者只是未测量，前者是对策略的判决）。"""
        if len(signal_rank) < 3 or len(forward_return) < 3:
            return None
        df = pl.DataFrame(
            {
                "signal_rank": signal_rank,
                "forward_return": forward_return,
            }
        )
        correlation = df.select(pl.corr("signal_rank", "forward_return", method="spearman")).item()
        if correlation is None:
            return None
        value = float(correlation)
        # D4-01: 零方差/全等秩时 Spearman 返回 NaN（不是 None），NaN 不是可进入
        # IC 序列的合法值，统一按「不可测量」返回 None（R21，不填 0.0）。
        return value if math.isfinite(value) else None

    @staticmethod
    def calc_ir(
        ic_series: pl.Series,
        num_days: int = TRADING_DAYS_PER_YEAR,
        trading_days_per_year: int = TRADING_DAYS_PER_YEAR,
        ic_sample_sizes: pl.Series | None = None,
    ) -> float | None:
        """计算 IC 信息比率 (IR)。

        年化系数 = sqrt(ic_count / years)，其中 years = num_days / TRADING_DAYS_PER_YEAR。
        IC 序列按调仓频率计算（非日频），不能机械套用日频年化系数 √(每年交易日数)，须按 IC 实际样本数折算。
        `num_days` 为回测区间的**收益期数**（交易日数 - 1），其默认值与 `trading_days_per_year` 同取 A 股口径
        常量，含义是「默认假设区间约为一年」（years ≈ 1.0），两者必须同口径，否则默认调用
        会把区间静默折算成非整数年。
        无定义（有效样本不足 / IC 零波动 / 均值或标准差非有限）时返回 None（R21）。

        005-D05-08: `ic_sample_sizes` 为该期候选样本数，缺省 None 时保持等权（向后兼容）。
        传入时均值与标准差同取可靠性加权口径，与 `calc_all_metrics` 的 `ic_mean` 完全一致——
        否则两者可异号（等权均值与加权均值符号不同），用户会读到自相矛盾的结论。
        """

        # R21 / D4-01: 先剔除「该期无法计算」的无效样本（None → null，NaN/±inf →
        # 零方差/全等秩产物）；有效样本不足 2 个时 IR 无定义，返回 None。若不剔除，
        # 全 null 序列会被误判为「信号无稳定性」(0.0)，NaN 会把 IR 污染成 NaN。
        valid_mask = _finite_ic_mask(ic_series)
        valid = ic_series.cast(pl.Float64).filter(valid_mask)
        if len(valid) < 2:
            return None
        ic_mean, ic_std = _ic_moments(valid, _reliability_weights(ic_sample_sizes, valid_mask))
        # 005-D05-08: 极值溢出（实测 Polars std 对 ±1e308 返回 inf）由 _ic_moments 统一归一
        # 为 None，与 ic_mean 共用同一处有限性判断，此处只处理「未测量」与零波动。
        if ic_mean is None or ic_std is None:
            return None
        if ic_std < _ZERO_STD_EPS:
            return None
        # 年化系数: ic_count / years = 每年 IC 样本数
        years = num_days / trading_days_per_year if num_days > 0 else 1.0
        ic_count = len(valid)
        annualization_factor = math.sqrt(ic_count / years)
        return ic_mean / ic_std * annualization_factor

    @staticmethod
    def calc_information_ratio(
        daily_returns: pl.Series,
        benchmark_returns: pl.Series,
        trading_days_per_year: int = TRADING_DAYS_PER_YEAR,
    ) -> tuple[float | None, float | None]:
        # D1-M1: 两序列按共同有效样本对齐后相减。缺口（基准缺失日 / 净值爆仓日）
        #   不参与超额计算，避免 null 传播污染跟踪误差与信息比率，也防止"基准缺失被
        #   伪装成 0"系统性拉低超额。对齐后不足 2 个样本则视为无超额（沿用旧语义）。
        # R21: 无定义时返回 (None, None)——「无超额收益、零跟踪误差」是具体业务含义，
        #   会把「无法计算」伪装成「业绩与基准完全持平」。
        aligned = pl.DataFrame({"daily_returns": daily_returns, "benchmark_returns": benchmark_returns}).drop_nulls()
        if len(aligned) < 2:
            return None, None

        excess_returns = aligned["daily_returns"] - aligned["benchmark_returns"]

        tracking_error = excess_returns.std()
        if tracking_error is None:
            return None, None
        tracking_error_float = float(cast(float, tracking_error))
        if not math.isfinite(tracking_error_float) or tracking_error_float < _ZERO_STD_EPS:
            return None, None

        excess_mean = excess_returns.mean()
        if excess_mean is None:
            return None, None

        tracking_error_annual = tracking_error_float * math.sqrt(trading_days_per_year)
        information_ratio = float(cast(float, excess_mean)) * trading_days_per_year / tracking_error_annual

        return information_ratio, tracking_error_annual

    @staticmethod
    def calc_investment_metrics(
        positions: pl.DataFrame,
        total_days: int | None = None,
    ) -> dict[str, float | int | None]:
        """计算仓位可见性指标（BT-03）。

        基于每日持仓快照（columns: trade_date, cash, total_value）统计资金运用效率：
        - 每日投资比例 invested_pct = (total_value - cash) / total_value（现金及未投出部分占比）
        - avg_invested_pct: 平均投资比例
        - min_invested_pct: 最低投资比例
        - cash_drag_days: 投资比例 < CASH_DRAG_THRESHOLD 的天数（现金拖累）

        持仓为空（无信号回测等）时视为 0% 投资。这些指标让「信号稀疏 → 资金闲置」
        变得可见：avg_invested_pct 低说明收益被现金稀释（volatility/回撤被压低但 Sharpe
        也被拉低），用户据此调低 max_single_weight 或增加选股数量。

        005-D05-08 / R21: 空持仓快照意味着区间内**天天满仓现金**，现金拖累天数应为区间
        总天数（``total_days``），而非 0——把「全程空仓」报告成「无现金拖累」正好与事实
        相反。``total_days`` 未知（None）时该指标无定义，返回 None，不填 0。
        区间内全部 ``total_value <= 0``（净值归零/为负）时投资比例不可算，三项指标一律
        返回 None：0.0 会被 UI 判为「平均仅投出 0% 资金」，把「不可算」误报成「全程空仓」。
        """
        if positions.is_empty() or "total_value" not in positions.columns or "cash" not in positions.columns:
            return {
                "avg_invested_pct": 0.0,
                "min_invested_pct": 0.0,
                "cash_drag_days": total_days,
            }
        total = positions["total_value"].cast(pl.Float64).fill_nan(0.0).fill_null(0.0)
        cash = positions["cash"].cast(pl.Float64).fill_nan(0.0).fill_null(0.0)
        invested = total - cash
        # D05-05: total_value <= 0（爆仓/负现金残留）时投资比例无定义，除法会产生
        # ±inf 污染均值。这些日不参与三项统计（R21：无定义不伪装成合法比例）。
        invested_pct = (invested / total).filter(total > 0)
        if len(invested_pct) == 0:
            # 005-D05-08 / R21: 全部日子比例不可算（净值归零/为负）时三项指标全部无定义。
            # avg_invested_pct 若退化为 0.0，UI 的现金稀释告警会把「比例不可算」误报成
            # 「全程空仓、资金闲置」；cash_drag_days 同理既非「有拖累」也非「无拖累」。
            return {"avg_invested_pct": None, "min_invested_pct": None, "cash_drag_days": None}
        _mean = invested_pct.mean()
        _min = invested_pct.min()
        _drag = (invested_pct < CASH_DRAG_THRESHOLD).sum()
        return {
            "avg_invested_pct": float(cast(float, _mean)) if _mean is not None else 0.0,
            "min_invested_pct": float(cast(float, _min)) if _min is not None else 0.0,
            "cash_drag_days": int(cast(float, _drag) if _drag is not None else 0.0),
        }

    @staticmethod
    def calc_all_metrics(
        nav_curve: pl.Series,
        daily_returns: pl.Series,
        benchmark_returns: pl.Series,
        trades: pl.DataFrame,
        ic_series: pl.Series,
        risk_free_rate: float = 0.02,
        ic_sample_sizes: pl.Series | None = None,
    ) -> dict[str, float | None]:
        total_return = BacktestMetrics.calc_total_return(nav_curve)
        # 005-D05-08: nav_curve 首项是 T0 锚点（当日无收益，daily_returns 首项为 null），
        # 收益期数 = 点数 - 1。用点数当「天数」会把区间多算一天，年化收益（及 Calmar）
        # 被系统性高估，且 60 点边界会提前触发年化。
        return_days = max(len(nav_curve) - 1, 0)
        ann_return = BacktestMetrics.calc_annualized_return(total_return, return_days)
        volatility = BacktestMetrics.calc_volatility(daily_returns)
        sharpe = BacktestMetrics.calc_sharpe_ratio(daily_returns, risk_free_rate)
        max_dd, _, _ = BacktestMetrics.calc_max_drawdown(nav_curve)
        calmar = BacktestMetrics.calc_calmar_ratio(ann_return, max_dd)

        information_ratio, tracking_error = BacktestMetrics.calc_information_ratio(daily_returns, benchmark_returns)

        # R21 / D4-01: IC 序列中的 None（该期无法计算）与 NaN/±inf（零方差/全等秩）
        # 均剔除后取均值——否则样本不足的期数会把均值系统性拉向 0，伪装成「信号无效」，
        # NaN 会把均值污染成 NaN。有效掩码同时用于 ic_sample_sizes，确保加权对齐。
        _valid_mask = _finite_ic_mask(ic_series)
        _valid_ic = ic_series.cast(pl.Float64).filter(_valid_mask)
        if len(_valid_ic) > 0:
            # BT-07: ic_mean 按样本数加权（Σ nᵢ·icᵢ / Σ nᵢ），让候选更充分的日期
            # 权重更高，噪声日（n 小）不再与 n 大的日子等权稀释结果。
            # ic_sample_sizes 缺省（None，历史调用方）时退化为等权，保持数值兼容。
            # 005-D05-08: 均值与 ic_ir 共用 _ic_moments 的加权口径，杜绝「均值加权、
            # 标准差等权」的口径分裂。
            _ic_mean_raw, _ = _ic_moments(_valid_ic, _reliability_weights(ic_sample_sizes, _valid_mask))
            ic_valid_days = len(_valid_ic)
            if ic_sample_sizes is not None and len(ic_sample_sizes) == len(ic_series):
                _valid_n = ic_sample_sizes.filter(_valid_mask)
                _median_raw = _valid_n.median() if len(_valid_n) > 0 else None
                ic_median_n = float(cast(float, _median_raw)) if _median_raw is not None else None
            else:
                ic_median_n = None
        else:
            _ic_mean_raw = None
            ic_valid_days = 0
            ic_median_n = None
        return {
            "total_return": total_return,
            "annualized_return": ann_return,
            "volatility": volatility,
            "sharpe_ratio": sharpe,
            "max_drawdown": max_dd,
            "calmar_ratio": calmar,
            "win_rate": BacktestMetrics.calc_win_rate(trades),
            "profit_factor": BacktestMetrics.calc_profit_factor(trades),
            "total_trades": len(trades),
            "ic_mean": float(cast(float, _ic_mean_raw)) if _ic_mean_raw is not None else None,
            "ic_ir": BacktestMetrics.calc_ir(
                ic_series,
                num_days=return_days,
                ic_sample_sizes=ic_sample_sizes,
            ),
            "ic_valid_days": float(ic_valid_days),
            "ic_median_n": ic_median_n,
            "information_ratio": information_ratio,
            "tracking_error": tracking_error,
        }
