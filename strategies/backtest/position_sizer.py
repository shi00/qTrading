"""仓位分配器模块

负责根据配置策略计算每只股票的目标仓位权重。
支持三种分配方式：
1. equal_weight: 等权重分配
2. market_cap_weight: 市值加权
3. rank_weighted: 按信号排名线性递减加权
"""

from __future__ import annotations

import logging
import math
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

import polars as pl

if TYPE_CHECKING:
    from strategies.backtest.config import BacktestConfig

logger = logging.getLogger(__name__)

# 005-D05-09 / R21 BT-03：``MarketCapWeightSizer.degraded_reason`` 的变体——**部分**标的缺
# 可用信号日市值时以「候选均值市值」兜底。此时权重仍按市值加权（不是降级为等权），但兜底
# 市值是合成值、属已知不可信输入，必须沿既有披露通道上报：
#   degraded_reason → portfolio 的 [position_sizing_degraded] 前缀告警 →
#   BacktestResult.data_warnings → quality_json["data_warnings"]。
PARTIAL_MARKET_CAP_FALLBACK_REASON = "partial_market_cap_fallback"


class PositionSizer(ABC):
    """仓位分配器基类"""

    @abstractmethod
    def compute_weights(
        self,
        signals: pl.DataFrame,
        quotes: pl.DataFrame,
        config: BacktestConfig,
    ) -> pl.DataFrame:
        """
        计算每只股票的目标权重。

        Args:
            signals: 信号 DataFrame（含 ts_code, signal_rank；市值加权时须含信号日 total_mv）
            quotes: 行情 DataFrame（执行日 T+1 行情；其 total_mv 属执行日信息，禁止用于 T 日权重）
            config: 回测配置

        Returns:
            DataFrame with columns: ts_code, signal_rank (if present), weight
        """
        pass


class EqualWeightSizer(PositionSizer):
    """等权重分配器

    每只股票分配相同的权重。
    权重 = 1 / N（N 为股票数量）
    """

    def compute_weights(
        self,
        signals: pl.DataFrame,
        quotes: pl.DataFrame,
        config: BacktestConfig,
    ) -> pl.DataFrame:
        num_positions = len(signals)
        if num_positions == 0:
            return signals.select("ts_code").with_columns(pl.lit(0.0).alias("weight"))

        weight = 1.0 / num_positions

        cols = ["ts_code"]
        if "signal_rank" in signals.columns:
            cols.append("signal_rank")

        result = signals.select(cols).with_columns(pl.lit(weight).alias("weight"))
        return result


