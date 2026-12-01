"""
K-Line Chart utilities.

Provides ``generate_kline_chart_data`` — flet-charts native data for
interactive ``CandlestickChart`` + ``BarChart`` (dynamic, with hover tooltips).
"""

import logging
import math
from dataclasses import dataclass

import flet as ft
import flet_charts as fch
import pandas as pd

from ui.theme import AppColors, AppStyles

logger = logging.getLogger(__name__)


@dataclass
class KlineChartData:
    """flet-charts K-line chart data (pure data, no rendering).

    Returned by :func:`generate_kline_chart_data` for consumption by
    :class:`flet_charts.CandlestickChart` + :class:`flet_charts.BarChart`.
    """

    spots: list[fch.CandlestickChartSpot]
    volume_groups: list[fch.BarChartGroup]
    date_labels: list[fch.ChartAxisLabel]
    min_x: float
    max_x: float
    min_y: float
    max_y: float
    max_volume: float
    # D5-01 复权口径：``"qfq"`` 表示已按窗口最新 adj_factor 前复权，
    # ``"none"`` 表示未复权（复权因子缺失/异常），消费方须显式标注（R21）。
    adjustment: str = "none"


# 前复权口径标记（KlineChartData.adjustment 取值）。
_ADJUSTMENT_QFQ = "qfq"
_ADJUSTMENT_NONE = "none"


# MA periods for tooltip display.
_MA_PERIODS = (5, 10, 20)


