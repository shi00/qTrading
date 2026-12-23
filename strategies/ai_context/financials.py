"""AI 财务上下文渲染器（review01-A5a 自 ai_mixin 移出）。

含多期财务趋势、业绩预告/质押/解禁/增减持/快报格式化、估值摘要。
"""

from __future__ import annotations

import logging
import typing
from datetime import date, datetime

import pandas as pd

from core.i18n import I18n
from strategies.utils import fmt_val, safe_float
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)


_TREND_PERIOD_LIMIT = 4


def _report_period_label(value: object) -> tuple[str, int] | None:
    """把报告期末日解析为 (``YYYYQn`` 标签, 季度序号)；不可解析时返回 None。

    季度归类沿用 ``strategies.fundamental._ensure_annualized_roe`` 的口径（按期末
    月份归季 ``(month - 1) // 3 + 1``），使多期趋势的年化 ROE 与基本面筛选同源；
    非自然季末的脏数据（如 2023-06-28）与之同样归入 Q2，不另立规则。
    """
    if value is None:
        return None
    try:
        parsed = pd.to_datetime(str(value))
    except (ValueError, TypeError):
        return None
    if pd.isna(parsed):
        return None
    quarter = (parsed.month - 1) // 3 + 1
    return (f"{parsed.year}Q{quarter}", quarter)


def _trend_rows(
    df: pd.DataFrame,
    limit: int = _TREND_PERIOD_LIMIT,
) -> list[tuple[str | None, int | None, pd.Series]]:
    """按 ``end_date`` 取最近 ``limit`` 个报告期，供各指标行同报告期对齐。

    调用方须已按 ``end_date`` 降序（无 ``end_date`` 时为输入行序）。同一报告期
    出现多行（修订版本）时只取首行；``end_date`` 全缺失或无法解析时退化为输入
    行序并保留 ``None`` 期间标签，由渲染侧标注「未年化」而非静默年化。
    """
    rows: list[tuple[str | None, int | None, pd.Series]] = []
    if "end_date" in df.columns:
        seen: set[str] = set()
        for _, row in df.iterrows():
            period = _report_period_label(row.get("end_date"))
            if period is None or period[0] in seen:
                continue
            seen.add(period[0])
            rows.append((period[0], period[1], row))
            if len(rows) >= limit:
                break
    if rows:
        return rows
    return [(None, None, row) for _, row in df.head(limit).iterrows()]


def _render_trend_items(
    rows: list[tuple[str | None, int | None, pd.Series]],
    column: str,
    *,
    annualize: bool = False,
) -> list[str]:
    """把单指标渲染为 ``期间:数值`` 列表（该期缺值则省略，不跨期补位）。

    ``annualize=True`` 时按报告期年化（Q1×4 / H1×2 / Q3×4/3 / 年报×1，与
    ``_ensure_annualized_roe`` 同公式）；期间缺失时保留原值并标注未年化。
    """
    items: list[str] = []
    for label, quarter, row in rows:
        value = safe_float(row.get(column), default=None)
        if value is None:
            continue
        period = label if label is not None else I18n.get("ai_unknown")
        if not annualize:
            items.append(f"{period}:{value:.2f}%")
        elif quarter is None:
            items.append(f"{period}:{value:.2f}%({I18n.get('ai_not_annualized')})")
        else:
            items.append(f"{period}:{value * 4.0 / quarter:.2f}%({I18n.get('ai_annualized')})")
    return items


def _latest_aligned_values(df: pd.DataFrame, columns: tuple[str, ...]) -> tuple[float, ...] | None:
    """取同一报告期内各列均有有效值的最近一期数值。

    多列各自 ``dropna()`` 后取首元素会跨报告期错配（某一期缺一侧时，用另一期
    的数据配对成伪指标），故必须按行联合过滤后再取最近一期。报告期由
    ``end_date`` 降序确定（无 ``end_date`` 或全为缺失时退化为输入行序）。

    Args:
        df: 多期财务数据（通常按 ``end_date`` 降序）
        columns: 需要同期限对齐的列名

    Returns:
        各列在最近有效报告期的数值元组；列缺失、无共同有效报告期或存在
        非数值（NaN/inf/不可转换）时返回 None，由调用方省略该指标。
    """
    if not all(col in df.columns for col in columns):
        return None
    aligned = df.dropna(subset=list(columns))
    if aligned.empty:
        return None
    if "end_date" in aligned.columns:
        aligned = aligned.sort_values("end_date", ascending=False, na_position="last", kind="stable")
    for _, row in aligned.iterrows():
        values: list[float] = []
        for col in columns:
            value = safe_float(row[col], default=None)
            if value is None:
                break
            values.append(value)
        else:
            return tuple(values)
    return None


