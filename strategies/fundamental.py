import pandas as pd
import polars as pl

from core.errors import StrategyParamError
from core.i18n import Message
from data.persistence.quality_gate import QualityTier
from strategies.attribution import FilterAttribution, FilterCondition, RankAttribution, fnum
from strategies.base_strategy import register_strategy
from strategies.polars_base import PolarsBaseStrategy
from strategies.utils import fmt_val, threshold_in_data_unit


def _ensure_annualized_roe(lf: pl.LazyFrame) -> pl.LazyFrame:
    """CRIT-01: 累计口径 ROE 年化——Q1×4 / H1×2 / Q3×4/3 / 年报×1，跨披露期可比。

    Tushare ``fina_indicator.roe`` 为报告期累计口径（YTD）：一季报仅约全年的 1/4
    量级，与固定阈值直接比较会随披露期切换筛出完全不同性质的公司（4 月披露切换
    窗口内还会出现混期比较）。按 ``fin_end_date`` 的季度序号年化后，同一阈值在
    各披露期语义一致（均为年化口径）。

    - ``fin_end_date`` 列缺失或非日期类型（测试数据/旧数据源）：注入
      ``roe_annualized = roe`` 等价列，保持既有行为不变（降级不改语义）；
    - ``fin_end_date`` 为空的脏数据行：退回未年化原值（不伪造期间、不排除行）；
    - 幂等：以 ``lf`` 自身 schema 是否已有 ``roe_annualized`` 判定（纯函数，不写
      ``context``）——同一 ``context`` 跨策略/重复执行时由新 ``LazyFrame`` 自行重建。
    """
    schema = lf.collect_schema()
    if "roe_annualized" in schema.names():
        return lf
    end_dtype = schema["fin_end_date"] if "fin_end_date" in schema.names() else None
    if end_dtype in (pl.Date, pl.Datetime):
        quarter = (pl.col("fin_end_date").dt.month() - 1) // 3 + 1
        expr = (
            pl.when(quarter.is_null())
            .then(pl.col("roe"))
            .otherwise(pl.col("roe") * 4.0 / quarter)
            .alias("roe_annualized")
        )
    else:
        expr = pl.col("roe").alias("roe_annualized")
    return lf.with_columns(expr)


def _interval_conditions(column: str, lo: float, hi: float, actual: float | None = None) -> tuple[FilterCondition, ...]:
    """D04-10: 归因区间条件与 ``_filter_logic`` 的 ``is_between`` 语义对齐。

    ``FilterCondition`` 的 ``between`` 是闭区间（``condition_to_expr`` 用默认
    ``closed="both"``），无法表达过滤侧的 ``closed="right"``；下界 ``lo <= 0`` 时
    （``pb`` 恒为 0、``pe_min`` 取滑块下限 0）改拆 ``gt lo`` + ``leq hi``，与开下界
    一一对应（R21：``0`` 属缺失/脏数据，不得在归因里渲染成「通过的下界」）。
    """
    if lo <= 0:
        return (
            FilterCondition(column, "gt", lo, actual),
            FilterCondition(column, "leq", hi, actual),
        )
    return (FilterCondition(column, "between", (lo, hi), actual),)


def _warn_on_mixed_report_periods(result_lf: pl.LazyFrame, context: dict) -> None:
    """CRIT-01 附加：结果集跨多个报告期时提示口径（年化后可比，不拦截）。

    统计过滤后结果（而非全市场输入池）——结果跨期才说明「本次入选股票来自不同
    披露期」，输入池恒含多期会让提示常态化而失去信号价值。
    """
    if "fin_end_date" not in result_lf.collect_schema().names():
        return
    try:
        n_periods = result_lf.select(pl.col("fin_end_date").drop_nulls().n_unique()).collect().item()
    except Exception:
        # NOTE(lazy): except Exception 保留（诊断增强不阻断主流程）。ceiling: 结果集报告期统计。
        # upgrade: 诊断/归因层统一错误处理时并入。
        return
    if n_periods and int(n_periods) > 1:
        context.setdefault("warnings", []).append(Message("strategy_mixed_report_periods", {"count": int(n_periods)}))


