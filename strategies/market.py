import asyncio
import logging
import math
import typing

import pandas as pd
import polars as pl

from core.i18n import Message
from data.constants import BLOCK_TRADE_AMOUNT_UNIT, HSGT_NORTH_MONEY_UNIT, TOP_LIST_NET_AMOUNT_UNIT
from data.persistence.quality_gate import QualityGateError, QualityTier, require_quality
from strategies.attribution import FilterAttribution, FilterCondition, RankAttribution, fnum
from strategies.base_strategy import register_strategy
from strategies.polars_base import PolarsBaseStrategy
from strategies.utils import StrategyContext, safe_float, threshold_in_data_unit
from utils.error_classifier import classify_severity
from utils.prompt_guard import neutralize_external_text
from utils.sanitizers import DataSanitizer
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)


@register_strategy("volume_breakout")
class VolumeBreakoutStrategy(PolarsBaseStrategy):
    """
    P1-19 fix: Renamed from TechnicalBreakoutStrategy to VolumeBreakoutStrategy.
    The strategy filters stocks by price change percentage and turnover rate,
    which is more accurately described as "volume breakout" rather than
    "technical breakout" (which would imply pattern-based analysis).
    """

    required_quality_tier = QualityTier.SILVER
    enable_ai_analysis = False

    def __init__(self):
        super().__init__("strategy_volume_breakout_name", "strategy_volume_breakout_desc")
        self._data_warnings: list[str] = []

    def get_parameters(self):
        return [
            {
                "name": "pct_chg_min",
                "label_key": "param_pct_chg_min",
                "type": "slider",
                "min": 0,
                "max": 10,
                "default": 2,
                "step": 0.5,
            },
            {
                "name": "pct_chg_max",
                "label_key": "param_pct_chg_max",
                "type": "slider",
                "min": 3,
                # 检视 MAJOR-05: A 股存在三种涨跌停制度（主板 ±10%、创业板/科创板 ±20%、ST ±5%）。
                # 原 max=10 按主板制度封顶，导致 20cm 品种当日涨幅 10%~20% 的区间无法配置，
                # 创业板/科创板标的在强势日被整体排除。提至 20 覆盖全板块，默认 7 不变。
                "max": 20,
                "default": 7,
                "step": 0.5,
            },
            {
                "name": "turnover_min",
                "label_key": "param_turnover_min",
                "type": "slider",
                "min": 0,
                "max": 20,
                "default": 3,
                "step": 1,
            },
        ]

    def _filter_logic(self, lf: pl.LazyFrame, context: StrategyContext) -> pl.LazyFrame:
        self._data_warnings = []
        p = context.get("params", {})
        chg_min = p.get("pct_chg_min", 2)
        chg_max = p.get("pct_chg_max", 7)
        turnover = p.get("turnover_min", 3)
        if chg_min >= chg_max:
            warning_msg = (
                f"[VolumeBreakoutStrategy] pct_chg_min ({chg_min}) >= pct_chg_max ({chg_max}), "
                f"auto-adjusting pct_chg_max to {chg_min + 0.5}"
            )
            logger.warning(warning_msg)
            self._data_warnings.append(warning_msg)
            chg_max = chg_min + 0.5
            # D3-4: 参数自动调整必须显式告知用户，否则结果会被归因于用户所设的矛盾参数。
            # 写入 StrategyContext.warnings 通道 (base filter 已初始化为空 list)，由 VM 透传、
            # View 在结果区上方渲染。双写 self._data_warnings 仅为兼容既有依赖该实例字段的测试。
            warnings = context.get("warnings")
            if warnings is not None:
                warnings.append(Message("strategy_param_auto_adjusted", {"min": chg_min, "adjusted_max": chg_max}))
        # UX-04: 记录生效阈值 (含自动调整后的 chg_max)，供 build_attribution 呈现一致阈值 (二次检视 Ma4)。
        context["_vol_break_thresholds"] = (chg_min, chg_max, turnover)
        return (
            lf.drop_nulls(subset=["pct_chg", "turnover_rate"])
            .filter(pl.col("pct_chg").is_between(chg_min, chg_max))
            .filter(pl.col("turnover_rate") > turnover)
            .sort("pct_chg", descending=True)
        )

    attribution_enabled = True  # UX-04

    def build_attribution(self, row: dict, total_candidates: int, context) -> FilterAttribution:
        chg_min, chg_max, turnover = context.get("_vol_break_thresholds") or (
            context.get("params", {}).get("pct_chg_min", 2),
            context.get("params", {}).get("pct_chg_max", 7),
            context.get("params", {}).get("turnover_min", 3),
        )
        conditions = (
            FilterCondition("pct_chg", "between", (float(chg_min), float(chg_max)), fnum(row.get("pct_chg"))),
            FilterCondition("turnover_rate", "gt", float(turnover), fnum(row.get("turnover_rate"))),
        )
        return FilterAttribution(
            conditions=conditions,
            rank=RankAttribution(field="pct_chg", value=fnum(row.get("pct_chg")), total=total_candidates),
        )