@log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
async def _build_multi_period_financials(
    ts_code: str,
    cache: typing.Any,
    prefetched: dict | None = None,
    as_of_date: str | None = None,
    labels_out: list[str] | None = None,
) -> tuple[str, bool]:
    """
    构建多期财务趋势数据。

    获取最近8个季度的财务数据，分析ROE、毛利率、营收/利润增速趋势。
    ROE/毛利率/营收增速/净利增速统一按 ``end_date`` 对齐最近4个报告期渲染，每个
    数值带 ``YYYYQn`` 标签（各列不再独立 ``dropna`` 后并列，避免同一行不同指标来自
    不同报告期的跨列错位）。``roe`` 为报告期累计口径，按季度序号年化后输出并标注
    「年化」（公式与 ``strategies.fundamental._ensure_annualized_roe`` 一致），避免
    Q1 约全年 1/4 被误读为盈利腰斩；报告期缺失时保留原值并标注「未年化」。
    现金流/净利润与商誉/总资产按**同一报告期**对齐后取最近有效报告期：
    仅当两侧均有值时计算，任一侧缺失则省略该指标，不用其他报告期数据补位。

    Args:
        ts_code: 股票代码
        cache: 数据缓存实例
        prefetched: 预取的辅助数据
        as_of_date: 截止日期（含），None 表示不限制，防止前视偏差
        labels_out: 输出参数，收集成功注入的标签 key

    Returns:
        (财务趋势文本, is_valid)：is_valid=False 表示数据不足/失败，调用方应跳过注入。
    """

    try:
        if prefetched and ts_code in prefetched and "financial_history" in prefetched[ts_code]:
            df = prefetched[ts_code]["financial_history"]
        else:
            df = await cache.get_financial_reports_history(ts_code, periods=8, as_of_date=as_of_date)

        if df is None or df.empty:
            return ("", False)

        # 统一按报告期降序（与 _latest_aligned_values 口径一致）：趋势类指标取
        # 最新 4 期、单值指标取最新一期，不得依赖预取/缓存帧的输入行序。
        if "end_date" in df.columns:
            df = df.sort_values("end_date", ascending=False, na_position="last", kind="stable")

        parts = []
        trend_rows = _trend_rows(df)

        if "roe" in df.columns:
            roe_items = _render_trend_items(trend_rows, "roe", annualize=True)
            if roe_items:
                parts.append(
                    I18n.get(
                        "ai_roe_trend_format",
                        label=I18n.get("ai_roe_trend"),
                        count=len(roe_items),
                        unit=I18n.get("ai_recent_quarters"),
                        values=", ".join(roe_items),
                    )
                )
                if labels_out is not None:
                    labels_out.append("ai_label_roe_trend")

        for column, text_key, label_key in (
            ("grossprofit_margin", "ai_gross_margin_trend", "ai_label_gross_margin_trend"),
            ("or_yoy", "ai_revenue_growth_trend", "ai_label_revenue_growth_trend"),
            ("netprofit_yoy", "ai_profit_growth_trend", "ai_label_profit_growth_trend"),
        ):
            if column not in df.columns:
                continue
            items = _render_trend_items(trend_rows, column)
            if not items:
                continue
            parts.append(f"{I18n.get(text_key)}: {', '.join(items)}")
            if labels_out is not None:
                labels_out.append(label_key)

        if "n_cashflow_act" in df.columns and "n_income_attr_p" in df.columns:
            cf_pair = _latest_aligned_values(df, ("n_cashflow_act", "n_income_attr_p"))
            if cf_pair is not None:
                latest_cf, latest_profit = cf_pair
                if latest_profit > 0:
                    cf_ratio = latest_cf / latest_profit
                    parts.append(f"{I18n.get('ai_cf_profit_ratio')}: {cf_ratio:.2f}")
                    if labels_out is not None:
                        labels_out.append("ai_label_cf_profit_ratio")

        if "total_assets" in df.columns and "goodwill" in df.columns:
            gw_pair = _latest_aligned_values(df, ("total_assets", "goodwill"))
            if gw_pair is not None:
                latest_ta, latest_gw = gw_pair
                if latest_ta > 0:
                    gw_ratio = (latest_gw / latest_ta) * 100
                    parts.append(f"{I18n.get('ai_goodwill_ratio')}: {gw_ratio:.2f}%")
                    if labels_out is not None:
                        labels_out.append("ai_label_goodwill_ratio")

        if "money_cap" in df.columns:
            mc_values = df["money_cap"].dropna().tolist()
            if mc_values:
                parts.append(
                    f"{I18n.get('ai_monetary_capital')}: {mc_values[0] / 1e8:.2f}{I18n.get('ai_unit_billion')}"
                )
                if labels_out is not None:
                    labels_out.append("ai_label_monetary_capital")

        if "accounts_receiv" in df.columns:
            ar_values = df["accounts_receiv"].dropna().tolist()
            if ar_values:
                parts.append(f"{I18n.get('ai_accounts_receiv')}: {ar_values[0] / 1e8:.2f}{I18n.get('ai_unit_billion')}")
                if labels_out is not None:
                    labels_out.append("ai_label_accounts_receiv")

        return ("\n".join(parts), True) if parts else ("", False)

    # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出多周期财务构建异常. upgrade: 策略层重构时统一走 classify_error.
    except Exception as e:
        logger.warning(
            "[ai_context] Failed to build multi-period financials for %s: %s", ts_code, DataSanitizer.sanitize_error(e)
        )
        if labels_out is not None:
            labels_out.clear()
        return ("", False)


