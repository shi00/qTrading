"""AI 技术面上下文渲染器（review01-A5a 自 ai_mixin 移出）。"""

from __future__ import annotations

import logging

import pandas as pd

from core.i18n import I18n
from strategies.ai_context.common import _finite_float
from utils.error_classifier import classify_severity
from utils.technical_analysis import TechnicalAnalysis

logger = logging.getLogger(__name__)


def _recent_vs_prior_vol_ratio(vol: pd.Series) -> float | None:
    """近 5 日均量 / 前 5 日均量（非重叠窗口，要求 ≥10 根 K 线）。

    D04-02：旧实现分母为「近 10 日均量」，因近 10 日**包含**近 5 日，比值数学上恒 < 2
    （2·近5/(近5+前5)），使 ``vol_ratio_threshold`` > 2 的取值成为死区间（默认 1.7 实际
    要求约 5.67 倍放量），且与 ``_build_history_text`` 的非重叠口径自相矛盾。此处分母
    只取倒数第 10~6 根（前 5 日），与分子不重叠，比值可如实反映放量倍数。

    两端均量须为有限正数（``_finite_float`` 守卫）：缺失、停牌零量或非有限时返回
    ``None``，由调用方降级为「无成交量数据」占位——既不伪装成「量能平稳」，
    也不产出 ``nan``/``inf`` 比值（R21）。
    """
    recent_avg = _finite_float(vol.tail(5).mean())
    prior_avg = _finite_float(vol.iloc[-10:-5].mean())
    if recent_avg is None or prior_avg is None or recent_avg <= 0 or prior_avg <= 0:
        return None
    return _finite_float(recent_avg / prior_avg)