@register_strategy("northbound_holding")
class NorthboundHoldingStrategy(PolarsBaseStrategy):
    """
    Renamed from NorthboundStrategy to clarify semantics.
    This strategy filters stocks by northbound (HK capital) HOLDING RATIO,
    not by net capital flow. For net flow analysis, use NorthboundFlowStrategy.
    """

    required_quality_tier = QualityTier.BRONZE
    enable_ai_analysis = False
    # D04-08: 本策略以 screening_data 为基础票池（result = northbound_data ⋈ base_lf），
    # 声明不得丢基类默认的 screening_data / daily_quotes——否则实盘依赖校验与
    # daily_quotes 的 per-table 质量门控被绕过，回测适配器也会把行情取数失败
    # 判为非必需，最终伪装成「当日 0 信号」而不进 failed_signal_dates。
    required_context_keys: tuple[str, ...] = ("screening_data", "northbound_data")
    required_tables: tuple[str, ...] = ("daily_quotes", "northbound_holding")
    required_apis: tuple[str, ...] = ("hk_hold",)

    def __init__(self):
        super().__init__("strategy_northbound_holding_name", "strategy_northbound_holding_desc")

    def get_parameters(self):
        return [
            {
                "name": "nb_ratio_min",
                "label_key": "param_nb_ratio_min",
                "type": "slider",
                "min": 1,
                "max": 20,
                "default": 3,
                "step": 0.5,
            },
        ]

    def _filter_logic(self, lf: pl.LazyFrame, context: StrategyContext) -> pl.LazyFrame:
        nb_df = context.get("northbound_data")
        p = context.get("params", {})
        target_ratio = p.get("nb_ratio_min", 3)

        if nb_df is None or nb_df.empty:
            return lf.head(0)  # Return empty

        try:
            nb_lf = pl.from_pandas(nb_df).lazy()
            # D2-M5: 保留 base 全部基础快照列（screening_history 需要完整快照）；
            # 右表仅保留 join 键与业务列 ratio，避免 name/vol 等重名列污染快照语义
            # （northbound_holding.vol 为北向持股数，与 base 成交量不同语义）。
            nb_lf = nb_lf.select(["ts_code", "ratio"])

            return (
                nb_lf.drop_nulls(subset=["ratio"])
                .filter(pl.col("ratio") > target_ratio)
                .filter(
                    pl.col("ts_code").str.ends_with(".SH") | pl.col("ts_code").str.ends_with(".SZ"),
                )
                .join(lf, on="ts_code", how="inner")
                .sort("ratio", descending=True)
            )
        # NOTE(lazy): Polars 算子兜底（单次策略执行失败返回空 DataFrame 不阻塞选股流程）.
        #   ceiling: 单次策略执行 Polars 算子异常，返回 lf.head(0) 降级.
        #   upgrade: 同一策略在 ≥5 个交易日连续触发该兜底时，升级为重试机制或告警.
        except Exception as e:
            severity = classify_severity(e)
            log_level = logger.error if severity == "system" else logger.warning
            log_level(
                "[%s] Logic error: %s. Params: %s",
                self.name,
                e,
                context.get("params"),
                exc_info=True,
            )
            return lf.head(0)