class MarketCapWeightSizer(PositionSizer):
    """市值加权分配器

    按总市值加权，大市值股票获得更高权重。
    权重 = 个股市值 / 所有候选股总市值

    D4-07：只能使用**信号日（T）**市值快照（signals.total_mv，由 adapter 从信号日
    ``screening_data`` / daily_indicators 补齐）。行情侧 ``quotes`` 是执行日（T+1）行情，
    其 total_mv 属执行日收盘后信息，禁止参与 T 日权重（R24 前视偏差）。因此不再回退
    行情侧市值；信号侧缺失时降级为等权，并在 ``degraded_reason`` 中记录原因，由
    portfolio/engine 显式披露，避免「配置宣称市值加权、实际等权」的静默失真（R21）。

    005-D05-09 / R21：``total_mv`` 仅「非空 + 有限 + 正」可进入加权分母（NaN/±inf 视为
    缺失并按候选均值兜底）；总额非有限/非正时降级等权并记录原因，权重恒为有限值。
    修复前 ``+inf`` 透传使权重为 NaN（Polars 中 NaN 比较恒为「最大」）：个别标的非有限时
    只有该标的拿到 ``max_single_weight`` 仓位、其余为 0（资金集中到该股且大量闲置），
    全部非有限时每只都被压成 ``max_single_weight``（等额铺满），且无任何告警；
    ``renormalize_after_cap`` 稀疏分支还会经 ``int(NaN)`` 抛 ValueError 中断整次回测。
    """

    def __init__(self) -> None:
        # 最近一次 compute_weights 的实际加权方式：None=按市值加权成功（无降级）；
        # PARTIAL_MARKET_CAP_FALLBACK_REASON=部分标的缺可用市值、已用候选均值近似；
        # 其他字符串=降级为等权的原因（如 signal_date_total_mv_missing）。
        # 非空字符串由 portfolio 汇总为 [position_sizing_degraded] 告警并入 data_warnings。
        self.degraded_reason: str | None = None
        # 仅当 degraded_reason == PARTIAL_MARKET_CAP_FALLBACK_REASON 时有效：
        # 本次以合成均值市值兜底的标的只数（供披露「近似范围有多大」）。
        self.partial_fallback_count: int = 0

    def compute_weights(
        self,
        signals: pl.DataFrame,
        quotes: pl.DataFrame,
        config: BacktestConfig,
    ) -> pl.DataFrame:
        self.degraded_reason = None
        self.partial_fallback_count = 0
        # D4-07 / R24：仅接受信号日快照 total_mv。执行日行情 quotes 的市值不得使用，
        # 否则回测会用到 T+1 收盘后才确定的市值（前视偏差）。
        if "total_mv" not in signals.columns:
            logger.warning("[MarketCapWeightSizer] signal-date total_mv column not found, falling back to equal weight")
            return self._fallback_to_equal_weight(signals, quotes, config, "signal_date_total_mv_missing")

        # 005-D05-09：signals 由 adapter 保证「每 ts_code 一行」，原先的
        # signals ⋈ unique(subset=["ts_code"]) 自连接既不去重（输出行数恒等于 signals 行数）
        # 也不改值，属纯冗余；改为直接使用 signals 的 ts_code / total_mv。
        # 市值须先统一 cast 为 Float64 再判定：非空 + 有限 + 正 才可进入加权分母。
        # 005-D05-09 实测（修复前只判「非空且 > 0」，+inf 进分母使 total_mv_sum = inf、
        # weight = inf/inf = NaN、其余为 0.0）：Polars 中 NaN 比较恒为「最大」，
        # apply_max_weight_constraint 会把它当作最高的那只优先截断为 max_single_weight——
        #   - 个别标的非有限：只有该标的被买入 max_single_weight（其余 0），即资金集中到
        #     该股且大量闲置；
        #   - 全部标的非有限：每只都被压成 max_single_weight（等额铺满，合计 n×上限）。
        # 两种形态都不是按市值加权，且修复前 degraded_reason 为空、无任何告警；
        # renormalize_after_cap 的稀疏分支还会经 int(NaN) 抛 ValueError 中断整次回测。
        mv = pl.col("total_mv").cast(pl.Float64, strict=False)
        valid_mv = mv.is_not_null() & mv.is_finite() & (mv > 0)
        candidates = signals.with_columns(mv.alias("total_mv"))

        valid = candidates.filter(valid_mv)
        if valid.is_empty():
            logger.warning("[MarketCapWeightSizer] No valid signal-date market cap data, falling back to equal weight")
            return self._fallback_to_equal_weight(signals, quotes, config, "no_valid_signal_date_total_mv")

        # 缺失/非正/非有限市值标的以「候选内等权均值市值」兜底参与分配（R21：不填 0 伪装合法市值）。
        # mean 仅对正有限市值候选求均值，恒为正有限。
        mean_mv = float(valid.select(pl.col("total_mv").mean()).item())

        invalid = candidates.filter(~valid_mv)
        if not invalid.is_empty():
            logger.warning(
                "[MarketCapWeightSizer] %d signals lack usable total_mv, using candidate equal-weight mean mv: %s",
                invalid.height,
                invalid["ts_code"].to_list()[:10],
            )
            # 005-D05-09 / R21 BT-03：合成市值属已知不可信输入，必须可披露——只落日志而
            # degraded_reason 为 None 时 portfolio 不产出任何 data_warnings，UI/报告会把
            # 「用均值近似市值」渲染成「无问题」。降级为等权是更严重的原因，若下方总额校验
            # 失败，_fallback_to_equal_weight 会覆盖本原因（单值契约下取更严重者）。
            self.degraded_reason = PARTIAL_MARKET_CAP_FALLBACK_REASON
            self.partial_fallback_count = invalid.height

        candidates = candidates.with_columns(
            pl.when(valid_mv).then(pl.col("total_mv")).otherwise(pl.lit(mean_mv)).alias("total_mv")
        )

        total_mv_sum = float(candidates.select(pl.col("total_mv").sum()).item())

        # 005-D05-09：逐行有限仍可能求和溢出为 inf（此时每只权重恒为 0.0，等同静默不开仓），
        # 故总额亦须显式校验有限且为正，不满足则降级并保留可披露原因（R21）。
        if not math.isfinite(total_mv_sum) or total_mv_sum <= 0:
            logger.warning(
                "[MarketCapWeightSizer] Total market cap is not finite/positive, falling back to equal weight"
            )
            return self._fallback_to_equal_weight(signals, quotes, config, "total_market_cap_invalid")

        cols = ["ts_code", "total_mv"]
        if "signal_rank" in signals.columns:
            cols = ["ts_code", "signal_rank", "total_mv"]

        # 分子为正有限市值、分母为有限正总额 → weight ∈ (0, 1]，恒为有限值。
        result = (
            candidates.select(cols).with_columns((pl.col("total_mv") / total_mv_sum).alias("weight")).drop("total_mv")
        )

        return result

    def _fallback_to_equal_weight(
        self,
        signals: pl.DataFrame,
        quotes: pl.DataFrame,
        config: BacktestConfig,
        reason: str,
    ) -> pl.DataFrame:
        """降级为等权，并记录可披露的原因（D4-07 / R21）。

        降级不再静默：``degraded_reason`` 由 portfolio 汇总为 ``data_warnings``，
        并在 ``BacktestResult.effective_position_sizing`` 中标注实际生效加权方式。
        005-D05-09：等权降级是比「部分市值近似」更严重的原因，覆盖前者并清空兜底只数，
        使 ``partial_fallback_count`` 仅在 ``PARTIAL_MARKET_CAP_FALLBACK_REASON`` 下非零。
        """
        self.degraded_reason = reason
        self.partial_fallback_count = 0
        return EqualWeightSizer().compute_weights(signals, quotes, config)