@register_strategy("value")
class ValueStrategy(PolarsBaseStrategy):
    required_quality_tier = QualityTier.GOLD
    requires_fundamental_coverage = True
    # SC-02: get_ai_context 承载定性风险检查（周期股/价值陷阱判定），AI 未运行须声明。
    ai_risk_check_in_prompt = True
    required_context_keys: tuple[str, ...] = ("screening_data", "fundamental_screening_data")
    required_tables: tuple[str, ...] = ("daily_quotes", "financial_reports")

    def __init__(self):
        super().__init__("strategy_value_name", "strategy_value_desc")

    def get_parameters(self):
        return [
            {
                "name": "pe_min",
                "label_key": "param_pe_min",
                "type": "slider",
                "min": 0,
                "max": 50,
                "default": 5,
                "step": 1,
            },
            {
                "name": "pe_max",
                "label_key": "param_pe_max",
                "type": "slider",
                "min": 5,
                "max": 100,
                "default": 20,
                "step": 1,
            },
            {
                "name": "pb_max",
                "label_key": "param_pb_max",
                "type": "slider",
                "min": 0.5,
                "max": 10,
                "default": 3,
                "step": 0.5,
            },
            {
                "name": "dv_min",
                "label_key": "param_dv_min",
                "type": "slider",
                "min": 0,
                "max": 10,
                "default": 2,
                "step": 0.5,
            },
        ]

    def get_ai_context(self, row: dict) -> str:
        # NOTE: AI prompts are intentionally in Chinese (A-share analysis context).
        # Do NOT internationalize these strings — they are LLM prompts, not UI text.
        fv = fmt_val
        pe = fv(row.get("pe_ttm"))
        pb = fv(row.get("pb"))
        dv = fv(row.get("dv_ttm"))
        # CRIT-01/D04-12: 展示年化 ROE 并标注报告期，避免一季报累计口径（约全年 1/4）
        # 被 AI 误读为盈利能力恶化（与 Growth/CashFlow 同口径）。
        roe = fv(row.get("roe_annualized"))
        debt = fv(row.get("debt_to_assets"))
        period = row.get("fin_end_date")
        period_text = str(period) if period is not None and not pd.isnull(period) else "N/A"
        return (
            f"该股票由价值投资策略筛选，满足低估值+高分红条件。\n"
            f"PE(TTM)={pe}, PB={pb}, 股息率(TTM)={dv}%, 年化ROE={roe}%(报告期={period_text}), 资产负债率={debt}%\n"
            f"请通过 ROE 水平代理评估护城河厚度；通过资产负债率结合 PB 评估是否存在高杠杆换取的虚假繁荣。\n"
            f"如果 ROE 方差较大但当前 PE 极低，请定性为'周期股'而非'价值股'；\n"
            f"如果不仅高股息且 PB<1，研判是否存在'价值陷阱'的财务特征（如经营现金流/净利润 < 1）。"
        )

    def _preprocess_lf(self, lf: pl.LazyFrame, context: dict) -> pl.LazyFrame:
        """CRIT-01: 注入年化 ROE 派生列，供 get_ai_context 展示报告期可比口径。"""
        return _ensure_annualized_roe(lf)

    def _filter_logic(self, lf: pl.LazyFrame, context: dict) -> pl.LazyFrame:
        p = context.get("params", {})
        pe_min = p.get("pe_min", 5)
        pe_max = p.get("pe_max", 20)
        pb_max = p.get("pb_max", 3)
        dv_min = p.get("dv_min", 2)
        if pe_min > pe_max:
            # D3-3: 区间参数交叉校验。矛盾参数绝不静默返回空集，
            # 否则用户会把参数错误误读为"市场上没有这种股票"。
            raise StrategyParamError(Message("strategy_param_range_invalid", {"min": pe_min, "max": pe_max}))
        return (
            lf.drop_nulls(subset=["pe_ttm", "pb", "dv_ttm"])
            # D04-10/R21: pb==0 属缺失/脏数据而非「极低估值」，下界取开区间
            # （Polars is_between 默认 closed="both" 会放行 0）；负 pb 行为不变。
            # pe_ttm==0 同理，但仅 pe_min<=0（滑块下限 0 的显式路径）敞口，
            # pe_min>0（默认 5）时 0 已被下界排除，保持原含端语义。
            .filter(pl.col("pe_ttm").is_between(pe_min, pe_max, closed="both" if pe_min > 0 else "right"))
            .filter(pl.col("pb").is_between(0, pb_max, closed="right"))
            .filter(pl.col("dv_ttm") > dv_min)
            .sort("dv_ttm", descending=True)
        )

    attribution_enabled = True  # UX-04

    def declared_conditions(self, context) -> tuple[FilterCondition, ...]:
        """SC-07/D04-12: 空集归因——声明 _filter_logic 的参数条件，供逐条件回溯。

        D04-10: 与过滤侧同语义——``pb`` 下界为开区间（另见 ``_interval_conditions``），
        ``pe_min <= 0`` 时 ``pe_ttm`` 同办。
        """
        p = context.get("params", {})
        pe_min = float(p.get("pe_min", 5))
        pe_max = float(p.get("pe_max", 20))
        pb_max = float(p.get("pb_max", 3))
        dv_min = float(p.get("dv_min", 2))
        return (
            *_interval_conditions("pe_ttm", pe_min, pe_max),
            *_interval_conditions("pb", 0.0, pb_max),
            FilterCondition("dv_ttm", "gt", dv_min),
        )

    def build_attribution(self, row: dict, total_candidates: int, context) -> FilterAttribution:
        p = context.get("params", {})
        pe_min, pe_max, pb_max, dv_min = (
            p.get("pe_min", 5),
            p.get("pe_max", 20),
            p.get("pb_max", 3),
            p.get("dv_min", 2),
        )
        conditions = (
            *_interval_conditions("pe_ttm", float(pe_min), float(pe_max), fnum(row.get("pe_ttm"))),
            *_interval_conditions("pb", 0.0, float(pb_max), fnum(row.get("pb"))),
            FilterCondition("dv_ttm", "gt", float(dv_min), fnum(row.get("dv_ttm"))),
        )
        return FilterAttribution(
            conditions=conditions,
            rank=RankAttribution(field="dv_ttm", value=fnum(row.get("dv_ttm")), total=total_candidates),
        )