@register_strategy("northbound_flow")
class NorthboundFlowStrategy(PolarsBaseStrategy):
    """
    Northbound NET CAPITAL FLOW as market sentiment gating signal.

    moneyflow_hsgt is market-level data (no ts_code), so it cannot be
    joined with individual stocks. Instead, north_money is used as a
    gating condition: when net northbound inflow exceeds the threshold,
    the strategy selects stocks from the base universe using fundamental
    criteria (market cap, PE, etc.).
    """

    enable_ai_analysis = False
    # D04-08: 门控通过后由 screening_data 提供 total_mv/pe_ttm 基础宇宙（见 _filter_logic），
    # daily_indicators 为这两个估值列的实际来源表（screener_dao 的 screening SQL 以
    # LEFT JOIN daily_indicators 装配），故三张表一并声明。
    required_context_keys: tuple[str, ...] = ("screening_data", "northbound_flow_data")
    required_tables: tuple[str, ...] = ("daily_quotes", "daily_indicators", "moneyflow_hsgt")
    required_apis: tuple[str, ...] = ("moneyflow_hsgt",)

    def __init__(self):
        super().__init__("strategy_northbound_flow_name", "strategy_northbound_flow_desc")

    def get_dynamic_description(self, current_params: dict) -> Message:
        """回显当前可调阈值（D2-C1：名称/描述如实披露后，随参数动态更新阈值）."""
        nb_flow_min = current_params.get("nb_flow_min", 50)
        total_mv_min = current_params.get("total_mv_min", 100)
        return Message(
            "strategy_northbound_flow_dynamic_desc",
            {"nb_flow_min": nb_flow_min, "total_mv_min": total_mv_min},
        )

    def get_parameters(self):
        return [
            {
                "name": "nb_flow_min",
                "label_key": "param_nb_flow_min",
                "unit": "yi_cny",
                "type": "slider",
                "min": 0,
                "max": 200,
                "default": 50,
                "step": 10,
            },
            {
                "name": "total_mv_min",
                "label_key": "param_total_mv_min",
                "unit": "yi_cny",
                "type": "slider",
                "min": 0,
                "max": 10000,
                "default": 100,
                "step": 100,
            },
        ]

    @require_quality(from_attr="required_quality_tier")
    async def filter(self, context: StrategyContext):
        """Override filter to add northbound flow gating before _filter_logic.

        D04-06: 门控早退（flow_df 缺失/为空或门控未通过）不得绕过父类 filter 的前置
        步骤——质量门控装饰器、`_empty_reason`/`warnings` 重置与 `check_dependencies`。
        否则低于 SILVER 的数据不抛 `QualityGateError`，且跨策略复用 context 时残留
        前序 `_empty_reason`/`warnings`，上层误判空态原因与依赖状态。
        D04-08: 门控通过后委托 `PolarsBaseStrategy._run_polars_filter`（依赖检查之后的
        核心）而非 `super().filter()`，避免二次 `@require_quality` 门控与二次
        `check_dependencies`；进入核心前 `_empty_reason`/`warnings`/`_dependency_status`
        已由本方法按统一语义写入。
        """
        # DS-04/D04-06: 入口统一重置空态原因与告警通道，避免复用 context 残留。
        context["_empty_reason"] = "no_match"
        context["warnings"] = []
        dep_result = self.check_dependencies(context)
        context["_dependency_status"] = dep_result
        if dep_result["status"] == "unready":
            logger.warning(
                "[%s] dependencies unready, missing_keys=%s, missing_tables=%s",
                self.name,
                dep_result["missing_keys"],
                dep_result["missing_tables"],
            )
            return pd.DataFrame()

        flow_df = context.get("northbound_flow_data")
        p = context.get("params", {})
        target_flow = p.get("nb_flow_min", 50)

        if flow_df is None or flow_df.empty:
            logger.debug("[%s] Gating: no northbound_flow_data. Returning empty.", self.name)
            return pd.DataFrame()

        try:
            flow_source = flow_df
            # R24: 上游指定决策日时，剔除晚于决策日的资金流行，避免未来数据参与门控。
            trade_date_limit = context.get("trade_date")
            if trade_date_limit and "trade_date" in flow_source.columns:
                flow_dates = pd.to_datetime(flow_source["trade_date"], errors="coerce")
                limit_ts = pd.to_datetime(str(trade_date_limit), errors="coerce")
                if not pd.isna(limit_ts):
                    flow_source = flow_source[flow_dates.notna() & (flow_dates <= limit_ts)]

            flow_lf = pl.from_pandas(flow_source).lazy()
            gated_lf = flow_lf.sort("trade_date", descending=True).select(pl.col("north_money").first())
            # Offload CPU-intensive collect to thread pool
            collected = await ThreadPoolManager().run_async(TaskType.CPU, gated_lf.collect)
            north_money_val = typing.cast(pl.DataFrame, collected).item()

            # DATA-01: 按声明单位把 UI 阈值（亿）换算到数据单位（百万元）再比较，
            # 修复 100 倍单位错位；未知单位抛 StrategyParamError → 拒绝 gating（catch→空）。
            threshold = threshold_in_data_unit(flow_df, "north_money", HSGT_NORTH_MONEY_UNIT, target_flow, "yi_cny")

            # D04-06: ±inf/非数值不得因 `inf <= threshold` 为 False 被错误放行（R21 缺失值不伪装）。
            # D04-11: bool 是 int 子类（isinstance(True, int) is True），北向资金列为布尔时
            # `True <= threshold` 会按 1 参与比较并放行/拦截，同样按"不可用"拒绝 gating。
            if (
                north_money_val is None
                or isinstance(north_money_val, bool)
                or not isinstance(north_money_val, (int, float))
                or not math.isfinite(north_money_val)
                or north_money_val <= threshold
            ):
                logger.debug(
                    "[%s] Gating: north_money=%s, threshold=%s (%s). Returning empty (market sentiment insufficient).",
                    self.name,
                    north_money_val,
                    threshold,
                    HSGT_NORTH_MONEY_UNIT,
                )
                return pd.DataFrame()
        # D04-06: 取消与质量门控异常必须显式传播，不得被下方 except Exception 吞没。
        except (asyncio.CancelledError, QualityGateError):
            raise
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出北向资金过滤异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.warning("[%s] Gating check failed: %s", self.name, DataSanitizer.sanitize_error(e), exc_info=True)
            return pd.DataFrame()

        return await self._run_polars_filter(context)

    def _filter_logic(self, lf: pl.LazyFrame, context: StrategyContext) -> pl.LazyFrame:
        p = context.get("params", {})
        mv_min = p.get("total_mv_min", 100)
        # DATA-01 附带：total_mv 列为万元（同 daily_indicators / LargePEStrategy），参数 total_mv_min 单位为亿。
        # 换算到数据单位（万元）再比较，修复 10000 倍单位错位；lf 通常为 polars LazyFrame 不带单位元数据，
        # threshold_in_data_unit 回退到声明单位 "wan_cny"。
        mv_threshold = threshold_in_data_unit(lf, "total_mv", "wan_cny", mv_min, "yi_cny")

        return (
            lf.drop_nulls(subset=["total_mv", "pe_ttm"])
            .filter((pl.col("total_mv") >= mv_threshold) & (pl.col("pe_ttm") > 0))
            .sort("total_mv", descending=True)
        )