def generate_kline_chart_data(
    df: pd.DataFrame,
    title: str = "",
) -> KlineChartData:
    """Generate flet-charts data for K-line + volume chart.

    Pure data conversion (no matplotlib/CPU-bound work), runs synchronously
    on the event loop without ThreadPoolManager (R16 exemption: pure memory op).

    :param df: DataFrame requiring columns: trade_date, open, high, low, close.
               Optional: vol (volume), adj_factor (复权因子).
    :param title: Chart title text (unused in data conversion, for API compat).
    :returns: KlineChartData with spots, volume groups, axis labels, ranges,
              and the ``adjustment`` caliber marker (``"qfq"`` / ``"none"``).
    """
    if df is None or df.empty:
        raise ValueError("Empty DataFrame — cannot render chart")

    # ── 1. Prepare OHLCV DataFrame ───────────────────────────────
    chart_df = df.copy()

    if "trade_date" not in chart_df.columns:
        raise ValueError("DataFrame needs a 'trade_date' column")

    chart_df["trade_date"] = pd.to_datetime(chart_df["trade_date"])

    # Standardise column names (lowercase ohlc → Capitalised OHLC)
    rename_map = {}
    for col in ("Open", "High", "Low", "Close"):
        lower = col.lower()
        if lower in chart_df.columns:
            rename_map[lower] = col
    if "vol" in chart_df.columns and "Volume" not in chart_df.columns:
        rename_map["vol"] = "Volume"
    if rename_map:
        chart_df = chart_df.rename(columns=rename_map)

    # Sort chronologically and reset index for positional x-axis
    chart_df = chart_df.sort_values("trade_date").reset_index(drop=True)

    for col in ("Open", "High", "Low", "Close"):
        if col not in chart_df.columns:
            raise ValueError(f"DataFrame missing required column: {col}")

    # NaN 防护: OHLC 任一列含 NaN 的行既无法绘制 (NaN 会进入 spots), 也会经
    # min/max 污染 Y 轴范围, 与空表同样拒绝静默渲染, 统一剔除后再判空。
    chart_df = chart_df.dropna(subset=["Open", "High", "Low", "Close"])
    if chart_df.empty:
        raise ValueError("DataFrame has no valid OHLC rows (all NaN) — cannot render chart")

    has_volume = bool("Volume" in chart_df.columns and chart_df["Volume"].sum() > 0)
    if has_volume:
        # 成交量 NaN 的行会使 BarChartRod.to_y 为 NaN (成交量副图同受 NaN 污染),
        # 且缺失成交量不应伪装为 0, 一并整行剔除保持 spots/volume_groups 对齐。
        chart_df = chart_df.dropna(subset=["Volume"])

    # ── 2. Price adjustment (前复权) ─────────────────────────────
    # D5-01: daily_quotes 为未复权原始行情，除权日会产生虚假跳空。仅当窗口内
    # adj_factor 全部有限且 >0 时，以最新交易日因子为基准做前复权；任一缺失/
    # 非正/非有限则**不缩放**并标记未复权，禁止静默冒充前复权（R21）。
    adjustment = _ADJUSTMENT_NONE
    if "adj_factor" in chart_df.columns:
        adj_numeric = pd.to_numeric(chart_df["adj_factor"], errors="coerce")
        adj_values = [float(v) if pd.notna(v) else math.nan for v in adj_numeric]
        if adj_values and all(math.isfinite(v) and v > 0 for v in adj_values):
            latest_adj = adj_values[-1]
            ratios = [v / latest_adj for v in adj_values]
            for col in ("Open", "High", "Low", "Close"):
                chart_df[col] = [float(v) * ratio for v, ratio in zip(chart_df[col], ratios, strict=True)]
            adjustment = _ADJUSTMENT_QFQ

    # ── 3. Moving Averages ───────────────────────────────────────
    # NOTE(lazy): MA 均线暂不在图表上绘制 (Stack+LineChart 坐标对齐复杂度高),
    #   改为在 CandlestickChartSpot.tooltip 文本中展示 MA5/10/20 数值.
    #   ceiling: 后续需可视化 MA 趋势时. upgrade: 用户明确要求 MA 均线可视化,
    #   或 Flet 提供 charts 联动 API.
    ma_values: dict[int, list[float | None]] = {p: [None] * len(chart_df) for p in _MA_PERIODS}
    for p in _MA_PERIODS:
        if len(chart_df) >= p:
            ma_series = chart_df["Close"].rolling(p).mean()
            ma_values[p] = [None if pd.isna(v) else float(v) for v in ma_series]

    # ── 4. Build spots and volume groups ─────────────────────────
    spots: list[fch.CandlestickChartSpot] = []
    volume_groups: list[fch.BarChartGroup] = []
    date_labels: list[fch.ChartAxisLabel] = []

    n = len(chart_df)
    label_step = max(1, n // 8)

    for i in range(n):
        row = chart_df.iloc[i]
        x = float(i)
        open_v = float(row["Open"])
        high_v = float(row["High"])
        low_v = float(row["Low"])
        close_v = float(row["Close"])
        date_str = row["trade_date"].strftime("%Y-%m-%d")

        # Tooltip: date + OHLCV + MA (standard financial abbreviations, no i18n)
        tooltip_lines = [
            date_str,
            f"O:{open_v:.2f} H:{high_v:.2f}",
            f"L:{low_v:.2f} C:{close_v:.2f}",
        ]
        if has_volume:
            vol_v = float(row.get("Volume", 0))
            tooltip_lines.append(f"Vol:{vol_v:.0f}")
        for p in _MA_PERIODS:
            v = ma_values[p][i]
            if v is not None:
                tooltip_lines.append(f"MA{p}:{v:.2f}")

        spots.append(
            fch.CandlestickChartSpot(
                x=x,
                open=open_v,
                high=high_v,
                low=low_v,
                close=close_v,
                tooltip="\n".join(tooltip_lines),
            )
        )

        if has_volume:
            vol_v = float(row.get("Volume", 0))
            is_rise = close_v >= open_v
            volume_groups.append(
                fch.BarChartGroup(
                    x=i,
                    rods=[
                        fch.BarChartRod(
                            from_y=0,
                            to_y=vol_v,
                            color=AppColors.UP_RED if is_rise else AppColors.DOWN_GREEN,
                        )
                    ],
                )
            )

        if i % label_step == 0 or i == n - 1:
            date_labels.append(
                fch.ChartAxisLabel(
                    value=x,
                    label=ft.Text(row["trade_date"].strftime("%m-%d"), size=AppStyles.FONT_SIZE_CAPTION),
                )
            )

    # ── 5. Compute axis ranges ───────────────────────────────────
    min_y = float(chart_df["Low"].min())
    max_y = float(chart_df["High"].max())
    if max_y > min_y:
        y_padding = (max_y - min_y) * 0.05
    else:
        # 单行/一字板等 OHLC 全等场景: 零范围 Y 轴交由图表缩放存在除零风险,
        # 按价格 5% (价格退化到 0 时取 1.0) 撑开最小可视区间。
        y_padding = abs(max_y) * 0.05 or 1.0
    min_y -= y_padding
    max_y += y_padding

    max_volume = float(chart_df["Volume"].max()) if has_volume else 0.0

    logger.debug("Generated KlineChartData: %d spots, title=%s", n, title)

    return KlineChartData(
        spots=spots,
        volume_groups=volume_groups,
        date_labels=date_labels,
        min_x=0.0,
        max_x=float(n - 1),
        min_y=min_y,
        max_y=max_y,
        max_volume=max_volume,
        adjustment=adjustment,
    )