@register_strategy("growth")
class GrowthStrategy(PolarsBaseStrategy):
    required_quality_tier = QualityTier.GOLD
    requires_fundamental_coverage = True
    # SC-02: get_ai_context 承载定性风险检查（非经常性损益质疑），AI 未运行须声明。
    ai_risk_check_in_prompt = True
    required_context_keys: tuple[str, ...] = ("screening_data", "fundamental_screening_data")
    required_tables: tuple[str, ...] = ("daily_quotes", "financial_reports")

    def __init__(self):
        super().__init__("strategy_growth_name", "strategy_growth_desc")

    def get_parameters(self):
        return [
            {
                "name": "revenue_growth_min",
                "label_key": "param_revenue_growth",
                "type": "slider",
                "min": 0,
                "max": 100,
                "default": 20,
                "step": 5,
            },
            {
                "name": "profit_growth_min",
                "label_key": "param_profit_growth",
                "type": "slider",
                "min": 0,
                "max": 200,
                "default": 25,
                "step": 5,
            },
            {
                "name": "roe_min",
                "label_key": "param_roe_min",
                "type": "slider",
                "min": 0,
                "max": 50,
                "default": 15,
                "step": 1,
            },
        ]

    def get_ai_context(self, row: dict) -> str:
        fv = fmt_val
        or_yoy = fv(row.get("or_yoy"))
        np_yoy = fv(row.get("netprofit_yoy"))
        roe = fv(row.get("roe_annualized"))
        gpm = fv(row.get("grossprofit_margin"))
        pe = fv(row.get("pe_ttm"))
        period = row.get("fin_end_date")
        period_text = str(period) if period is not None and not pd.isnull(period) else "N/A"
        return (
            f"该股票由高成长策略筛选，满足高增长+高盈利条件。\n"
            f"营收YOY={or_yoy}%, 净利润YOY={np_yoy}%, 年化ROE={roe}%(报告期={period_text}), "
            f"毛利率={gpm}%, PE(TTM)={pe}\n"
            f"请严格比对营收YOY和净利润YOY：如果利润增速远高于营收增速，且毛利率并未显著提升，\n"
            f"强烈质疑其非经常性损益或降本增效带来的不可持续性增长。\n"
            f"如果此时 PE 极高(>60)，提示右侧杀跌的戴维斯双杀风险。"
        )

    def _preprocess_lf(self, lf: pl.LazyFrame, context: dict) -> pl.LazyFrame:
        """CRIT-01: 注入年化 ROE 派生列，统一报告期口径（见 _ensure_annualized_roe）。"""
        return _ensure_annualized_roe(lf)

    def _filter_logic(self, lf: pl.LazyFrame, context: dict) -> pl.LazyFrame:
        p = context.get("params", {})
        rev = p.get("revenue_growth_min", 20)
        profit = p.get("profit_growth_min", 25)
        roe = p.get("roe_min", 15)
        # CRIT-01: 直调兜底（_preprocess_lf 已注入时为幂等空操作）。
        lf = _ensure_annualized_roe(lf)
        # SC-03: netprofit_yoy 基期（上年同期）亏损时无业务含义（Tushare 公式分母为 |上年同期净利|）。
        # ① 绝对盈利下限 n_income > 0 兜底（null 缺失放行，不伪造，R21）；
        # ② 增长质量存疑降权而非硬过滤：利润增速远超营收增速（> 2 倍）且毛利率未改善
        # （<= 上一报告期）时标记 growth_quality_doubt=1 并置后排序，交 AI 二次审查。
        result_lf = (
            lf.drop_nulls(subset=["or_yoy", "netprofit_yoy", "roe"])
            .filter(pl.col("or_yoy") > rev)
            .filter(pl.col("netprofit_yoy") > profit)
            .filter((pl.col("n_income").is_null()) | (pl.col("n_income") > 0))
            # CRIT-01: 累计口径 ROE 年化后再比较（原值跨披露期不可比）
            .filter(pl.col("roe_annualized") > roe)
            .with_columns(
                (
                    (pl.col("netprofit_yoy") > 2 * pl.col("or_yoy"))
                    & pl.col("grossprofit_margin").is_not_null()
                    & pl.col("gpm_prev").is_not_null()
                    & (pl.col("grossprofit_margin") <= pl.col("gpm_prev"))
                )
                .cast(pl.Int8)
                .fill_null(0)
                .alias("growth_quality_doubt")
            )
            .sort(["growth_quality_doubt", "roe_annualized"], descending=[False, True])
        )
        _warn_on_mixed_report_periods(result_lf, context)
        return result_lf

    attribution_enabled = True  # UX-04

    def declared_conditions(self, context) -> tuple[FilterCondition, ...]:
        """SC-07: 空集归因——三滑块拉满时定位元凶条件（or_yoy/netprofit_yoy/roe 之一）。"""
        p = context.get("params", {})
        rev = float(p.get("revenue_growth_min", 20))
        profit = float(p.get("profit_growth_min", 25))
        roe = float(p.get("roe_min", 15))
        return (
            FilterCondition("or_yoy", "gt", rev),
            FilterCondition("netprofit_yoy", "gt", profit),
            FilterCondition("roe_annualized", "gt", roe),
        )

    def build_attribution(self, row: dict, total_candidates: int, context) -> FilterAttribution:
        p = context.get("params", {})
        rev, profit, roe = (
            p.get("revenue_growth_min", 20),
            p.get("profit_growth_min", 25),
            p.get("roe_min", 15),
        )
        conditions = [
            FilterCondition("or_yoy", "gt", float(rev), fnum(row.get("or_yoy"))),
            FilterCondition("netprofit_yoy", "gt", float(profit), fnum(row.get("netprofit_yoy"))),
            FilterCondition("roe_annualized", "gt", float(roe), fnum(row.get("roe_annualized"))),
        ]
        # SC-03: 增长质量存疑仅在命中（doubt=1）时追加条件；doubt=0 不渲染，避免归因卡
        # 出现"未命中的存疑条件"误导。列值由 _filter_logic 的 with_columns 注入筛选结果行。
        if float(row.get("growth_quality_doubt") or 0) > 0:
            conditions.append(FilterCondition("growth_quality_doubt", "gt", 0.0, 1.0))
        return FilterAttribution(
            conditions=tuple(conditions),
            rank=RankAttribution(field="roe_annualized", value=fnum(row.get("roe_annualized")), total=total_candidates),
        )