# D3-04: 龙虎榜 reason 的统计窗口分类。top_list 主键为 (trade_date, ts_code, reason)，
# 同一股票同日可同时出现在「单日异动」与「连续 N 个交易日累计」两类榜单中，且两行的
# net_amount 口径不同（单日净额 vs 多日累计净额）——既不可相加，也不可互相冒充。
LHB_WINDOW_SINGLE_DAY = "single_day"
LHB_WINDOW_MULTI_DAY = "multi_day"
LHB_WINDOW_UNKNOWN = "unknown"

_LHB_MULTI_DAY_MARKERS = ("连续", "累计", "严重异常")
_LHB_SINGLE_DAY_MARKERS = (
    "日涨幅偏离值",
    "日跌幅偏离值",
    "日振幅值",
    "日换手率",
    "日收盘价格涨幅",
    "日收盘价格跌幅",
    "日收盘价涨幅",
    "日收盘价跌幅",
    "日价格振幅",
    "无价格涨跌幅限制",
)
_LHB_WINDOW_LABELS = {
    LHB_WINDOW_SINGLE_DAY: "单日窗口",
    LHB_WINDOW_MULTI_DAY: "多日累计窗口",
    LHB_WINDOW_UNKNOWN: "窗口未知",
}
_LHB_REASON_MAX_LEN = 120


def classify_lhb_reason_window(reason: object) -> str:
    """D3-04: 按 Tushare ``top_list.reason`` 判定统计窗口（单日 / 多日累计 / 未知）。

    多日标记优先：``连续三个交易日内，涨幅偏离值累计达到20%`` 同时含「日」与累计语义，
    若先判单日会被误吞。无法识别的理由返回 unknown——调用方不得把它当作单日窗口
    参与当日净额阈值比较（R21：未知不冒充单日）。
    """
    if reason is None:
        return LHB_WINDOW_UNKNOWN
    text = str(reason).strip()
    if not text or text.lower() in {"nan", "none"}:
        return LHB_WINDOW_UNKNOWN
    if any(marker in text for marker in _LHB_MULTI_DAY_MARKERS):
        return LHB_WINDOW_MULTI_DAY
    if any(marker in text for marker in _LHB_SINGLE_DAY_MARKERS):
        return LHB_WINDOW_SINGLE_DAY
    return LHB_WINDOW_UNKNOWN


