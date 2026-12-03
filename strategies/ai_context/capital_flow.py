"""AI 资金流上下文渲染器（review01-A5a 自 ai_mixin 移出）。"""

from __future__ import annotations

import logging
import math

import pandas as pd

from core.i18n import I18n
from data.constants import TOP_LIST_NET_AMOUNT_UNIT, get_column_unit
from strategies.ai_context.common import _build_stale_section
from strategies.utils import safe_float
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

# 项目标准金额单位 → 元 的换算倍率（data/constants.py 单位约定）。
# 未知单位不得回退为「元」：会静默缩水/放大 1e4 倍（R20），调用方须渲染「未知」（R21）。
_AMOUNT_UNIT_MULTIPLIERS: dict[str, float] = {
    "yuan": 1.0,
    "wan_cny": 1e4,
    "wan_yuan": 1e4,  # 历史别名，与 wan_cny 等价
    "million_cny": 1e6,
    "yi_cny": 1e8,
}


def _build_capital_flow_text(ts_code: str, prefetched: dict, labels_out: list[str] | None = None) -> str:
    """
    Build a human-readable capital flow summary from pre-fetched batch DataFrames.

    Args:
        ts_code: 股票代码
        prefetched: 预取的资金数据
        labels_out: 输出参数，收集成功注入的标签 key；异常时自动清空
    """
    try:
        sf = safe_float
        parts = []
        # 缺失/非法字段统一渲染为「未知」哨兵（R21：不得把缺失伪装成业务合法的 0）
        unknown = I18n.get("ai_unknown")

        def parse_optional(value: object) -> float | None:
            """缺失或非有限值返回 None，真实 0 / 负数原样返回。

            在调用点显式使用 NaN 默认值，不改动 safe_float 的全局默认 0.0 语义。
            """
            fval = sf(value, default=float("nan"))
            return fval if math.isfinite(fval) else None

        def format_amount(amount: float, source_unit: str | None) -> str:
            multiplier = _AMOUNT_UNIT_MULTIPLIERS.get(source_unit or "")
            if multiplier is None:
                # 未知单位不得按「元」渲染（R20），也不得用 0 冒充（R21）。
                logger.warning(
                    "[ai_context] Unknown amount unit %r for %s; rendering %s",
                    source_unit,
                    ts_code,
                    unknown,
                )
                return unknown
            amount_yuan = amount * multiplier
            abs_amount = abs(amount_yuan)
            if abs_amount >= 1e8:
                return f"{amount_yuan / 1e8:.2f}{I18n.get('ai_unit_billion')}"
            if abs_amount >= 1e4:
                return f"{amount_yuan / 1e4:.2f}{I18n.get('ai_unit_ten_thousand')}"
            return f"{amount_yuan:.0f}{I18n.get('ai_unit_yuan')}"

        def format_optional_amount(amount: float | None, source_unit: str | None) -> str:
            return unknown if amount is None else format_amount(amount, source_unit)

        mf_df = prefetched.get("moneyflow_df")
        if mf_df is not None and not mf_df.empty:
            stock_mf = mf_df[mf_df["ts_code"] == ts_code]
            if not stock_mf.empty:
                row = stock_mf.iloc[0]
                buy_lg = parse_optional(row.get("buy_lg_amount"))
                sell_lg = parse_optional(row.get("sell_lg_amount"))
                buy_elg = parse_optional(row.get("buy_elg_amount"))
                sell_elg = parse_optional(row.get("sell_elg_amount"))
                net_total = parse_optional(row.get("net_mf_amount"))
                # 四项任一缺失即无法还原净额，整项渲染「未知」，不得用 0 补齐后求差
                if buy_lg is None or sell_lg is None or buy_elg is None or sell_elg is None:
                    main_text = unknown
                else:
                    main_text = format_amount((buy_lg + buy_elg) - (sell_lg + sell_elg), "wan_yuan")
                parts.append(f"{I18n.get('ai_main_net_inflow')}: {main_text} ({I18n.get('ai_large_extra_large')})")
                parts.append(f"{I18n.get('ai_total_net_inflow')}: {format_optional_amount(net_total, 'wan_yuan')}")
                if labels_out is not None:
                    labels_out.append("ai_label_main_flow")
            else:
                parts.append(I18n.get("ai_stock_mf_no_record"))
        else:
            parts.append(I18n.get("ai_stock_mf_na"))

        tl_df = prefetched.get("top_list_df")
        if tl_df is not None and not tl_df.empty:
            stock_tl = tl_df[tl_df["ts_code"] == ts_code]
            if not stock_tl.empty:
                # 同一股票当日可能因多个理由上榜，各行统计窗口不同、净买入额不可相加也不可任取其一，故列出全部记录。
                # 排序键为（规范化 reason, 净买入额）：同理由按金额升序、缺失金额排在最后，使输出与 DB 返回行序无关；
                # 键完全相同（金额亦缺失，渲染结果一致）时保持相对顺序，输出文本仍确定可复现。
                net_amount_unit = get_column_unit(tl_df, "net_amount", TOP_LIST_NET_AMOUNT_UNIT)
                entries: list[tuple[str, float | None]] = []
                for _, row in stock_tl.iterrows():
                    reason = "" if pd.isna(row.get("reason")) else str(row.get("reason"))
                    # 缺失/非有限净买入额置 None 渲染 N/A，避免被 safe_float 的默认值伪装成业务合法的「0元」（R21）
                    net_amt = parse_optional(row.get("net_amount"))
                    entries.append((reason, net_amt))
                detail = "; ".join(
                    f"{I18n.get('ai_reason')}: {reason or 'N/A'}, {I18n.get('ai_net_buy')}: "
                    f"{'N/A' if net_amt is None else format_amount(net_amt, net_amount_unit)}"
                    for reason, net_amt in sorted(
                        entries, key=lambda item: (item[0], item[1] if item[1] is not None else float("inf"))
                    )
                )
                parts.append(f"{I18n.get('ai_top_list_yes')} ({detail})")
                if labels_out is not None:
                    labels_out.append("ai_label_top_list")
            else:
                parts.append(I18n.get("ai_top_list_no"))
        else:
            parts.append(I18n.get("ai_top_list_na"))

        nb_df = prefetched.get("northbound_df")
        if nb_df is not None and not nb_df.empty:
            stock_nb = nb_df[nb_df["ts_code"] == ts_code]
            if not stock_nb.empty:
                row = stock_nb.iloc[0]
                vol = parse_optional(row.get("vol"))
                ratio = parse_optional(row.get("ratio"))
                vol_text = unknown if vol is None else f"{vol:.0f}{I18n.get('ai_shares')}"
                ratio_text = unknown if ratio is None else f"{ratio:.2f}%"
                parts.append(
                    f"{I18n.get('ai_north_holding')}: {vol_text}, {I18n.get('ai_circulating_ratio')}: {ratio_text}"
                )
                if labels_out is not None:
                    labels_out.append("ai_label_northbound")
            else:
                parts.append(I18n.get("ai_north_no_record"))
        else:
            parts.append(I18n.get("ai_north_na"))

        # Phase 3C：top_inst 龙虎榜机构席位（auxiliary 数据，遵循 §4.4.5 stale 标注）
        # 与 top_list/northbound 不同：top_inst 是 Phase 3C 新增段落，按 §4.4.5 设计
        # 空 df 不注入占位文本（不污染 prompt）；非空但档位不覆盖时由 _build_stale_section 标注。
        ti_df = prefetched.get("top_inst_df")
        if ti_df is not None and not ti_df.empty:
            stock_ti = ti_df[ti_df["ts_code"] == ts_code]
            if not stock_ti.empty:

                def _format_top_inst(df: pd.DataFrame) -> str:
                    # 只统计最近一个上榜交易日的席位明细，历史买单不得伪装为当日机构行为。
                    day_df = df
                    date_text = unknown
                    if "trade_date" in df.columns:
                        dates = pd.to_datetime(df["trade_date"], errors="coerce")
                        if dates.notna().any():
                            latest = dates.max()
                            day_df = df[dates == latest]
                            date_text = latest.strftime("%Y-%m-%d")

                    if "exalter" in day_df.columns:
                        # 仅聚合「机构专用」席位（R21：不得把其他营业部或缺失席位冒充机构）。
                        seats = day_df[day_df["exalter"].astype("string").str.strip().eq("机构专用").fillna(False)]
                        # 同一席位因多个上榜理由会重复出现（TopInst 主键含 reason），
                        # 按席位与金额列去重，避免跨理由重复求和。
                        dedup_cols = [
                            col for col in ("exalter", "side", "buy", "sell", "net_buy") if col in seats.columns
                        ]
                        if dedup_cols:
                            seats = seats.drop_duplicates(subset=dedup_cols)
                    else:
                        # 缺少席位名称列时无法区分席位类型，按整表明细聚合（top_inst 本身即机构席位明细）。
                        seats = day_df

                    def _total(column: str) -> float | None:
                        if column not in seats.columns:
                            return None
                        total = 0.0
                        for value in seats[column]:
                            parsed = parse_optional(value)
                            if parsed is None:
                                return None
                            total += parsed
                        return total

                    if seats.empty:
                        return f"{I18n.get('ai_top_inst_no_institution')} ({I18n.get('ai_trade_date')}: {date_text})"

                    return (
                        f"{I18n.get('ai_top_inst_yes')} ({I18n.get('ai_trade_date')}: {date_text}, "
                        f"{I18n.get('ai_buy_amount')}: "
                        f"{format_optional_amount(_total('buy'), TOP_LIST_NET_AMOUNT_UNIT)}, "
                        f"{I18n.get('ai_sell_amount')}: "
                        f"{format_optional_amount(_total('sell'), TOP_LIST_NET_AMOUNT_UNIT)}, "
                        f"{I18n.get('ai_net_buy')}: "
                        f"{format_optional_amount(_total('net_buy'), TOP_LIST_NET_AMOUNT_UNIT)})"
                    )

                section = _build_stale_section("top_inst", stock_ti, _format_top_inst, date_column="trade_date")
                if section:
                    parts.append(section)
                    if labels_out is not None:
                        labels_out.append("ai_label_top_inst")

        return "\n".join(parts)

    # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出资金流文本构建异常. upgrade: 策略层重构时统一走 classify_error.
    except Exception as e:
        logger.warning(
            "[ai_context] Failed to build capital flow text for %s: %s",
            ts_code,
            DataSanitizer.sanitize_error(e),
        )
        if labels_out is not None:
            labels_out.clear()
        return I18n.get("ai_capital_flow_fetch_failed")