def _format_forecast_section(df: pd.DataFrame) -> str:
    """格式化业绩预告段落（Phase 3A）。

    入参 df 由 ``get_fina_forecast_batch`` 返回，使用 ``DISTINCT ON (ts_code)``
    仅返回每只股票最新一期预告，故直接取 ``iloc[0]``。

    格式示例：``- 业绩预告: 2024Q3 预增 50.0%-70.0%（公告日 2024-10-15）``
    """
    if df is None or df.empty:
        return ""
    row = df.iloc[0]
    end_date = row.get("end_date")
    ann_date = row.get("ann_date")
    forecast_type = row.get("type") or I18n.get("ai_unknown")
    p_min = row.get("p_change_min")
    p_max = row.get("p_change_max")

    # end_date 为 Date 类型（季度末日期），转换为 "YYYYQN" 格式
    # M17-F9：end_date 为 NaT 时 pd.to_datetime("NaT") 返回 NaT 且 NaT.month 为 nan
    # （不抛异常），try 块会把占位值覆盖为 "nanQnan"；故 NaT/None 直接跳过 try 块。
    quarter_str = I18n.get("ai_unknown")
    if end_date is not None and not pd.isna(end_date):
        try:
            d = pd.to_datetime(str(end_date))
            q = (d.month - 1) // 3 + 1
            quarter_str = f"{d.year}Q{q}"
        except (ValueError, TypeError):
            logger.warning("[ai_context] Failed to parse forecast end_date to quarter: %r", end_date)

    # 拼接预告幅度区间
    range_str = ""
    if p_min is not None and not pd.isna(p_min) and p_max is not None and not pd.isna(p_max):
        range_str = f" {float(p_min):.1f}%-{float(p_max):.1f}%"

    # 公告日格式化为 YYYY-MM-DD（M17-F9：NaT/NaN 同上拦截，降级 i18n 占位）
    ann_str = I18n.get("ai_unknown")
    if ann_date is not None and not pd.isna(ann_date):
        try:
            ann_str = pd.to_datetime(str(ann_date)).strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            logger.warning("[ai_context] Failed to format forecast ann_date: %r", ann_date)

    return (
        f"- {I18n.get('ai_forecast')}: {quarter_str} {forecast_type}{range_str}"
        f"（{I18n.get('ai_forecast_ann_date')}: {ann_str}）"
    )