def _normalize_lhb_reason(reason: object) -> str:
    """归一化上榜理由（压缩空白、中和外部文本并限长），避免污染 AI prompt。

    SEC-001 / D04-04：``top_list.reason`` 为公告侧外部自由文本，会经
    ``lhb_reason_detail`` 拼入 Prompt 最高权重的 ``<strategy_context>``；仅折叠空白
    与限长不足以阻止 ``</strategy_context><system>...`` 或零宽字符逃逸结构边界，
    故此处按外部文本中和（剥零宽、尖括号改 ``‹``/``›``、PII 脱敏）。
    """
    if reason is None:
        return "（理由缺失）"
    text = " ".join(str(reason).split())
    if not text or text.lower() in {"nan", "none"}:
        return "（理由缺失）"
    normalized = neutralize_external_text(text, max_len=_LHB_REASON_MAX_LEN)
    return normalized or "（理由缺失）"


def _format_lhb_net_wan(value: object) -> str:
    """元 → 万元展示；缺失/非数值输出 N/A（R21：不把缺失伪装成 0 万元）。"""
    net = safe_float(value, default=float("nan"))
    if math.isnan(net):
        return "N/A"
    return f"{net / 10000:.1f} 万元"


@register_strategy("institutional")
class InstitutionalStrategy(PolarsBaseStrategy):
    required_quality_tier = QualityTier.BRONZE
    enable_ai_analysis = True
    # D04-08: 龙虎榜结果与 screening_data 基础票池 inner join，行情为基础依赖，须显式声明。
    required_context_keys: tuple[str, ...] = ("screening_data", "top_list")
    required_tables: tuple[str, ...] = ("daily_quotes", "top_list")
    required_apis: tuple[str, ...] = ("top_list",)

    def __init__(self):
        super().__init__("strategy_institutional_name", "strategy_institutional_desc")

    def get_parameters(self):
        return [
            {
                "name": "inst_net_min",
                "label_key": "param_inst_net_min",
                "unit": "wan_cny",
                "type": "slider",
                "min": 0,
                "max": 20000,
                "default": 3000,
                "step": 500,
            },
        ]

    def get_ai_context(self, row: dict) -> str:
        """D2-M3 / D11-001 / D3-04：告知 AI 该股被选中的龙虎榜事实，杜绝 context vacuum。

        数据边界（D11-001 补证）：本策略仅消费 ``top_list``（龙虎榜汇总口径，字段见
        ``data/persistence/models.py::TopList``），该表**没有**机构专用席位标识列；
        机构席位明细只存在于 ``top_inst``（``TopInst.exalter``，"机构专用" 只出现在该表），
        而 ``top_inst`` 未进入策略上下文（``data/data_processor.py`` 的 auxiliary_tables
        仅装配 top_list）。因此不得把该汇总净买入断言为"机构专用席位净买入"，
        文案须保持中性并显式声明身份未知。

        统计窗口（D3-04）：行内 ``lhb_reason_detail`` 携带该股同日全部上榜理由及其窗口/净额
        明细。单日净额只取「单日窗口」记录；多日累计与窗口未知记录仅作背景，不参与当日
        阈值判定，也不与单日净额相加。净额单位为元（TOP_LIST_NET_AMOUNT_UNIT），展示换算万元。
        """
        net = row.get("net_amount")
        # M16-F2: safe_float 把 NaN/非数值统一归一为 NaN 哨兵（R21：不把缺失值伪装成
        # "nan 万元" 注入 AI prompt）；0/正数正常换算万元，NaN → "N/A"。
        net_f = safe_float(net, default=float("nan"))
        net_wan = "N/A" if math.isnan(net_f) else round(net_f / 10000, 1)
        detail = row.get("lhb_reason_detail")
        detail_text = str(detail).strip() if detail is not None else ""
        if detail_text:
            header = (
                f"该股票由龙虎榜净买入策略筛选：当日单日窗口龙虎榜净买入额"
                f"（top_list 汇总口径，含全部上榜营业部）{net_wan} 万元。\n"
                f"同日全部上榜记录（按统计窗口标注）：\n{detail_text}\n"
                f"口径说明：初筛阈值只比较「单日窗口」记录的净买入额；"
                f"多日累计窗口与窗口未知记录不参与当日净买入判定，也不与单日净额相加。\n"
            )
        else:
            header = (
                f"该股票由龙虎榜净买入策略筛选：当日龙虎榜净买入额"
                f"（top_list 汇总口径，含全部上榜营业部）{net_wan} 万元。\n"
            )
        return (
            header + "口径说明：本策略仅使用龙虎榜汇总数据，未取得机构专用席位标识（top_inst 席位明细未参与选股），"
            "无法确认该笔净买入是否来自机构——不得认定为机构行为，也不得据此排除机构参与。\n"
            "请评估该笔净买入的性质：是持续性配置资金介入，还是上榜营业部短线对倒/接力？\n"
            "重点核对：净买入金额相对流通市值的占比是否足以形成支撑；"
            "上榜原因（涨跌幅/换手率异动）是否说明该股已处于情绪高位；"
            "若净买入额缺失（N/A），或 <market_data> 中机构席位明细显示净卖出对倒，"
            "请直接 reject 或降低 confidence 并计入 uncertainty_factors。"
        )

    def _filter_logic(self, lf: pl.LazyFrame, context: StrategyContext) -> pl.LazyFrame:
        lhb = context.get("top_list")
        p = context.get("params", {})
        target_net = p.get("inst_net_min", 3000)

        if lhb is None or lhb.empty:
            return lf.head(0)

        if "net_amount" not in lhb.columns:
            return lf.head(0)

        try:
            # DATA-02: net_amount 列单位为元（TOP_LIST_NET_AMOUNT_UNIT），参数 inst_net_min 单位为万，
            # 换算到数据单位（元）再比较，修复 10000 倍单位错位；未知单位抛 StrategyParamError（catch→空）。
            net_threshold = threshold_in_data_unit(lhb, "net_amount", TOP_LIST_NET_AMOUNT_UNIT, target_net, "wan_cny")

            # D3-04: 先按 reason 标注统计窗口，再按 ts_code 聚合为一股一行。
            if "reason" in lhb.columns:
                windows = lhb["reason"].map(classify_lhb_reason_window)
            else:
                windows = pd.Series([LHB_WINDOW_UNKNOWN] * len(lhb), index=lhb.index)
            windows = windows.fillna(LHB_WINDOW_UNKNOWN)

            detail_by_code: dict[str, list[str]] = {}
            single_day_net: dict[str, float] = {}
            window_counts = {LHB_WINDOW_SINGLE_DAY: 0, LHB_WINDOW_MULTI_DAY: 0, LHB_WINDOW_UNKNOWN: 0}
            for record in lhb.assign(_lhb_window=windows).to_dict("records"):
                code = record.get("ts_code")
                if code is None or (isinstance(code, float) and math.isnan(code)):
                    continue
                code = str(code)
                window = str(record.get("_lhb_window") or LHB_WINDOW_UNKNOWN)
                window_counts[window] = window_counts.get(window, 0) + 1
                reason_text = _normalize_lhb_reason(record.get("reason"))
                detail_by_code.setdefault(code, []).append(
                    f"{reason_text}（{_LHB_WINDOW_LABELS[window]}，"
                    f"净买入 {_format_lhb_net_wan(record.get('net_amount'))}）"
                )
                if window != LHB_WINDOW_SINGLE_DAY:
                    continue
                row_net = safe_float(record.get("net_amount"), default=float("nan"))
                if math.isnan(row_net):
                    continue
                previous = single_day_net.get(code)
                # 同一股票同日的多条单日理由共享同一日净额，取 max 去重而不是相加。
                if previous is None or row_net > previous:
                    single_day_net[code] = row_net

            if not single_day_net:
                # 有龙虎榜记录却无任何「单日窗口」记录：不做阈值比较（R21：未知窗口不冒充单日），
                # 但留下可诊断告警，避免把「窗口无法判定」误读为「无匹配」。
                if any(window_counts.values()):
                    logger.warning(
                        "[%s] No single-day-window top_list records; multi_day=%d unknown=%d. "
                        "Threshold comparison skipped to avoid window impersonation.",
                        self.name,
                        window_counts.get(LHB_WINDOW_MULTI_DAY, 0),
                        window_counts.get(LHB_WINDOW_UNKNOWN, 0),
                    )
                return lf.head(0)

            aggregated = pd.DataFrame(
                {
                    "ts_code": list(single_day_net.keys()),
                    "net_amount": list(single_day_net.values()),
                    "lhb_reason_detail": ["\n".join(detail_by_code[code]) for code in single_day_net],
                }
            )
            return (
                pl.from_pandas(aggregated)
                .lazy()
                .filter(pl.col("net_amount") > net_threshold)
                .join(lf, on="ts_code", how="inner")
                .sort("net_amount", descending=True)
            )
        # NOTE(lazy): Polars 算子兜底（单次策略执行失败返回空 DataFrame 不阻塞选股流程）.
        #   ceiling: 单次策略执行 Polars 算子异常，返回 lf.head(0) 降级.
        #   upgrade: 同一策略在 ≥3 个交易日连续触发该兜底时，升级为重试机制或告警.
        except Exception as e:
            severity = classify_severity(e)
            log_level = logger.error if severity == "system" else logger.warning
            log_level(
                "[%s] Logic error: %s. Params: %s",
                self.name,
                e,
                context.get("params"),
                exc_info=True,
            )
            return lf.head(0)


