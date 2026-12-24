"""
AIStrategyMixin — Universal AI Analysis Engine

Any strategy that inherits this Mixin gains Level-2 AI analysis capability.
The strategy only needs to:
  1. Call `self.run_ai_analysis(candidates_df, context)` after its math filtering.
  2. Override `get_ai_context(row)` to inject strategy-specific context into the AI prompt.
  3. (Optional) Register custom context builders via `register_context_builder()`.

The Mixin handles:
  - Sequential analysis with streaming output support
  - Progress callbacks and streaming results to UI
  - Graceful degradation when AI is not configured
  - Cancellation detection
  - Candidate count capping (cost control)
  - Pluggable context builder mechanism for strategy-specific enhancements
"""

import asyncio
import logging
import sys
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
from cachetools import TTLCache

import numpy as np
import pandas as pd

from core.i18n import I18n, Message
from core.model_management_types import StockAgentBatchIdentity, StockAgentCall, new_stock_agent_batch
from data.external.news_fetcher import NewsFetcher
from services.ai_service import AIService
from strategies.ai_context import (
    ContextBuilder,
    PreFetchedContext,
    _build_auxiliary_data_text,
    _build_capital_flow_text,
    _build_financials_text,
    _build_history_text,
    _build_macro_context,
    _build_multi_period_financials,
    _compute_technical_structure,
)
from utils.async_utils import gather_for_shutdown_cleanup, gather_return_exceptions_propagating_cancel
from utils.config_handler import ConfigHandler
from utils.egress_ack import collect_cloud_ack_providers
from utils.error_classifier import classify_severity, log_classified
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.qfq import qfq_ratio_series, qfq_series_status
from utils.sanitizers import DataSanitizer
from utils.technical_analysis import TechnicalAnalysis
from utils.time_utils import get_now, to_yyyymmdd_str

if TYPE_CHECKING:
    from services.ai_service.scenario_dispatch import ScenarioDispatch

logger = logging.getLogger(__name__)

# D3-07（R24）：学习样本 T+5 成熟性的交易日口径。样本 T 的第 5 个后续交易日收盘须严格
# 早于决策日；120 自然日回溯窗口足以覆盖 6 个前置交易日（含春节等长假）。
_LEARNING_MATURITY_TRADE_DAYS = 5
_LEARNING_CALENDAR_LOOKBACK_DAYS = 120


def _dataframe_sizeof(value: Any) -> int:
    """
    计算放入 TTLCache 的对象的内存字节数。
    对 DataFrame 使用 memory_usage(deep=True).sum()，非 DataFrame 使用 sys.getsizeof。
    最小返回 1，防止 0 大小导致 cachetools 内部除零或状态异常。
    """
    if isinstance(value, pd.DataFrame):
        try:
            return max(1, int(value.memory_usage(deep=True).sum()))
        except Exception:
            return max(1, sys.getsizeof(value, 1024))
    return max(1, sys.getsizeof(value, 1024))


@dataclass
class BatchRunState:
    """单次 ``run_ai_analysis`` 批次的运行态（D04-11）。

    策略单例被 UI 选股 / 单股重试 / 回测 / 定时任务共享，批次态若直接挂实例会被
    后一批次覆盖（``retry_single`` 串用其它批次的 prefetched / as_of）。按
    ``batch_id``（= 批次 ``operation_id``）隔离存储后，重试经 context 的
    ``_ai_operation_id`` 命中所属批次；无身份时回退到最新批次。
    """

    batch_id: str
    candidates_df: pd.DataFrame | None = None
    prefetched: PreFetchedContext | None = None
    data_processor: object | None = None
    stock_agent_batch: StockAgentBatchIdentity | None = None
    unpriced_acknowledged: bool = False


def _build_egress_prompt_preview(
    candidates_df: pd.DataFrame | None,
    context: dict,
    *,
    providers: list[str] | None = None,
) -> str:
    """SEC-01 gap3: 构造「真实 prompt 预览」用于外发确认对话框。

    gating 点早于逐股完整预取，故此处用候选集第一股的现有字段（已在筛选结果中）
    组装一份结构化的预览文本：展示将发送给云端 LLM 的数据类别与首股样例，
    而非逐股完整 prompt。经 DataSanitizer 脱敏后返回。

    对话框侧会额外标注「示例预览，实际发送内容可能略有差异」，向用户诚实披露预览
    与最终一致性的边界（SEC-01 gap3 方案结论）。

    ``providers`` 非空时，在预览头部追加确认对象（主 + failover 云端 provider 集合），
    让用户确认时知道数据实际可能发往的每个云端供应商（SEC-01 复核修复：failover
    授权对象漂移的可视化披露）。
    """
    if candidates_df is None or candidates_df.empty:
        return ""

    first = candidates_df.iloc[0]
    sample = _safe_preview_field(first)

    # 数据类别摘要（V1 范围：股票基本信息、行情、财务指标、公开新闻摘要）
    # 文案经 I18n.get 取 key，locale 已收录中/英；不经 default 提供 CJK 回退（i18n 门禁）。
    sections = []
    if providers:
        sections.append(I18n.get("ai_egress_preview_providers", providers=", ".join(providers)))
    sections += [
        I18n.get("ai_egress_preview_header"),
        "- " + I18n.get("ai_egress_preview_stock"),
        "- " + I18n.get("ai_egress_preview_news"),
        "",
        sample,
    ]
    return "\n".join(sections)


def _safe_preview_field(row: pd.Series) -> str:
    """提取首股样例为可读文本（脱敏，字段缺失容错）。"""
    try:
        name = row.get("name", row.get("ts_code", ""))
        ts = row.get("ts_code", "")
        close = row.get("close")
        pct = row.get("pct_chg")
        parts = [str(name), str(ts)]
        if close is not None:
            parts.append(f"close={DataSanitizer.sanitize_error(str(close))}")
        if pct is not None:
            parts.append(f"pct_chg={DataSanitizer.sanitize_error(str(pct))}")
        return " | ".join(DataSanitizer.sanitize_error(p) for p in parts)
    except Exception:
        return ""