class RankWeightedSizer(PositionSizer):
    """按信号排名线性递减分配权重的仓位分配器

    M10-001 修复：统一 signal_rank 语义为 "rank 大 = 信号强"。
    使用 signal_rank 本身作为权重代理：rank 大 = 信号强 = 权重大。

    语义：signal_rank 数值越大信号越强，因此权重与 signal_rank 成正比
    （rank N 最强，权重最高）。

    计算公式：weight_i = rank_i / sum(rank)

    注意：本 sizer 不含任何风险度量。若需按波动率控制风险暴露，
    见 InverseVolatilitySizer（如已实现）。

    D3-9 说明 —— 仅 ordinal rank 的权衡：
    signal_rank 是 1..N 的整数**序数**，不携带信号强度的量级信息：
      - 打分 95/94/93（几乎等价）与 95/50/20（差异巨大）会得到**相同**的 rank(1,2,3)
        与相同权重——本 sizer 不感知打分间距；
      - 权重依赖候选总数 N：同一排名第 2 的标的，在 3 个候选时权重远高于 30 个候选时。
    这是"排名加权"这一分配方式的固有语义（按定义只用排名，不用打分量级）。
    若需按信号**强度**（而非仅排名）分配，应使用支持原始打分归一化的 sizer
    （如 adapter 同时输出 signal_score 时改用打分加权）。
    """

    def compute_weights(
        self,
        signals: pl.DataFrame,
        quotes: pl.DataFrame,
        config: BacktestConfig,
    ) -> pl.DataFrame:
        if "signal_rank" not in signals.columns:
            logger.warning("[RankWeightedSizer] signal_rank column not found, falling back to equal weight")
            return EqualWeightSizer().compute_weights(signals, quotes, config)

        # 过滤非正 signal_rank（避免除零）和 null 值
        valid_signals = signals.filter((pl.col("signal_rank") > 0) & pl.col("signal_rank").is_not_null())
        if valid_signals.is_empty():
            logger.warning("[RankWeightedSizer] No valid signal_rank data, falling back to equal weight")
            return EqualWeightSizer().compute_weights(signals, quotes, config)

        signals_sorted = valid_signals.sort("signal_rank", descending=True)

        rank_sum = signals_sorted.select(pl.col("signal_rank").sum()).item()

        if rank_sum is None or rank_sum <= 0:
            logger.warning("[RankWeightedSizer] Invalid rank sum, falling back to equal weight")
            return EqualWeightSizer().compute_weights(signals, quotes, config)

        result = signals_sorted.with_columns((pl.col("signal_rank") / rank_sum).alias("weight"))

        return result