def _format_pledge_detail_section(df: pd.DataFrame) -> str:
    """格式化股权质押明细段落（Phase 3B，DAT-09 重写为官方字段）。

    入参 df 由 ``get_pledge_detail_batch`` 返回，使用 ``DISTINCT ON (ts_code)``
    仅返回每只股票最新公告日记录，故直接取 ``iloc[0]``。

    格式示例：``- 质押明细: 公告 2018-01-06，股东 中科汇通(深圳)股权投资基金有限公司
    （质押股数: 500.00 万股，持股总数: 2321.99 万股，质押总数: 2321.99 万股），质押比例 5.2%``
    """
    if df is None or df.empty:
        return ""
    row = df.iloc[0]
    ann_date = row.get("ann_date")
    holder_name = row.get("holder_name")
    pledge_amount = row.get("pledge_amount")
    holding_amount = row.get("holding_amount")
    pledged_amount = row.get("pledged_amount")
    p_total_ratio = row.get("p_total_ratio")

    def _fmt_date(v):
        # M17-F6：pd.NaT 是 datetime 子类实例，isinstance 判断会命中 NaT.strftime
        # → ValueError（炸掉整个辅助文本）；None/NaN/NaT 统一先经 pd.isna 拦截降级 N/A。
        if v is None or pd.isna(v):
            return "N/A"
        if isinstance(v, (date, datetime)):
            return v.strftime("%Y-%m-%d")
        return str(v)

    parts: list[str] = []
    if pledge_amount is not None and not pd.isna(pledge_amount):
        parts.append(f"{I18n.get('ai_pledge_amount')}: {float(pledge_amount):.2f} 万股")
    if holding_amount is not None and not pd.isna(holding_amount):
        parts.append(f"{I18n.get('ai_pledge_holding')}: {float(holding_amount):.2f} 万股")
    if pledged_amount is not None and not pd.isna(pledged_amount):
        parts.append(f"{I18n.get('ai_pledge_pledged')}: {float(pledged_amount):.2f} 万股")

    if not parts:
        return ""

    detail_str = "（" + "，".join(parts) + "）"
    holder_str = str(holder_name) if holder_name is not None and not pd.isna(holder_name) else "N/A"
    ratio_str = (
        f"，{I18n.get('ai_pledge_ratio')} {float(p_total_ratio):.1f}%"
        if p_total_ratio is not None and not pd.isna(p_total_ratio)
        else ""
    )
    return (
        f"- {I18n.get('ai_pledge_detail')}: {I18n.get('ai_pledge_announce')} {_fmt_date(ann_date)}，"
        f"{I18n.get('ai_pledge_holder')} {holder_str}{detail_str}{ratio_str}"
    )


def _format_share_float_section(df: pd.DataFrame) -> str:
    """格式化限售解禁段落（Phase 3D）。

    入参 df 由 ``get_share_float_upcoming_batch`` 返回，包含未来解禁记录。
    最多展示 3 条最近解禁事件。

    格式示例：``- 限售解禁: 2024-08-15 解禁 1000.00 万股（5.2%）；2024-09-20 解禁 500.00 万股（2.6%）``
    """
    if df is None or df.empty:
        return ""
    items: list[str] = []
    for _, row in df.head(3).iterrows():
        float_date = row.get("float_date")
        float_share = row.get("float_share")
        float_ratio = row.get("float_ratio")
        # M17-F6：float_date 为 NaT 时 isinstance 命中 datetime 子类 → NaT.strftime 抛
        # ValueError；为 float NaN 时 str(nan) → "nan"。统一 pd.isna 拦截降级 N/A
        # （与 _format_holder_trade_section 的 ann_date 防御同模式）。
        if float_date is not None and not pd.isna(float_date):
            if isinstance(float_date, (date, datetime)):
                date_str = float_date.strftime("%Y-%m-%d")
            else:
                date_str = str(float_date)
        else:
            date_str = "N/A"
        share_str = f"{float(float_share):.2f}" if float_share is not None and not pd.isna(float_share) else "N/A"
        ratio_str = f"（{float(float_ratio):.1f}%）" if float_ratio is not None and not pd.isna(float_ratio) else ""
        items.append(f"{date_str} 解禁 {share_str} 万股{ratio_str}")
    if not items:
        return ""
    return f"- {I18n.get('ai_share_float')}: " + "；".join(items)