class AIStrategyMixin:
    """
    Mixin class providing sequential AI analysis capability to any strategy.

    Usage:
        class OversoldStrategy(BaseStrategy, AIStrategyMixin):
            def __init__(self):
                super().__init__()
                # Register custom context builders
                self.register_context_builder("turnover", self._build_turnover_context)
                self.register_context_builder("sector", self._build_sector_context)

            async def filter(self, context):
                candidates = ... # Math filtering
                return await self.run_ai_analysis(candidates, context)

            def get_ai_context(self, row: dict) -> str:
                return f"RSI({row.get('_rsi_period', 14)})={row.get('rsi_14', 'N/A')} — oversold candidate"

    Attributes:
        enable_ai_analysis: Class-level flag; set False to skip Phase 2 AI analysis.
        _context_builders: Dict of registered context builder functions.
            Key: context block name (e.g., "turnover", "sector")
            Value: Callable[[row: dict, prefetched: PreFetchedContext], tuple[str, bool]]
                where the bool is `is_valid` (True = inject block, False = skip).
    """

    enable_ai_analysis: bool = True

    # SC-02: get_ai_context 承载了定性风险检查职责（如假高息/护城河/资金链判定）
    # 的策略应置 True。AI 实际不运行时（enable_ai_analysis=False / AI 未配置 /
    # 回测 disable_ai），经 _note_ai_risk_check_skipped 向 context["warnings"]
    # 写入降级声明，避免"风险检查缺失"被静默吞掉。
    ai_risk_check_in_prompt: bool = False

    _HISTORY_CACHE_MAX = 4
    _HISTORY_CACHE_MAX_BYTES = 128 * 1024 * 1024  # 128MB
    _HISTORY_CACHE_TTL = 120

    # D04-11: 按 batch_id 隔离的批次运行态上限（有界 OrderedDict，超出淘汰最旧批次，
    # 避免长进程内批次态无界增长）；重试命中的批次若已被淘汰则安全失败，不串用其它批次。
    _BATCH_STATE_MAX = 4

    # AI-01: 预算护栏「不可计价调用」保守提示的**本次运行**一次性确认标记。
    # 本次运行内用户确认后置 True，同批次的后续批次/重试不再重复弹提示；
    # 每次 run_ai_analysis 开启新运行时重置为 False（review09-24 维度04 MINOR-02），
    # 使确认有效期止于本次运行而非整个进程——避免「一次点击确认后本进程内
    # 不可计价调用始终不受预算护栏约束、花费无上限」。
    # D04-11: 权威值在 ``BatchRunState.unpriced_acknowledged``（按批次隔离）；本属性
    # 仅作为「最新批次」镜像与无批次态时的兼容回退（测试/旧调用语义）。
    _ai_unpriced_acknowledged = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._context_builders: dict[str, ContextBuilder] = {}
        self._history_cache: TTLCache = TTLCache(
            maxsize=self._HISTORY_CACHE_MAX_BYTES,
            ttl=self._HISTORY_CACHE_TTL,
            getsizeof=_dataframe_sizeof,
        )
        # UX-2.3: 供 retry_single 复用（_last_prefetched 避免重新预取 news）。
        # D04-11: 批次态按 batch_id 隔离存放，latest 仅作为无批次身份时的默认回退。
        self._batch_states: OrderedDict[str, BatchRunState] = OrderedDict()
        self._latest_batch_id: str | None = None

    # --- D04-11: 批次运行态隔离（并发/交错批次互不覆盖） ---

    def _batch_states_map(self) -> OrderedDict[str, BatchRunState]:
        """惰性取得批次态表（兼容未执行 ``__init__`` 的构造路径，如测试 ``__new__``）。"""
        states = self.__dict__.get("_batch_states")
        if states is None:
            states = OrderedDict()
            self.__dict__["_batch_states"] = states
        return states

    def _latest_batch_state(self) -> BatchRunState | None:
        latest_id = self.__dict__.get("_latest_batch_id")
        if latest_id is None:
            return None
        return self._batch_states_map().get(latest_id)

    def _remember_batch_state(self, state: BatchRunState) -> None:
        """登记批次态并设为本轮最新；超出上限淘汰最旧批次（释放引用）。"""
        states = self._batch_states_map()
        states[state.batch_id] = state
        states.move_to_end(state.batch_id)
        while len(states) > self._BATCH_STATE_MAX:
            states.popitem(last=False)
        self.__dict__["_latest_batch_id"] = state.batch_id

    def _ensure_latest_batch_state(self) -> BatchRunState:
        """无批次态时惰性创建（兼容直接写 ``_last_*`` 属性的旧调用/测试）。"""
        state = self._latest_batch_state()
        if state is not None:
            return state
        state = BatchRunState(batch_id=f"local-{id(self):x}")
        self._remember_batch_state(state)
        return state

    def _resolve_batch_state(self, context: dict | None = None) -> BatchRunState | None:
        """按 context 的批次身份定位运行态；显式身份未命中时返回 None（不串用其它批次）。

        无 ``_ai_operation_id``（旧调用/直接注入缓存）时回退到最新批次。
        """
        batch_id = (context or {}).get("_ai_operation_id")
        if batch_id:
            return self._batch_states_map().get(str(batch_id))
        return self._latest_batch_state()

    @property
    def _last_candidates_df(self) -> pd.DataFrame | None:
        state = self._latest_batch_state()
        return state.candidates_df if state is not None else None

    @_last_candidates_df.setter
    def _last_candidates_df(self, value: pd.DataFrame | None) -> None:
        self._ensure_latest_batch_state().candidates_df = value

    @property
    def _last_prefetched(self) -> PreFetchedContext | None:
        state = self._latest_batch_state()
        return state.prefetched if state is not None else None

    @_last_prefetched.setter
    def _last_prefetched(self, value: PreFetchedContext | None) -> None:
        self._ensure_latest_batch_state().prefetched = value

    @property
    def _last_dp(self) -> object | None:
        state = self._latest_batch_state()
        return state.data_processor if state is not None else None

    @_last_dp.setter
    def _last_dp(self, value: object | None) -> None:
        self._ensure_latest_batch_state().data_processor = value

    # F34/AC23：本批次预存的稳定调用身份（重试经 new_turn 关联原批次/原股）
    @property
    def _last_stock_agent_batch(self) -> StockAgentBatchIdentity | None:
        state = self._latest_batch_state()
        return state.stock_agent_batch if state is not None else None

    @_last_stock_agent_batch.setter
    def _last_stock_agent_batch(self, value: StockAgentBatchIdentity | None) -> None:
        self._ensure_latest_batch_state().stock_agent_batch = value

    def register_context_builder(self, name: str, builder: ContextBuilder) -> None:
        """
        Register a custom context builder for this strategy.

        Args:
            name: Context block name (e.g., "turnover", "sector", "market")
            builder: Function(row: dict, prefetched: PreFetchedContext) -> tuple[str, bool]
                Returns (text, is_valid); block is injected only when is_valid is True.
        """
        self._context_builders[name] = builder
        logger.debug("[AIStrategyMixin] Registered context builder: %s", name)

    @staticmethod
    def _resolve_ui_prompt_override(context: dict) -> str | None:
        """读取并校验 UI 实时 prompt override（批量与单股重试共用，保证同口径）。

        处理用户点击运行但 Flet textarea 未失焦的场景：读取 ``params.ai_system_prompt``，
        经 ``prompt_guard.validate_prompt`` 校验失败时拒绝并回退 None（R21：拒绝时记录
        警告日志，不静默使用无效 override）；校验通过经 ``sanitize_prompt`` 清洗后返回。
        """
        ui_prompt_override = context.get("params", {}).get("ai_system_prompt", None)
        if not ui_prompt_override:
            return None
        from utils.prompt_guard import validate_prompt, sanitize_prompt

        is_valid, warning = validate_prompt(ui_prompt_override)
        if not is_valid:
            logger.warning("[AIStrategyMixin] User prompt override rejected: %s", warning)
            return None
        return sanitize_prompt(ui_prompt_override)

    def _note_ai_risk_check_skipped(self, context: dict) -> None:
        """SC-02: AI 实际不运行时声明能力边界（复用 D3-4 warnings 通道）。

        仅对 ``ai_risk_check_in_prompt=True``（get_ai_context 承载风险检查职责）的
        策略生效；其余策略为 no-op。warnings 缺失时静默跳过（调用方未初始化通道）。
        """
        if not self.ai_risk_check_in_prompt:
            return
        warnings = context.get("warnings")
        if warnings is not None:
            warnings.append(Message("strategy_ai_risk_check_skipped"))

    def _sort_for_ai(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Preserve the strategy's business sort order for AI analysis truncation.
        D2-M2: previously the default sorted by market cap / volume (descending),
        injecting a large-cap preference into every AI strategy regardless of the
        strategy's own ranking. Now the default keeps the input order so truncation
        honors the strategic ranking produced by ``_filter_logic``.

        Subclasses should override if a custom order better matches the strategy
        intent (e.g. OversoldStrategy sorts by RSI ascending).
        """
        if df.empty:
            return df
        logger.debug(
            "[%s] Using default (business) order for AI analysis (%d candidates)",
            self.__class__.__name__,
            len(df),
        )
        return df.reset_index(drop=True)

    def get_context_blocks(self) -> list[str]:
        """Get list of context block names to build for this strategy."""
        return list(self._context_builders.keys())

    def should_include_global_context(self) -> bool:
        """Whether this strategy should inject shared market/global context."""
        return True

    def should_include_learning_context(self) -> bool:
        """Whether this strategy should inject cross-run historical learning context."""
        return True

    async def _prefetch_strategy_specific(
        self, candidates_df: pd.DataFrame, context: dict, prefetched: PreFetchedContext
    ) -> PreFetchedContext:
        """
        Hook for strategy-specific pre-fetching. Override in subclasses.

        Args:
            candidates_df: DataFrame of candidate stocks.
            context: Full strategy context dict.
            prefetched: PreFetchedContext with base pre-fetched data.

        Returns:
            Updated PreFetchedContext with strategy-specific data added.
        """
        return prefetched

    def get_ai_context(self, row: dict) -> str:
        """
        Override to inject strategy-specific context into the AI prompt.
        This tells the AI WHY this stock was selected, preventing "context vacuum".

        Args:
            row: Dict of stock data for a single candidate.
        Returns:
            A human-readable string describing the strategy context.
        """
        return ""  # Default: no additional context

    @staticmethod
    def _normalize_trade_date_for_cache(value):
        """Normalize context trade_date for cache APIs that expect YYYYMMDD strings."""
        return to_yyyymmdd_str(value)

    @staticmethod
    def resolve_end_date(ctx_td, is_historical):
        """解析 AI 取数的 end_date（R24 时点正确性）。

        历史时点（回测或显式历史 as-of）缺失 / 无法解析 trade_date 时抛 ``ValueError``
        （fail-closed）——回退今日即用晚于决策日的数据决策，属前视偏差。仅实盘（非历史）
        允许以当前日期为 end_date。
        """
        import datetime as _dt

        if not ctx_td:
            if is_historical:
                raise ValueError(
                    f"Cannot resolve end_date for historical context: trade_date is {ctx_td!r}. "
                    f"Refusing to fall back to current date to prevent lookahead bias."
                )
            return get_now().date()

        try:
            end_date = _dt.datetime.strptime(ctx_td, "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
            return end_date
        except (ValueError, TypeError):
            if is_historical:
                raise ValueError(
                    f"Cannot parse trade_date for backtest/historical context: {ctx_td!r}. "
                    f"Refusing to fall back to current date to prevent lookahead bias."
                ) from None
            return get_now().date()

    @staticmethod
    def compute_learning_as_of(
        trade_date_raw,
        *,
        prior_trade_dates: list[date],
        is_backtest: bool = False,
    ) -> date | None:
        """按交易日历计算学习样本的排他 cutoff（``trade_date < cutoff``）。

        D3-07（R24）：样本的 T+5 实际收盘日必须**严格早于**决策日才可见。设决策日 D 之前
        已确认的交易日为 ``prior``（升序，可含 D，内部过滤），则取 ``T_max = prior[-6]``：
        T_max 之后的第 5 个交易日恰为 ``prior[-1]``（D 的前一交易日），其收盘价在 D 决策
        前已可见。cutoff = ``T_max + 1 天``，使 ``trade_date < cutoff`` 恰好包含 T_max 及
        更早样本。

        无法证明成熟性（前置交易日不足 6 个）时返回 ``None``，由调用方关闭历史学习注入
        并告警——**禁止用固定自然日偏移冒充安全兜底**。解析失败 / 决策日缺失：回测抛
        ``ValueError``（fail-closed），实盘记 warning 后返回 ``None``。
        """
        from utils.time_utils import parse_date

        decision: date | None = None
        if trade_date_raw is not None:
            try:
                parsed = parse_date(str(trade_date_raw))
            except (ValueError, TypeError) as e:
                if is_backtest:
                    raise ValueError(
                        f"Cannot parse trade_date for backtest learning context: {trade_date_raw!r}. "
                        f"Refusing to use unbounded learning context to prevent lookahead bias."
                    ) from e
                logger.warning("AI context error: %s", e, exc_info=True)
                return None
            if isinstance(parsed, datetime):
                decision = parsed.date()
            elif isinstance(parsed, date):
                decision = parsed

        if decision is None:
            if is_backtest:
                raise ValueError(
                    f"Cannot compute learning as_of for backtest: trade_date is {trade_date_raw!r}. "
                    f"Refusing to use unbounded learning context to prevent lookahead bias."
                )
            return None

        prior = sorted(d for d in prior_trade_dates if d < decision)
        required = _LEARNING_MATURITY_TRADE_DAYS + 1
        if len(prior) < required:
            return None
        return prior[-required] + timedelta(days=1)

    async def resolve_learning_cutoff(self, dp, context: dict) -> tuple[date | None, str | None]:
        """按交易日历覆盖证据解析学习 cutoff；不可证明时返回 ``(None, reason)``。

        R24：日历缺失 / 覆盖不完整 / 前置交易日不足时**关闭**历史学习注入，由调用方
        写入 warnings 与 ``learning_meta.reason``（R21），不得自然日兜底。
        """
        calendar = getattr(dp, "trade_calendar", None)
        if calendar is None:
            return None, "calendar_unavailable"

        from utils.time_utils import parse_date

        try:
            decision = parse_date(str(context.get("trade_date")))
            if isinstance(decision, datetime):
                decision = decision.date()
        except (ValueError, TypeError) as e:
            if context.get("is_backtest"):
                raise ValueError(
                    f"Cannot parse trade_date for backtest learning context: {context.get('trade_date')!r}. "
                    f"Refusing to use unbounded learning context to prevent lookahead bias."
                ) from e
            logger.warning("AI context error: %s", e, exc_info=True)
            return None, "decision_date_unparseable"

        start = decision - timedelta(days=_LEARNING_CALENDAR_LOOKBACK_DAYS)
        try:
            coverage = await calendar.get_trade_dates_with_coverage(start, decision)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[AIStrategyMixin] Trade calendar lookup failed (%s): %s",
            )
            return None, "calendar_unavailable"

        if not getattr(coverage, "complete", False):
            return None, "calendar_coverage_incomplete"

        cutoff = self.compute_learning_as_of(
            decision,
            prior_trade_dates=list(getattr(coverage, "dates", None) or []),
            is_backtest=bool(context.get("is_backtest")),
        )
        if cutoff is None:
            return None, "calendar_coverage_insufficient"
        return cutoff, None

    def _begin_stock_agent_batch(self, context: dict) -> StockAgentBatchIdentity:
        """批次入口预存稳定调用身份（F34/AC23）：一次分配，整批与重试关联复用。

        ``context`` 可选 ``agent_session_id`` / ``agent_turn_id`` 为主会话与轮次
        引用（调用方已知 Agent 会话时透传；未知保持 ``None``，不伪造）；可选
        ``_ai_operation_id`` 复用调用方已存批次身份（夜间任务等），否则新分配。
        返回身份同时写回 ``context["_ai_operation_id"]``，供结果落库方以同一
        ``run_id`` 关联账本费用链。
        """

        batch = new_stock_agent_batch(
            strategy_key=getattr(self, "name_key", None) or getattr(self, "key", None),
            session_id=context.get("agent_session_id"),
            turn_id=context.get("agent_turn_id"),
            operation_id=context.get("_ai_operation_id"),
        )
        # D04-11: 批次态以 operation_id 为 batch_id 登记；同 id 复用（夜间任务透传）
        # 时以新状态覆盖，保证新运行不继承上一轮预取/确认态。
        self._remember_batch_state(BatchRunState(batch_id=batch.operation_id, stock_agent_batch=batch))
        context["_ai_operation_id"] = batch.operation_id
        return batch

    @staticmethod
    def _attach_stock_agent_call(row: dict, agent_call: StockAgentCall | None) -> dict:
        """结果行附加调用身份（F34）：失败/异常行同样保留（R21，不丢「已发起」事实）。"""

        if agent_call is not None:
            row["stock_agent_call"] = agent_call.as_metadata()
        return row

    @staticmethod
    def _is_screening_task_cancelled(context: dict) -> bool:
        """D3-02：以本次选股任务身份判定取消，替代 DataProcessor.is_cancelled()。

        ``_task_id`` 由 UI ViewModel 提交任务时注入（``_execute_screening``）；
        缺失（夜间任务 / 单股重试显式解绑）视为未取消——不得借用同循环上其它
        路径（如数据同步）的取消标志，否则会把别处的取消残留错当成本次选股取消。
        ``strategies → services`` 为允许方向（R1）。
        """
        task_id = context.get("_task_id")
        if not task_id:
            return False
        from services.task_manager import TaskManager  # lazy-import：避免模块级跨层依赖

        return TaskManager().is_cancelled(str(task_id))

    @classmethod
    def _raise_if_screening_cancelled(cls, context: dict) -> None:
        """D3-02：确认本次选股任务已取消时抛 ``asyncio.CancelledError``（R2）。

        禁止抛继承 ``Exception`` 的取消异常——会被 ``gather`` / 通用
        ``except Exception`` 吞掉并转成普通失败，最终仍把未完成结果当成功落库。
        """
        if cls._is_screening_task_cancelled(context):
            raise asyncio.CancelledError()

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE)
    async def run_ai_analysis(
        self,
        candidates_df: pd.DataFrame,
        context: dict,
        max_stocks: int | None = None,
    ) -> pd.DataFrame:
        """
        Run sequential AI analysis on pre-filtered candidates.

        Args:
            candidates_df: DataFrame of stocks that passed Level-1 math filtering.
            context: Full strategy context dict (contains data_processor, callbacks, etc.)
            max_stocks: Override for max candidates to analyze (default: from config).

        Returns:
            DataFrame enriched with ai_score, ai_reason columns, sorted by ai_score desc.
            Falls back to original candidates_df if AI is unavailable.
        """
        # ADD-AI-001: news_tasks 在资金/辅助/限价/策略 hook/宏观等后续预取之前创建，
        # 而这些预取阶段的异常或取消（CancelledError 不被各自的 except Exception 捕获）
        # 发生在并发分析循环的 try/finally 之前，原实现会留下未取消的孤儿新闻任务
        # （后台 HTTP 请求/连接泄漏）。故在方法级建立统一清理作用域：任何退出路径
        # （正常 / 异常 / 取消）都取消并 await 回收未完成的新闻任务。
        news_tasks: dict = {}
        try:
            return await self._run_ai_analysis_impl(candidates_df, context, news_tasks, max_stocks)
        finally:
            # 正常路径（任务均已完成，含分析循环内已清理）不进入，避免额外等待；
            # 清理协程先 cancel 全部未完成任务再 gather 回收，即使清理自身再次被取消，
            # 任务也已被 cancel，不会遗留孤儿，且不吞取消信号（R2）。
            if any(not task.done() for task in news_tasks.values()):
                await self._cancel_orphan_news_tasks(news_tasks)

    async def _run_ai_analysis_impl(
        self,
        candidates_df: pd.DataFrame,
        context: dict,
        news_tasks: dict,
        max_stocks: int | None = None,
    ) -> pd.DataFrame:
        """``run_ai_analysis`` 的实现体。

        ``news_tasks`` 由 ``run_ai_analysis`` 创建并负责最终清理（其生命周期跨越本方法内
        全部后续预取），本方法只写入 ``bg_fetch_news`` 派生的任务引用。
        """
        ai_client = AIService()
        dp = context.get("data_processor")
        on_progress = context.get("on_progress")
        on_result = context.get("on_stream_result") or context.get("on_result")

        # D04-11: 不同批次的运行态按 batch_id 隔离，互不清空/覆盖；本批次状态在
        # ``_begin_stock_agent_batch`` 登记，预取失败时保持空态，retry_single 命中该
        # 批次会安全失败而不会复用其它批次的 prefetched（状态错配）。

        # AI-01（review09-24 维度04 MINOR-02）：每次批量运行开启新的「不可计价调用」
        # 确认范围，重置确认标记，使确认有效期止于本次运行而非整个进程（否则一次确认后
        # 本进程内所有运行时段的不可计价调用都不再受限）。单股重试（retry_single）不重置，
        # 与所属运行共享同一确认。
        self._ai_unpriced_acknowledged = False

        # Extract UI real-time prompt override (handles users clicking Run before blurring Flet textarea)
        ui_prompt_override = self._resolve_ui_prompt_override(context)

        # --- Guard: Backtest AI Disabled? ---
        # 位于批次入口轨道判定之前：_disable_ai 是调用方显式禁用（AI 未被请求），
        # 与「AI 被请求但不可用」（legacy_stopped）语义不同——禁用批次无需轨道
        # 判定与配置读取，也不得因配置不可读被误标 legacy_stopped（R21 语义边界）。
        if context.get("_disable_ai"):
            logger.info(
                "[AIStrategyMixin] AI disabled by backtest config — returning math-only results",
            )
            # SC-02: 回测关闭 AI 属"AI 有效不运行"，向 warnings 声明风险检查缺失。
            self._note_ai_risk_check_skipped(context)
            return candidates_df

        # --- F34/AC23：批次入口预存稳定调用身份（首次派发前一次分配，整批复用）---
        # 每股经 for_stock 派生唯一 call_id（研究/费用链同源）；已知 Agent 主会话/轮次
        # 由调用方经 context 透传，未知保持 None（不伪造，R21）。批次身份写入
        # context["_ai_operation_id"]，由结果落库方以同一 run_id 关联回查。
        stock_agent_batch = self._begin_stock_agent_batch(context)

        # --- F04: 批次入口先定执行轨道并冻结 run 快照（同请求单轨，模型统一.md §14.2-6）---
        # 旧云端可用性与旧链准入 guard 仅对旧轨（None）应用：统一调度链 active 且场景
        # 路由启用时走新轨（ExecutionSnapshot 由 Executor 承担候选资格与授权），若仍套
        # 旧链 guard，仅配置统一连接的用户（无旧链 api_key）或 active 停接会把全部候选
        # 安静丢弃（结果变少而非明显异常）。分派/准入读取失败 fail-closed（F05）以
        # read_failed 阻断——明确不可用必须显式标记，不得伪装成筛选结果（R21）。
        from core.model_management_types import LegacyDispatchBlockedError  # lazy-import
        from services.ai_service.scenario_dispatch import resolve_analysis_track  # lazy-import

        batch_dispatch: ScenarioDispatch | None
        try:
            batch_dispatch = await resolve_analysis_track()
        except asyncio.CancelledError:
            raise
        except LegacyDispatchBlockedError as e:
            # 分派/准入明确阻断（draining_stop / refused / read_failed）：AI 功能
            # 明确不可用——逐行显式标记而非静默丢弃，下游可区分「AI 未跑」与
            # 「AI 已跑」（R21：不把不可用伪装成无候选；review_manager 对该状态
            # 不入库，与 policy_not_acknowledged 同语义）。
            logger.info(
                "[AIStrategyMixin] AI dispatch stopped at batch entry (admission=%s) — marking candidates legacy_stopped",
                e.admission,
            )
            # SC-02: AI 未运行，向 warnings 声明风险检查缺失。
            self._note_ai_risk_check_skipped(context)
            if on_progress:
                progress_key = (
                    "ai_dispatch_route_incomplete"
                    if e.admission == "route_incomplete"
                    else "ai_legacy_dispatch_stopped"
                )
                on_progress(0, 0, Message(progress_key))
            return candidates_df.assign(
                ai_score=None,
                ai_status="legacy_stopped",
            )
        if batch_dispatch is None:
            # --- 旧轨 guard：AI Available?（新轨不经旧云端，无此约束）---
            if not ai_client.is_cloud_available():
                # MAJOR-04（review09-24 维度04）：区分「仅本地模式」（用户主动选择，
                # 能力边界：个股深度分析需云端 LLM，本地模型仅支撑新闻分类等）与「云端
                # 未配置」，前者提示能力边界而非「未配置」，避免误导（README 同步修正）。
                local_only = ConfigHandler.is_ai_local_only_mode()
                notice_key = "ai_local_only_capability_boundary" if local_only else "ai_not_configured"
                logger.info(
                    "[AIStrategyMixin] AI cloud unavailable (local_only=%s) — returning math-only results",
                    local_only,
                )
                # SC-02: 未配置 LLM 属"AI 有效不运行"，向 warnings 声明风险检查缺失。
                self._note_ai_risk_check_skipped(context)
                if on_progress:
                    on_progress(
                        0,
                        0,
                        Message(notice_key),
                    )
                return candidates_df

        # --- 旧轨 guard: AI External Data Acknowledged? (D5-1 / AI-04 / SEC-01) ---
        # 仅旧轨应用：新轨外发授权由 ExecutionSnapshot.security_scope_version +
        # Executor 逐次 authorize_attempt 承担（F01），不经旧链 provider 确认。
        # run_ai_analysis 旧轨是云端专用路径：上方 is_cloud_available() 已保证走到
        # 此处必已配置云端 LLM 的 api_key。本地模型（数据不出本机）无需外发确认——
        # 若用户未配云端或仅配本地，已在 is_cloud_available 提前返回，因此本 guard
        # 仅需按 provider 校验：更换 provider 后新 provider 无确认记录 → 未确认；
        # 外发范围版本升级后旧确认自动失效（SEC-01，scope_version 不满足）→ 同样需
        # 重新确认，满足 UN-07。
        if batch_dispatch is None:
            current_provider = ConfigHandler.get_llm_provider()
            ack_request = context.get("on_ai_egress_ack_request")
            # SEC-01 复核修复: 确认对象 = 主 provider + failover 不同 provider（主失败时
            # 自动切换到 fallback，若 fallback 未确认则数据外发给未授权对象——授权语义
            # 漂移）。任一未确认即触发运行时确认或跳过，与单 provider 语义保持一致。
            ack_providers = collect_cloud_ack_providers(current_provider)
            if not all(ConfigHandler.is_ai_external_acknowledged(provider=p) for p in ack_providers):
                # SEC-01 gap3: 若调用方注入了运行时确认回调（UI），则构造真实 prompt 预览并
                # 请求用户确认；确认通过后持久化全部确认对象 provider+scope 版本并继续执行。
                # 否则（无确认能力，如夜间/无 UI 调度）回落为直接跳过，确保未经确认绝不发起
                # 云端请求。
                if ack_request is not None:
                    try:
                        preview = _build_egress_prompt_preview(candidates_df, context, providers=ack_providers)
                        if await ack_request(preview, current_provider):
                            for p in ack_providers:
                                ConfigHandler.set_ai_external_acknowledged(provider=p, acknowledged=True)
                            logger.info(
                                "[AIStrategyMixin] AI external data policy acknowledged at runtime for providers=%s",
                                ack_providers,
                            )
                        else:
                            logger.info(
                                "[AIStrategyMixin] User declined AI external data policy for provider=%s — skipping AI analysis",
                                current_provider,
                            )
                            if on_progress:
                                on_progress(0, 0, Message("ai_external_acknowledgment_declined"))
                            return candidates_df.assign(ai_score=None, ai_status="policy_not_acknowledged")
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        log_classified(
                            logger,
                            e,
                            "llm",
                            "[AIStrategyMixin] Runtime egress ack request failed (%s: %s) — falling back to skip",
                        )
                        return candidates_df.assign(ai_score=None, ai_status="policy_not_acknowledged")
                else:
                    logger.info(
                        "[AIStrategyMixin] AI external data policy not acknowledged for provider=%s — skipping AI analysis (no external requests initiated)",
                        current_provider,
                    )
                    if on_progress:
                        on_progress(0, 0, Message("ai_external_acknowledgment_prompt"))
                    # 政策未确认时返回带状态标记的结果行（与其他 AI 路径同构）：
                    # ai_status="policy_not_acknowledged" 让下游能区分"政策未确认"与
                    # "AI 分析失败"；review_manager 对非 "analyzed" 状态不写库，
                    # 避免未经确认的候选结果污染 AI 学习闭环数据。
                    return candidates_df.assign(
                        ai_score=None,
                        ai_status="policy_not_acknowledged",
                    )

        # --- Guard: DataProcessor Available? ---
        if dp is None:
            logger.warning(
                "[AIStrategyMixin] DataProcessor missing from context — returning math-only results",
            )
            return candidates_df

        # --- 月度成本预算 / 不可计价确认 guard：仅旧轨 (D04-04) ---
        # 旧轨账本为本进程 AIUsageTracker（分落库）；新轨的月度预算由 Executor 按
        # 路由候选的 budget_limit_cny 逐次预留/落账（见 scenario_dispatch 的
        # budget_policy_snapshot 冻结与 usage_recorder.reserve）。此处若对新轨仍读旧
        # 账本，旧账本里的历史超额/不可计价残留会误阻断纯新轨批量选股与夜间预测
        # （跨轨污染：账本归属不同轨却共享同一判定），故整体限定在旧轨分支内，
        # 与下方批内落账分支、retry_single 的 _preflight_cloud_call 隔离口径一致。
        if batch_dispatch is None:
            # --- Guard: 月度成本预算未超限 (AI-03 完整版) ---
            # 发起任何 LLM 调用前先读本月累计成本；若已达月度预算上限则软停，
            # 不再发起新的云端调用（软停标记供 UI 提示用户调整预算）。
            await self._ensure_cost_tracker_engine()
            if await self._ai_budget_exhausted():
                logger.warning(
                    "[AIStrategyMixin] Monthly AI cost budget exhausted — skipping AI analysis",
                )
                if on_progress:
                    on_progress(0, 0, Message("ai_budget_exceeded"))
                context["_ai_budget_exceeded"] = True
                return candidates_df.assign(
                    ai_score=None,
                    ai_status="budget_exceeded",
                )

            # --- Guard: 本次不可计价调用保守提示 (AI-01 / R21) ---
            # 预算已设但本月存在不可计价调用（cost 为 None）时，即便未超限也应先向用户确认，
            # 否则不可计量调用可绕过预算护栏。与 retry_single 共用 _confirm_unpriced，语义一致。
            if await self._should_prompt_unpriced(context):
                if not await self._confirm_unpriced(context):
                    # B1（review-pr1073）：拒绝原因写 context 标志，夜间 _prediction_logic 据此
                    # 返回专门消息（"因 unpriced 保守拒绝"），与"无候选"可区分，避免静默失败+每日重试刷日志。
                    context["_ai_unpriced_prompt"] = True
                    if on_progress:
                        on_progress(0, 0, Message("ai_budget_unpriced_prompt"))
                    return candidates_df.assign(
                        ai_score=None,
                        ai_status="budget_unpriced_prompt",
                    )

        # --- Guard: Empty Input ---
        if candidates_df is None or candidates_df.empty:
            return pd.DataFrame()

        # --- Cost Control: Cap candidates ---
        cap = max_stocks or ConfigHandler.get_ai_max_candidates()
        if len(candidates_df) > cap:
            total_before = len(candidates_df)
            logger.info(
                "[AIStrategyMixin] Capping candidates from %d to %d",
                total_before,
                cap,
            )
            candidates_df = candidates_df.head(cap)
            # D2-M2: 截断不再静默 — 复用 warnings 通道，VM/View 经既有 state.warnings
            # 横幅渲染，用户在结果页可见「候选被截断」提示（D3-4 / screener_param_impact 惯例）。
            context.setdefault("warnings", []).append(
                Message("strategy_ai_candidate_truncated", {"total": total_before, "analyzed": cap})
            )

        # --- Historical / Backtest as-of flag ---
        # D3-07（R24）：历史时点判定统一由数据层标记驱动（回测或显式历史 as-of），
        # 不再只看 is_backtest——实盘非回测但指定历史 trade_date 同样属历史时点。
        # D04-01：判定必须先于新闻 as_of 与 end_date 解析完成，使两处统一消费同一口径，
        # 避免仅设 is_historical_as_of 时静默回退今日。
        is_historical = bool(context.get("is_historical_as_of", context.get("is_backtest", False)))

        # --- Calculate News as_of ---
        news_as_of = None
        trade_date_raw = context.get("trade_date")
        if trade_date_raw is not None:
            try:
                from utils.time_utils import parse_date

                parsed = parse_date(str(trade_date_raw))
                if isinstance(parsed, datetime):
                    news_as_of = parsed.date()
                elif isinstance(parsed, date):
                    news_as_of = parsed
            except (ValueError, TypeError) as e:
                if is_historical:
                    raise ValueError(
                        f"Cannot parse trade_date for backtest news context: {trade_date_raw!r}. "
                        f"Refusing to use unbounded news context to prevent lookahead bias."
                    ) from e
                severity = classify_severity(e)
                log_level = logger.error if severity == "system" else logger.warning
                log_level("AI context error: %s", e, exc_info=True)

        # --- Fetch Global Context ONCE ---
        # --- Pre-fetch Learning Context ONCE for the entire batch ---
        history_context = ""
        # D4-M3 可追溯：本批次注入的学习样本元数据（样本 ID / 学习开关状态），随结果落库。
        learning_meta: dict | None = None
        if self.should_include_learning_context():
            as_of, disabled_reason = await self.resolve_learning_cutoff(dp, context)
            if disabled_reason is not None:
                # R24/R21：无法证明 T+5 成熟时关闭历史学习注入并显式告警，禁止自然日兜底。
                # 无决策日（非选股链路的直接调用）不产用户可见警告，但仍由 learning_meta 显式记录未注入。
                if context.get("trade_date") is not None:
                    context.setdefault("warnings", []).append(
                        Message("strategy_ai_learning_disabled_history", {"reason": disabled_reason})
                    )
                learning_meta = {
                    "enabled": True,
                    "injected": False,
                    "reason": disabled_reason,
                    "sample_ids": [],
                }
            else:
                try:
                    from data.persistence.review_manager import ReviewManager

                    rm = ReviewManager()
                    # D4-M3: 传入 name_key 只取同策略 few-shot 样本，避免跨策略污染。
                    history_context, learning_meta = await rm.get_learning_context_with_meta(
                        as_of=as_of,
                        strategy_name=getattr(self, "name_key", None),
                    )
                except Exception as e:
                    log_classified(
                        logger,
                        e,
                        "llm",
                        "[AIStrategyMixin] Failed to pre-fetch learning context: %s: %s",
                    )
        else:
            # 学习开关关闭：仍记录开关状态，使「开启 vs 关闭学习」的效果差异可归因。
            learning_meta = {"enabled": False, "injected": False, "sample_ids": []}

        global_context = ""
        if self.should_include_global_context():
            try:
                global_context = await NewsFetcher.get_us_major_moves(as_of=news_as_of)
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "llm",
                    "[AIStrategyMixin] Failed to fetch global context: %s: %s",
                )

        # --- Pre-fetch Concepts for all candidates (N+1 optimization) ---
        # R24：stock_concepts 为当前快照（表无生效日期），历史时点（回测或显式历史 as-of）
        # 不得注入——否则 AI 会看到「后来才成立」的概念归属（前视）。实盘沿用当前快照属正常口径。
        concepts_map = {}
        all_ts_codes = candidates_df["ts_code"].tolist()
        if not is_historical:
            try:
                concepts_map = await dp.cache.get_concepts(all_ts_codes)  # type: ignore[union-attr]
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "llm",
                    "[AIStrategyMixin] Failed to pre-fetch concepts: %s: %s",
                )

        # --- Ultimate Pipeline: Bulk History DB Query & Async News Task Pipelining (Fixing N+1) ---
        # R24/D04-01：end_date 解析必须先于下方预取 try 块执行——解析失败（历史时点缺
        # trade_date）须 fail-closed 直接传播；放在 try 内会被 except Exception 吞掉，
        # 随后以无界 end_date 取数（DAO 默认查到今日）即前视。
        ctx_td = self._normalize_trade_date_for_cache(context.get("trade_date"))
        end_date = self.resolve_end_date(ctx_td, is_historical)

        prefetched_history = {}
        try:
            # 1. O(1) DB Query for History (with LRU cache)
            years = ConfigHandler.get_init_history_years()
            start_date = end_date - timedelta(days=365 * years + 30)

            cache_key = (frozenset(all_ts_codes), start_date, end_date, ctx_td)
            bulk_history_df = self._history_cache.get(cache_key)

            if bulk_history_df is None:
                bulk_history_df = await dp.cache.quote_dao.get_daily_quotes(  # type: ignore[union-attr]
                    ts_code_list=all_ts_codes,
                    start_date=start_date,
                    end_date=end_date,
                    suppress_errors=False,
                )
                if bulk_history_df is not None:
                    try:
                        self._history_cache[cache_key] = bulk_history_df
                    except ValueError:
                        logger.warning(
                            "[%s] Bulk history dataframe exceeds cache max size (%d bytes), skipping cache",
                            self.__class__.__name__,
                            self._HISTORY_CACHE_MAX_BYTES,
                        )
            if bulk_history_df is not None and not bulk_history_df.empty:
                for code, group in bulk_history_df.groupby("ts_code"):
                    prefetched_history[code] = group

            # 2. Background Pipelining for News (concurrency follows analysis concurrency)
            _news_concurrency = ConfigHandler.get_ai_max_concurrent_analysis()
            news_sem = asyncio.Semaphore(_news_concurrency)

            async def bg_fetch_news(code) -> tuple[list, bool]:
                """抓取新闻上下文。

                D5-7: 返回 (news_list, ok)。新闻是可选增强上下文 — 任何抓取失败都
                降级为空列表并返回 ok=False，绝不向上传播导致整只股票分析失败。
                ok 标记透传到结果行，使 UI 能提示"本次分析未包含新闻"，AI 结论的
                信息完备度对用户透明。
                """
                async with news_sem:
                    try:
                        news = await NewsFetcher.get_stock_news(code, limit=5, as_of=news_as_of)
                        return news, True
                    except asyncio.CancelledError:
                        # R2: 传播取消信号，配合优雅停机
                        raise
                    except Exception as e:
                        log_classified(
                            logger,
                            e,
                            "network",
                            "[AIStrategyMixin] Failed to fetch news (%s: %s) for %s, degrading to empty news context",
                            code,
                        )
                        return [], False

            # M16-F3: 逐个 create_task 而非 dict comprehension——创建中途异常/取消
            # （含 CancelledError，R2）时已创建 task 的引用不会随 comprehension 丢弃，
            # 显式 cancel 防孤儿 HTTP task 泄漏（F4-ST-001 同语义覆盖创建失败场景）；
            # 并同步清空映射：analyze_one 对「code 不在 news_tasks」降级为无 news 继续
            # 分析，若保留已取消 task 在映射中，await 它会触发 CancelledError re-raise
            # 路径导致整批分析被取消（回归防护见 test_news_task_creation_failure_*）。
            try:
                for _code in all_ts_codes:
                    news_tasks[_code] = asyncio.create_task(bg_fetch_news(_code))
            except BaseException:
                _pending = list(news_tasks.values())
                news_tasks.clear()
                for _t in _pending:
                    _t.cancel()
                if _pending:
                    await asyncio.gather(*_pending, return_exceptions=True)
                raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "llm",
                "[AIStrategyMixin] Ultimate Pipeline init failed: %s: %s",
            )

        # --- Batch Pre-Fetch: Capital Flow Data (Moneyflow, TopList, Northbound) ---
        # Fetch once for the trade date, filter per-stock in the loop (0ms per stock)
        # R24：资金流必须按被决策交易日的时点取数。缺 trade_date 时不得回退「最新交易日」
        # （回测中即前视偏差，且静默发生），按 R21 不伪造数据，跳过资金流注入。
        trade_date = self._normalize_trade_date_for_cache(context.get("trade_date"))
        if trade_date is None:
            logger.warning(
                "[AIStrategyMixin] context 缺少 trade_date，按 R24 跳过资金流注入，不得用最新交易日替代；"
                "moneyflow / top_list / northbound / top_inst 均不预取"
            )

        moneyflow_df = pd.DataFrame()
        top_list_df = pd.DataFrame()
        northbound_df = pd.DataFrame()
        top_inst_df = pd.DataFrame()

        if trade_date:
            try:
                moneyflow_df = await dp.cache.quote_dao.get_moneyflow(trade_date=trade_date)  # type: ignore[union-attr]
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "llm",
                    "[AIStrategyMixin] Failed to pre-fetch moneyflow: %s: %s",
                )

            try:
                top_list_df = await dp.cache.quote_dao.get_top_list(trade_date=trade_date)  # type: ignore[union-attr]
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "llm",
                    "[AIStrategyMixin] Failed to pre-fetch top_list: %s: %s",
                )

            try:
                northbound_df = await dp.cache.quote_dao.get_northbound(trade_date=trade_date)  # type: ignore[union-attr]
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "llm",
                    "[AIStrategyMixin] Failed to pre-fetch northbound: %s: %s",
                )

            # Phase 3C：top_inst 龙虎榜机构席位预取（auxiliary 数据，权限不足时由 _build_stale_section 标注）
            try:
                top_inst_df = await dp.cache.get_top_inst_batch(all_ts_codes, as_of_date=trade_date)  # type: ignore[union-attr]
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "llm",
                    "[AIStrategyMixin] Failed to pre-fetch top_inst: %s: %s",
                )

        logger.info(
            "[AIStrategyMixin] Pre-fetched capital data: moneyflow=%d, top_list=%d, northbound=%d, top_inst=%d",
            len(moneyflow_df),
            len(top_list_df),
            len(northbound_df),
            len(top_inst_df),
        )

        # --- Pre-fetch Auxiliary Data (Audit, Dividend, Pledge, Holders) ---
        auxiliary_data = {}
        try:
            auxiliary_data = await dp.cache.prefetch_auxiliary_data(all_ts_codes, as_of_date=trade_date)
            logger.info("[AIStrategyMixin] Pre-fetched auxiliary data for %d stocks", len(auxiliary_data))
        except Exception as e:
            log_classified(
                logger,
                e,
                "llm",
                "[AIStrategyMixin] Failed to pre-fetch auxiliary data: %s: %s",
            )

        # --- Batch Pre-Fetch: stk_limit 交易所公布涨跌停价（整批一次，供 AI 上下文判定封板）---
        # 取 prefetched_history 各候选近 3 个交易日的日期，以其 [min, max] **连续日期区间**作为近端
        # 窗口（非真实日期并集：区间内停牌/无成交的日期也会被一并查询），禁止按股逐次查询。
        # NOTE(lazy): 近端窗口以 [min, max] 连续日期区间近似各候选交易日并集. ceiling: 候选含长期停牌/久无成交股票时 min 被拉回很久以前，而 stk_limit_dao.get_stk_limit_range(start, end) 不按 ts_code 过滤（全市场区间查询），查询行数与耗时随之上升. upgrade: 该查询成为性能瓶颈时改为按去重交易日分片查询，或为该 DAO 方法增加 ts_code 过滤参数.
        limit_df: pd.DataFrame | None = None
        limit_date_vals: list[pd.Timestamp] = []
        for _grp in prefetched_history.values():
            if _grp is None or _grp.empty or "trade_date" not in _grp.columns:
                continue
            _s = pd.to_datetime(_grp["trade_date"], errors="coerce").dropna()
            if _s.empty:
                continue
            limit_date_vals.extend(_s.sort_values().tail(3).tolist())
        if limit_date_vals:
            try:
                limit_df = await dp.cache.stk_limit_dao.get_stk_limit_range(  # type: ignore[union-attr]
                    min(limit_date_vals).date().isoformat(),
                    max(limit_date_vals).date().isoformat(),
                )
            except asyncio.CancelledError:
                # R2: 传播取消信号，配合优雅停机
                raise
            except Exception as e:
                logger.warning(
                    "[ai_mixin] stk_limit prefetch failed, fallback to board-rule limit pct: %s",
                    DataSanitizer.sanitize_error(e),
                )
                limit_df = None

        # --- Bundle all pre-fetched data into PreFetchedContext ---
        prefetched = PreFetchedContext(
            capital={
                "moneyflow_df": moneyflow_df,
                "top_list_df": top_list_df,
                "northbound_df": northbound_df,
                "top_inst_df": top_inst_df,
                "trade_date": trade_date,
            },
            history=prefetched_history,
            concepts_map=concepts_map,
            news_tasks=news_tasks,
            history_context=history_context,
            global_context=global_context,
            trade_date=trade_date,
            auxiliary_data=auxiliary_data,
            news_as_of=news_as_of,
            is_backtest=is_historical,
            limit_df=limit_df,
        )

        # --- Strategy-specific prefetch hook ---
        prefetched = await self._prefetch_strategy_specific(candidates_df, context, prefetched)
        # UX-2.3 / D04-11: 仅写入本批次状态，供 retry_single 复用（避免重新预取
        # news/history）；并发/交错批次各自持有 prefetched，不会相互覆盖。
        batch_state = self._resolve_batch_state(context)
        if batch_state is not None:
            batch_state.candidates_df = candidates_df
            batch_state.prefetched = prefetched
            batch_state.data_processor = dp

        # D7: Prefetch macro_context once before concurrent loop to avoid thundering herd
        try:
            prefetched.macro_context = await _build_macro_context(dp.cache, as_of_date=prefetched.trade_date)
        except Exception as e:
            log_classified(
                logger,
                e,
                "llm",
                "[AIStrategyMixin] Failed to prefetch macro context: %s: %s",
            )

        # --- Concurrent Analysis ---
        concurrency = ConfigHandler.get_ai_max_concurrent_analysis()
        screening_sem = asyncio.Semaphore(concurrency)
        stream_enabled = concurrency == 1

        total_tasks = len(candidates_df)
        completed = 0
        final_rows: list[dict] = []
        # AI-03(完整版): 累计本次选股实际消耗的 LLM 调用次数、token 总量与货币成本。
        # 仅统计成功分析(非失败)的调用, token 取自 LLM 返回的 usage.total_tokens,
        # 成本取自 res["cost"]（litellm_client 基于 estimate_cost 计算, 未知模型为 None）。
        # 循环结束后若确有消耗, 回写 context["_ai_usage_summary"] 供 UI 展示,
        # 并累计到 AIUsageTracker 按月持久化。
        ai_usage_cluster = {
            "calls": 0,
            "tokens": 0,
            "cost_cny": 0.0,
            "unpriced_calls": 0,
            "unpriced_tokens": 0,
            # Mi2（review-pr1073）：不可计价明细 model→calls map，供诊断"哪些模型无法计价"。
            "unpriced_by_model": {},
        }
        on_stream_start = context.get("on_stream_start") if stream_enabled else None
        on_card_start = context.get("on_card_start") if not stream_enabled else None

        if on_progress:
            if stream_enabled:
                on_progress(0, total_tasks, Message("ai_progress_init"))
            else:
                on_progress(0, total_tasks, Message("ai_progress_concurrent_info", {"concurrency": concurrency}))

        if not stream_enabled:
            logger.info(
                "[AIStrategyMixin] Concurrent analysis enabled (concurrency=%d). "
                "Streaming chunk output is disabled in multi-concurrency mode; reporting real-time card and progress updates.",
                concurrency,
            )

        on_card_error = context.get("on_card_error")  # UX-2.3: 单股失败回调

        all_records = candidates_df.to_dict("records")
        # F34/AC23：每股调用身份在派发前一次性预存（同批同股稳定，重试复用同一
        # operation_id 并用新轮次关联原股）；缺 ts_code 的异常行不伪造身份。
        stock_calls: dict[str, StockAgentCall] = {}
        for _record in all_records:
            _code = str(_record.get("ts_code") or "")
            if _code:
                stock_calls[_code] = stock_agent_batch.for_stock(_code)

        # D3-02：本批次因旧链停接而未执行 AI 的候选数（批后聚合成一条 warning）。
        legacy_stopped_count = 0

        async def analyze_one(row_data: dict) -> dict | None:
            nonlocal completed, legacy_stopped_count
            async with screening_sem:
                # D3-02：绑定本次选股任务身份判定取消；确认取消即抛 CancelledError
                # （R2），不再用 DataProcessor.is_cancelled() 的同循环残留标志静默跳过。
                self._raise_if_screening_cancelled(context)
                # S6 D6 批量循环收敛（在途停接）：仅旧轨（批次入口冻结 batch_dispatch
                # 为 None）每股新鲜读旧链准入，非 allowed 安静停接（不触发
                # on_card_error 噪音，对齐「已许可调用跑完、后续停接」语义）；
                # 新轨走批次冻结快照，不经旧链准入（F04：否则 active 下全部候选
                # 被安静丢弃）。strategies→services 为合法方向（R1）。
                if batch_dispatch is None:
                    from services.ai_service.scenario_dispatch import evaluate_legacy_admission  # lazy-import

                    # NOTE(lazy): 每股一次配置新鲜读。ceiling: 批量 N 股 × ~1ms 文件读，且并发上限受限（默认 semaphore）。upgrade: 用户可感知批量卡顿时引入秒级只读快照缓存。
                    try:
                        admission = await evaluate_legacy_admission()
                    except Exception as e:
                        # F05 fail-closed：准入读取失败不得伪装为 allowed 继续旧链——
                        # 授权状态未知时静默放行即把「未知」伪装成「允许」（R21）。
                        # 以 read_failed 落入下方停接分支安静跳过该股（CancelledError
                        # 继承 BaseException 不被捕获，R2）。
                        log_classified(
                            logger,
                            e,
                            "llm",
                            "[AIStrategyMixin] legacy admission read failed, blocking candidate (%s): %s",
                            exc_info=True,
                        )
                        admission = "read_failed"
                    if admission != "allowed":
                        # D3-02：停接不等于「无候选」——逐行显式标记未完成，禁止以无
                        # ai_status 的裸候选返回（save_results 会将其当作推荐结果落库）。
                        legacy_stopped_count += 1
                        logger.info(
                            "[AIStrategyMixin] Legacy AI dispatch stopped (admission=%s), "
                            "marking candidate %s legacy_stopped",
                            admission,
                            row_data.get("ts_code", "?"),
                        )
                        stopped_row = self._build_result_row(
                            row_data,
                            None,
                            error_reason=I18n.get("screener_ai_incomplete"),
                        )
                        stopped_row["ai_status"] = "legacy_stopped"
                        stopped_row["ai_score"] = None
                        stopped_row["conclusion_label"] = None
                        return stopped_row
                stock_name = row_data.get("name", row_data.get("ts_code", "?"))
                agent_call = stock_calls.get(str(row_data.get("ts_code") or ""))
                on_chunk = on_stream_start(stock_name) if on_stream_start else None
                if on_card_start:
                    on_card_start(stock_name)
                try:
                    hist_df = prefetched.history.get(row_data.get("ts_code"), pd.DataFrame())
                    news_list = []
                    news_ok = True
                    if row_data.get("ts_code") in prefetched.news_tasks:
                        try:
                            news_list, news_ok = await prefetched.news_tasks[row_data.get("ts_code")]
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            log_classified(
                                logger,
                                e,
                                "network",
                                "[AIStrategyMixin] Failed to await news task (%s: %s) for %s, degrading to empty news context",
                                row_data.get("ts_code", "?"),
                            )
                            news_list = []
                            news_ok = False
                    row_data["_ai_news_ok"] = news_ok
                    res = await self._mixin_analyze_single(
                        row_data,
                        dp,
                        ai_client,
                        prefetched,
                        on_chunk=on_chunk,
                        history_df=hist_df,
                        news=news_list,
                        ui_prompt_override=ui_prompt_override,
                        vol_ratio_threshold=context.get("params", {}).get("vol_ratio_threshold", 1.7),
                        # F04: 传递批次冻结快照（新轨整批复用；旧轨为 None 时
                        # analyze_stock 自行新鲜分派），批次中途配置变化不混版。
                        scenario_dispatch=batch_dispatch,
                        # F34/AC23：单股调用身份透传（两层 analyze_stock 同源）。
                        agent_call=agent_call,
                    )
                    if res is None:
                        # UX-2.3: 软失败（_mixin_analyze_single 内部已日志）
                        if on_card_error:
                            on_card_error(stock_name, I18n.get("ai_card_analysis_failed"))
                        # D3-6/D3-7: 失败也保留候选行（ai_status="failed"），
                        # 使下游能区分"AI 跑过但失败" 与 "AI 未跑"。UI 错误呈现仍由
                        # on_card_error 承载（失败行 UI 化属 D7-3 范围，本层不重复 on_result）。
                        return self._attach_stock_agent_call(
                            self._build_result_row(
                                row_data,
                                None,
                                error_reason=I18n.get("ai_card_analysis_failed"),
                            ),
                            agent_call,
                        )
                    row = self._attach_stock_agent_call(self._build_result_row(row_data, res), agent_call)
                    # AI-03(完整版): 累计本次消耗。仅统计成功分析（res 为 dict、
                    # 非失败且携带 usage），避免把失败调用计入用户可见的消耗量。
                    if isinstance(res, dict) and res.get("ai_status") != "failed":
                        self._accumulate_usage(ai_usage_cluster, res)
                    if on_result:
                        on_result(row)
                    return row
                except asyncio.CancelledError:
                    raise  # R2 合规
                except Exception as e:
                    # UX-2.3: 网络错误等（_mixin_analyze_single raise 的异常）
                    if on_card_error:
                        on_card_error(stock_name, DataSanitizer.sanitize_error(e))
                    # D3-6/D3-7: 异常不吞没（R2），但构造 failed 行保留候选，
                    # 避免下游将"分析失败"静默当作"被否决/未入选"。异常信息经脱敏。
                    return self._attach_stock_agent_call(
                        self._build_result_row(
                            row_data,
                            None,
                            error_reason=DataSanitizer.sanitize_error(e),
                        ),
                        agent_call,
                    )
                finally:
                    if on_chunk and hasattr(on_chunk, "final_flush"):
                        on_chunk.final_flush()
                    if not self._is_screening_task_cancelled(context):
                        completed += 1
                        if on_progress:
                            on_progress(
                                completed,
                                total_tasks,
                                Message("ai_progress_done", {"done": completed, "total": total_tasks}),
                            )

        # Batch task creation to avoid unbounded coroutine explosion
        _BATCH_SIZE = 20
        # AI-05: 批内周期性预算复查 + 增量落账节奏（与批次粒度一致，20 股一次）。
        # 预算复查必须在每批累计落账之后进行——落账使累计成本单调更新，复查读到最新值。
        # 增量落账将「崩溃丢账」损失从整批收敛到至多一批（20 股）成本。
        results: list = []

        # F4-ST-001: try/finally 确保任何路径（含 CancelledError）下 news_tasks 被清理，
        # 避免后台 HTTP 任务句柄/连接泄漏。gather_return_exceptions_propagating_cancel
        # 在 CancelledError 时直接 raise，若无 try/finally，下方 for 循环与
        # _cancel_orphan_news_tasks 调用将不会执行（成为死代码）。
        try:
            budget_hit_early = False
            for batch_count, batch_start in enumerate(range(0, len(all_records), _BATCH_SIZE), start=1):
                self._raise_if_screening_cancelled(context)
                # AI-05: 批开始前快照 usage 四量，批结束 diff 得本批增量（落账差量）。
                usage_snapshot = (
                    ai_usage_cluster["calls"],
                    ai_usage_cluster["tokens"],
                    ai_usage_cluster["cost_cny"],
                    ai_usage_cluster["unpriced_calls"],
                    ai_usage_cluster["unpriced_tokens"],
                )
                batch = all_records[batch_start : batch_start + _BATCH_SIZE]
                batch_tasks = [asyncio.create_task(analyze_one(row_data)) for row_data in batch]
                batch_results = await gather_return_exceptions_propagating_cancel(*batch_tasks)
                results.extend(batch_results)

                # AI-05: 批量落账差量（本批新耗用）。批内所有成本为正单调累加（R22），
                # 负差仅可能因模型切换/计价口径变化，记录 debug 供诊断。
                diff_cost = ai_usage_cluster["cost_cny"] - usage_snapshot[2]
                if diff_cost < 0:
                    logger.debug(
                        "[AIStrategyMixin] cost diff negative (model changed): %s",
                        diff_cost,
                    )
                # D6-05：新轨用量/成本已由 Executor 账本逐次落账，不再写旧 tracker
                # （避免双记账 / 封口期噪音）；旧轨维持增量落账。
                if batch_dispatch is None and ai_usage_cluster["calls"] > usage_snapshot[0]:
                    try:
                        await self._track_cost(
                            diff_cost,
                            unpriced_calls=ai_usage_cluster["unpriced_calls"] - usage_snapshot[3],
                            unpriced_tokens=ai_usage_cluster["unpriced_tokens"] - usage_snapshot[4],
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        # 增量落账失败不阻断批次（与批次末落账同语义），下批 diff 仍会重试累加
                        log_classified(
                            logger,
                            e,
                            "general",
                            "[AIStrategyMixin] Failed to persist batch AI cost delta: %s",
                        )

                # AI-05: 批内周期性预算复查——落账后累计单调更新，超限则软停剩余批次。
                # D04-04：仅旧轨复查（旧账本）；新轨预算由 Executor 逐次预留/落账，
                # 逐行以 ai_status="budget_blocked" 显式标记，故此处读旧账本即跨轨污染。
                if batch_dispatch is None and await self._ai_budget_exhausted():
                    logger.warning(
                        "[AIStrategyMixin] Monthly AI cost budget exhausted mid-batch (after %d batches) — stopping remaining candidates",
                        batch_count,
                    )
                    budget_hit_early = True
                    # 与入口 guard 语义一致：软停标记供 UI/夜间任务区分"预算超限"与"无候选"。
                    context["_ai_budget_exceeded"] = True
                    break

            if budget_hit_early:
                # 与入口 guard 语义一致：剩余候选标记 budget_exceeded，保留行供 UI 呈现。
                processed = batch_start + (len(batch) if "batch" in locals() else 0)
                remaining = all_records[processed:]
                if remaining:
                    logger.info(
                        "[AIStrategyMixin] Marking %d remaining candidates budget_exceeded",
                        len(remaining),
                    )
                    for row_data in remaining:
                        row = self._build_result_row(
                            row_data,
                            None,
                            error_reason=I18n.get("ai_budget_exceeded"),
                        )
                        row["ai_status"] = "budget_exceeded"
                        row["ai_score"] = None
                        results.append(row)

            # D3-02：停接候选已逐行标记未完成，这里聚合一条 warning 让 UI/历史
            # 回看知道「本轮部分候选未跑 AI」，不把已知不可信渲染成无信息（R21）。
            if legacy_stopped_count:
                context.setdefault("warnings", []).append(
                    Message("strategy_ai_legacy_stopped", {"count": legacy_stopped_count})
                )

            for res in results:
                # F4-ST-001: 防御性 — CancelledError 继承 BaseException 而非 Exception,
                # 若未来 gather 实现变化导致 CancelledError 漏入 results, 此处显式 raise (R2)
                if isinstance(res, asyncio.CancelledError):
                    raise res
                if isinstance(res, Exception):
                    # UX-2.3: on_card_error 已在 analyze_one 内调用, 此处仅日志
                    log_classified(
                        logger,
                        res,
                        "llm",
                        "[AIStrategyMixin] Task error (%s: %s)",
                    )
                elif isinstance(res, dict):
                    # D3-6/D3-7: analyze_one 已对 analyzed/rejected/failed 均返回 dict 行,
                    # 因此此处收集的即完整候选集（含否决与失败），不再仅筛出成功结果。
                    final_rows.append(res)

            logger.info(
                "[AIStrategyMixin] Complete. %d/%d processed, %d valid results",
                completed,
                total_tasks,
                len(final_rows),
            )
        finally:
            # F4-ST-001: 无论正常完成、CancelledError 或异常，都清理 news_tasks
            # _cancel_orphan_news_tasks 内部用 gather_for_shutdown_cleanup（清理语义，
            # 吞内部 CancelledError、不抛普通异常），finally 中安全
            await self._cancel_orphan_news_tasks(prefetched.news_tasks)

        # D3-02：最终结果提交前再确认一次取消——取消可能恰好在最后一批结束后到达，
        # 此时若正常返回，上层会把未完成的批结果当作成功提交/落库。
        self._raise_if_screening_cancelled(context)

        # D3-02：任何路径都不得返回无 ai_status 的裸候选集——save_results 会将其
        # 当作推荐结果落库，把「未 AI 复评」伪装成「AI 已通过」（R21）。取消路径已在
        # 批次入口/派发前直接抛 CancelledError；此处仅剩不可达兜底，仍显式标记未完成。
        if not final_rows:
            logger.warning(
                "[AIStrategyMixin] No AI result rows produced (candidates=%d) — marking legacy_stopped",
                len(all_records),
            )
            context.setdefault("warnings", []).append(
                Message("strategy_ai_legacy_stopped", {"count": len(all_records)})
            )
            return candidates_df.assign(
                ai_score=None,
                ai_status="legacy_stopped",
                conclusion_label=None,
            )

        result_df = pd.DataFrame(final_rows)

        # D4-M3 可追溯：把本批次学习上下文元数据（样本 ID / 学习开关状态）附为批次级列，
        # 由 ReviewManager.save_results 合并进 params_snapshot。UI 表格经 _HIDDEN_COLS 隐藏该列。
        if learning_meta is not None:
            result_df["learning_context_meta"] = pd.Series(
                [learning_meta] * len(result_df),
                index=result_df.index,
                dtype=object,
            )

        # Log partial analysis: if some stocks were skipped due to errors,
        # record it in logs so downstream consumers (UI, CSV, DB) are not polluted.
        error_count = total_tasks - len(final_rows)
        if error_count > 0:
            logger.info(
                "[AIStrategyMixin] Partial analysis: %d/%d stocks skipped or failed",
                error_count,
                total_tasks,
            )

        # 排序规则：analyzed → rejected → failed → budget_exceeded → legacy_stopped，
        # 同 ai_status 内按 ai_score 降序。
        # ai_status 为字符串，"analyzed/failed/rejected" 的字典序与目标顺序不一致（f<r），
        # 故用显式次序映射；ai_score=None (failed/legacy_stopped) 在 pandas 中始终排最后。
        _AI_STATUS_ORDER = {
            "analyzed": 0,
            "rejected": 1,
            "failed": 2,
            "budget_exceeded": 3,
            # S4 新链显式枚举状态（D6-05）：必须收录，否则排序键为 NaN 落到末尾，
            # 与既有「未完成」分区次序不一致。
            "unsupported": 4,
            "budget_blocked": 5,
            "policy_blocked": 6,
            "unavailable": 7,
            "legacy_stopped": 8,
        }
        order_series = result_df["ai_status"].map(_AI_STATUS_ORDER)

        # AI-03(完整版): 本次选股实际消耗的 LLM 调用次数、token 总量与货币成本回写 context,
        # 供 UI ViewModel 在策略完成后读取并展示。仅当确有成功调用才回写,
        # 避免「一次未发起调用」被 UI 误读为「消耗 0 次」。
        # cost 为浮点元；持久化落账已在每批完成后以增量方式执行（AI-05 增量落账），
        # 此处仅展示回写、不再重复调 _track_cost（避免重复记账）。
        if ai_usage_cluster["calls"] > 0:
            context["_ai_usage_summary"] = {
                "calls": ai_usage_cluster["calls"],
                "tokens": ai_usage_cluster["tokens"],
                "cost_cny": round(ai_usage_cluster["cost_cny"], 4),
                "unpriced_calls": ai_usage_cluster["unpriced_calls"],
                "unpriced_tokens": ai_usage_cluster["unpriced_tokens"],
            }

        return (
            result_df.assign(_ai_order=order_series)
            .sort_values(["_ai_order", "ai_score"], ascending=[True, False])
            .drop(columns=["_ai_order"])
        )

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE)
    async def retry_single(self, stock_name: str, context: dict) -> None:
        """UX-2.3: 重试单股 AI 分析。

        v3: 不走 run_ai_analysis（会覆盖本批次缓存），改为按 context 的批次身份
        （``_ai_operation_id``）复用所属批次的 prefetched 直接调 ``_mixin_analyze_single``。
        避免重新预取 news/history（节省网络开销）+ 避免批次态被其它批次覆盖。
        """
        on_card_error = context.get("on_card_error")  # R1-7: 前移到早退检查之前
        # D04-11: 按批次身份取运行态，禁止串用其它批次的 candidates/prefetched（as_of 错配）。
        batch_state = self._resolve_batch_state(context)
        if batch_state is None or batch_state.candidates_df is None or batch_state.prefetched is None:
            logger.warning("[AIStrategyMixin] retry_single: no cached batch state")
            if on_card_error:
                on_card_error(stock_name, I18n.get("ai_card_analysis_failed"))
            return
        df = batch_state.candidates_df
        # 最小快照/回测候选表可能无 name 列：优先按 ts_code 匹配，name 存在时再补充匹配。
        if "ts_code" in df.columns:
            mask = df["ts_code"] == stock_name
            if "name" in df.columns:
                mask = mask | (df["name"] == stock_name)
        else:
            mask = pd.Series(False, index=df.index, dtype=bool)
        single_records = df.loc[mask].to_dict("records")
        if not single_records:
            logger.warning("[AIStrategyMixin] retry_single: stock %s not found", stock_name)
            if on_card_error:
                on_card_error(stock_name, I18n.get("ai_card_analysis_failed"))
            return
        row_data = single_records[0]
        prefetched = batch_state.prefetched
        ai_client = AIService()
        dp = context.get("data_processor") or batch_state.data_processor
        # F34/AC23：重试 = 原批次下的新轮次调用（同一 operation_id 关联原股，
        # 新 turn/call_id 形成独立费用链；无缓存批次身份时不伪造身份）。
        _retry_code = str(row_data.get("ts_code") or "")
        retry_agent_call = (
            batch_state.stock_agent_batch.for_stock(_retry_code, new_turn=True)
            if batch_state.stock_agent_batch is not None and _retry_code
            else None
        )
        # F04/D6-05：重试与批量同源判定执行轨道——统一调度链 active 且场景路由启用时
        # 走新轨（候选资格 / 逐次外发授权 / 月度预算门由 Executor 承担），不再套旧链
        # _preflight_cloud_call 的旧全局 ai_api_key / 旧 AIUsageTracker 门控，否则
        # 纯新轨用户点击单股重试会被直接拒绝。
        from core.model_management_types import LegacyDispatchBlockedError  # lazy-import
        from services.ai_service.scenario_dispatch import resolve_analysis_track  # lazy-import

        retry_dispatch: ScenarioDispatch | None
        try:
            retry_dispatch = await resolve_analysis_track()
        except asyncio.CancelledError:
            raise
        except LegacyDispatchBlockedError as e:
            # 分派/准入明确阻断（draining_stop / refused / read_failed / route_incomplete）：
            # AI 功能明确不可用——显式失败，不降级伪装成功（R21）。
            logger.info(
                "[AIStrategyMixin] retry_single dispatch stopped (admission=%s)",
                e.admission,
            )
            if on_card_error:
                dispatch_key = (
                    "ai_dispatch_route_incomplete"
                    if e.admission == "route_incomplete"
                    else "ai_legacy_dispatch_stopped"
                )
                on_card_error(stock_name, I18n.get(dispatch_key))
            return
        if retry_dispatch is None:
            # D4-M2: 旧轨重试同样必须通过云端/政策/预算 guard——若跳过预算检查，预算
            # 上限可被点击次数无限突破；跳过 provider 确认则数据可能外发至未授权对象。
            block_reason = await self._preflight_cloud_call(context)
            if block_reason is not None:
                logger.warning("[AIStrategyMixin] retry_single blocked by guard: %s", block_reason)
                if on_card_error:
                    on_card_error(stock_name, I18n.get(block_reason))
                return
        # P1-1: retry_single 不调用 on_card_start（避免重复建卡）。
        # 调用方（ScreenerViewModel.retry_single_stock）已先将失败卡复用为占位卡；
        # 重试语义是"更新已有卡"，此处再触发 on_card_start（start_stream_card 追加）
        # 会造成同名股票出现两张卡。
        on_result = context.get("on_result") or context.get("on_stream_result")
        name_str = row_data.get("name", row_data.get("ts_code", "?"))
        try:
            ts_code = row_data.get("ts_code")
            hist_df = prefetched.history.get(ts_code, pd.DataFrame())
            news_list: list = []
            news_ok = True
            if ts_code in prefetched.news_tasks:
                news_task = prefetched.news_tasks[ts_code]
                if news_task.done() and news_task.cancelled():
                    # UX-2.3 v4 P1-1: 原 news task 已被 cancel（批次取消场景），降级重新拉取
                    if prefetched.news_as_of:
                        try:
                            news_list = await NewsFetcher.get_stock_news(ts_code, limit=5, as_of=prefetched.news_as_of)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            log_classified(
                                logger,
                                e,
                                "network",
                                "[AIStrategyMixin] retry_single re-fetch news failed (%s: %s) for %s, degrading to empty news context",
                                ts_code,
                            )
                            news_list = []
                            news_ok = False
                    else:
                        news_list = []
                        news_ok = False
                else:
                    # task 未完成或正常完成，await 复用（CancelledError 由外层传播）
                    try:
                        news_list, news_ok = await news_task
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        log_classified(
                            logger,
                            e,
                            "network",
                            "[AIStrategyMixin] retry_single await news task failed (%s: %s) for %s, degrading to empty news context",
                            ts_code,
                        )
                        news_list = []
                        news_ok = False
            elif prefetched.news_as_of:
                try:
                    news_list = await NewsFetcher.get_stock_news(ts_code, limit=5, as_of=prefetched.news_as_of)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log_classified(
                        logger,
                        e,
                        "network",
                        "[AIStrategyMixin] retry_single re-fetch news failed (%s: %s) for %s, degrading to empty news context",
                        ts_code,
                    )
                    news_list = []
                    news_ok = False
            row_data["_ai_news_ok"] = news_ok
            res = await self._mixin_analyze_single(
                row_data,
                dp,
                ai_client,
                prefetched,
                history_df=hist_df,
                news=news_list,
                # D4-M2 配套（M16-F1）：重试与批量共用同一 prompt override 读取/校验，
                # 批量分析应用了用户自定义系统 prompt 时，单股重试保持同口径（否则
                # 同一批次内 AI 结论口径漂移）。
                ui_prompt_override=self._resolve_ui_prompt_override(context),
                vol_ratio_threshold=context.get("params", {}).get("vol_ratio_threshold", 1.7),
                # F04/D6-05：重试复用本次轨道判定快照，同请求单轨不混版。
                scenario_dispatch=retry_dispatch,
                agent_call=retry_agent_call,
            )
            if res is None:
                if on_card_error:
                    on_card_error(name_str, I18n.get("ai_card_analysis_failed"))
                return
            result_row = self._attach_stock_agent_call(self._build_result_row(row_data, res), retry_agent_call)
            # D4-M2: 旧轨重试成功同样计入旧 tracker 的月度成本与不可计价量
            # （与 run_ai_analysis 收尾 _track_cost 同口径）。failed 路径不产生有效调用，不计费。
            # D6-05：新轨（retry_dispatch 非 None）的用量与成本已由 Executor 账本逐次
            # 落账，此处不得再次写入旧 AIUsageTracker（避免双记账 / 封口期噪音）。
            if retry_dispatch is None and isinstance(res, dict) and res.get("ai_status") != "failed":
                cluster = {
                    "calls": 0,
                    "tokens": 0,
                    "cost_cny": 0.0,
                    "unpriced_calls": 0,
                    "unpriced_tokens": 0,
                    # Mi2（review-pr1073）：重试路径同样维护不可计价明细 map。
                    "unpriced_by_model": {},
                }
                self._accumulate_usage(cluster, res)
                if cluster["calls"] > 0 or cluster["unpriced_calls"] > 0:
                    try:
                        await self._track_cost(
                            cluster["cost_cny"],
                            unpriced_calls=cluster["unpriced_calls"],
                            unpriced_tokens=cluster["unpriced_tokens"],
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        # 成本持久化失败不阻断结果交付（仅记录），与批量路径一致
                        log_classified(
                            logger,
                            e,
                            "general",
                            "[AIStrategyMixin] retry_single failed to persist cost to tracker: %s",
                        )
            if on_result:
                # D3-6: _build_result_row 不再返回 None（score==0 亦视为 rejected 行）。
                # 调用方 retry_single_stock 已把失败卡转为 is_analyzing=True 占位卡，
                # 此处 on_result 更新该卡状态，不再依赖 score==0 判定失败。
                on_result(result_row)
        except asyncio.CancelledError:
            raise  # R2 合规
        except Exception as e:
            if on_card_error:
                on_card_error(name_str, DataSanitizer.sanitize_error(e))
            log_classified(
                logger,
                e,
                "llm",
                "[AIStrategyMixin] retry_single failed (%s: %s)",
                exc_info=True,
            )

    async def _preflight_cloud_call(self, context: dict) -> str | None:
        """云端调用前置检查，返回阻断原因 i18n key（None 表示放行）。

        批量路径（run_ai_analysis）与 retry_single 必须共用同一套 guard：
        重试若跳过预算检查，预算上限会被点击次数无限突破；跳过 provider 确认
        则数据可能外发至未授权对象。此方法仅做静态检查，不产出 UI 通知——
        由调用方据此触发 on_card_error / on_progress。
        """
        if not AIService().is_cloud_available():
            # MAJOR-04（review09-24 维度04）：仅本地模式走能力边界提示，其余维持
            # 「未配置」，与 run_ai_analysis 入口文案保持一致。
            if ConfigHandler.is_ai_local_only_mode():
                return "ai_local_only_capability_boundary"
            return "ai_not_configured"
        ack_providers = collect_cloud_ack_providers(ConfigHandler.get_llm_provider())
        if not all(ConfigHandler.is_ai_external_acknowledged(provider=p) for p in ack_providers):
            return "ai_external_acknowledgment_prompt"
        await self._ensure_cost_tracker_engine()
        if await self._ai_budget_exhausted():
            return "ai_budget_exceeded"
        if await self._should_prompt_unpriced(context):
            # 保守提示：预算已设且本月存在不可计价调用 → 先向用户确认（本次运行一次）。
            # 有确认能力（UI 注入 on_ai_unpriced_ack_request）→ 用户确认后放行并置本次运行
            # 标记；无法确认（夜间任务 / 无 UI）→ 保守拒绝，不静默放行不可计量调用（R21）。
            if await self._confirm_unpriced(context):
                return None
            # B1（review-pr1073）：拒绝原因写 context 标志，夜间 _prediction_logic 据此可诊断。
            context["_ai_unpriced_prompt"] = True
            return "ai_budget_unpriced_prompt"
        return None

    async def _ensure_cost_tracker_engine(self) -> None:
        """经 EngineProvider 惰性注入 AIUsageTracker 的引擎。

        对抗审查修正：AIUsageTracker 不反向依赖 ``CacheManager`` 单例，engine 由
        调用方注入。此处经 ``engine_provider.get_engine`` 获取 CacheManager 登记的
        受管引擎，仅在引擎存在且未释放（R5 判活）时注入，避免在 disposed 引擎上持久化。
        """
        from data.persistence.engine_provider import is_disposed, get_engine as _provider_engine
        from services.ai_service.usage_tracker import AIUsageTracker  # lazy-import: 运行期依赖

        engine = _provider_engine()
        if engine is not None and not is_disposed(engine):
            AIUsageTracker().configure(engine=engine)

    async def _ai_budget_exhausted(self) -> bool:
        """本月累计成本是否已达月度预算上限。

        上限取自 ``ai_cost_limit_cny`` 配置（元，>0 时启用；None/0 视为不限制）。
        读取失败或未启用均按「未超限」处理（不软停, 不阻断 AI 分析）。
        """
        from services.ai_service.usage_tracker import AIUsageTracker  # lazy-import

        limit_cny = ConfigHandler.get_setting("ai_cost_limit_cny")
        if not limit_cny or limit_cny <= 0:
            return False
        month_cost_cents = await AIUsageTracker().get_month_cost_cents()
        return month_cost_cents >= round(limit_cny * 100)

    async def _should_prompt_unpriced(self, context: dict | None = None) -> bool:
        """是否应弹出「本月存在不可计价调用」保守确认提示。

        语义（用户拍板「保守 —— 提示确认」）：预算已设置（``ai_cost_limit_cny>0``）且
        本月存在不可计价调用时，即便未超限也要先向用户确认（不可计价量可能绕过预算护栏）。
        确认动作由 UI 层触发；确认标记的作用域为**本次运行**——同一运行内确认一次即不再
        重复提示，但下次 ``run_ai_analysis`` 会重置该标记并重新提示
        （review09-24 维度04 MINOR-02），避免「一次点击后本进程内花费无上限」。
        D04-11：确认标记按批次隔离（``BatchRunState.unpriced_acknowledged``），
        并发批次的确认互不放行；无批次态时回退到 ``_ai_unpriced_acknowledged``。
        """
        state = self._resolve_batch_state(context)
        acknowledged = state.unpriced_acknowledged if state is not None else self._ai_unpriced_acknowledged
        if acknowledged:
            return False
        limit_cny = ConfigHandler.get_setting("ai_cost_limit_cny")
        if not limit_cny or limit_cny <= 0:
            return False
        from services.ai_service.usage_tracker import AIUsageTracker  # lazy-import

        month_unpriced_calls, _ = await AIUsageTracker().get_month_unpriced()
        return month_unpriced_calls > 0

    async def _confirm_unpriced(self, context: dict) -> bool:
        """向用户确认「继续发起不可计价调用」（本次运行一次确认）。

        经 context 注入的 ``on_ai_unpriced_ack_request`` 协程（由 UI ViewModel 提供，
        与 SEC-01 的 ``on_ai_egress_ack_request`` 桥接同构）挂起等待用户决策：
        - 确认 ⇒ 置所属批次确认标记后返回 True（本次运行不再弹）；
        - 拒绝 ⇒ 返回 False；
        - 无确认能力（夜间任务 / 未注入回调）⇒ 返回 False（保守拒绝，不静默放行，R21）。
        R2：asyncio.CancelledError 直接传播，不被 except Exception 吞没。
        """
        ack_request = context.get("on_ai_unpriced_ack_request")
        if ack_request is None:
            return False
        try:
            confirmed = await ack_request()
        except asyncio.CancelledError:
            raise  # R2: 必须传播
        except Exception as e:
            # log_classified 自动填充前两个 %s（error code + 脱敏异常），勿额外传参。
            log_classified(
                logger,
                e,
                "llm",
                "[AIStrategyMixin] Unpriced ack request failed (%s: %s) — conservatively refusing to proceed",
            )
            return False
        if confirmed:
            state = self._resolve_batch_state(context)
            if state is not None:
                state.unpriced_acknowledged = True
            if state is None or state.batch_id == self._latest_batch_id:
                # 兼容镜像：无批次态或确认的是最新批次时同步旧属性（测试/旧调用语义）。
                self._ai_unpriced_acknowledged = True
        return confirmed

    @staticmethod
    def _accumulate_usage(ai_usage_cluster: dict, res: dict) -> None:
        """把一次成功 LLM 调用的消耗统一累加进 usage 聚簇（批量 + 重试共用）。

        - ``usage`` 存在 → 无条件计数 calls / tokens；
        - ``cost`` 为 int/float（含 0.0，即 ``cost is not None``）→ 计入 ``cost_cny``；
          免费模型 cost==0.0 属已计价，走成本记账归零，不误计 unpriced（对齐 litellm 语义）；
        - ``cost`` 为 None（不可计量，R21）→ 计入 ``unpriced_calls``/``unpriced_tokens``，
          避免「不可计量」被呈现为「零成本」；同时经 ``res["model"]``（litellm_client 携带）
          聚合 ``unpriced_by_model`` 明细（Mi2，供诊断"哪些模型无法计价"）。

        R2-I05：``duplicate_submission`` 结果来自同一研究请求（会话/轮次/批次/股票
        相同）的重复提交，费用事实已由原请求的账本与月账承载——此处不得再次累加，
        否则同一请求被双计费。
        """
        if res.get("duplicate_submission") is True:
            return
        usage = res.get("usage")
        if not usage or not isinstance(usage, dict):
            return
        ai_usage_cluster["calls"] += 1
        # D6-05/R21：新链 usage 可能显式携带 total_tokens=None（上游未报告完整用量）。
        # 此时不得按 0 累加 token（把「未知」伪装成「零」），仅计数 calls。
        raw_tokens = usage.get("total_tokens")
        total_tokens = (
            int(raw_tokens) if isinstance(raw_tokens, (int, float)) and not isinstance(raw_tokens, bool) else None
        )
        if total_tokens is not None:
            ai_usage_cluster["tokens"] += total_tokens
        cost = res.get("cost")
        if cost is not None and isinstance(cost, (int, float)):
            ai_usage_cluster["cost_cny"] += float(cost)
        else:
            # SEC/R21: 不可计价（cost None / 非数值）必须计数，否则「不可计量」被呈现为「零成本」。
            ai_usage_cluster["unpriced_calls"] += 1
            if total_tokens is not None:
                ai_usage_cluster["unpriced_tokens"] += total_tokens
            # Mi2（review-pr1073）：model→calls 明细计数（litellm_client result 带 model 键）。
            model = res.get("model")
            if isinstance(model, str) and model:
                by_model = ai_usage_cluster.get("unpriced_by_model")
                if isinstance(by_model, dict):
                    by_model[model] = by_model.get(model, 0) + 1

    async def _track_cost(
        self,
        cost_cny: float | None,
        unpriced_calls: int = 0,
        unpriced_tokens: int = 0,
    ) -> None:
        """将本次耗用的成本（元）与不可计价量计入 AIUsageTracker 本月累计。

        - ``cost_cny`` 非 None（含 0.0 免费）→ 按「元」累加，由 tracker 把分以下余数
          跨批/跨重试进位后以整数分落账（D06-11：逐次 ``round(元*100)`` 会把低价模型
          的小批/单股重试余数丢弃，累计账单偏低甚至归零，R21）。批量路径传本批差量、
          重试路径传本次单股成本，两者共用同一余数账；
        - ``None``（不可计量）不累计成本；
        - ``unpriced_calls > 0`` → 累计不可计价调用量与 tokens（R21 诚实兜底，
          修正原「0 元不写库」导致的不可计价记账缺失）。
        """
        from services.ai_service.usage_tracker import AIUsageTracker  # lazy-import

        tracker = AIUsageTracker()
        # N1（review-pr1073）：cost_cny > 0 才写成本账——cost_cny==0.0（免费模型）跳过分
        # 转为 0 的记账写入（账目无意义写零），等价于"归零记账"，与成本语义不冲突。
        if cost_cny is not None and cost_cny > 0:
            await tracker.add_cost_cny(cost_cny)
        if unpriced_calls > 0:
            await tracker.add_unpriced(unpriced_calls, unpriced_tokens)

    @staticmethod
    async def _cancel_orphan_news_tasks(news_tasks: dict) -> None:
        """Cancel any orphan news fetch tasks that were never awaited.

        R2 合规：调用 ``task.cancel()`` 后必须 ``await`` 被取消的 task 实际终止，
        避免 HTTP 连接/文件句柄等资源泄漏（被取消的 task 仍可能持有资源直到调度器回收）。
        幂等：已完成的 task 被跳过，重复调用不会重复 cancel 或抛异常。
        """
        pending = [task for task in news_tasks.values() if not task.done()]
        if not pending:
            return
        for task in pending:
            task.cancel()
        # 等待被取消的 task 完成；CancelledError 和其他异常都被吞没（已记录日志或预期）
        await gather_for_shutdown_cleanup(*pending)

    @staticmethod
    def _build_result_row(
        row_data: dict,
        res: object,
        *,
        error_reason: str | None = None,
    ) -> dict:
        """把单股 AI 结果组装为结果行。

        D3-6: 不再以 score==0 作为丢弃判据。结果行始终保留原始候选列，
        并通过 ai_status 表达单股 AI 结论：

        - ai_status="analyzed": res 为正常 dict 且 score>0，携带 ai_score/ai_reason/confidence/thinking
        - ai_status="rejected": res 为正常 dict 且 score==0（模型明确否决），ai_score=0，ai_reason 保留否决理由
        - ai_status="failed":   res 为 None/异常，或 stock_analysis 失败分支的 dict
                                （含 error 字段 / ai_status="failed"），或成功返回但 score 缺失/不可解析
                                （R21：不把"没打分"伪装成"否决"），ai_score=None，ai_reason 承载错误分类
        - ai_status="unsupported": res 为 stock_analysis 能力边界分支的 dict
                                （ai_status="unsupported"，如仅本地模式下个股深度分析
                                不可用），ai_score=None，ai_reason 承载能力边界说明
                                （R21：不把"能力边界不支持"伪装成"失败/无结果"）
        - ai_status="budget_blocked" / "policy_blocked" / "unavailable": S4 新链候选
                                预算 / 外发授权 / 可用性拦截的显式枚举状态，原样保留
                                （R21：不覆写为 "failed"），conclusion_label=None

        MAJOR-01（输出契约统一）：额外写入 ``conclusion_label``（模型结论枚举，由
        ``validate_ai_analysis_response`` 规范化）。失败/未打分路径置 None（R21），正常
        路径透传模型结论。该字段正交于 ai_status（三态仍由 score 决定），不改变分区语义。

        返回始终为 dict（保留原始行全部字段），不再返回 None。
        """
        row_dict = dict(row_data)

        # S4 统一场景链（s4_plan §3.3）：execution_metadata 透传（analyze_stock 新链
        # 返回的 8 键程序字段，模型输出不可覆写）。旧链 / 缺失 / 非 dict 不设键——
        # save_results 提取为 None → SQL NULL（「未记录」分支，R21 不伪装）。
        if isinstance(res, dict) and isinstance(res.get("execution_metadata"), dict):
            row_dict["execution_metadata"] = res["execution_metadata"]

        # 失败/未完成路径：保留原始候选行，填充 failed 状态
        if isinstance(res, Exception) or res is None:
            row_dict["ai_status"] = "failed"
            row_dict["ai_score"] = None
            row_dict["ai_reason"] = error_reason or ""
            row_dict["thinking"] = ""
            row_dict["confidence"] = None
            row_dict["conclusion_label"] = None
            return row_dict

        # MAJOR-04 / D6-05：程序判定的显式枚举状态必须原样保留，不得被下方 error
        # 字段判定覆写为运行异常 "failed"（R21）：
        # - unsupported：能力边界（如仅本地模式下个股深度分析不可用）；
        # - budget_blocked / policy_blocked / unavailable：S4 新链候选预算 / 外发授权 /
        #   可用性拦截（stock_analysis._scenario_ai_status）。
        # 这些分支的 score/confidence 均为 None，conclusion_label 不适用 → None。
        if isinstance(res, dict):
            explicit_status = res.get("ai_status")
            if explicit_status in {"unsupported", "budget_blocked", "policy_blocked", "unavailable"}:
                row_dict["ai_status"] = explicit_status
                row_dict["ai_score"] = None
                row_dict["ai_reason"] = str(res.get("error") or error_reason or "")
                row_dict["thinking"] = ""
                row_dict["confidence"] = None
                row_dict["conclusion_label"] = None
                return row_dict

        # 失败 dict 路径（stock_analysis 失败分支返回）：显式标记 ai_status="failed"
        # 或携带 error 字段（如 "All LLM providers unavailable" / "Analysis timeout"）。
        # 这些 dict 的 score 已为 None，不能按 score==0 判为"AI 否决"（AI-01）——
        # 否则"AI 没跑成"会被伪装成"AI 结论是否决"，污染复盘与误导用户。
        if isinstance(res, dict) and (res.get("ai_status") == "failed" or res.get("error")):
            row_dict["ai_status"] = "failed"
            row_dict["ai_score"] = None
            row_dict["confidence"] = None
            row_dict["ai_reason"] = str(res.get("error") or error_reason or "")
            row_dict["thinking"] = ""
            row_dict["conclusion_label"] = None
            return row_dict

        summary_raw = res.get("summary", "")  # type: ignore[union-attr]
        summary = str(summary_raw) if summary_raw else ""
        confidence = res.get("confidence")  # type: ignore[union-attr]
        # AI-02 / MINOR-01（R21 纵深防御）：越界或非数值置信度置 None，不钳位——正常链路已由
        # validate_ai_analysis_response 归一化（0~1 概率口径按比例换算为百分数，越界置 None）。
        # 此处兜底保证绕过校验的调用同样不把"模型失控输出"钳位成满置信度，与 score 的处理一致。
        # D04-11：bool 是 int 子类（isinstance(True, int) is True），模型返回 true/false 会被当作
        # 1%/0% 置信度落库（R21 缺失值伪装），故显式排除，与越界/非数值同语义置 None。
        if isinstance(confidence, bool) or not (isinstance(confidence, (int, float)) and 0 <= float(confidence) <= 100):
            confidence = None
        uncertainty = res.get("uncertainty_factors")  # type: ignore[union-attr]

        if confidence is not None:
            summary = f"[{I18n.get('ai_confidence_label')}: {confidence}%] {summary}"
        if uncertainty:
            if isinstance(uncertainty, list):
                uncertainty_str = ", ".join(str(u) for u in uncertainty if u)
            else:
                uncertainty_str = str(uncertainty).strip()
            if uncertainty_str and uncertainty_str not in [
                "",
                "None",
                I18n.get("ai_none_risk"),
                I18n.get("ai_none_risk_period"),
                "[]",
            ]:
                summary += f" ({I18n.get('ai_risk_label')}: {uncertainty_str})"

        # D3-6: score==0 表示模型明确否决，不再丢弃；得分>0 为 analyzed
        # 三态区分：None = 模型未打分（视为分析未完成，failed）；0 = 模型明确否决；>0 = 正常。
        # 不用 res.get("score", 0) 的默认值——缺省 0 会把"没打分"伪装成"否决"（R21）。
        # D04-11：同 confidence——bool 亦为 int 子类，true/false 不得被当成 1/0 分落库
        # （R21：不把布尔缺失伪装成"模型明确否决 score==0"）。
        score_val = res.get("score")  # type: ignore[union-attr]
        if score_val is None or isinstance(score_val, bool) or not isinstance(score_val, (int, float)):
            row_dict["ai_status"] = "failed"
            row_dict["ai_score"] = None
            row_dict["ai_reason"] = summary or I18n.get("ai_card_no_score")
            row_dict["thinking"] = str(res.get("thinking", "") or "")  # type: ignore[union-attr]
            row_dict["confidence"] = None
            row_dict["conclusion_label"] = None
            return row_dict
        score_float = float(score_val)
        if not (0 <= score_float <= 100):
            # R21（纵深防御）：越界评分是模型失控信号，正常链路已由 validate_ai_analysis_response
            # 置 None；此处兜底同语义——置 None 按"未打分"处理，不把违规输出钳位成满分/否决。
            row_dict["ai_status"] = "failed"
            row_dict["ai_score"] = None
            row_dict["ai_reason"] = summary or I18n.get("ai_card_no_score")
            row_dict["thinking"] = str(res.get("thinking", "") or "")  # type: ignore[union-attr]
            row_dict["confidence"] = None
            row_dict["conclusion_label"] = None
            return row_dict
        score_int = round(score_float, 1)
        row_dict["ai_status"] = "rejected" if score_val == 0 else "analyzed"
        row_dict["ai_score"] = score_int
        row_dict["conclusion_label"] = res.get("conclusion_label")  # type: ignore[union-attr]
        row_dict["ai_reason"] = summary
        thinking_raw = res.get("thinking", "")  # type: ignore[union-attr]
        row_dict["thinking"] = str(thinking_raw) if thinking_raw else ""
        # AI-02 / MINOR-01: 缺失或越界一律 None（R21），不钳位、不取整截断；已在函数上方归一化。
        row_dict["confidence"] = round(float(confidence), 1) if confidence is not None else None
        # D4-M3 可追溯：直接分析路径（stock_analysis 自取学习上下文）逐行携带注入元数据。
        if isinstance(res, dict) and "learning_context_meta" in res:
            row_dict["learning_context_meta"] = res["learning_context_meta"]
        return row_dict

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE)
    async def _mixin_analyze_single(
        self,
        row: dict,
        dp,
        ai_client: AIService,
        prefetched: PreFetchedContext,
        on_chunk: Callable | None = None,
        history_df: pd.DataFrame | None = None,
        news: list | None = None,
        ui_prompt_override: str | None = None,
        vol_ratio_threshold: float = 1.7,
        scenario_dispatch: "ScenarioDispatch | None" = None,
        agent_call: StockAgentCall | None = None,
    ):
        """
        Analyze a single stock. Fetches history, tech indicators, news,
        capital flow, financials, then calls AI with strategy-specific context injected.

        Args:
            row: Dict of stock data for a single candidate.
            dp: DataProcessor instance.
            ai_client: AIService instance.
            prefetched: PreFetchedContext containing all pre-fetched batch data.
            on_chunk: Optional streaming callback.
            history_df: Optional pre-fetched history DataFrame.
            news: Optional pre-fetched news list.
            ui_prompt_override: Optional user-provided prompt override.
            scenario_dispatch: Optional batch-frozen scenario dispatch snapshot
                (F04: passed through to ``analyze_stock`` so the whole batch shares
                one ExecutionSnapshot; ``None`` lets analyze_stock self-dispatch).
            agent_call: F34/AC23 单股调用身份（批次入口预存，keyword 透传两层
                ``analyze_stock``）；``None`` 表示旧兼容调用（一次调用一个新意图）。
        """
        try:
            ts_code = row["ts_code"]

            # 1. History (60 trading days)
            # R24/D04-01：历史时点（回测或显式历史 as-of）缺 trade_date 时禁止以
            # end_date=None 调 get_stock_history——DAO 会无界查到今日（前视）。
            # 按缺失处理并显式告警，由技术面既有「数据不足」哨兵表达（R21）。
            if history_df is None or history_df.empty:
                if prefetched.is_backtest and prefetched.trade_date is None:
                    logger.warning(
                        "[AIStrategyMixin] %s: 历史时点缺少 trade_date，跳过历史行情取数（R24，不得回退最新数据）",
                        row.get("ts_code"),
                    )
                    history_df = pd.DataFrame()
                else:
                    req_days = getattr(self, "required_history_days", 60)
                    history_df = await dp.get_stock_history(ts_code, days=req_days, end_date=prefetched.trade_date)

            # 2. Technical Indicators (pointwise)
            # D1/D3 (OSS-05 收敛)：get_macd/get_kdj 委托 Polars 正本后第三返回值
            # 变为 ×2 macd 柱，且预热期/一字板场景可能显式返回 None（R21）。
            # 缺失时省略对应字段，而非注入 "k: nan" 或伪造中性值。
            trend_signal, _, _ = TechnicalAnalysis.get_macd(history_df)
            kdj_signal, k, _d, j = TechnicalAnalysis.get_kdj(history_df)  # D 指标未用于上下文

            # get_kdj 对 df is None / len(df) < n 返回 ("UNKNOWN", 0, 0, 0)：0 是接口哨兵
            # 而非业务数值（R21），只判 is not None 放行会让 "k/j: 0" 以极端超卖语义进入
            # prompt。故以契约中的 "UNKNOWN" 判定整体可用性，不可用时按技术面既有
            # 「数据不足」约定（同 _compute_technical_structure）表达，且不写任何数值；
            # 真实 0（超卖）属正常枚举 + 数值，按值判哨兵会误删，故不按数值判定。
            tech_context: dict[str, object] = {"macd_signal": trend_signal}
            if kdj_signal != "UNKNOWN" and k is not None and j is not None:
                tech_context["kdj_signal"] = kdj_signal
                tech_context["k"] = round(k, 1)
                tech_context["j"] = round(j, 1)
            else:
                tech_context["kdj_signal"] = I18n.get("ai_data_insufficient")

            # 2b. Technical Structure (MA alignment + volume trend from history_df)
            tech_structure = _compute_technical_structure(history_df, vol_ratio_threshold=vol_ratio_threshold)
            tech_context.update(tech_structure)

            # 2c. RSI Oversold Features —— 仅在可证实复权价与收敛窗口下计算（D3-06 / R21）
            if history_df is not None and not history_df.empty:
                rsi_period = int(row.get("_rsi_period", 14))
                rsi_threshold = float(row.get("_rsi_threshold", 30.0))
                df_sorted = history_df.sort_values("trade_date", ascending=True)
                qfq_close: pd.Series | None = None
                _skip_reason: str | None = None
                if "adj_factor" not in df_sorted.columns:
                    _skip_reason = "复权因子缺失"
                elif len(df_sorted) < rsi_period * 5:
                    _skip_reason = "未达 RSI 收敛窗口(period*5)"
                else:
                    adj = pd.to_numeric(df_sorted["adj_factor"], errors="coerce")
                    if adj.isna().any() or not np.isfinite(adj.to_numpy(dtype=float)).all() or (adj <= 0).any():
                        _skip_reason = "复权因子不可信(空/非有限/非正)"
                    else:
                        qfq_status = qfq_series_status(adj)
                        if qfq_status == "identity":
                            qfq_close = df_sorted["close"].astype(float)
                        elif qfq_status == "adjusted":
                            qfq_ratio = qfq_ratio_series(adj)
                            if qfq_ratio is None:
                                _skip_reason = "复权因子不可用"
                            else:
                                qfq_close = df_sorted["close"].astype(float) * qfq_ratio
                        else:
                            _skip_reason = "复权因子未知"
                if _skip_reason is None and qfq_close is not None:
                    rsi_features = TechnicalAnalysis.analyze_rsi_oversold_features(
                        qfq_close, period=rsi_period, threshold=rsi_threshold
                    )
                    row["_rsi_feature_text"] = rsi_features.get("feature_text", "")
                    row["_rsi_consecutive_days"] = rsi_features.get("consecutive_oversold_days", 0)
                    row["_rsi_days_since_healthy"] = rsi_features.get("days_since_healthy")
                    row["_rsi_stagnation"] = rsi_features.get("stagnation_detected", False)
                else:
                    # 跳过并标注；含「历史数据不足」以便 OversoldStrategy.get_ai_context 抑制该段
                    row["_rsi_feature_text"] = f"RSI 状态: 历史数据不足（{_skip_reason}），暂不解读超卖形态"
            else:
                row["_rsi_feature_text"] = ""

            # 3. News
            if news is None:
                news = await NewsFetcher.get_stock_news(ts_code, limit=5, as_of=prefetched.news_as_of)

            # 4. Concepts (use pre-fetched map)
            # R24：与 run_ai_analysis 预取同口径——回测不注入当前快照概念（表无生效日期），
            # 避免历史决策看到未来概念归属；同时不触发逐股兜底查询。
            concepts = []
            if not prefetched.is_backtest:
                if prefetched.concepts_map and ts_code in prefetched.concepts_map:
                    concepts = prefetched.concepts_map[ts_code]
                elif not prefetched.concepts_map:
                    cmap = await dp.cache.get_concepts([ts_code])
                    concepts = cmap.get(ts_code, [])

            # 5. Strategy-specific context (The Hook!)
            strategy_ctx = self.get_ai_context(row)

            # 5b. Registered context builders
            custom_context_blocks = []
            for name, builder in self._context_builders.items():
                try:
                    block_text, block_valid = builder(row, prefetched)
                    if block_valid and block_text:
                        custom_context_blocks.append(f"### {name}\n{block_text}")
                except Exception as e:
                    log_classified(
                        logger,
                        e,
                        "llm",
                        "[AIStrategyMixin] Context builder failed (%s: %s): name=%s",
                        name,
                    )

            if custom_context_blocks:
                strategy_ctx = strategy_ctx + "\n\n" + "\n\n".join(custom_context_blocks)

            # 6. Capital Flow (filter pre-fetched batch data by ts_code)
            # R24：无 trade_date 时预取阶段未取资金流（见 _ai_screen_pipeline），此处不构建文本；
            # 空文本经 AIService 既有「Data not available」分支跳过 <capital_flow> 段落注入。
            capital_labels: list[str] = []
            capital_flow_text = (
                _build_capital_flow_text(ts_code, prefetched.capital or {}, labels_out=capital_labels)
                if prefetched.trade_date is not None
                else ""
            )

            # 7. Financials (extract from stock_info which already has screening data)
            financial_labels: list[str] = []
            base_financials = _build_financials_text(row, labels_out=financial_labels)

            # 7a. Multi-Period Financial Trends (Phase 1.2)
            multi_period_labels: list[str] = []
            multi_period_text, multi_period_valid = await _build_multi_period_financials(
                ts_code,
                dp.cache,
                prefetched.auxiliary_data,
                as_of_date=prefetched.trade_date,
                labels_out=multi_period_labels,
            )

            # 7b. Auxiliary Data (Phase 1.2)
            auxiliary_labels: list[str] = []
            auxiliary_text, auxiliary_valid = await _build_auxiliary_data_text(
                ts_code,
                dp.cache,
                prefetched.auxiliary_data,
                as_of_date=prefetched.trade_date,
                labels_out=auxiliary_labels,
            )

            # 7c. Macro Context

            # Combine all financial context
            financials_parts = [base_financials]
            if multi_period_valid:
                financials_parts.append(
                    f"\n{I18n.get('ai_section_wrapper', title=I18n.get('ai_multi_period_trend'))}\n{multi_period_text}"
                )
                financial_labels.extend(multi_period_labels)
            if auxiliary_valid:
                financials_parts.append(
                    f"\n{I18n.get('ai_section_wrapper', title=I18n.get('ai_auxiliary_data'))}\n{auxiliary_text}"
                )
                financial_labels.extend(auxiliary_labels)
            if prefetched.macro_context:
                financials_parts.append(f"\n{prefetched.macro_context}")
                # Phase 2A.1 §4.1 v1.6.0 P0-1：拆分 ai_label_macro 为
                # ai_label_shibor（points_120，shibor 段落）+ ai_label_macro_full
                # （points_2000，cn_m/cn_cpi/cn_ppi 段落）。filter_available_labels
                # 按档位动态过滤（points_120 时 ai_label_macro_full 被移除）
                financial_labels.append("ai_label_shibor")
                financial_labels.append("ai_label_macro_full")

            financials_text = "\n".join(financials_parts)

            # 7d. History Feature Summary (Level-3: Factor Extraction + Summarization)
            history_labels: list[str] = []
            # DS-02 P3: 一次性批量拉取该股名称生效区间（非逐日查询），供历史 K 线涨跌停 as-of 判定
            name_ranges = None
            try:
                name_ranges = await dp.cache.stock_name_history_dao.get_name_ranges(ts_code)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(
                    "[ai_mixin] get_name_ranges failed, fallback to current-name ST tag: %s",
                    DataSanitizer.sanitize_error(e),
                )
            history_text = _build_history_text(
                history_df,  # type: ignore[arg-type]
                ts_code=ts_code,
                stock_name=row.get("name", ""),
                name_ranges=name_ranges,
                vol_ratio_threshold=vol_ratio_threshold,
                labels_out=history_labels,
                limit_df=prefetched.limit_df,
            )

            # 8. Build stock_info and call AI
            stock_info = dict(row)
            stock_info["concepts"] = concepts

            ai_result = await ai_client.analyze_stock(
                stock_info,
                tech_context,
                news,
                prefetched.global_context,
                strategy_context=strategy_ctx,
                capital_flow_text=capital_flow_text,
                financials_text=financials_text,
                history_text=history_text,
                on_chunk=on_chunk,
                history_context=prefetched.history_context,
                strategy_key=getattr(self, "key", None),
                include_global_context=self.should_include_global_context(),
                include_learning_context=self.should_include_learning_context(),
                ui_prompt_override=ui_prompt_override,
                is_backtest=prefetched.is_backtest,
                financial_labels=financial_labels,
                capital_labels=capital_labels,
                history_labels=history_labels,
                learning_strategy_name=getattr(self, "name_key", None),
                scenario_dispatch=scenario_dispatch,
                agent_call=agent_call,
            )
            return ai_result

        except asyncio.CancelledError:
            raise
        except (ConnectionError, TimeoutError, httpx.TimeoutException) as e:
            log_classified(
                logger,
                e,
                "llm",
                "[AIStrategyMixin] Network error (%s: %s) for %s",
                row.get("ts_code", "?"),
            )
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "llm",
                "[AIStrategyMixin] Analysis failed (%s: %s) for %s",
                row.get("ts_code", "?"),
                exc_info=True,
            )
            logger.debug("[AIStrategyMixin] Analysis failed traceback:", exc_info=True)
            return None