@register_strategy("dividend")
class DividendStrategy(PolarsBaseStrategy):
    required_quality_tier = QualityTier.GOLD
    requires_fundamental_coverage = True
    # SC-02: get_ai_context 承载假高息判定，AI 未运行须声明。
    ai_risk_check_in_prompt = True
    required_context_keys: tuple[str, ...] = ("screening_data", "fundamental_screening_data")
    required_tables: tuple[str, ...] = ("daily_quotes", "financial_reports")

    def __init__(self):
        super().__init__("strategy_dividend_name", "strategy_dividend_desc")

    def get_parameters(self):
        return [
            {
                "name": "dv_min",
                "label_key": "param_dv_min",
                "type": "slider",
                "min": 1,
                "max": 15,
                "default": 4,
                "step": 0.5,
            },
        ]

    def get_ai_context(self, row: dict) -> str:
        fv = fmt_val
        dv = fv(row.get("dv_ttm"))
        pe = fv(row.get("pe_ttm"))
        or_yoy = fv(row.get("or_yoy"))
        # CRIT-01/D04-12: 展示年化 ROE 并标注报告期，避免一季报累计口径被误读为恶化。
        roe = fv(row.get("roe_annualized"))
        period = row.get("fin_end_date")
        period_text = str(period) if period is not None and not pd.isnull(period) else "N/A"
        return (
            f"该股票由高股息策略筛选，以持续高分红为核心筛选条件。\n"
            f"股息率(TTM)={dv}%, PE(TTM)={pe}, 营收YOY={or_yoy}%, 年化ROE={roe}%(报告期={period_text})\n"
            f"请判断分红的底气（自由现金流vs变卖资产）和分红的意愿（历史稳定性）。\n"
            f"严查'假高息'：如果当前超高股息率是由近一年股价暴跌被动造成的，\n"
            f"且最新财报显示 ROE 和营收增速均恶化，请直接判定为雷区并 reject。"
        )

    def _preprocess_lf(self, lf: pl.LazyFrame, context: dict) -> pl.LazyFrame:
        """CRIT-01: 注入年化 ROE 派生列，供 get_ai_context 展示报告期可比口径。"""
        return _ensure_annualized_roe(lf)

    def _filter_logic(self, lf: pl.LazyFrame, context: dict) -> pl.LazyFrame:
        p = context.get("params", {})
        dv_min = p.get("dv_min", 4)
        return (
            lf.drop_nulls(subset=["dv_ttm"])
            .filter(pl.col("dv_ttm") > dv_min)
            # SC-02: 假高息防护下沉到代码（原仅存于 AI prompt）。高股息策略的头号
            # 陷阱是股价暴跌被动抬高股息率；roe<=0（盈利能力恶化）或 or_yoy<=-20
            # （成长性恶化）的高股息标的直接剔除。null 放行（is_null()|...）是
            # 有意的：财报缺失属数据问题而非风险信号，不得因此剔除（R21 精神）。
            .filter((pl.col("roe").is_null()) | (pl.col("roe") > 0))
            .filter((pl.col("or_yoy").is_null()) | (pl.col("or_yoy") > -20))
            .sort("dv_ttm", descending=True)
        )

    attribution_enabled = True  # UX-04

    def declared_conditions(self, context) -> tuple[FilterCondition, ...]:
        """SC-07/D04-12: 空集归因——声明 _filter_logic 的硬条件（含 SC-02 假高息防护）。

        注：``roe``/``or_yoy`` 防护为 null 放行语义（财报缺失不剔除，R21 精神），
        ``FilterCondition`` 无法表达「null 或 >阈值」；当全部候选两列均为 null 时
        本诊断可能把空集归因到该条件，属已知近似（null 行实际不会被该条件排除）。
        """
        p = context.get("params", {})
        dv_min = float(p.get("dv_min", 4))
        return (
            FilterCondition("dv_ttm", "gt", dv_min),
            FilterCondition("roe", "gt", 0.0),
            FilterCondition("or_yoy", "gt", -20.0),
        )

    def build_attribution(self, row: dict, total_candidates: int, context) -> FilterAttribution:
        p = context.get("params", {})
        dv_min = p.get("dv_min", 4)
        conditions = [FilterCondition("dv_ttm", "gt", float(dv_min), fnum(row.get("dv_ttm")))]
        # D04-12: SC-02 假高息防护亦实际参与筛选，归因须补齐；仅在实际值非空时声明，
        # 避免对 null 放行行渲染「ROE > 0」通过的误导条件（R21）。
        roe_actual = fnum(row.get("roe"))
        if roe_actual is not None:
            conditions.append(FilterCondition("roe", "gt", 0.0, roe_actual))
        or_yoy_actual = fnum(row.get("or_yoy"))
        if or_yoy_actual is not None:
            conditions.append(FilterCondition("or_yoy", "gt", -20.0, or_yoy_actual))
        return FilterAttribution(
            conditions=tuple(conditions),
            rank=RankAttribution(field="dv_ttm", value=fnum(row.get("dv_ttm")), total=total_candidates),
        )


