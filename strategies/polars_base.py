import logging
from abc import abstractmethod
from dataclasses import replace

import pandas as pd
import polars as pl

from core.errors import StrategyParamError
from core.i18n import Message
from data.persistence.quality_gate import QualityGateError, QualityTier, require_quality
from strategies.attribution import (
    ATTRIBUTION_COLUMN,
    FilterCondition,
    attribution_to_json,
    condition_to_expr,
)
from strategies.ai_mixin import AIStrategyMixin
from strategies.base_strategy import BaseStrategy
from strategies.utils import StrategyContext
from utils.sanitizers import DataSanitizer
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)

# DS-04: 基本面策略「数据缺失」守卫阈值。与 data/constants.py 的
# TIER_FUNDAMENTAL_LOW_THRESHOLD（0.3）同源，两处判定同一质量底线。
# 因 R1（strategies 不得 import data 层）复制本常量，修改须两侧同步。
FUNDAMENTAL_MIN_COVERAGE = 0.3
# 财报关键列（经 LEFT JOIN 后仍可能全 NULL）：任一列非空即计该行有财务数据。
_FUNDAMENTAL_KEY_COLS = ("roe", "or_yoy", "netprofit_yoy", "debt_to_assets")


class PolarsBaseStrategy(BaseStrategy, AIStrategyMixin):
    """
    Base class for strategies that use Polars for efficient filtering.
    Handles the boilerplate of:
    1. Input validation (DataFrame empty check)
    2. Conversion to LazyFrame
    3. Error handling
    4. Collecting back to Pandas
    5. Phase 2: AI analysis (via AIStrategyMixin) — graceful degradation when AI is not configured

    Subclasses can override `required_quality_tier` to raise the data quality bar.
    Default is SILVER (continuity check). Strategies that only need data availability
    (e.g. snapshot-based filters) can set BRONZE, but will receive a runtime warning.

    Subclasses can set `enable_ai_analysis = False` (inherited from AIStrategyMixin)
    to skip Phase 2 AI analysis entirely.

    AI Context Design:
    - Subclasses MUST override `get_ai_context(row)` to inject strategy-specific context.
    - Subclasses MAY register custom context builders via `register_context_builder()`
      in __init__ for richer AI prompts (see OversoldStrategy for reference).
    - Subclasses MAY override `_prefetch_strategy_specific()` for batch data pre-fetching.
    - Subclasses MAY override `_sort_for_ai()` to customize pre-AI sort order.
    - Strategies without custom context builders will use the base AI context from
      AIStrategyMixin (history, tech indicators, news, capital flow, financials).
    """

    required_quality_tier: QualityTier = QualityTier.SILVER
    requires_fundamental_coverage: bool = False
    required_context_keys: tuple[str, ...] = ("screening_data",)
    required_tables: tuple[str, ...] = ("daily_quotes",)

    # SC-01: 是否排除 ST/*ST 风险警示股（基类统一过滤，根因优先于症状）。
    # A 股量化的行业默认；专门研究 ST 股特征的策略可覆盖为 False。
    # context["exclude_st"] 可运行时覆盖（UI 开关），缺省回退本类属性。
    exclude_st: bool = True

    @require_quality(from_attr="required_quality_tier")
    async def filter(self, context: StrategyContext):
        if self.required_quality_tier == QualityTier.BRONZE:
            logger.warning(
                "[Strategy] %s: running on BRONZE-tier data (lowest quality). "
                "This strategy only checks data availability, not historical continuity. "
                "Consider upgrading to SILVER if you need MA/RSI or other technical indicators.",
                self.name,
            )

        # DS-04: 空结果原因通道（区分「无符合条件」与「数据缺失」）。
        # 默认 no_match；基本面覆盖率守卫拦截时改为 fundamental_data_missing，
        # VM 据此决定空态文案（不显示「无匹配可调条件」的误导提示）。
        # 每次 filter 开头重置，避免同一 context 跨策略残留上一策略的原因。
        context["_empty_reason"] = "no_match"

        dep_result = self.check_dependencies(context)
        if dep_result["status"] == "unready":
            logger.warning(
                "[Strategy] %s: dependencies unready, missing_keys=%s, missing_tables=%s",
                self.name,
                dep_result["missing_keys"],
                dep_result["missing_tables"],
            )
            context["_dependency_status"] = dep_result
            return pd.DataFrame()
        elif dep_result["status"] == "degraded":
            logger.info("[Strategy] %s: running in degraded mode, empty_keys=%s", self.name, dep_result["empty_keys"])
            context["_dependency_status"] = dep_result

        return await self._run_polars_filter(context)

    async def _run_polars_filter(self, context: StrategyContext) -> pd.DataFrame:
        """D04-08：依赖检查之后的筛选核心（无质量门控装饰器、不重复依赖检查）。

        ``filter`` 的装饰器与 BRONZE 告警保留在外层；覆写 ``filter`` 的子类在完成
        自有前置门控（含 ``check_dependencies``）后应直接调用本方法，而不是
        ``await super().filter(context)``——后者会二次触发 ``@require_quality``
        门控与 ``check_dependencies``，并在门控之后再次清空 ``warnings`` 通道。

        调用契约：进入前 ``_empty_reason`` 已重置、依赖检查已通过（unready 已早退），
        且 ``_dependency_status`` 已由调用方按需写入。
        """
        if self.requires_fundamental_coverage:
            df = context.get("fundamental_screening_data")
            if df is None or df.empty:
                # DS-04: 真·缺失/空表。check_dependencies 已把 None 判 unready 早退，
                # 此分支兜底 degraded（空表）路径；对用户可见地标记数据缺失原因。
                context["_empty_reason"] = "fundamental_data_missing"
                logger.warning(
                    "[Strategy] %s: fundamental_screening_data unavailable, cannot execute fundamental strategy without it",
                    self.name,
                )
                return pd.DataFrame()
            # DS-04: 行数守卫失效的根因——fundamental_screening_data 以 stock_basic 为基表、
            # 财报 LEFT JOIN，故财报表为空时仍有 ~5400 行全 NULL 行，df.empty=False。
            # 改判关键财报列的有效覆盖率：任一关键列非空的行占比 < FUNDAMENTAL_MIN_COVERAGE
            # ⇒ 实际无财务数据 ⇒ 「数据缺失」警告 + 空返回（R21：不把无数据伪装成无结果）。
            # 显式赋新 list（而非 append/残留复用），保证每次 filter 的警告通道独立，
            # 不混入同 context 前序策略执行残留。
            key_cols = [c for c in _FUNDAMENTAL_KEY_COLS if c in df.columns]
            coverage = float(df[key_cols].notna().any(axis=1).mean()) if key_cols else 0.0
            if coverage < FUNDAMENTAL_MIN_COVERAGE:
                context["_empty_reason"] = "fundamental_data_missing"
                context["warnings"] = [Message("strategy_fundamental_data_missing", {"coverage": round(coverage, 3)})]
                logger.warning(
                    "[Strategy] %s: fundamental data coverage %.3f below minimum %.3f, refusing to run",
                    self.name,
                    coverage,
                    FUNDAMENTAL_MIN_COVERAGE,
                )
                return pd.DataFrame()
        else:
            df = context.get("screening_data")
        if df is None:
            df = context.get("data")

        if df is None or df.empty:
            return pd.DataFrame()

        try:
            # D3-4: 每次策略执行从空通道开始，避免同一 context 跨运行/跨策略残留旧警告。
            # _filter_logic 在线程池线程内仅对 list append（GIL 原子），run_async 等待
            # 完成后主协程再读取，无并发写读竞态。
            context["warnings"] = []

            # Offload CPU-intensive from_pandas, _filter_logic graph building, collect, and conversion to thread pool
            # to avoid blocking the Flet event loop during full-market screening.
            # Thread-safety: df and context are not mutated concurrently during filter() execution.
            def _convert_and_filter(df_in, ctx):
                lf = pl.from_pandas(df_in).lazy()
                lf = self._apply_exclude_st(lf, ctx)
                lf = self._apply_exclude_delisting(lf, ctx)
                # CRIT-01: 派生列注入（默认 no-op）。须在 base_lf 定稿前执行，
                # 使注入列对 _filter_logic 与空集诊断（在 base_lf 上回溯）同列可求值。
                lf = self._preprocess_lf(lf, ctx)
                base_lf = lf
                result_lf = self._filter_logic(lf, ctx)
                result_df = result_lf.collect().to_pandas()
                # SC-07: 空集归因——参数条件把候选池砍到 0 时，逐条件回溯找出
                # 元凶并写入 warnings（用户据此知道该调参数而非市场无股）。
                if result_df.empty:
                    self._diagnose_empty(base_lf, result_lf, ctx)
                return result_df

            candidates_df = await ThreadPoolManager().run_async(
                TaskType.CPU,
                lambda: _convert_and_filter(df, context),
            )
        except QualityGateError:
            raise
        except StrategyParamError:
            raise
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出策略过滤异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.error("[Strategy] %s failed: %s", self.name, e, exc_info=True)
            raise RuntimeError(f"Strategy {self.name} execution failed: {DataSanitizer.sanitize_error(e)}") from e

        if candidates_df is None or candidates_df.empty:
            return pd.DataFrame()

        # UX-04: 归因在 AI 分支 (排序/截断) 之前生成，rank.total = AI 截断前真实候选池
        # (一次检视 Major#1: 排名语义不因 ai_mixin 的 head(cap) 失真)。早退路径同样生成。
        if self.attribution_enabled:
            total = len(candidates_df)
            candidates_df = await ThreadPoolManager().run_async(
                TaskType.CPU,
                lambda: _build_attributions(self, candidates_df, total, context),
            )

        if not self.enable_ai_analysis:
            # SC-02: 类级关闭 AI 属"AI 有效不运行"，向 warnings 声明风险检查缺失。
            # type: ignore[arg-type]  # StrategyContext→dict 不兼容，同下方 run_ai_analysis 既有模式
            self._note_ai_risk_check_skipped(context)  # type: ignore[arg-type]
            return candidates_df

        candidates_df = self._sort_for_ai(candidates_df)

        return await self.run_ai_analysis(candidates_df, context)  # type: ignore[arg-type]

    def _apply_exclude_st(self, lf: pl.LazyFrame, ctx: StrategyContext) -> pl.LazyFrame:
        """SC-01: 基类统一排除 ST/*ST 风险警示股。

        在 ``_filter_logic`` 之前施加（根因优先于症状，避免每个策略各加一次）。
        - ``ctx["exclude_st"]`` 运行时覆盖（UI 开关），缺省回退类属性 ``exclude_st``；
        - 无 ``is_st`` 列（如测试构造数据/未升级数据源）时跳过，保持向后兼容；
        - 排除数量经既有 D3-4 warnings 通道透传（「已排除 N 只风险警示股」），
          避免变成一次静默过滤（SC-01 报告建议 3）。
        在线程池线程内执行：仅对 ctx list append（GIL 原子），主协程 await 完成后读取，无竞态。
        """
        exclude = ctx.get("exclude_st", self.exclude_st)
        if not exclude or "is_st" not in lf.collect_schema().names():
            return lf
        # D12-002 dtype 健壮性：is_st 三态（TRUE/FALSE/NULL）。全 NULL 的 object 列经
        # pl.from_pandas 会被推断为 String（pandas object 列无原型时缺失 dtype 信息），
        # 直接作谓词会抛 "filter predicate must be of type Boolean, got String"，而
        # polars 不支持 String→Boolean cast。生产数据中非 Boolean 的 is_st 只可能是
        # 全 NULL（未知）——按「无任何已知 ST 行」处理：跳过排除（NULL=不排除、不计数，
        # 语义与下方 NULL 行一致）。
        if lf.collect_schema()["is_st"] != pl.Boolean:
            return lf
        st_flag = pl.col("is_st")
        # NULL is_st 为**未知**（D12-002：name-history 无 as-of 覆盖，或 name 可空），不得当作
        # 「非 ST」宣称已判定，也不得当作 ST：不排除且不计数，避免 NULL 行被 ~pl.col() 过滤掉
        # 造成静默漏股。历史回放中该未知由回测结果 st_asof_approximation 显式声明（R24）；
        # 实盘 as_of=当前快照，DataProcessor 已用当前名称补齐 is_st，不产生 NULL。
        excluded = lf.filter(st_flag.is_not_null() & st_flag).select(pl.len()).collect().item()
        if excluded:
            ctx.setdefault("warnings", []).append(Message("strategy_excluded_st", {"count": excluded}))
        return lf.filter(st_flag.fill_null(False).not_())

    def _apply_exclude_delisting(self, lf: pl.LazyFrame, ctx: StrategyContext) -> pl.LazyFrame:
        """F1（review09-24-dim01-major01）: 基类统一排除退市整理期股票（「XX退」）。

        在 ``_apply_exclude_st`` 之后、``_filter_logic`` 之前施加。退市可推荐性是
        正确性问题而非用户偏好，故**无条件排除**（不设 ctx 开关，区别于可选的
        ``exclude_st``）。回测侧 ``data_provider`` 仅按 ``is_tradable`` 过滤、无对等
        兜底，此前会选中「XX退」股，与实盘（data_processor 已按同名派生列过滤）口径
        分裂；本方法同时覆盖实盘与回测，且对实盘幂等。
        - 无 ``is_delisting`` 列（旧数据源/测试构造）时跳过，保持向后兼容；
        - NULL 按「非退市」处理：不排除且不计数，避免 NULL 行被 ``~pl.col()``
          过滤掉造成静默漏股；
        - 排除数量经既有 D3-4 warnings 通道透传，避免变成一次静默过滤。
        在线程池线程内执行：仅对 ctx list append（GIL 原子），主协程 await 完成后读取，无竞态。
        """
        if "is_delisting" not in lf.collect_schema().names():
            return lf
        # 与 _apply_exclude_st 同源的 dtype 健壮性：is_delisting 三态，全 NULL object 列
        # 经 pl.from_pandas 会被推断为 String，直接作谓词会崩溃且 polars 不支持
        # String→Boolean cast——非 Boolean 即视为全部未知，跳过排除（NULL=不排除）。
        if lf.collect_schema()["is_delisting"] != pl.Boolean:
            return lf
        delisting_flag = pl.col("is_delisting")
        excluded = lf.filter(delisting_flag.is_not_null() & delisting_flag).select(pl.len()).collect().item()
        if excluded:
            ctx.setdefault("warnings", []).append(Message("strategy_excluded_delisting", {"count": excluded}))
        return lf.filter(delisting_flag.fill_null(False).not_())

    def _preprocess_lf(self, lf: pl.LazyFrame, context: StrategyContext) -> pl.LazyFrame:
        """可选钩子：过滤前注入派生列（默认 no-op，CRIT-01）。

        在 ``_apply_exclude_st`` 之后、``base_lf`` 定稿前调用，注入的派生列
        对 ``_filter_logic`` 与 SC-07 空集诊断（在 base_lf 上逐条件回溯）同时可见。
        重写者须保证 ``declared_conditions`` 声明条件与实际过滤条件同列同义，
        否则诊断会因列缺失静默跳过或误报。
        """
        return lf

    @abstractmethod
    def _filter_logic(self, lf: pl.LazyFrame, context: StrategyContext) -> pl.LazyFrame:
        """
        Implement the specific filtering logic here.
        :param lf: Input LazyFrame containing merged data
        :param context: StrategyContext dict (see strategies.utils.StrategyContext)
        :return: Filtered/Sorted LazyFrame
        """
        pass

    def declared_conditions(self, context: StrategyContext) -> tuple[FilterCondition, ...]:
        """SC-07: 声明全部筛选条件（供空集归因逐条件回溯）。

        默认空元组：未覆写的策略不启用空集诊断（不破坏既有空集行为）。
        ``_filter_logic`` 实际执行的硬条件（drop_nulls 等）无法用
        FilterCondition 表达，需在子类覆写时按需包含可诊断的参数条件。
        """
        return ()

    def _diagnose_empty_batch(
        self, base_lf: pl.LazyFrame, result_lf: pl.LazyFrame, context: StrategyContext
    ) -> list[Message]:
        """SC-07: 空集时逐条件回溯，找出把候选池砍到 0 的条件（原检视报告建议②）。

        复用 ``declared_conditions`` 声明的 FilterCondition（含 column/阈值），
        在基础 lf 上逐条施加 filter 统计通过数；通过数为 0 的条件即为空集元凶。
        R19 配套：仅当 attribution_enabled 且声明了条件时才参与诊断，避免误报。
        """
        messages: list[Message] = []
        if not self.attribution_enabled:
            return messages
        total = base_lf.select(pl.len()).collect().item()
        for cond in self.declared_conditions(context):
            try:
                n_pass = base_lf.filter(condition_to_expr(cond)).select(pl.len()).collect().item()
            except Exception:
                # 条件字段缺失（如测试数据降级）不应中断诊断
                n_pass = total
            if n_pass == 0:
                threshold_text = (
                    f"{cond.threshold[0]}~{cond.threshold[1]}"
                    if isinstance(cond.threshold, tuple)
                    else str(cond.threshold)
                )
                messages.append(
                    Message(
                        "strategy_condition_excludes_all",
                        {"column": cond.column, "threshold": threshold_text, "total": total},
                    )
                )
                break  # 只报告第一个砍到 0 的条件，避免刷屏
        return messages

    def _diagnose_empty(self, base_lf: pl.LazyFrame, result_lf: pl.LazyFrame, context: StrategyContext) -> None:
        """SC-07 入口：在线程池内调用（R16），将空集归因消息写入 context warnings。"""
        msgs = self._diagnose_empty_batch(base_lf, result_lf, context)
        if msgs:
            warnings = context.setdefault("warnings", [])
            warnings.extend(msgs)