def apply_max_weight_constraint(
    weights_df: pl.DataFrame,
    max_weight: float,
    renormalize: bool = False,
) -> pl.DataFrame:
    """
    应用单股权重上限约束（迭代收敛算法）。

    截断后重新归一化可能导致权重再次超过 max_weight（例: [0.5,0.3,0.2] max=0.4 →
    截断 [0.4,0.3,0.2] → 归一化 [0.444,...] → 0.444 > 0.4 失效）。
    因此采用"截断→归一化"迭代直到收敛，保证 max(weight) <= max_weight + tolerance。

    边界: N * max_weight < 1 时无法满仓且无法全 ≤ max_weight（D1-M3）。保留 sizer 的
    相对权重形状、等比缩放到触顶 max_weight（剩余留现金），即"信号稀疏 → 资金闲置"
    （BT-03），不覆写为 1/N 等权。当 renormalize=True 时放宽单票硬上限、等比归一化到
    满仓（权总=1），避免资金闲置（资金效率优先）。
    兜底: 100 次迭代未收敛则强制截断（总权重可能 < 1，剩余留现金，优于违反约束）。

    Args:
        weights_df: 包含 ts_code 和 weight 列的 DataFrame
        max_weight: 单股权重上限
        renormalize: 截顶后是否重新归一化到满仓（BT-03，仅影响 N*max_weight < 1 的稀疏信号分支；
            该分支以上 N*max_weight >= 1 时迭代已收敛至权总=1，语义不受影响）

    Returns:
        截断并归一化后的 DataFrame
    """
    if weights_df.is_empty():
        return weights_df

    n = weights_df.height
    # N * max_weight < 1: 无法满仓且无法全 ≤ max_weight。保留 sizer 的相对权重形状，
    # 不覆写为 1/n 常数（D1-M3）——否则 market_cap/rank 加权在候选数 < 1/max_weight 时
    # 会静默退化为等权（对集中度高的策略在最需要加权时刻恰好失效）。
    if n * max_weight < 1.0:
        total_weight = weights_df.select(pl.col("weight").sum()).item()
        if total_weight is None or total_weight <= 0:
            total_weight = 1.0
        if renormalize:
            # 资金效率优先：放宽单票上限，等比归一到满仓（权总=1），保留相对形状；
            # 部分权重 > max_weight 属 renormalize 语义的固有取舍。
            return weights_df.with_columns((pl.col("weight") / total_weight).alias("weight"))
        # 留现金（默认）：等比缩放到触顶（max_weight），保留相对形状，剩余资金闲置
        peak = weights_df.select(pl.col("weight").max()).item()
        if peak is not None and peak > 0:
            return weights_df.with_columns((pl.col("weight") * (max_weight / peak)).alias("weight"))
        return weights_df.with_columns(pl.lit(max_weight).alias("weight"))

    result = weights_df
    max_iterations = 100  # 线性收敛比率≈0.4，达 1e-6 需约 15 次，100 次足够
    tolerance = 1e-6  # 放宽容差避免振荡

    for _ in range(max_iterations):
        # 截断
        result = result.with_columns(
            pl.when(pl.col("weight") > max_weight).then(pl.lit(max_weight)).otherwise(pl.col("weight")).alias("weight")
        )
        # 归一化
        total_weight = result.select(pl.col("weight").sum()).item()
        if total_weight is None or total_weight <= 0:
            return weights_df
        result = result.with_columns((pl.col("weight") / total_weight).alias("weight"))
        # 检查收敛
        max_current = result.select(pl.col("weight").max()).item()
        if max_current is not None and max_current <= max_weight + tolerance:
            break

    # 兜底：未收敛时强制截断（总权重可能 < 1，剩余留现金，优于违反约束）
    max_current = result.select(pl.col("weight").max()).item()
    if max_current is not None and max_current > max_weight + tolerance:
        result = result.with_columns(
            pl.when(pl.col("weight") > max_weight).then(pl.lit(max_weight)).otherwise(pl.col("weight")).alias("weight")
        )

    return result


def get_sizer(position_sizing: str) -> PositionSizer:
    """
    工厂函数：根据配置获取仓位分配器。

    Args:
        position_sizing: 分配策略名称

    Returns:
        对应的仓位分配器实例
    """
    sizers: dict[str, type[PositionSizer]] = {
        "equal_weight": EqualWeightSizer,
        "market_cap_weight": MarketCapWeightSizer,
        "rank_weighted": RankWeightedSizer,
    }
    sizer_cls = sizers.get(position_sizing, EqualWeightSizer)
    return sizer_cls()