@register_strategy("cashflow")
class CashFlowStrategy(PolarsBaseStrategy):
    required_quality_tier = QualityTier.GOLD
    requires_fundamental_coverage = True
    # SC-02: get_ai_context 承载资金链断裂风险判定，AI 未运行须声明。
    ai_risk_check_in_prompt = True
    required_context_keys: tuple[str, ...] = ("screening_data", "fundamental_screening_data")
    required_tables: tuple[str, ...] = ("daily_quotes", "financial_reports")

    def __init__(self):
        super().__init__("strategy_cashflow_name", "strategy_cashflow_desc")

    def get_parameters(self):
        return [
            {
                "name": "debt_max",
                "label_key": "param_debt_max",
                "type": "slider",
                "min": 10,
                "max": 90,
                "default": 50,
                "step": 5,
            },
            {
                "name": "roe_min",
                "label_key": "param_roe_min",
                "type": "slider",
                "min": 0,
                "max": 50,
                "default": 10,
                "step": 1,
            },
        ]

    def get_ai_context(self, row: dict) -> str:
        fv = fmt_val
        debt = fv(row.get("debt_to_assets"))
        roe = fv(row.get("roe_annualized"))
        period = row.get("fin_end_date")
        period_text = str(period) if period is not None and not pd.isnull(period) else "N/A"
        return (
            f"该股票由现金流优质策略筛选，满足低负债+高盈利条件。\n"
            f"资产负债率={debt}%, 年化ROE={roe}%(报告期={period_text})\n"
            f"请评估资产负债表的铁甲程度、产业链话语权、抗寒冬能力，\n"
            f"以及是否存在资金链断裂隐患。一旦发现资金链存在断裂风险，请直接 reject。"
        )

    def _preprocess_lf(self, lf: pl.LazyFrame, context: dict) -> pl.LazyFrame:
        """CRIT-01: 注入年化 ROE 派生列，统一报告期口径（见 _ensure_annualized_roe）。"""
        return _ensure_annualized_roe(lf)

    def _filter_logic(self, lf: pl.LazyFrame, context: dict) -> pl.LazyFrame:
        p = context.get("params", {})
        debt_max = p.get("debt_max", 50)
        roe_min = p.get("roe_min", 10)
        # CRIT-01: 直调兜底（_preprocess_lf 已注入时为幂等空操作）。
        lf = _ensure_annualized_roe(lf)
        result_lf = (
            lf.drop_nulls(subset=["debt_to_assets", "roe"])
            .filter(pl.col("debt_to_assets") < debt_max)
            # CRIT-01: 累计口径 ROE 年化后再比较（原值跨披露期不可比）
            .filter(pl.col("roe_annualized") > roe_min)
            .sort("roe_annualized", descending=True)
        )
        _warn_on_mixed_report_periods(result_lf, context)
        return result_lf

    attribution_enabled = True  # UX-04

    def declared_conditions(self, context) -> tuple[FilterCondition, ...]:
        """SC-07/D04-12: 空集归因——声明 _filter_logic 的负债率与年化 ROE 条件。"""
        p = context.get("params", {})
        debt_max = float(p.get("debt_max", 50))
        roe_min = float(p.get("roe_min", 10))
        return (
            FilterCondition("debt_to_assets", "lt", debt_max),
            FilterCondition("roe_annualized", "gt", roe_min),
        )

    def build_attribution(self, row: dict, total_candidates: int, context) -> FilterAttribution:
        p = context.get("params", {})
        debt_max = p.get("debt_max", 50)
        roe_min = p.get("roe_min", 10)
        conditions = (
            FilterCondition("debt_to_assets", "lt", float(debt_max), fnum(row.get("debt_to_assets"))),
            FilterCondition("roe_annualized", "gt", float(roe_min), fnum(row.get("roe_annualized"))),
        )
        return FilterAttribution(
            conditions=conditions,
            rank=RankAttribution(field="roe_annualized", value=fnum(row.get("roe_annualized")), total=total_candidates),
        )