def _build_attributions(strategy, df: pd.DataFrame, total: int, context: StrategyContext) -> pd.DataFrame:
    """为每个筛选行构建归因并写入 ``ATTRIBUTION_COLUMN`` 列 (UX-04).

    在线程池 (``TaskType.CPU``) 内执行, 不阻塞 Flet 事件循环 (R16)。

    ``rank.position`` = 该行在候选池 (``_filter_logic`` 输出序, 即 AI 截断前展示序) 中的
    1-based 序位, 直接取行序; base **不再**按 ``rank.field`` 二次重排——序位权威来源是策略
    自身的排序 (检视 MINOR-01: 策略用复合排序键, 如 ``growth_quality_doubt`` 置后 + ``roe``
    降序时, 按单键重排会让归因排名与列表序位对不上)。``rank.field`` / ``ascending`` 仅声明
    主排序依据供展示, ``rank.total`` = AI 截断前候选池总数 (一次检视 Major#1)。
    """
    rows = df.to_dict("records")
    built: list = [strategy.build_attribution(r, total, context) for r in rows]

    # 序位即候选池行序 (1-based); 无归因/无排名的行保持原样。冻结构用 replace 重建。
    for pos, attr in enumerate(built, start=1):
        if attr is None or attr.rank is None:
            continue
        built[pos - 1] = replace(attr, rank=replace(attr.rank, position=pos, total=total))

    df[ATTRIBUTION_COLUMN] = [attribution_to_json(a) for a in built]
    return df