def _format_holder_trade_section(df: pd.DataFrame) -> str:
    """格式化股东增减持段落（Phase 3E）。

    入参 df 由 ``get_stk_holdertrade_batch`` 返回，包含近期增减持记录。
    最多展示 3 条最近记录。

    格式示例：``- 股东增减持: 2024-06-01 张三 增持 100.00 股（增持比例 0.5%）``
    ``change_vol`` 为 Tushare ``stk_holdertrade`` 原始值，单位为「股」。
    """
    if df is None or df.empty:
        return ""
    if "ann_date" in df.columns:
        recent = df.sort_values("ann_date", ascending=False).head(3)
    else:
        recent = df.head(3)
    items: list[str] = []
    for _, row in recent.iterrows():
        ann_date = row.get("ann_date")
        date_str = str(ann_date) if ann_date is not None and not pd.isna(ann_date) else "N/A"
        holder_name = row.get("holder_name")
        name_str = str(holder_name) if holder_name is not None and not pd.isna(holder_name) else "N/A"
        in_de = row.get("in_de")
        if in_de == "IN":
            action_str = I18n.get("ai_holder_trade_increase")
        elif in_de == "DE":
            action_str = I18n.get("ai_holder_trade_decrease")
        else:
            action_str = "N/A"
        change_vol = row.get("change_vol")
        vol_str = f"{float(change_vol):.2f}" if change_vol is not None and not pd.isna(change_vol) else "N/A"
        change_ratio = row.get("change_ratio")
        ratio_str = f"（{float(change_ratio):.2f}%）" if change_ratio is not None and not pd.isna(change_ratio) else ""
        items.append(f"{date_str} {name_str} {action_str} {vol_str} 股{ratio_str}")
    if not items:
        return ""
    return f"- {I18n.get('ai_holder_trade')}: " + "；".join(items)


def _format_express_section(df: pd.DataFrame) -> str:
    """格式化业绩快报段落（Phase 3G §4.3.4）。

    入参 df 由 ``get_express_batch`` 返回，使用 ``DISTINCT ON (ts_code)``
    仅返回每只股票最新一期快报，故直接取 ``iloc[0]``。

    业绩快报早于正式财报 30-60 天公告，AI 可提前反应业绩拐点。
    营收/净利/扣非单位由元转换为亿元（÷1e8）保留 2 位小数。

    格式示例：``- 业绩快报: 2024Q3 营收 50.00亿（+25.0% YoY）、净利 8.00亿（+40.0% YoY）、扣非 7.50亿（+35.0% YoY）（公告日 2024-10-15）``
    """
    if df is None or df.empty:
        return ""
    row = df.iloc[0]
    end_date = row.get("end_date")
    ann_date = row.get("ann_date")

    # end_date 为 Date 类型（季度末日期），转换为 "YYYYQN" 格式
    # M17-F9：NaT 时 pd.to_datetime("NaT") 返回 NaT 且 NaT.month 为 nan（不抛异常），
    # try 块会把占位值覆盖为 "nanQnan"；故 NaT/None 直接跳过 try 块。
    quarter_str = I18n.get("ai_unknown")
    if end_date is not None and not pd.isna(end_date):
        try:
            d = pd.to_datetime(str(end_date))
            q = (d.month - 1) // 3 + 1
            quarter_str = f"{d.year}Q{q}"
        except (ValueError, TypeError):
            logger.warning("[ai_context] Failed to parse express end_date to quarter: %r", end_date)

    # 拼接营收/净利/扣非段落（单位转换：元 → 亿元）
    parts: list[str] = []
    revenue = row.get("revenue")
    yoy_sales = row.get("yoy_sales")
    if revenue is not None and not pd.isna(revenue):
        rev_str = f"{I18n.get('ai_express_revenue')}: {float(revenue) / 1e8:.2f}{I18n.get('ai_billion_yuan')}"
        if yoy_sales is not None and not pd.isna(yoy_sales):
            rev_str += f"（{float(yoy_sales):+.1f}% YoY）"
        parts.append(rev_str)

    n_income = row.get("n_income")
    yoy_profit = row.get("yoy_profit")
    if n_income is not None and not pd.isna(n_income):
        ni_str = f"{I18n.get('ai_express_n_income')}: {float(n_income) / 1e8:.2f}{I18n.get('ai_billion_yuan')}"
        if yoy_profit is not None and not pd.isna(yoy_profit):
            ni_str += f"（{float(yoy_profit):+.1f}% YoY）"
        parts.append(ni_str)

    deduct_profit = row.get("deduct_profit")
    yoy_dedu_np = row.get("yoy_dedu_np")
    if deduct_profit is not None and not pd.isna(deduct_profit):
        dp_str = f"{I18n.get('ai_express_deduct')}: {float(deduct_profit) / 1e8:.2f}{I18n.get('ai_billion_yuan')}"
        if yoy_dedu_np is not None and not pd.isna(yoy_dedu_np):
            dp_str += f"（{float(yoy_dedu_np):+.1f}% YoY）"
        parts.append(dp_str)

    if not parts:
        return ""

    # 公告日格式化为 YYYY-MM-DD（M17-F9：NaT/NaN 拦截，降级 i18n 占位）
    ann_str = I18n.get("ai_unknown")
    if ann_date is not None and not pd.isna(ann_date):
        try:
            ann_str = pd.to_datetime(str(ann_date)).strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            logger.warning("[ai_context] Failed to format express ann_date: %r", ann_date)

    return (
        f"- {I18n.get('ai_express')}: {quarter_str} {'、'.join(parts)}（{I18n.get('ai_express_ann_date')}: {ann_str}）"
    )