@register_strategy("large_pe")
class LargePEStrategy(PolarsBaseStrategy):
    required_quality_tier = QualityTier.SILVER
    required_context_keys: tuple[str, ...] = ("screening_data",)
    required_tables: tuple[str, ...] = ("daily_quotes",)

    def __init__(self):
        super().__init__("strategy_large_pe_name", "strategy_large_pe_desc")

    def get_parameters(self):
        return [
            {
                "name": "market_cap_min",
                "label_key": "param_market_cap",
                "unit": "yi_cny",
                "type": "slider",
                "min": 50,
                "max": 5000,
                "default": 500,
                "step": 50,
            },
            {
                "name": "pe_max",
                "label_key": "param_pe_max",
                "type": "slider",
                "min": 5,
                "max": 50,
                "default": 15,
                "step": 1,
            },
        ]

    def get_ai_context(self, row: dict) -> str:
        fv = fmt_val
        total_mv = row.get("total_mv", 0)
        mv_yi = (
            round(total_mv / 10000, 1)
            if total_mv and not (isinstance(total_mv, float) and total_mv != total_mv)
            else "N/A"
        )
        pe = fv(row.get("pe_ttm"))
        pb = fv(row.get("pb"))
        dv = fv(row.get("dv_ttm"))
        return (
            f"该股票由大盘低估策略筛选，满足大市值+低估值条件。\n"
            f"总市值={mv_yi}亿, PE(TTM)={pe}, PB={pb}, 股息率(TTM)={dv}%\n"
            f"请判断低估值的成因：是周期性底部（可逆）还是基本面永久恶化（不可逆）？\n"
            f"是否存在明确的估值修复催化剂？即使估值不修复，当前股息率能否提供足够安全垫？"
        )

    def _filter_logic(self, lf: pl.LazyFrame, context: dict) -> pl.LazyFrame:
        p = context.get("params", {})
        # R20：total_mv 为红线列，禁止裸乘换算；与 NorthboundFlowStrategy 共用统一入口（亿 → 万元）。
        cap_min = threshold_in_data_unit(lf, "total_mv", "wan_cny", p.get("market_cap_min", 500), "yi_cny")
        pe_max = p.get("pe_max", 15)
        return (
            lf.drop_nulls(subset=["total_mv", "pe_ttm"])
            .filter(pl.col("total_mv") > cap_min)
            # D04-10/R21: pe_ttm==0 属缺失/脏数据（原闭区间会放行，并被升序
            # _sort_for_ai 排到送 AI 的第 1 位）；下界改开区间，pe_ttm 必须 > 0。
            .filter(pl.col("pe_ttm").is_between(0, pe_max, closed="right"))
            .sort("total_mv", descending=True)
        )

    def _sort_for_ai(self, df: pd.DataFrame) -> pd.DataFrame:
        if df.empty:
            return df
        if "pe_ttm" in df.columns:
            return df.sort_values("pe_ttm", ascending=True)
        return df