def _compute_technical_structure(history_df, vol_ratio_threshold: float = 1.7) -> dict:
    """
    Compute MA alignment and volume trend from history DataFrame.
    Returns a dict of human-readable technical structure signals.
    """
    result = {}
    if history_df is None or history_df.empty or len(history_df) < 5:
        result["ma_alignment"] = I18n.get("ai_data_insufficient")
        result["volume_trend"] = I18n.get("ai_data_insufficient")
        result["price_trend_5d"] = I18n.get("ai_data_insufficient")
        return result

    try:
        # D11: Apply Forward Adjusted Prices (QFQ) to avoid split/dividend gaps fooling the AI
        df_qfq = TechnicalAnalysis._get_qfq_df(history_df)
        df = df_qfq.sort_values("trade_date", ascending=True).copy()  # type: ignore[union-attr]
        close = df["close"]

        # UIR-X01-105 / R21：价格全缺（adj_factor 未知 → `_get_qfq_df` 显式置 NaN）时
        # 全部结构字段降级为「数据不足」哨兵；不得让 NaN 流下分支产出 0.0%（业务上合法的
        # 「持平」），也不得改用未复权价算出「看似正常」的均线/趋势。
        if close.isna().all():
            result["ma_alignment"] = I18n.get("ai_data_insufficient")
            result["volume_trend"] = I18n.get("ai_data_insufficient")
            result["price_trend_5d"] = I18n.get("ai_data_insufficient")
            return result

        # MA Alignment
        ma5 = close.rolling(5).mean().iloc[-1] if len(close) >= 5 else None
        ma10 = close.rolling(10).mean().iloc[-1] if len(close) >= 10 else None
        ma20 = close.rolling(20).mean().iloc[-1] if len(close) >= 20 else None
        current_price = close.iloc[-1]

        # F4-ST-003: NaN 防御 — MA 值为 NaN 时降级为 i18n 占位，避免输出 "nan"
        if (
            ma5 is not None
            and ma10 is not None
            and ma20 is not None
            and not pd.isna(ma5)
            and not pd.isna(ma10)
            and not pd.isna(ma20)
        ):
            if ma5 > ma10 > ma20:
                result["ma_alignment"] = (
                    f"{I18n.get('ai_ma_bullish')} (MA5={ma5:.2f} > MA10={ma10:.2f} > MA20={ma20:.2f})"
                )
            elif ma5 < ma10 < ma20:
                result["ma_alignment"] = (
                    f"{I18n.get('ai_ma_bearish')} (MA5={ma5:.2f} < MA10={ma10:.2f} < MA20={ma20:.2f})"
                )
            else:
                result["ma_alignment"] = (
                    f"{I18n.get('ai_ma_crossing')} (MA5={ma5:.2f}, MA10={ma10:.2f}, MA20={ma20:.2f})"
                )

            if ma20 != 0 and not pd.isna(ma20) and not pd.isna(current_price):
                deviation = ((current_price - ma20) / ma20) * 100
                result["price_vs_ma20"] = f"{I18n.get('ai_ma20_deviation')} {deviation:+.1f}%"
            else:
                result["price_vs_ma20"] = I18n.get("ai_ma20_zero")
        else:
            result["ma_alignment"] = I18n.get("ai_ma_insufficient")

        # Volume Trend (近 5 日均量 vs 前 5 日均量，非重叠窗口；D04-02)
        if "vol" in df.columns and len(df) >= 10:
            vol_ratio = _recent_vs_prior_vol_ratio(df["vol"])
            # F7(M17) / D04-02：尾段量能缺失、停牌零量或非有限时比值不可得，NaN 不满足
            # 任何比较分支会误落入「量能平稳」并输出 "nan" 比值；显式降级为无数据占位。
            if vol_ratio is None:
                result["volume_trend"] = I18n.get("ai_vol_no_data")
            elif vol_ratio < 0.7:
                result["volume_trend"] = f"{I18n.get('ai_vol_shrink')} ({I18n.get('ai_5d_10d_ratio')}: {vol_ratio:.2f})"
            elif vol_ratio > vol_ratio_threshold:
                result["volume_trend"] = f"{I18n.get('ai_vol_expand')} ({I18n.get('ai_5d_10d_ratio')}: {vol_ratio:.2f})"
            else:
                result["volume_trend"] = f"{I18n.get('ai_vol_stable')} ({I18n.get('ai_5d_10d_ratio')}: {vol_ratio:.2f})"
        else:
            result["volume_trend"] = I18n.get("ai_data_insufficient")

        # 5-day Price Trend
        if len(df) >= 5:
            price_5d_ago = close.iloc[-5]
            # F4-ST-003 / D04-08(R21): NaN/非有限防御，缺失保留 None 并渲染 N/A，
            # 不回填 0.0（否则会把缺失伪装成「5 日持平」）。
            base_price = _finite_float(price_5d_ago)
            latest_price = _finite_float(current_price)
            if base_price is not None and base_price != 0 and latest_price is not None:
                pct_5d = ((latest_price - base_price) / base_price) * 100
            else:
                pct_5d = None
            pct_5d_text = f"{pct_5d:+.1f}%" if pct_5d is not None else "N/A"
            # F4-ST-003: 过滤 NaN closes 避免 "nan" 出现在 close 序列
            closes_5d = ", ".join([f"{c:.2f}" for c in close.tail(5).tolist() if not pd.isna(c)])
            result["price_trend_5d"] = (
                f"{I18n.get('ai_price_trend_5d')} {pct_5d_text} ({I18n.get('ai_close_series')}: {closes_5d})"
            )
        else:
            result["price_trend_5d"] = I18n.get("ai_data_insufficient")

    # NOTE(lazy): 技术结构计算容错（单股票单次计算失败不影响整体 AI 分析）.
    #   ceiling: 单股票单次计算失败，result 字段降级为 i18n 错误占位.
    #   upgrade: 该方法被 ≥3 处调用方依赖，或单日失败影响 ≥10 只股票时，
    #           升级为按异常类型分类的 fail-fast 或重试机制.
    except Exception as e:
        severity = classify_severity(e)
        if severity == "system":
            logger.error(
                "[ai_context] Technical structure computation system error: %s",
                e,
                exc_info=True,
            )
        else:
            logger.warning(
                "[ai_context] Technical structure computation failed (transient): %s",
                e,
            )
        result["ma_alignment"] = I18n.get("ai_calc_error")
        result["volume_trend"] = I18n.get("ai_calc_error")
        result["price_trend_5d"] = I18n.get("ai_calc_error")

    return result