def _build_financials_text(row: dict, labels_out: list[str] | None = None) -> str:
    """
    Build a human-readable financials summary from the stock_info data.
    The screening data already contains key financial metrics from the join.

    Args:
        row: 筛选数据行（含 PE/PB/ROE 等估值指标）
        labels_out: 输出参数，收集成功注入的标签 key；异常时自动清空
    """
    try:
        parts = []

        parts.append(f"{I18n.get('ai_pe_ttm')}: {fmt_val(row.get('pe_ttm'))}")
        parts.append(f"{I18n.get('ai_pb')}: {fmt_val(row.get('pb'))}")
        # CRIT-01/D04-12: ROE 展示须标注报告期与口径——优先年化口径（与基本面策略
        # 筛选同源），否则回退累计 YTD 原值并显式标注，禁止静默展示未标期间的累计值
        # （一季报约为全年 1/4，易误导 AI 低估盈利能力）。
        roe_annualized = safe_float(row.get("roe_annualized"), default=None)
        roe_cumulative = safe_float(row.get("roe"), default=None)
        if roe_annualized is not None:
            roe_label = I18n.get("ai_roe_annualized")
            roe_value = roe_annualized
        elif roe_cumulative is not None:
            roe_label = I18n.get("ai_roe_cumulative")
            roe_value = roe_cumulative
        else:
            roe_label = I18n.get("ai_roe")
            roe_value = None
        if roe_value is None:
            parts.append(f"{roe_label}: N/A")
        else:
            period = row.get("fin_end_date")
            period_text = str(period) if period is not None and not pd.isna(period) else I18n.get("ai_unknown")
            parts.append(
                I18n.get(
                    "ai_roe_with_period",
                    label=roe_label,
                    value=fmt_val(roe_value, suffix="%"),
                    period=period_text,
                )
            )
        parts.append(f"{I18n.get('ai_gross_margin')}: {fmt_val(row.get('grossprofit_margin'), suffix='%')}")
        parts.append(f"{I18n.get('ai_debt_ratio')}: {fmt_val(row.get('debt_to_assets'), suffix='%')}")
        parts.append(f"{I18n.get('ai_revenue_yoy')}: {fmt_val(row.get('or_yoy'), suffix='%')}")
        parts.append(f"{I18n.get('ai_profit_yoy')}: {fmt_val(row.get('netprofit_yoy'), suffix='%')}")

        tmv = safe_float(row.get("total_mv"), default=None)  # type: ignore[union-attr]
        if tmv is not None:
            tmv_str = f"{tmv / 10000:.2f}{I18n.get('ai_billion_yuan')}"
        else:
            tmv_str = "N/A"
        parts.append(f"{I18n.get('ai_total_mv')}: {tmv_str}")

        parts.append(f"{I18n.get('ai_dividend_yield_ttm')}: {fmt_val(row.get('dv_ttm'), suffix='%')}")

        pe_val = safe_float(row.get("pe_ttm"), default=None)  # type: ignore[union-attr]
        growth_val = safe_float(row.get("netprofit_yoy"), default=None)  # type: ignore[union-attr]
        if pe_val is not None and growth_val is not None and growth_val > 0:
            peg = pe_val / growth_val
            parts.append(f"{I18n.get('ai_peg')}: {peg:.2f} ({I18n.get('ai_peg_pe_profit_growth')})")
        else:
            parts.append(I18n.get("ai_peg_na"))

        if parts and labels_out is not None:
            labels_out.append("ai_label_valuation")

        return "\n".join(parts)

    # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出财务文本构建异常. upgrade: 策略层重构时统一走 classify_error.
    except Exception as e:
        logger.warning("[ai_context] Failed to build financials text: %s", DataSanitizer.sanitize_error(e))
        if labels_out is not None:
            labels_out.clear()
        return I18n.get("ai_financial_insufficient")
