import logging

import pandas as pd

from core.i18n import Message
from data.persistence.quality_gate import QualityTier, require_quality
from strategies.ai_mixin import AIStrategyMixin
from strategies.utils import StrategyContext, filter_exclude_delisting, filter_exclude_st
from strategies.base_strategy import BaseStrategy, register_strategy
from utils.config_handler import ConfigHandler
from utils.log_decorators import PerfThreshold, log_async_operation

logger = logging.getLogger(__name__)


@register_strategy("ai_active")
class AISelectionStrategy(BaseStrategy, AIStrategyMixin):
    required_context_keys: tuple[str, ...] = ("screening_data",)
    required_tables: tuple[str, ...] = ("daily_quotes", "daily_indicators")

    @property
    def required_history_days(self):
        return ConfigHandler.get_init_history_years() * 250

    def __init__(self):
        super().__init__("strategy_ai_active_name", "strategy_ai_active_desc")

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE)
    @require_quality(QualityTier.SILVER)
    async def filter(self, context: StrategyContext):
        if context is None:
            return pd.DataFrame()

        # D04-09 / R21: 入口统一初始化执行上下文通道（与 PolarsBaseStrategy / NorthboundFlowStrategy
        # 同源）。干净运行（确实无告警）时上层必须读到 []（=「已记录且无告警」）而非缺失的
        # None——后者落库为 SQL NULL，历史回看被渲染成「未记录执行上下文」，把「确实无告警」
        # 伪装成「未记录」；同时避免复用同一 context 运行多个策略时残留上一策略的原因与告警。
        context["_empty_reason"] = "no_match"
        context["warnings"] = []

        dep_result = self.check_dependencies(context)
        # unready 路径也必须留下依赖状态证据（含 missing_keys），否则无法归因空结果。
        context["_dependency_status"] = dep_result
        if dep_result["status"] == "unready":
            logger.warning(
                "[Strategy] %s: dependencies unready, missing_keys=%s, missing_tables=%s",
                self.name,
                dep_result["missing_keys"],
                dep_result["missing_tables"],
            )
            return pd.DataFrame()

        # Support both keys (test uses screening_data, legacy uses data)
        df = context.get("screening_data")
        if df is None:
            df = context.get("data")

        # Task 3.4: AI 不可用行为统一 — 不再 raise ValueError.
        # 改由 run_ai_analysis (ai_mixin) 统一处理 is_cloud_available() 检查,
        # 返回量化初筛结果 + on_progress 提示 "ai_not_configured".
        if df is None or df.empty:
            logger.warning("[AIStrategy] No data provided in context")
            return pd.DataFrame()

        # D3-03: 与 PolarsBaseStrategy._apply_exclude_st 同源，补策略层 ST 排除——此前
        # ai_active 仅排除退市整理期，回测/独立调用（data_provider 仅按 is_tradable 过滤）
        # 下 exclude_st 在策略层失效。顺序与 Polars 基类一致（先 ST 后退市）；无 is_st 列
        # 时原样返回（向后兼容）；NULL 未知保留不排除（R21）。排除数经既有 warnings 通道上报。
        df, excluded_st = filter_exclude_st(df, context)
        if excluded_st:
            context.setdefault("warnings", []).append(Message("strategy_excluded_st", {"count": excluded_st}))

        # G2（review09-24-dim01-major01 复核）: ai_active 继承 BaseStrategy、不走 Polars 基类，
        # 此前 filter() 未接线退市整理期排除——回测路径（data_provider 仅按 is_tradable 过滤）
        # 会把「XX退」纳入候选，与实盘（data_processor 已按同名派生列过滤）及策略层修复声明
        # 「策略层排除」口径分裂。此处复用与 OversoldStrategy / PolarsBaseStrategy 同源的
        # filter_exclude_delisting：无条件排除（可推荐性是正确性问题，无 UI 开关）；无
        # is_delisting 列（旧数据源/测试构造）时原样返回（向后兼容）；实盘侧该列已全为 False
        # 故幂等；排除数经既有 D3-4 warnings 通道上报（不静默过滤）。
        df, _ = filter_exclude_delisting(df, context)

        # --- Step 1: Pre-Filter (The Sieve) ---
        # Rule: Profitable (PE>0), Active (Turnover > min)
        # DAT-01: 存活（Listed）过滤由 DAO 的 PIT 条件承担（as_of 时点判定），
        # 此处不再按当前 list_status 过滤，否则回测场景会把「已退市但 as_of 时仍存活」
        # 的股票二次滤除，重新引入生存者偏差。
        min_turnover = ConfigHandler.get_strategy_min_turnover()

        mask = (df["pe_ttm"] > 0) & (df["turnover_rate"] > min_turnover)
        candidates = df[mask].copy()

        # Sort by turnover_rate desc (Most active), cap at limit
        # MAJOR-04: 现读配置而非实例缓存——策略实例由 StrategyManager 单例长期持有，
        # __init__ 快照会让设置页改动「不重启不生效」（与 ai_mixin.run_ai_analysis 现读一致）。
        limit = ConfigHandler.get_ai_max_candidates()
        candidates = candidates.sort_values(by="turnover_rate", ascending=False).head(  # type: ignore[call-arg]
            limit,
        )

        if candidates.empty:
            return pd.DataFrame()

        # --- Step 2: AI Analysis via Mixin (with full data enrichment) ---
        return await self.run_ai_analysis(candidates, context)  # type: ignore[arg-type]

    def get_ai_context(self, row: dict) -> str:
        # NOTE: AI prompts are intentionally in Chinese (A-share analysis context).
        # Do NOT internationalize these strings — they are LLM prompts, not UI text.
        """Strategy-specific context: explain WHY this stock was selected."""
        turnover = row.get("turnover_rate", "N/A")
        pe = row.get("pe_ttm", "N/A")
        pct_chg = row.get("pct_chg", "N/A")
        return f"该股票由 AI 主动策略筛选：换手率={turnover}%（高活跃度），PE(TTM)={pe}（盈利），日涨跌幅={pct_chg}%"