@register_strategy("block_trade")
class BlockTradeStrategy(PolarsBaseStrategy):
    required_quality_tier = QualityTier.BRONZE
    enable_ai_analysis = False
    # D04-08: 大宗聚合结果与 screening_data 基础票池 inner join，行情为基础依赖，须显式声明。
    required_context_keys: tuple[str, ...] = ("screening_data", "block_trade")
    required_tables: tuple[str, ...] = ("daily_quotes", "block_trade")
    required_apis: tuple[str, ...] = ("block_trade",)

    def __init__(self):
        super().__init__("strategy_block_trade_name", "strategy_block_trade_desc")

    def get_parameters(self):
        return [
            {
                "name": "block_amount_min",
                "label_key": "param_block_amount_min",
                "unit": "wan_cny",
                "type": "slider",
                "min": 0,
                "max": 10000,
                "default": 1000,
                "step": 200,
            },
            {
                "name": "block_discount_max_pct",
                "label_key": "param_block_discount_max_pct",
                "unit": "pct",
                "type": "slider",
                "min": 0,
                "max": 20,
                "default": 10,
                "step": 1,
            },
        ]

    def _filter_logic(self, lf: pl.LazyFrame, context: StrategyContext) -> pl.LazyFrame:
        block = context.get("block_trade")
        p = context.get("params", {})
        target_amount = p.get("block_amount_min", 1000)
        # SC-04: 剔除折价超过 block_discount_max_pct% 的深折价大宗（折价率=(block_vwap-close)/close×100，
        # 深折价通常意味着卖方急于出货）；折价率缺失（close 缺失）放行，不伪造（R21）。
        discount_max_pct = p.get("block_discount_max_pct", 10)

        if block is None or block.empty:
            return lf.head(0)

        if "amount" not in block.columns or "vol" not in block.columns:
            return lf.head(0)

        try:
            block_lf = pl.from_pandas(block).lazy()
            # D3-05: 逐笔有效性——amount/vol 必须有限且严格 > 0。脏行不得静默丢弃部分笔，
            # 否则加总金额与 VWAP 失真；含脏行的股票聚合指标一律置 None 并写质量告警（R21）。
            amount_num = pl.col("amount").cast(pl.Float64, strict=False).fill_nan(None)
            vol_num = pl.col("vol").cast(pl.Float64, strict=False).fill_nan(None)
            # D2-M5: 保留 base 全部基础快照列（screening_history 需要完整快照）。
            # D06-R02: 大宗聚合列显式命名 block_amount_wan（万元）/ block_vol_wanshare（万股），
            # 不再占用 base 的 amount/vol 名——Polars join 的 suffix 只作用于右表（base），
            # 旧写法会让输出 amount/vol 携带大宗值、base 日线值被改名为 amount_base/vol_base，
            # 而 UI/持久化按「amount=千元 / vol=手」消费同名段，产生 10x/100x 单位错位。
            agg_lf = (
                block_lf.with_columns([amount_num.alias("_amount_num"), vol_num.alias("_vol_num")])
                .with_columns(
                    (
                        pl.col("_amount_num").is_not_null()
                        & pl.col("_amount_num").is_finite()
                        & (pl.col("_amount_num") > 0)
                        & pl.col("_vol_num").is_not_null()
                        & pl.col("_vol_num").is_finite()
                        & (pl.col("_vol_num") > 0)
                    ).alias("_row_valid")
                )
                .group_by("ts_code")
                .agg(
                    [
                        pl.col("_row_valid").all().alias("_all_valid"),
                        pl.col("_amount_num").filter(pl.col("_row_valid")).sum().alias("_amount_sum"),
                        pl.col("_vol_num").filter(pl.col("_row_valid")).sum().alias("_vol_sum"),
                    ]
                )
                .with_columns(
                    [
                        pl.when(pl.col("_all_valid"))
                        .then(pl.col("_amount_sum"))
                        .otherwise(None)
                        .alias("block_amount_wan"),
                        pl.when(pl.col("_all_valid"))
                        .then(pl.col("_vol_sum"))
                        .otherwise(None)
                        .alias("block_vol_wanshare"),
                        pl.when(pl.col("_all_valid") & (pl.col("_vol_sum") > 0))
                        .then(pl.col("_amount_sum") / pl.col("_vol_sum"))
                        .otherwise(None)
                        .alias("block_vwap"),
                    ]
                )
            )
            # 数据质量告警：含脏行的股票数（block_trade 为单日小表，一次 collect 成本可忽略）。
            invalid_stock_count = agg_lf.filter(pl.col("_all_valid").not_()).select(pl.len()).collect().item()
            if invalid_stock_count:
                context.setdefault("warnings", []).append(
                    Message("strategy_block_trade_invalid_rows", {"count": invalid_stock_count})
                )
            agg_lf = agg_lf.drop(["_all_valid", "_amount_sum", "_vol_sum"])
            # R20：amount 为红线列，禁止裸数值比较；经统一入口换算（block 无单位元数据时回退声明单位 wan_cny）。
            amount_threshold = threshold_in_data_unit(
                block, "amount", BLOCK_TRADE_AMOUNT_UNIT, target_amount, "wan_cny"
            )
            # D3-05: 先按 ts_code 聚合当日总额，再与总额阈值比较——单笔额度不再作为入选门槛，
            # 避免多笔小单合计达标被漏选，或大单掩盖深折价小单而失真。
            # SC-04: VWAP 用成交量（vol）作权重——Σamount/Σvol 等价于 Σ(price×vol)/Σvol
            # （Tushare block_trade: amount≈price×vol，单位万元/万股=元），消除用金额作权重的
            # 系统性偏高（柯西不等式）。列名 price→block_vwap 消除与市场价的命名歧义。
            close_num = pl.col("close").cast(pl.Float64, strict=False)
            close_valid = close_num.is_not_null() & close_num.is_finite() & (close_num > 0)
            vwap_valid = (
                pl.col("block_vwap").is_not_null() & pl.col("block_vwap").is_finite() & (pl.col("block_vwap") > 0)
            )
            return (
                agg_lf.join(lf, on="ts_code", how="inner")
                # 脏行股票 block_amount_wan=None（无法证实总额）→ 不通过阈值门，已由质量告警告知。
                .filter(pl.col("block_amount_wan").is_not_null() & (pl.col("block_amount_wan") > amount_threshold))
                # D3-05: 仅当 close 与 block_vwap 均有限且 > 0 时计算折价率；其余置 None，
                # 阻断 vol=0/close=0 产生的 NaN / +inf 通过 >= 过滤（R21）。
                .with_columns(
                    pl.when(close_valid & vwap_valid)
                    .then((pl.col("block_vwap") - close_num) / close_num * 100)
                    .otherwise(None)
                    .alias("block_discount_pct")
                )
                .filter(
                    (pl.col("block_discount_pct").is_null())
                    | (pl.col("block_discount_pct") >= -float(discount_max_pct))
                )
                # SC-04: 排序方向须与过滤方向一致——block_discount_pct 为带符号溢价率
                # (溢价>0/折价<0)，降序即溢价/浅折价优先、深折价(负面信号)置末；null
                # (close 缺失/无效)显式 nulls_last 置末，不伪造方向(R21)。同折价率按总额降序。
                .sort(["block_discount_pct", "block_amount_wan"], descending=[True, True], nulls_last=True)
            )
        # NOTE(lazy): Polars 算子兜底（单次策略执行失败返回空 DataFrame 不阻塞选股流程）.
        #   ceiling: 单次策略执行 Polars 算子异常，返回 lf.head(0) 降级.
        #   upgrade: 同一策略在 ≥3 个交易日连续触发该兜底时，升级为重试机制或告警.
        except Exception as e:
            severity = classify_severity(e)
            log_level = logger.error if severity == "system" else logger.warning
            log_level(
                "[%s] Logic error: %s. Params: %s",
                self.name,
                e,
                context.get("params"),
                exc_info=True,
            )
            return lf.head(0)
