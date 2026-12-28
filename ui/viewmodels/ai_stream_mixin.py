"""ScreenerViewModel AI 流式聚合 mixin（C3-4 拆分）。

从 ``screener_view_model.py`` 按职责拆出：策略筛选编排 ``run_strategy``/``cancel_strategy``、
流式卡片生命周期（``start_stream_card``/``append_stream_chunk``/``_flush_stream_card``/``_on_card_error``）、
AI 批量缓冲 ``_on_ai_result_stream``/``_flush_ai_buffer``、单股重试 ``retry_single_stock``/``schedule_retry``。

本 mixin 无独立状态，依赖宿主 VM 的共享成员（``_state``/``_full_results``/``_ai_buffer``/
``_stream_buffers``/``_set_state`` 等）；跨 mixin 方法（如 ``_update_pagination``、
``_sort_helper``）在组合实例上解析。``_state`` 以类级注解声明以满足类型检查
（沿用 observable_mixin.py 的 mixin 类型化惯例；其余共享成员访问为 pyright warning，
不构成 error 阻断）。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import replace
from functools import cached_property
from typing import TYPE_CHECKING, Any

import pandas as pd

from core.errors import StrategyParamError
from data.persistence.quality_gate import QualityGateError
from services.task_manager import TaskManager
from ui.agent_decision_arbiter import get_decision_arbiter
from ui.viewmodels import Message
from ui.viewmodels.screener_types import (
    LogEntry,
    RealtimeSnapshot,
    ScreenerState,
    StreamCard,
    _MAX_LOG_CARDS,
)
from utils.loop_local import get_loop_local
from utils.sanitizers import DataSanitizer
from utils.thread_pool import TaskType, ThreadPoolManager

if TYPE_CHECKING:
    from data.data_processor import DataProcessor
    from data.persistence.review_manager import ReviewManager
    from strategies.all_strategies import StrategyManager

logger = logging.getLogger(__name__)

# Stream card throttle
# NOTE(lazy): 流式节流 50ms (~20fps) 平衡流畅度与 reconcile 压力. ceiling: 策略结果行数 >5000 时 20fps 可能卡顿. upgrade: 行数突破 ceiling 或用户反馈卡顿时改 33ms/动态节流.
_STREAM_THROTTLE = 0.05  # seconds

# UX-02: 整批 AI 分析失败占比严格超过该阈值时, 在结果页顶部警告横幅提示
# 「AI 分析未能完成」, 避免用户在 50 行表格里自己数灰色行 (报告 04 §1.1 / 05 §1.2)。
_AI_FAILED_RATIO_BANNER_THRESHOLD = 0.30

#: 旧运行期确认在统一仲裁层的许可身份（R2-I04）：与研究决定共用唯一人工许可
#: 槽位，防止同一时刻出现两份可被批准的许可。它们不是 research round 决定
#: （无 execution/round），故以 ``begin_runtime_ack`` 登记而非 ``begin_submit``。
_RUNTIME_EGRESS_DECISION_ID = "runtime-egress-ack"
_RUNTIME_UNPRICED_DECISION_ID = "runtime-unpriced-ack"


def _settle_ack_future_fail_closed(future: asyncio.Future) -> None:
    """D09-06: 以 fail-closed（``False``）结算待决确认 Future。

    跨线程经 ``loop.call_soon_threadsafe`` 投递后可能已由 View 点击并发结算，
    因此回调内复查 ``done()`` 并容忍 ``InvalidStateError``（先到结果为准）。
    """

    if future.done():
        return
    try:
        future.set_result(False)
    except asyncio.InvalidStateError:
        # 并发 resolve 已结算（dispose 与点击竞态）：保留先到结果，不覆盖。
        return


def _build_ai_failed_banner_message(result_df: pd.DataFrame | None) -> Message | None:
    """UX-02: 整批 AI 分析失败占比超阈值时产出结果页横幅 Message (仅产 i18n key)。

    基于整批 ``result_df`` 而非当前页计算占比 (避免页码采样偏差)。以下情形返回
    ``None`` 不告警: 空表 / 无 ``ai_status`` 列 (HISTORY 历史记录或 AI 未启用,
    此时「未完成」属预期而非异常) / 无失败 / 占比未严格超过阈值。
    VM 不感知 locale (CLAUDE.md §3.2 MVVM), 文案经既有 ``state.warnings``
    通道由 View 按当前 locale 渲染。
    """
    if result_df is None or result_df.empty or "ai_status" not in result_df.columns:
        return None
    total = len(result_df)
    if total == 0:
        return None
    failed = int((result_df["ai_status"] == "failed").sum())
    if failed == 0 or failed / total <= _AI_FAILED_RATIO_BANNER_THRESHOLD:
        return None
    return Message("screener_ai_failed_banner", {"count": failed})


def _resolve_candidate_total(context: dict, strategy: Any) -> int:
    """UX-03/MINOR-02: 返回当前策略真实输入口径下的「筛选前候选规模」。

    与 ``PolarsBaseStrategy.filter`` 的数据源选择保持同构：基本面类策略
    (``requires_fundamental_coverage``) 实际消费 ``fundamental_screening_data``
    (以 stock_basic 为基表、财报 LEFT JOIN, 与 ``screening_data`` 口径/行数不同)；
    其余策略消费 ``screening_data``。「参数影响」分母须用策略真实输入, 否则
    基本面策略的「筛选前 N 只」失真 (review09-24 MINOR-02)。
    """
    key = (
        "fundamental_screening_data" if getattr(strategy, "requires_fundamental_coverage", False) else "screening_data"
    )
    pool = context.get(key)
    return len(pool) if pool is not None else 0


# CRITICAL-03: save_results 返回 0 时的定向归因表。仅收录「可由 ai_status 全体一致
# 直接推出」的状态；未收录者一律回退通用 key（R21：不臆造未知原因）。
_UNSAVED_STATUS_KEY_BY_AI_STATUS: dict[str, str] = {
    "budget_exceeded": "screener_done_not_saved_budget",
    "policy_not_acknowledged": "screener_done_not_saved_policy",
    # S4 新链显式枚举状态（D6-05）：预算 / 授权拦截归入对应原因；
    # 可用性拦截（unavailable）表示 AI 未跑成，与 failed 同归「分析失败」。
    "budget_blocked": "screener_done_not_saved_budget",
    "policy_blocked": "screener_done_not_saved_policy",
    "unavailable": "screener_done_not_saved_failed",
    "failed": "screener_done_not_saved_failed",
}

_UNSAVED_STATUS_KEY_GENERIC = "screener_done_not_saved"


def _column_has_truthy_value(series: pd.Series) -> bool:
    """判断 ``series`` 中是否存在「非缺失且为真」的元素。

    真值判定必须显式排除缺失值：``bool(float("nan"))`` 为 ``True``，故不得直接
    对原列调用 ``astype(bool)``；缺失的股票代码本身即数据缺陷、不构成可落库结果，
    故按「无有效值」保守处理（R21：不臆造具体原因）。``0`` / ``""`` 等 Python
    假值同样视为「无有效值」，与 ``ReviewManager.save_results`` 的
    ``if not ts_code: continue`` 语义一致。
    """
    for value in series.to_list():
        if value is None or value is pd.NaT or value is pd.NA:
            continue
        if isinstance(value, float) and value != value:  # NaN
            continue
        if value:
            return True
    return False


def _infer_unsaved_status_key(result_df: pd.DataFrame | None) -> str | None:
    """CRITICAL-03: ``save_results`` 落库 0 条时推断「未保存」提示的 i18n key。

    ``ReviewManager.save_results`` 仅持久化 ``ts_code`` 为真且
    ``ai_status ∈ {None, "analyzed", "rejected"}`` 的行（D4-C1 / MINOR-03：AI 明确
    否决的 rejected 行照常落库参与复盘）；因此结果表非空却落库 0 条，意味着没有任何
    行满足该条件。本函数只在**可由 ``ai_status`` 全体一致直接推出**时才返回定向 key，
    避免把未知原因误归因（R21）：

    - ``ts_code`` 列缺失，或该列真值判定后无一为真 → 通用 key（落库被跳过与 AI
      状态无关，归因到 AI 即误报）；
    - 缺 ``ai_status`` 列，或列内含缺失值 → 通用 key；
    - 去重后仅剩 ``{"rejected"}`` → ``None``（MINOR-03 后 rejected 行照常入库，
      生产调用方仅在 ``saved == 0`` 时调用本函数，而该情形不会与「全 rejected 且
      ``ts_code`` 有真值」并存；此分支为模块级函数的防御性兜底，保留中立语义不告警）；
    - 去重后仅剩 ``{"budget_exceeded"}`` / ``{"policy_not_acknowledged"}`` /
      ``{"failed"}`` → 对应定向 key；
    - 其余（含 ``budget_unpriced_prompt``、混合状态、``{"analyzed"}`` 等）→ 通用 key。

    Returns:
        定向（或通用）i18n key；归因为「业务正常」时返回 ``None``，由调用方改用
        中立文案而非告警。
    """
    if result_df is None or result_df.empty:
        return _UNSAVED_STATUS_KEY_GENERIC
    if "ts_code" not in result_df.columns:
        return _UNSAVED_STATUS_KEY_GENERIC
    if not _column_has_truthy_value(result_df["ts_code"]):
        return _UNSAVED_STATUS_KEY_GENERIC
    if "ai_status" not in result_df.columns:
        return _UNSAVED_STATUS_KEY_GENERIC
    statuses = result_df["ai_status"]
    if statuses.isna().any():
        return _UNSAVED_STATUS_KEY_GENERIC
    distinct = set(statuses.to_list())
    if len(distinct) != 1:
        return _UNSAVED_STATUS_KEY_GENERIC
    only_status = next(iter(distinct))
    if only_status == "rejected":
        return None
    return _UNSAVED_STATUS_KEY_BY_AI_STATUS.get(only_status, _UNSAVED_STATUS_KEY_GENERIC)


class AIStreamMixin:
    """AI 流式聚合职责（C3-4）。组合进 ``ScreenerViewModel``。"""

    AI_UPDATE_INTERVAL = 0.5  # Seconds

    _state: ScreenerState
    _full_results: pd.DataFrame | None
    _ai_buffer: list[dict]
    _discarded_buffer: list[dict]
    _stream_buffers: dict[str, dict]
    # UIR-F09-002: 数据集修订号（_full_results 被整体替换时递增，供排序写回判定过期）
    # 与实时快照（HISTORY 模式下容纳后台完成的运行结果，切回实时消费）。
    _dataset_revision: int
    _realtime_snapshot: RealtimeSnapshot | None
    _last_ai_update: float
    _flush_pending: bool
    _disposed: bool
    _background_tasks: set[asyncio.Task]
    _strategy_submitted: bool
    _active_task_id: str | None
    # VMS-F03: 运行 loading 所有权 token（与排序/历史共享的 _loading_owner 配对使用）。
    _run_loading_owner: object | None
    _begin_loading_operation: Callable[[], object]
    _release_loading_operation: Callable[[object | None], dict[str, bool]]
    _run_unique_key: str
    _last_ai_context: dict | None
    _last_strategy_key: str | None
    # D3-11: 最近一次运行的落库身份冻结（run_id / trade_date / params_snapshot /
    # exec_warnings / learning_meta / save_enabled / persisted）。单股重试成功时据此
    # 以同一 run_id 幂等补写，避免与主批次在途落库竞态。VM 内存态，不进 state。
    _last_run_persist: dict | None
    _retrying: bool
    _retrying_name: str | None
    _retrying_prev_error: str | None
    _retry_task: asyncio.Task | None
    strategy_mgr: StrategyManager
    review_mgr: ReviewManager
    _set_state: Callable[..., None]
    _update_pagination: Callable[..., None]
    _sort_helper: Callable[..., Any]
    _ensure_processor: Callable[[], Coroutine[Any, Any, DataProcessor]]
    _get_loop_or_none: Callable[[], asyncio.AbstractEventLoop | None]
    _on_background_task_done: Callable[[asyncio.Task], None]
    # SEC-01 gap3: 运行时 AI 外发确认的待决 Future（同一 asyncio loop，详见 _request_egress_ack）。
    _egress_ack_future: asyncio.Future | None = None
    # AI-01: 运行时「不可计价调用」保守确认的待决 Future（同 loop 桥接，详见 _request_unpriced_ack）。
    _unpriced_ack_future: asyncio.Future | None = None

    def clear_stream_cards(self) -> None:
        """Clear all stream cards and buffers (called on new run)."""
        self._stream_buffers.clear()
        self._set_state(stream_cards=(), stream_cards_truncated=False)

    def start_stream_card(self, name: str, is_analyzing: bool = False) -> None:
        """Create a new stream/placeholder card."""
        self._stream_buffers[name] = {"reasoning": "", "content": "", "last_flush": 0.0, "pending": False}
        card = StreamCard(name=name, is_analyzing=is_analyzing)
        # Task 8.4: 检测截断 — 新增卡片导致超出 _MAX_LOG_CARDS 时标记 truncated
        truncated = len(self._state.stream_cards) + 1 > _MAX_LOG_CARDS
        new_cards = ((*self._state.stream_cards, card))[-_MAX_LOG_CARDS:]
        self._set_state(
            stream_cards=new_cards,
            stream_cards_truncated=self._state.stream_cards_truncated or truncated,
        )

    def append_stream_chunk(self, name: str, chunk: str, is_reasoning: bool) -> None:
        """Accumulate LLM chunk, throttle-flush to state."""
        buf = self._stream_buffers.get(name)
        if not buf:
            return
        if is_reasoning:
            buf["reasoning"] += chunk
        else:
            buf["content"] += chunk
        now = time.time()
        if now - buf["last_flush"] >= _STREAM_THROTTLE:
            self._flush_stream_card(name)
        else:
            buf["pending"] = True

    def finalize_stream_card(self, name: str) -> None:
        """Force flush pending buffer (called by strategy on completion)."""
        buf = self._stream_buffers.get(name)
        if buf and buf.get("pending"):
            self._flush_stream_card(name)

    def _flush_stream_card(self, name: str) -> None:
        """Flush single card buffer to state."""
        buf = self._stream_buffers.get(name)
        if not buf:
            return
        # Guard: card may have been truncated by _MAX_LOG_CARDS; avoid orphan buffer + noop notify
        if not any(c.name == name for c in self._state.stream_cards):
            self._stream_buffers.pop(name, None)
            return
        new_cards = tuple(
            replace(c, reasoning=buf["reasoning"], content=buf["content"], is_analyzing=False) if c.name == name else c
            for c in self._state.stream_cards
        )
        self._set_state(stream_cards=new_cards)
        buf["last_flush"] = time.time()
        buf["pending"] = False

    def _on_stream_start_adapter(self, name: str):
        """Adapter for strategy's on_stream_start contract (returns on_chunk closure)."""
        self.start_stream_card(name, is_analyzing=False)

        def _on_chunk(chunk_text: str, is_reasoning: bool = False) -> None:
            self.append_stream_chunk(name, chunk_text, is_reasoning)

        _on_chunk.final_flush = lambda: self.finalize_stream_card(name)  # type: ignore[attr-defined]  # [reason: ai_mixin.py:576 用 hasattr 检查 final_flush]
        return _on_chunk

    def _on_card_start_adapter(self, name: str) -> None:
        """Adapter for strategy's on_card_start contract."""
        self.start_stream_card(name, is_analyzing=True)

    def _on_card_error(self, name: str, error: str) -> None:
        """UX-2.3: 单股 AI 分析失败时终结占位卡为错误状态。"""
        new_cards = tuple(
            replace(c, error=error, is_analyzing=False) if c.name == name and c.is_analyzing else c
            for c in self._state.stream_cards
        )
        self._set_state(stream_cards=new_cards)

    async def retry_single_stock(self, name: str) -> None:
        """UX-2.3: 重试单股 AI 分析。

        流程：防抖检查 → 策略一致性检查 → 复用失败卡片为占位卡 → 构建新 context
        （注入本次专用 on_result）→ 调用策略 retry_single → 就地替换既有结果行。
        """
        # 1. 防抖：重试中拒绝再次触发
        if self._retrying:
            logger.debug("[ScreenerVM] retry_single_stock: already retrying, skip")
            return
        # 2. 策略一致性检查：策略切换后 _last_candidates_df 已失效
        if self._last_strategy_key != self._state.selected_strategy:
            self._set_state(
                status_message=Message("ai_retry_strategy_changed"),
                status_color="warning",
            )
            return
        if not self._last_ai_context:
            return
        # R1-6: 策略能力检查前移到卡片转换之前，避免无 retry_single 时卡片卡在 is_analyzing
        strategy = self.strategy_mgr.get_strategy(self._state.selected_strategy)
        if not strategy or not hasattr(strategy, "retry_single"):
            logger.warning(
                "[ScreenerVM] retry_single_stock: strategy %s has no retry_single",
                self._state.selected_strategy,
            )
            return  # 卡片保持 error 状态，用户可切换策略或重试
        # UX-2.3 v4 P0-1: 将失败卡转为重试中占位卡（不删除，避免 on_card_error 找不到目标卡片）
        # 重试成功由 on_result 自然终结；重试失败由 on_card_error 重新标记 error
        # P1-1: 记录重试前的原始错误文案，供 select_strategy 取消重试时还原（VM 不感知 locale, §3.2）
        self._retrying_prev_error = next(
            (c.error for c in self._state.stream_cards if c.name == name and c.error), None
        )
        new_cards = tuple(
            replace(c, error=None, is_analyzing=True) if c.name == name and c.error else c
            for c in self._state.stream_cards
        )
        # UX-2.3: is_retrying 进 state，View 派生 run_disabled 禁用主运行按钮
        self._set_state(stream_cards=new_cards, is_retrying=True)
        self._retrying = True
        self._retrying_name = name  # P1-1: 记录重试中的占位卡名，供 select_strategy 取消时终结
        # 4. 构建新 context（替换 _task_id 和 on_progress，避免污染原批次）
        retry_context = dict(self._last_ai_context)
        retry_context["_task_id"] = None  # 不关联 TaskManager
        retry_context["on_progress"] = lambda c, t, m: None  # noop，不更新进度
        retry_context["strategy_key"] = self._last_strategy_key  # 透传给 retry_single
        # D16-001: 本次重试专用结果回调 —— 捕获结果行，待 retry_single 返回后在结果锁内
        # 就地替换既有行；不复用批量追加通道（_on_ai_result_stream → _flush_ai_buffer 的
        # concat 会保留原失败行，使同股同时出现在失败与推荐/排除分区）。
        captured_result: dict | None = None

        def _capture_retry_result(result_row: dict) -> None:
            nonlocal captured_result
            captured_result = result_row

        retry_context["on_result"] = _capture_retry_result
        retry_revision = self._dataset_revision
        # D3-11: 重试发起前捕获批量落库身份快照（重试 await 期间新运行可能替换
        # _last_run_persist，补写必须用原批次身份）。
        retry_persist_meta = self._last_run_persist
        # on_card_start / on_card_error 保持原回调（更新 StreamCard）
        # 5. 调用策略重试
        try:
            await strategy.retry_single(name, retry_context)
            if captured_result is not None:
                applied = await self._apply_single_retry_result(
                    name,
                    captured_result,
                    strategy_key=retry_context["strategy_key"],
                    dataset_revision=retry_revision,
                )
                # D3-11: 重试行已真实落地到表且原批次已落库时，以同一 run_id 幂等补写。
                if applied:
                    await self._persist_retry_result(
                        captured_result,
                        retry_context["strategy_key"],
                        retry_persist_meta,
                    )
        except asyncio.CancelledError:
            raise  # R2 合规（占位卡终结由 select_strategy 取消路径处理）
        except Exception as e:
            logger.error("[ScreenerVM] retry_single_stock failed: %s", DataSanitizer.sanitize_error(e), exc_info=True)
            # A-1: retry_single 抛异常时（含 try 块之前的异常）恢复卡片为 error 状态避免假死
            # _on_card_error 仅更新 is_analyzing=True 的卡片，成功路径不受影响
            self._on_card_error(name, DataSanitizer.sanitize_error(e))
            self._set_state(
                status_message=Message("ai_retry_failed"),
                status_color="error",
            )
        finally:
            self._retrying = False
            self._retrying_name = None
            self._set_state(is_retrying=False)

    def schedule_retry(self, name: str) -> None:
        """UX-2.3: 调度单股重试，task 加入 _background_tasks 跟踪（VM dispose 时自动取消）。

        同步签名以满足 Flet on_click 回调契约；内部经 loop.create_task 提交，
        task 加入 _background_tasks + _on_background_task_done 跟踪生命周期。
        """
        if self._retrying:
            return
        loop = self._get_loop_or_none()
        if loop is None:
            return  # 无事件循环（测试环境/已 disposed），静默跳过
        task = loop.create_task(self.retry_single_stock(name))
        self._retry_task = task
        self._background_tasks.add(task)
        task.add_done_callback(self._on_background_task_done)

    def cancel_retry(self) -> None:
        """UX-2.3: 取消当前正在执行的单股重试任务并清理重试状态上下文。"""
        if not self._retrying:
            return
        if self._retry_task is not None and not self._retry_task.done():
            self._retry_task.cancel()
        self._retry_task = None
        self._retrying = False
        # P1-1: 取消重试后终结占位卡（否则 is_analyzing=True 卡永久停留在"分析中"旋转假死）。
        # 仅当确有重试中的占位卡名时还原为错误态，后续 on_result/on_card_error 均不会再来。
        # 还原重试前的原始错误文案（VM 不感知 locale，§3.2），不调用 I18n。
        if self._retrying_name:
            self._on_card_error(self._retrying_name, self._retrying_prev_error or "screener_ai_incomplete")
        self._retrying_name = None
        self._retrying_prev_error = None
        # 清空重试上下文（防止 retry_single 完成后回调污染新策略）
        self._last_ai_context = None
        self._last_strategy_key = None
        # D3-11: 随重试上下文一并失效落库身份，避免取消后迟到结果补写
        self._last_run_persist = None
        self._set_state(is_retrying=False)

    @staticmethod
    def _match_existing_result_mask(base_df: pd.DataFrame, result_row: dict, name: str) -> pd.Series | None:
        """D16-001: 定位结果表中同一股票的既有行（优先 ts_code，缺失时回落 name）。

        同一股票在批次结果中唯一；若旧缺陷已写入重复行，调用方负责收敛为一行。
        返回 ``None`` 表示表中无该股行（不改表，仅终结卡片）。
        """
        ts_code = result_row.get("ts_code")
        if ts_code is not None and "ts_code" in base_df.columns:
            mask = base_df["ts_code"] == ts_code
            if bool(mask.any()):
                return mask
        if "name" in base_df.columns:
            target_name = result_row.get("name") or name
            mask = base_df["name"] == target_name
            if bool(mask.any()):
                return mask
        return None

    async def _apply_single_retry_result(
        self,
        name: str,
        result_row: dict,
        *,
        strategy_key: str | None,
        dataset_revision: int,
    ) -> bool:
        """D16-001: 单股重试结果就地替换既有结果行，并同帧重算分页/分区。

        D3-11: 返回是否真正替换到表内行 —— 供调用方判定可否以原批次身份幂等补写
        ``screening_history``（迟到/过期结果未落地到表，不得写库）。

        重试原先复用批量回调 ``_on_ai_result_stream``：结果进入 ``_ai_buffer`` 后经
        ``_flush_ai_buffer`` concat **追加**，批次最终表中原失败行不会被替换，同一股票
        同时出现在失败与推荐/排除分区（全量计数、导出随之重复）。本方法不与批量缓冲
        交互，单次回调即立即可见，不受批量节流窗口影响。

        实现要点：
        - 在 ``screener_vm_results_lock``（与 flush/sort/最终提交同锁）内按身份
          （ts_code，缺失时回落 name）替换该行；旧缺陷遗留的同股重复行一并收敛为一行。
        - 先复制再整体替换 ``_full_results`` 引用，不就地改行：导出线程可能仍持有旧
          DataFrame 引用（``to_csv``/``to_excel`` 在 CPU 线程池读取）。
        - 所有权守卫：仅当重试发起时的策略 key、``_dataset_revision`` 与重试占位卡仍是
          当前值时写表 —— 切策略/取消/新运行后的迟到结果不得修改新表。等待锁期间的取消
          经 CancelledError 正常传播（R2）。
        - 失败重试不产生结果（策略走 ``on_card_error``），原失败行保持不变。
        """
        lock = get_loop_local("screener_vm_results_lock", asyncio.Lock)
        async with lock:
            if self._disposed or self._state.mode != "REALTIME":
                return False
            if not self._retrying or self._retrying_name != name:
                return False
            if self._last_strategy_key != strategy_key or self._dataset_revision != dataset_revision:
                return False

            updated_df: pd.DataFrame | None = None
            base_df = self._full_results
            if base_df is not None and not base_df.empty:
                mask = self._match_existing_result_mask(base_df, result_row, name)
                if mask is None:
                    logger.warning("[ScreenerVM] retry result row not found in results: %s", name)
                else:
                    positions = [i for i, hit in enumerate(mask.to_list()) if hit]
                    replacement_df = pd.DataFrame([result_row])
                    # 以位置索引重建，避免依赖原表索引唯一性（并发写点可能留下重复索引）
                    updated_df = base_df.reset_index(drop=True).copy()
                    for col in replacement_df.columns:
                        if col not in updated_df.columns:
                            # 仅失败行的批次缺少 conclusion_label/execution_metadata 等列
                            updated_df[col] = None
                        updated_df.at[positions[0], col] = replacement_df.iloc[0][col]
                    if len(positions) > 1:
                        # 旧缺陷可能已写入同股多行：收敛为一行，保证「同股仅一行」不变量
                        updated_df = updated_df.drop(index=positions[1:]).reset_index(drop=True)
                    self._full_results = updated_df

            entry = LogEntry(
                name=name,
                score=result_row.get("ai_score", 0),
                thinking=str(result_row.get("thinking", "")),
            )
            content = str(result_row.get("ai_reason", ""))
            new_cards = tuple(
                replace(c, reasoning=entry.thinking, content=content, is_analyzing=False)
                if c.name == name and c.is_analyzing
                else c
                for c in self._state.stream_cards
            )
            # 卡片/日志与分页/分区同帧原子落定（唯一 owner _update_pagination）
            self._update_pagination(stream_cards=new_cards, logs=(*self._state.logs, entry))
            return updated_df is not None

    async def _persist_retry_result(
        self,
        result_row: dict,
        strategy_key: str | None,
        meta: dict | None,
    ) -> None:
        """D3-11: 单股重试成功后以原批次身份幂等补写 ``screening_history``。

        仅在原批次已成功落库（``persisted``）、开启持久化、策略一致且重试行已真实
        替换到表内时补写；以同 ``run_id`` 调 ``ReviewManager.save_results``，DAO 按
        ``(trade_date, strategy_name, ts_code, run_id)`` upsert —— 不删除/覆盖同 run
        其他行，重复调用幂等。落库失败仅告警（不改变重试成功语义，也不宣称已保存）。

        ``meta`` 由调用方在重试发起前捕获（引用不可变），避免重试 await 期间新运行
        替换 ``_last_run_persist`` 后错误地以新批次身份补写旧结果。
        """
        if not meta or not meta.get("persisted") or not meta.get("save_enabled"):
            return
        if meta.get("strategy_key") != strategy_key:
            return
        trade_date = meta.get("trade_date")
        run_id = meta.get("run_id")
        if not trade_date or not run_id or not result_row.get("ts_code"):
            return
        strategy = self.strategy_mgr.get_strategy(strategy_key) if strategy_key else None
        if strategy is None:
            return
        df = pd.DataFrame([dict(result_row)])
        learning_meta = meta.get("learning_meta")
        if isinstance(learning_meta, dict):
            # 与主批次 save_results 的学习元数据合并口径一致（BT-03：不丢可信度元数据）
            df["learning_context_meta"] = pd.Series([learning_meta], dtype=object)
        try:
            await self.review_mgr.save_results(
                strategy.name_key,
                df,
                trade_date=trade_date,
                run_id=run_id,
                params_snapshot=meta.get("params_snapshot"),
                exec_warnings=meta.get("exec_warnings"),
            )
        except asyncio.CancelledError:
            raise  # R2 合规
        except Exception as e:
            logger.warning(
                "[ScreenerVM] retry result backfill to screening_history failed: %s",
                DataSanitizer.sanitize_error(e),
            )

    # --- AI Streaming Handlers ---

    def _runtime_ack_owner(self, kind: str) -> str:
        """运行期确认的仲裁 owner（按 VM 实例 + 确认类型隔离，避免互相释放）。"""

        return f"screener-{kind}:{id(self)}"

    def _release_runtime_ack_permits(self) -> None:
        """释放本 VM 持有的旧确认许可（幂等；dispose / 异常路径兜底）。"""

        arbiter = get_decision_arbiter()
        arbiter.end_submit(self._runtime_ack_owner("egress"))
        arbiter.end_submit(self._runtime_ack_owner("unpriced"))

    def _settle_pending_runtime_ack_futures(self) -> None:
        """D09-06: dispose 时以 fail-closed（``False``）结算并清空两个待决确认 Future。

        选股任务由全局 ``TaskManager`` 运行（不在 ``_background_tasks`` 内），
        可能正挂起在 ``await _egress_ack_future`` / ``await _unpriced_ack_future``。
        仅释放仲裁槽位而不结算会让该协程永远等待已销毁对话框的点击，持续占用
        ``TaskManager`` 槽位直至进程退出。此处先置空字段再结算，等待方 ``finally``
        因身份不匹配跳过许可释放（许可由 ``_release_runtime_ack_permits`` 统一释放）。
        不无条件取消策略任务：避免误伤无需确认的后台在途任务。
        """

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        for attr in ("_egress_ack_future", "_unpriced_ack_future"):
            future = getattr(self, attr, None)
            setattr(self, attr, None)
            if not isinstance(future, asyncio.Future) or future.done():
                continue
            try:
                loop = future.get_loop()
            except RuntimeError:
                continue
            if loop.is_closed():
                continue
            if loop is running_loop:
                _settle_ack_future_fail_closed(future)
                continue
            try:
                loop.call_soon_threadsafe(_settle_ack_future_fail_closed, future)
            except RuntimeError:
                logger.debug("[ScreenerVM] dispose ack settle skipped (loop closed)", exc_info=True)

    async def _request_egress_ack(self, preview: str, provider: str) -> bool:
        """SEC-01 gap3: 运行时 AI 外发确认桥接（由策略层经 context 注入回调调用）。

        在**同一** asyncio loop 内创建待决 Future（R11：strategy.filter 与 UI 均在
        ScreenerView 的 loop 内 await），写入 state 由 View 渲染确认对话框；用户在
        View 点击「同意/拒绝」调 ``resolve_ai_egress_ack`` 落地。返回值即用户决策。

        R2-I04：渲染前先占用统一仲裁的唯一人工许可槽位；已有研究决定在途时
        fail-closed 返回 False（不弹第二份许可、不经旧对话框绕过仲裁）。取消/
        异常路径在 finally 释放槽位。

        CancelledError 直接传播（R2：调取方/停机路径需要感知取消，不能吞没）。
        """
        # D09-06: dispose 后不再新建待决确认（对话框已销毁、state 已冻结），
        # 直接 fail-closed，避免策略协程在销毁后再次永久挂起。
        if self._disposed:
            return False
        arbiter = get_decision_arbiter()
        owner = self._runtime_ack_owner("egress")
        # 若上一个确认尚未结算（异常路径残留），先按拒绝关闭并释放其许可。
        prev = self._egress_ack_future
        if prev is not None and not prev.done():
            prev.set_result(False)
        arbiter.end_submit(owner)
        if arbiter.begin_runtime_ack(owner, _RUNTIME_EGRESS_DECISION_ID) is not None:
            return False

        loop = self._get_loop_or_none() or asyncio.get_running_loop()
        future = loop.create_future()
        self._egress_ack_future = future
        self._set_state(
            pending_egress_ack_preview=preview,
            pending_egress_ack_provider=provider,
        )
        try:
            return await future
        finally:
            # 只释放本次请求占用的许可：并发/残留请求的 finally 不得释放新许可。
            if self._egress_ack_future is future:
                self._egress_ack_future = None
                arbiter.end_submit(owner)

    def resolve_ai_egress_ack(self, confirmed: bool) -> None:
        """SEC-01 gap3: 用户对运行时 AI 外发确认的决策落地（View 调）。

        只结算待决 Future，不清空 ``_egress_ack_future``：许可槽位由等待方在
        收到结果后的 finally 释放（本方法可能被迟到的旧点击调用，不能代释放）。
        """

        future = self._egress_ack_future
        self._set_state(pending_egress_ack_preview="", pending_egress_ack_provider="")
        if future is not None and not future.done():
            future.set_result(bool(confirmed))

    async def _request_unpriced_ack(self) -> bool:
        """AI-01: 运行时「不可计价调用」保守确认桥接（由策略层经 context 注入回调调用）。

        与 ``_request_egress_ack`` 同构：在**同一** asyncio loop 内创建待决 Future，写入
        state 由 View 渲染确认对话框；用户在 View 点击「继续/取消」调
        ``resolve_ai_unpriced_ack`` 落地。返回值即用户决策。本次运行一次确认由策略层
        ``_confirm_unpriced`` 在确认后置 ``_ai_unpriced_acknowledged = True`` 达成
        （作用域止于本次运行，下次 ``run_ai_analysis`` 重置并重新提示）。

        R2-I04：与外发确认共用统一仲裁槽位；研究决定在途时 fail-closed 返回 False。

        R2：CancelledError 直接传播（不吞没）。
        """
        # D09-06: dispose 后不再新建待决确认，直接 fail-closed（同 _request_egress_ack）。
        if self._disposed:
            return False
        arbiter = get_decision_arbiter()
        owner = self._runtime_ack_owner("unpriced")
        prev = self._unpriced_ack_future
        if prev is not None and not prev.done():
            prev.set_result(False)
        arbiter.end_submit(owner)
        if arbiter.begin_runtime_ack(owner, _RUNTIME_UNPRICED_DECISION_ID) is not None:
            return False

        loop = self._get_loop_or_none() or asyncio.get_running_loop()
        future = loop.create_future()
        self._unpriced_ack_future = future
        self._set_state(pending_unpriced_ack=True)
        try:
            return await future
        finally:
            if self._unpriced_ack_future is future:
                self._unpriced_ack_future = None
                arbiter.end_submit(owner)

    def resolve_ai_unpriced_ack(self, confirmed: bool) -> None:
        """AI-01: 用户对「不可计价调用保守确认」的决策落地（View 调）。

        同 ``resolve_ai_egress_ack``：只结算 Future，许可槽位由等待方 finally 释放。
        """

        future = self._unpriced_ack_future
        self._set_state(pending_unpriced_ack=False)
        if future is not None and not future.done():
            future.set_result(bool(confirmed))

    def _on_ai_progress(self, current, total, msg):
        # D7: msg 为 data 层 ai_mixin 的 Message (key+params), VM 只透传 key:
        # msg_key 走 *_key 约定由 View 翻译, 内层 params (done/total) 平铺供模板填入.
        params: dict[str, Any] = {"done": current, "total": total}
        if isinstance(msg, Message):
            params["msg_key"] = msg.key
            params.update(msg.params)
        else:  # 兜底: 非 Message 路径 (向后兼容)
            params["msg"] = msg
        self._set_state(
            status_message=Message("screener_ai_analyzing", params),
            status_color="info",
            status_action_key=None,
        )

    def _on_ai_result_stream(self, row_data):
        """Buffer incoming AI results and update in batches"""
        if not row_data:
            return

        # 1. Update Log immediately (append-only tuple in state, §3.2 H5)
        name = row_data.get("name", "Unknown")
        score = row_data.get("ai_score", 0)
        thinking = str(row_data.get("thinking", ""))
        entry = LogEntry(name=name, score=score, thinking=thinking)
        new_logs = (*self._state.logs, entry)

        # Task 3.1: 终结并发模式占位卡 (concurrency>1, is_analyzing=True).
        # _on_card_start_adapter 在并发模式创建 is_analyzing=True 占位卡; 结果到达时
        # 写入最终 reasoning/content 并 is_analyzing=False, 避免占位卡假死.
        # 流式卡 (is_analyzing=False, concurrency=1) 不受影响: 其内容由 chunk 流式写入.
        content = str(row_data.get("ai_reason", ""))
        new_cards = tuple(
            replace(c, reasoning=thinking, content=content, is_analyzing=False)
            if c.name == name and c.is_analyzing
            else c
            for c in self._state.stream_cards
        )
        # 合并为单次 _set_state：2 次 state 写 + 1 次 notify → 1 次 replace + 1 次 _notify
        # (修复 Skeptic P2 #5：语义等价，notify 次数从 2 次潜在可能性收敛为 1 次)
        if new_cards != self._state.stream_cards:
            self._set_state(logs=new_logs, stream_cards=new_cards)
        else:
            self._set_state(logs=new_logs)

        # 2. Buffer for Table Update
        self._ai_buffer.append(row_data)

        now = time.time()
        if now - self._last_ai_update > self.AI_UPDATE_INTERVAL or len(self._ai_buffer) >= 20:
            # Trigger Batch Update
            # Note: We trigger a task to run the update on main thread context eventually,
            # but here we are likely in a background thread from AI Strategy?
            # Actually AI Strategy runs awaitable, so we are in async context.
            # We can't await here directly if this is called synchronously.
            # But on_result is usually called from async loop.

            # Schedule update if not already pending
            if not self._flush_pending:
                self._flush_pending = True
                # 统一通过 Mixin 的 lazy getter 获取 loop（架构 P1-2 修复）
                loop = self._get_loop_or_none()
                if loop is not None and loop.is_running():
                    task = loop.create_task(self._flush_ai_buffer())
                    self._background_tasks.add(task)
                    task.add_done_callback(self._on_background_task_done)
                else:
                    # 同步上下文（无 loop）场景：同步执行，不创建 task
                    # （通常发生在单测中）
                    self._flush_pending = False
                    logger.warning("[ScreenerVM] Cannot schedule flush: no running loop; sync flush skipped")

    def _schedule_ai_flush(self) -> None:
        """按需调度一次 buffer flush（幂等：已有在途 flush 时不重复创建）。

        仅在有运行中事件循环时创建任务，复用 ``_background_tasks`` 跟踪生命周期；
        供 mode 往返后基于最新数据重算（VMS-F01）。
        """
        if self._flush_pending:
            return
        loop = self._get_loop_or_none()
        if loop is None or not loop.is_running():
            return
        self._flush_pending = True
        task = loop.create_task(self._flush_ai_buffer())
        self._background_tasks.add(task)
        task.add_done_callback(self._on_background_task_done)

    async def _flush_ai_buffer(self):
        """Flush buffer to main DataFrame.

        M-UI-05 / VMS-F01: 全数据临界区纳入 ``screener_vm_results_lock``（与
        ``sort_data`` / ``load_history_data`` / 最终权威结果提交同锁）。flush 对
        ``_full_results`` 的读与「concat → 排序 → 列重排」跨多个 await，但只读取
        开始时快照的 ``base_df``，全部结果保存在局部变量，worker 计算结束前不写共享
        ``_full_results``；无 await 的提交点再核对 disposed / mode=REALTIME / 同一
        ``_dataset_revision``，不合格批次按 mode 归属归还缓冲，绝不覆盖最终权威结果
        或 HISTORY 可见表。锁内 await 线程池与 ``sort_data`` 同模式，单锁无嵌套，
        无死锁；CancelledError 经 ``async with`` 释放锁后正常传播 (R2)。
        """
        reschedule = False
        try:
            lock = get_loop_local("screener_vm_results_lock", asyncio.Lock)
            async with lock:
                if not self._ai_buffer:
                    return
                # U-3 fix: Race guard - save buffer to discarded_buffer if user has switched to history mode
                if self._state.mode != "REALTIME":
                    self._discarded_buffer.extend(self._ai_buffer)
                    self._ai_buffer = []
                    logger.debug(
                        "[ScreenerVM] Saved %s items to discarded_buffer during HISTORY mode",
                        len(self._discarded_buffer),
                    )
                    return

                # Swap buffer to process safely
                current_batch = self._ai_buffer
                self._ai_buffer = []
                revision_at_start = self._dataset_revision
                base_df = self._full_results

                new_df = pd.DataFrame(current_batch)

                # Offload Concatenation（结果仅存局部变量，不写共享表）
                if base_df is None or base_df.empty:
                    merged_df = new_df
                else:
                    merged_df = await ThreadPoolManager().run_async(
                        TaskType.CPU,
                        pd.concat,
                        [base_df, new_df],
                        ignore_index=True,
                    )

                # D3-11: 用户已选排序列时必须尊重其意图，不得每轮 flush 固定按
                # ai_score 重排覆盖 state.sort_column（否则表格排序被流式批次回退）；
                # 未选排序列时沿用原「ai_score 降序置顶」展示。
                sort_column = self._state.sort_column
                if sort_column and sort_column in merged_df.columns:
                    merged_df = await ThreadPoolManager().run_async(
                        TaskType.CPU,
                        self._sort_helper,
                        merged_df,
                        sort_column,
                        self._state.sort_ascending,
                    )
                elif "ai_score" in merged_df.columns:
                    merged_df = await ThreadPoolManager().run_async(
                        TaskType.CPU,
                        self._sort_helper,
                        merged_df,
                        "ai_score",
                        False,
                    )

                if "ai_score" in merged_df.columns:
                    # Pin ai_score and ai_reason to the front (after name)
                    # Ensure ai_reason column exists (some AI results may only return score)
                    if "ai_reason" not in merged_df.columns:
                        merged_df["ai_reason"] = ""
                    cols = list(merged_df.columns)
                    # Remove if exists
                    if "ai_score" in cols:
                        cols.remove("ai_score")
                    if "ai_reason" in cols:
                        cols.remove("ai_reason")

                    # Find insertion index (after 'name', or else at idx 1)
                    insert_idx = cols.index("name") + 1 if "name" in cols else 1

                    # Insert back
                    cols.insert(insert_idx, "ai_score")
                    cols.insert(insert_idx + 1, "ai_reason")

                    merged_df = merged_df[cols]

                # VMS-F01: 无 await 提交点 —— 再次核对数据集所有权。
                # 本 flush 持锁跨越上述 await，最终权威提交（同锁）不可能插入；此时
                # revision/mode 变化只可能来自同步 mode 切换（switch_to_history /
                # switch_to_realtime 不取锁）。按当前 mode 归属归还 in-flight 批次：
                # disposed 丢弃；HISTORY → discarded_buffer；已往返 REALTIME → 归还
                # ai_buffer 并按最新数据重算。不得仅凭 revision 变化推断最终提交已发生。
                if self._disposed:
                    return
                if revision_at_start != self._dataset_revision or self._state.mode != "REALTIME":
                    if self._state.mode == "HISTORY":
                        self._discarded_buffer.extend(current_batch)
                    else:
                        # 旧批次早于 await 期间新抵达的行，归还到缓冲前端保持时序
                        self._ai_buffer = current_batch + self._ai_buffer
                        reschedule = True
                    return

                self._full_results = merged_df
                # C2b H1: 数据内容变更后经唯一 owner 原子产出分页元数据 + 当前页切片
                self._update_pagination()

                self._last_ai_update = time.time()

        except Exception as e:
            logger.error("Error flushing AI buffer: %s", DataSanitizer.sanitize_error(e), exc_info=True)
        finally:
            self._flush_pending = False
            if reschedule and self._ai_buffer:
                self._schedule_ai_flush()

    # --- Strategy execution orchestration (TaskManager) ---

    @cached_property
    def _task_manager(self) -> TaskManager:
        """缓存注册单例引用（M12-022），避免每次调用重复进入 TaskManager.__new__。

        单例为进程级资源、生命周期由 singleton registry 管理（VM dispose 不释放），
        故每实例仅惰性获取一次即可（惰性而非 __init__ 构造，保持既有测试 patch 时点语义）。
        """
        return TaskManager()

    def _commit_realtime_results(
        self,
        result_df: pd.DataFrame,
        *,
        warnings: tuple[Message, ...] = (),
        empty_message: Message | None = None,
        **status_changes,
    ) -> None:
        """UIR-F09-002: 实时运行结果的统一提交入口（按 mode 决定写入位置）。

        目标不变量：「只有当前模式拥有可见数据的所有权」。运行可能在后端继续、而用户已
        切到 HISTORY —— 此时运行结果**不得**覆盖历史表。因此：

        - ``mode == "REALTIME"``：结果作为可见表 ``_full_results`` 提交，经唯一 owner 单帧
          原子产出分页 / 警告 / 空态 / 运行状态（``_update_pagination`` 的 ``**changes``）；
        - 否则（HISTORY）：不触碰可见表，改以 ``replace`` **整体替换**快照的结果与诊断：
          ``full_results`` + ``page_no=1`` + ``warnings`` + ``empty_message``（保留排序 /
          流卡片 / 缓冲等其余快照字段）。结果行、执行警告与空态原因必须同源，否则
          ``switch_to_realtime`` 会把旧诊断贴到新结果（本轮「无匹配」原因丢失 / 旧警告
          残留，VMS-F02）；仅将运行状态（loading / status）经 ``_set_state`` 上报，
          **不**注入历史表的 warnings / empty_message。
        - 两种模式均清空 ``_ai_buffer`` / ``_discarded_buffer``：result_df 为本次运行的权威
          结果（已含全部行），残留缓冲若在切回实时后再 flush 会与结果表重复追加（重复行）。

        Args:
            result_df: 本次运行的权威结果表（成功为结果、空态为空表）。
            warnings: 随结果展示的业务警告（REALTIME 注入可见表；HISTORY 随快照保存，
                切回实时时恢复）。
            empty_message: 结果空态原因（REALTIME 注入可见表；HISTORY 随快照保存，
                切回实时时恢复）。
            **status_changes: 运行状态变更（如 loading / status_message / status_color /
                status_action_key），两种模式均生效。
        """
        if self._state.mode == "REALTIME":
            self._full_results = result_df
            self._dataset_revision += 1
            self._ai_buffer = []
            self._discarded_buffer = []
            self._update_pagination(
                page_no=1,
                warnings=warnings,
                empty_message=empty_message,
                **status_changes,
            )
        else:
            snap = self._realtime_snapshot
            if snap is not None:
                # VMS-F02: 结果与诊断信息同源 —— 替换 full_results 时同步写入本轮
                # warnings / empty_message，并把页码重置到 1（与 REALTIME 分支同一语义，
                # 新数据集从第 1 页开始）；排序 / 流卡片 / 缓冲等其余快照字段保留。
                # 仅更新快照，不触碰 HISTORY 可见表 / 标签 / 警告。
                self._realtime_snapshot = replace(
                    snap,
                    full_results=result_df,
                    ai_buffer=[],
                    page_no=1,
                    warnings=warnings,
                    empty_message=empty_message,
                )
            self._ai_buffer = []
            self._discarded_buffer = []
            if status_changes:
                self._set_state(**status_changes)

    async def _commit_realtime_results_in_lock(
        self,
        result_df: pd.DataFrame,
        *,
        warnings: tuple[Message, ...] = (),
        empty_message: Message | None = None,
        loading_owner: object | None = None,
        **status_changes,
    ) -> None:
        """VMS-F01: 在同一结果锁内提交本次运行的最终权威结果。

        最终提交是权威全集，必须与 ``_flush_ai_buffer`` 的流式写点串行化（共用
        ``screener_vm_results_lock``）：flush 已持锁并跨 concat/sort await 时，本提交
        排队等待，flush 的旧批次先落盘也不影响本提交随后整体替换 ``_full_results``
        （不会丢 C 或重复 A/B）；本提交先取得锁时清空 ``_ai_buffer`` /
        ``_discarded_buffer``，排队中的 flush 见空缓冲直接返回。锁内仅执行同步
        ``_commit_realtime_results``（无 await），CancelledError 在等待锁阶段经
        ``async with`` 正常传播（R2）。

        VMS-F03: ``loading_owner`` 传入时，loading=False 在**锁内、提交同一同步段**
        依据当时 owner 判定，避免等待锁期间后发操作接管 loading 后被本次提交误清。
        """
        lock = get_loop_local("screener_vm_results_lock", asyncio.Lock)
        async with lock:
            if loading_owner is not None:
                status_changes = {
                    **status_changes,
                    **self._finish_run_loading(loading_owner),
                }
            self._commit_realtime_results(
                result_df,
                warnings=warnings,
                empty_message=empty_message,
                **status_changes,
            )

    async def run_strategy(
        self,
        strategy_key: str,
        save_results: bool = True,
        params: dict | None = None,  # type: ignore[untyped]
        exclude_st: bool = True,
    ):
        """Execute strategy screening via the global TaskManager."""
        from utils.correlation import ensure_correlation_id

        ensure_correlation_id()

        # F02: 入口去重/占用 — 已有本 VM 拥有的活动运行（持有取消句柄或本 VM 已提交）时
        # 拒绝本次重复命令，不清进度/结果/流卡片，也不新建任务，避免多次执行共享单一
        # _active_task_id 导致互相覆盖、取消错任务。检查与设置同处无 await 的同步段，
        # 单线程事件循环内原子，无需额外 asyncio.Lock (R11)。
        # 注：不复用 state.loading（排序/历史加载等非运行路径亦会置位），仅以本 VM
        # 运行所有权为准，避免无关加载期间误拒正常运行命令。
        if self._active_task_id is not None or self._strategy_submitted:
            self._set_state(
                status_message=Message("screener_already_running"),
                status_color="warning",
                status_action_key=None,
            )
            return

        self.clear_stream_cards()

        strategy = self.strategy_mgr.get_strategy(strategy_key)
        if not strategy:
            logger.error("[ScreenerVM] Strategy not found: %s", strategy_key)
            self._set_state(
                status_message=Message("screener_strategy_not_found"),
                status_color="error",
                status_action_key=None,
            )
            return

        # UIR-F07-001: 冻结本次运行的全局筛选配置（提交时刻值）。运行中用户编辑 VM 草稿
        # （如切换「排除 ST」）不得影响已提交任务——数据准备、策略 context 与结果快照必须
        # 消费同一份冻结值，否则同一提交参数会因提交后编辑产生不同票池。此处无 await，
        # 值即调用方传入（提交瞬间）的 exclude_st/params；每次 run_strategy 各自捕获，
        # 故懒初始化/init_data 重试/取消后重跑各取各自快照。
        _run_config: dict[str, Any] = {
            "exclude_st": bool(exclude_st),
            "params": dict(params) if params else {},
        }

        # VMS-F03: 运行入口在同步段获取 loading owner token（先于提交/任何 await）。
        # 运行结束（成功/异常/取消/排队期终态兜底）仅在仍持有该 token 时复位 loading，
        # 避免旧运行清掉排序/历史等后发操作接管后的 loading。
        run_loading_owner = self._begin_loading_operation()
        self._run_loading_owner = run_loading_owner
        # D3-11: 冻结本次运行的落库身份（运行起点无 await，单线程事件循环内原子）。
        # 单股重试成功且原批次已完成落库时，以同一 run_id 幂等补写该行（见
        # _persist_retry_result）；落库段再补齐 run_id / trade_date / params_snapshot 等。
        self._last_run_persist = {
            "strategy_key": strategy_key,
            "save_enabled": bool(save_results),
            "persisted": False,
        }

        # Define the inner coroutine for the task manager
        async def _execute_screening(task_id: str, **kwargs):
            try:
                # 1. Prepare Context (may trigger massive data load)
                # 首次筛选在此懒异步构造 DataProcessor（IO 线程池 offload，R16）
                dp = await self._ensure_processor()
                self._task_manager.update_progress(
                    task_id,
                    0.05,
                    Message("task_loading_data"),
                )
                # UIR-F07-001: 数据准备消费提交时刻冻结的 exclude_st（不再读 _state，
                # 提交后编辑开关不得改变本次票池）；init_data 重试分支同样用冻结值。
                context = await dp.get_strategy_data(exclude_st=_run_config["exclude_st"])
                if not context:
                    self._task_manager.update_progress(
                        task_id,
                        0.1,
                        Message("task_cache_empty_init"),
                    )
                    await dp.init_data()
                    context = await dp.get_strategy_data(exclude_st=_run_config["exclude_st"])

                if not context or "screening_data" not in context or context["screening_data"].empty:
                    raise RuntimeError("No valid screening data available")

                diagnostics = context.get("_diagnostics") if isinstance(context, dict) else None
                if isinstance(diagnostics, dict) and diagnostics.get("strategy_ready") is False:
                    table_status = diagnostics.get("table_status") or {}
                    not_ready = [
                        key
                        for key, status in table_status.items()
                        if isinstance(status, dict) and not status.get("ready", True)
                    ]
                    if not_ready:
                        self._set_state(
                            status_message=Message(
                                "strategy_dep_degraded_detail",
                                {"tables": ", ".join(not_ready)},
                            ),
                            status_color="warning",
                            status_action_key=None,
                        )
                    else:
                        self._set_state(
                            status_message=Message("strategy_dep_degraded"),
                            status_color="warning",
                            status_action_key=None,
                        )

                context["data_processor"] = dp
                context["params"] = _run_config["params"]  # Dynamic strategy parameters from UI
                # SC-01: 全局筛选设置（排除 ST/风险警示股，UI 开关）注入策略基类。
                # UIR-F07-001: 消费提交时刻冻结值（与数据准备同一份），不再读入参外的状态。
                context["exclude_st"] = _run_config["exclude_st"]

                # Setup AI Callbacks
                # (Forward updates both to ViewModel local UI and Global TaskManager)
                def _combined_ai_progress(current, total, msg):
                    self._on_ai_progress(current, total, msg)  # For local View UI
                    # D7: msg 为 Message, 直接透传 (不再拼 "[c/t] " 前缀, 防 dataclass repr)
                    self._task_manager.update_progress(
                        task_id,
                        current / total if total > 0 else 0,
                        msg,
                    )

                context["on_progress"] = _combined_ai_progress
                context["on_result"] = self._on_ai_result_stream
                context["on_stream_start"] = self._on_stream_start_adapter
                context["on_card_start"] = self._on_card_start_adapter
                # UX-2.3: 单股失败回调 + 策略 key 透传给 mixin
                context["on_card_error"] = self._on_card_error
                # SEC-01 gap3: 注入运行时 AI 外发确认回调（同 loop 桥接，R11 安全）。
                # strategy.filter 与 UI 在同一 asyncio loop 内 await（见 run_strategy 末尾），
                # 策略层经此协程挂起等待用户确认；确认/拒绝由 View 调用 resolve_ai_egress_ack 落地。
                context["on_ai_egress_ack_request"] = self._request_egress_ack
                # AI-01: 注入运行时「不可计价调用」保守确认回调（同 loop 桥接，R11 安全）。
                # 策略层在 _preflight_cloud_call / run_ai_analysis 中发现本月存在不可计价
                # 调用且预算已设时，经此协程挂起等待用户确认；确认/拒绝由 View 调
                # resolve_ai_unpriced_ack 落地。
                context["on_ai_unpriced_ack_request"] = self._request_unpriced_ack
                context["strategy_key"] = strategy_key
                self._last_ai_context = context
                self._last_strategy_key = strategy_key

                # We inject the task_id into context so deep AI tasks can check cancellation
                context["_task_id"] = task_id

                self._task_manager.update_progress(
                    task_id,
                    0.2,
                    Message("task_executing_strategy", {"name_key": strategy.name_key}),
                )

                if inspect.iscoroutinefunction(strategy.filter):
                    # Async strategy (e.g. PolarsBaseStrategy) — CPU-intensive work
                    # is already offloaded inside the strategy's filter() method,
                    # so awaiting here only blocks for IO (thread pool result, AI API calls)
                    result_df = await strategy.filter(context)
                else:
                    # Sync strategy — offload entire filter() to CPU thread pool
                    result_df = await ThreadPoolManager().run_async(
                        TaskType.CPU,
                        strategy.filter,
                        context,
                    )

                self._task_manager.update_progress(
                    task_id,
                    0.95,
                    Message("task_aggregating_results"),
                )

                # D3-4: 捕获策略执行期业务警告，随结果单帧透传给 state（frozen dataclass 用 tuple）。
                # dep unready 等提前返回路径未初始化通道时 .get() 为 None，判空后 () 空载。
                strategy_warnings = tuple(context.get("warnings") or ())
                # AI-03(完整版): 读取 ai_mixin 回写的本次消耗统计。
                # ai_usage_summary 仅在其中 dict 时展开为
                # (calls, tokens, cost_cny, unpriced_calls, unpriced_tokens) 元组；
                # 无消耗/未执行 AI 时为 None（View 据此决定是否渲染汇总行，避免 "消耗 0" 误读）。
                _ai_usage = context.get("_ai_usage_summary")
                ai_usage_summary = (
                    (
                        int(_ai_usage["calls"]),
                        int(_ai_usage["tokens"]),
                        round(float(_ai_usage.get("cost_cny", 0.0)), 4),
                        int(_ai_usage.get("unpriced_calls", 0)),
                        int(_ai_usage.get("unpriced_tokens", 0)),
                    )
                    if isinstance(_ai_usage, dict)
                    else None
                )

                if result_df is not None and not result_df.empty:
                    # UX-03 (影响反馈): 筛选真实输入 (基本面策略 fundamentals / 其余 screening_data)
                    # 是本次策略的输入; 结果非空且明显收窄时, 向 D3-4 警告通道追加
                    # 「候选从 N 收窄至 M」横幅, 让参数实际效力立即可见, 使任何单位/阈值错位
                    # 在首次使用时暴露。分母用策略真实输入口径 (MINOR-02), 避免基本面策略失真。
                    # 结果为空(收窄至 0)时移到下方空态原因分支, 避免与本横幅冗余。
                    candidate_total = _resolve_candidate_total(context, strategy)
                    if candidate_total > len(result_df):
                        strategy_warnings = (
                            *strategy_warnings,
                            Message("screener_param_impact", {"before": candidate_total, "after": len(result_df)}),
                        )
                    # UX-02: 整批 AI 分析失败占比超阈值时, 向既有 D3-4 警告通道追加
                    # 横幅 Message (View 零改动, 复用结果区上方横幅渲染)。
                    if (ai_failed_msg := _build_ai_failed_banner_message(result_df)) is not None:
                        strategy_warnings = (*strategy_warnings, ai_failed_msg)
                    # 成功路径显式清空态原因 (防上一轮「无匹配」残留污染本轮),
                    # 本轮有结果由表格承载, 空态原因仅空结果时设置 (下方分支)。
                    # UIR-F09-002: 经模式感知统一提交入口 —— HISTORY 下运行在后台完成时
                    # 只更新实时快照, 不覆盖历史表 (仅 REALTIME 才写可见表)。
                    # VMS-F01: 最终权威提交与 _flush_ai_buffer 共用结果锁，避免在途
                    # flush 的旧批次在提交后覆盖权威全集（丢 C / 重复 A/B）。
                    await self._commit_realtime_results_in_lock(
                        result_df, warnings=strategy_warnings, empty_message=None
                    )

                    # Task 3.3: save_results 失败不再落入 screener_exec_error.
                    # 结果已提交（REALTIME 上屏 / HISTORY 入实时快照）照常可查看,
                    # 状态栏提示「未保存：原因」. trade_date 缺失属于程序错误 (context 协议违规), 仍 raise.
                    save_failed_reason: str | None = None
                    # CRITICAL-03: 预置 0，使 save_results=False 时不产生未绑定引用；
                    # 该分支另有显式状态支，不依赖此预置值做「未保存」判定。
                    saved = 0
                    if save_results:
                        analysis_trade_date = context.get("trade_date")
                        if not analysis_trade_date:
                            raise RuntimeError(
                                "Missing analysis trade_date in screening context; refusing to save results",
                            )
                        import uuid as _uuid

                        # F34/AC23：沿用批次预存的调用身份作运行身份，使落库结果与
                        # 模型账本费用链（run_id/invocation_id）同源可回查；无身份
                        # （AI 未运行等）仍按原方式生成（不伪造批次身份）。
                        run_id = context.get("_ai_operation_id") or _uuid.uuid4().hex[:16]
                        # D3-11: 冻结本次落库参数，供单股重试成功后以同一身份幂等补写。
                        # learning_meta 与 save_results 内部提取口径一致（首个非空 dict）。
                        learning_meta: dict | None = None
                        if "learning_context_meta" in result_df.columns:
                            non_null_meta = result_df["learning_context_meta"].dropna()
                            if not non_null_meta.empty and isinstance(non_null_meta.iloc[0], dict):
                                learning_meta = dict(non_null_meta.iloc[0])
                        params_snapshot_value = {
                            **_run_config["params"],
                            # UIR-F07-001: 全局筛选配置以独立子对象落库（避免与策略参数
                            # 重名）；旧历史缺该键时须显示「未记录」，不得假定 True。
                            "global_config": {"exclude_st": _run_config["exclude_st"]},
                        }
                        exec_warnings_value = context.get("warnings")
                        if self._last_run_persist is not None:
                            self._last_run_persist.update(
                                {
                                    "run_id": run_id,
                                    "trade_date": analysis_trade_date,
                                    "params_snapshot": params_snapshot_value,
                                    "exec_warnings": exec_warnings_value,
                                    "learning_meta": learning_meta,
                                }
                            )
                        try:
                            saved = await self.review_mgr.save_results(
                                strategy.name_key,
                                result_df,
                                trade_date=analysis_trade_date,
                                run_id=run_id,
                                params_snapshot=params_snapshot_value,
                                # CRITICAL-02 (R21/BT-03): 执行期 warnings 随结果落库，
                                # 避免历史回看把「已知不可信」渲染成「无信息」。传原始
                                # 通道（list 或 None），不传含 UI 派生横幅的 strategy_warnings。
                                exec_warnings=exec_warnings_value,
                            )
                            if self._last_run_persist is not None:
                                self._last_run_persist["persisted"] = True
                        except Exception as save_err:
                            # 必须捕获 Exception 而非 BaseException, 保留 CancelledError
                            # 传播 (R2 红线).
                            logger.error(
                                "[ScreenerVM] save_results failed (results retained in memory): %s",
                                DataSanitizer.sanitize_error(save_err),
                                exc_info=True,
                            )
                            save_failed_reason = DataSanitizer.sanitize_error(save_err) or save_err.__class__.__name__

                    if save_failed_reason is not None:
                        self._set_state(
                            **self._finish_run_loading(run_loading_owner),
                            status_message=Message(
                                "screener_done_unsaved",
                                {
                                    "count": len(result_df),
                                    "reason": save_failed_reason,
                                },
                            ),
                            status_color="warning",
                            status_action_key=None,
                            ai_usage_summary=ai_usage_summary,
                        )
                    elif not save_results:
                        # 未请求落库 ≠ 落库失败：用不含「已保存」的中立文案，不告警。
                        self._set_state(
                            **self._finish_run_loading(run_loading_owner),
                            status_message=Message("screener_done", {"count": len(result_df)}),
                            status_color="success",
                            status_action_key=None,
                            ai_usage_summary=ai_usage_summary,
                        )
                    elif saved == 0:
                        # CRITICAL-03: save_results 落库 0 条必须视为非成功 (D4-C1)，
                        # 不得谎报「已保存」。仅在可由 ai_status 全体一致直接推出原因时
                        # 定向提示 (warning)；归因为「业务正常」时改用中立文案且不告警
                        # (R21：不臆造未知原因。MINOR-03 后 rejected 行照常入库，该归因
                        # 分支为防御性兜底，正常链路不会命中)。
                        unsaved_key = _infer_unsaved_status_key(result_df)
                        self._set_state(
                            **self._finish_run_loading(run_loading_owner),
                            status_message=Message(
                                unsaved_key or "screener_done",
                                {"count": len(result_df)},
                            ),
                            status_color="success" if unsaved_key is None else "warning",
                            status_action_key=None,
                            ai_usage_summary=ai_usage_summary,
                        )
                    else:
                        # 部分落库：预算耗尽 / 政策未确认 / 分析失败等「未产出结论」的行按设计
                        # 不入库（MINOR-03 后 rejected 行照常入库），故 saved < count 属预期；
                        # 如实同时给出总数与实际落库数即可让用户看到缺口 (finding 修改方案 3)，
                        # 此处不叠加 warning —— 整批 failed 占比 > 30% 另有
                        # _build_ai_failed_banner_message 横幅兜底。
                        self._set_state(
                            **self._finish_run_loading(run_loading_owner),
                            status_message=Message(
                                "screener_done_saved",
                                {"count": len(result_df), "saved": saved},
                            ),
                            status_color="success",
                            status_action_key=None,
                            ai_usage_summary=ai_usage_summary,
                        )
                    return Message("task_screening_success", {"count": len(result_df)})

                # UX-03 (空态原因): 走到此分支说明筛选前有真实候选输入 (452 已兜底非空),
                # 但当前条件下无匹配 —— 在结果区空态提示「共考虑 N 只候选, 可调低条件」,
                # 区分于「无数据」(需先同步), 避免用户误判「这个参数没用 / 软件有 bug」。
                # 分母用策略真实输入口径 (MINOR-02): 基本面策略取 fundamentals 行数。
                candidate_total = _resolve_candidate_total(context, strategy)
                # DS-04: 基本面策略因财务数据缺失/覆盖率不足被守卫拦截时（_empty_reason
                # = fundamental_data_missing），不显示「无匹配可调条件」空态提示——那会
                # 给出与事实相反的指引（实际缺财务数据）。仅保留上方
                # strategy_fundamental_data_missing 警告横幅承载缺失原因。
                if context.get("_empty_reason") == "fundamental_data_missing":
                    empty_message = None
                else:
                    empty_message = (
                        Message("screener_nomatch", {"total": candidate_total}) if candidate_total > 0 else None
                    )
                # C2b H1: 无结果退出路径经唯一 owner 单帧原子产出 (空切片 + loading=False + 提示),
                # 避免分两帧触发重复通知 (第 3 轮对抗检视)。
                # UIR-F09-002: 经模式感知统一提交入口 —— HISTORY 下只更新实时快照为「空结果」,
                # 不覆盖历史表; 运行状态 (loading/status) 两种模式皆上报。
                # VMS-F01: 同锁提交，清空缓冲后排队 flush 见空直接返回。
                await self._commit_realtime_results_in_lock(
                    pd.DataFrame(),
                    warnings=strategy_warnings,
                    empty_message=empty_message,
                    loading_owner=run_loading_owner,
                    status_message=Message("screener_no_results"),
                    status_color="warning",
                    status_action_key=None,
                )
                return Message("screener_no_results")

            except asyncio.CancelledError:
                self._set_state(
                    **self._finish_run_loading(run_loading_owner),
                    status_message=Message("screener_cancelled"),
                    status_color="warning",
                    status_action_key=None,
                )
                raise
            except QualityGateError as e:
                logger.warning(
                    "[ScreenerVM] Strategy execution blocked by Quality Gate: %s",
                    DataSanitizer.sanitize_error(e),
                    exc_info=True,
                )
                self._set_state(
                    **self._finish_run_loading(run_loading_owner),
                    status_message=Message("screener_blocked", {"reason": DataSanitizer.sanitize_error(e)}),
                    status_color="warning",
                    # Task 5.2: 附 "前往同步" 跳转 action 供 View 渲染按钮
                    status_action_key="screener_action_go_sync",
                )
                return Message("screener_blocked", {"reason": DataSanitizer.sanitize_error(e)})
            except StrategyParamError as e:
                logger.warning(
                    "[ScreenerVM] Invalid strategy parameter: %s",
                    DataSanitizer.sanitize_error(e),
                    exc_info=True,
                )
                self._set_state(
                    **self._finish_run_loading(run_loading_owner),
                    status_message=e.message,
                    status_color="warning",
                    status_action_key=None,
                )
                return e.message
            except Exception as e:
                logger.error(
                    "[ScreenerVM] Strategy execution failed: %s",
                    DataSanitizer.sanitize_error(e),
                    exc_info=True,
                )
                # Show generic user-friendly message, avoid raw traceback on UI
                self._set_state(
                    **self._finish_run_loading(run_loading_owner),
                    status_message=Message("screener_exec_error"),
                    status_color="error",
                    status_action_key=None,
                )
                raise RuntimeError(f"Strategy execution crashed: {DataSanitizer.sanitize_error(e)}") from e
            finally:
                # F02: id-scoped 释放 — 仅当句柄仍指向本任务时清空。防「旧任务完成清空
                # 新任务句柄」导致新运行失去页面取消入口；陈旧回调不再无条件覆盖。
                # D09-06: 同一 id-scoped 段内一并复位 _strategy_submitted（提交标记与取消
                # 句柄共同构成入口占用，单清其一会让运行结束后仍拒绝新运行）。
                self._release_run(task_id)
                # VMS-F03: 兜底释放本运行 loading（各显式结束分支已优先释放；此处仅在
                # 意外提前返回路径仍持有 token 时复位，绝不清后发操作接管的 loading）。
                release = self._finish_run_loading(run_loading_owner)
                if release:
                    self._set_state(**release)

        # Reset Local UI State
        self._full_results = None
        self._ai_buffer = []
        # C2b H1: 清空结果后经唯一 owner 单帧原子产出 (空切片 + loading=True + 状态消息),
        # 避免「loading=False + 空切片」导致 View 闪烁渲染 EmptyState (第 3 轮对抗检视)
        self._update_pagination(
            page_no=1,
            loading=True,
            # D3-11: 运行生命周期独立于 loading —— 排序/历史加载抢占并释放 loading
            # 时不得把「停止选股」按钮复位成「运行选股」。
            is_screening=True,
            # §3.2: VM 只产出 i18n key (name_key), View 渲染时翻译为当前 locale 策略名.
            # 避免 VM 持有翻译字符串导致 locale 切换后 state 残留旧 locale 翻译.
            status_message=Message(
                "screener_running_strategy",
                {"name_key": strategy.name_key},
            ),
            status_color="info",
            # Task 5.2: 重置上一次 QualityGateError 残留的 action key
            status_action_key=None,
        )

        # Dispatch to TaskManager!
        # Task 3.1: name 改为 Message (复用 screener_running_strategy key + name_key params),
        # task_type 也是 Message. _on_tasks_updated 通过 task_type.key 检测策略任务 (替代
        # 旧 TASK_NAME_PREFIX in t.name 字符串检测, 因 t.name 现为 Message 实例不支持 `in`).
        try:
            task_id = self._task_manager.submit_task(
                name=Message("screener_running_strategy", {"name_key": strategy.name_key}),
                task_type=Message("task_type_ai_screening"),
                coroutine_factory=_execute_screening,
                cancellable=True,
                # F02 第二保障: 实例/业务粒度唯一键，阻止本 VM 的筛选与任务中心重推并发
                # （主保障为上方入口守卫）；限定 VM 实例粒度，不跨页面误合并其它任务。
                unique_key=self._run_unique_key,
            )
        except Exception as e:
            # F02: 提交失败必须释放本次入口占用（loading=True），避免 UI 永久 loading。
            # 捕获 Exception 而非 BaseException，保留 CancelledError 传播 (R2)。
            logger.error(
                "[ScreenerVM] submit_task failed: %s",
                DataSanitizer.sanitize_error(e),
                exc_info=True,
            )
            self._set_state(
                **self._finish_run_loading(run_loading_owner),
                status_message=Message("screener_exec_error"),
                status_color="error",
                status_action_key=None,
            )
            raise

        if task_id is None:
            self._set_state(
                **self._finish_run_loading(run_loading_owner),
                status_message=Message("screener_task_rejected"),
                status_color="warning",
                status_action_key=None,
            )
        else:
            self._strategy_submitted = True
            self._active_task_id = task_id  # Task 3.2: 保存供 cancel_strategy

    def _release_run(self, task_id: str) -> None:
        """F02/D09-06: id-scoped 释放运行句柄与提交标记 — 仅当句柄仍指向 ``task_id`` 时清空。

        防止陈旧回调（旧任务的 ``_execute_screening`` finally / 终态兜底）清空已被
        新任务占用的句柄与提交标记，从而误取消正在运行的新任务、或让新运行丢失入口
        去重语义。``_strategy_submitted`` 必须与 ``_active_task_id`` 同段复位：二者共同
        构成 ``run_strategy`` 的入口占用，单清其一会残留一侧导致永久拒绝新运行。
        """
        if self._active_task_id != task_id:
            return
        self._active_task_id = None
        self._strategy_submitted = False

    def _finish_run_loading(self, token: object | None) -> dict[str, bool]:
        """VMS-F03: 运行结束路径释放 loading 所有权。

        仅当 ``token`` 仍是当前运行 owner 时清空 ``_run_loading_owner`` 与其指向的
        loading owner；被排序/历史等后发操作接管时不清他人的 loading。

        D3-11: ``is_screening`` 为运行作用域唯一 owner（同一 VM 同时至多一个运行），
        此处无条件清 False —— 排序/历史加载抢占并释放 ``loading`` 时不得让运行按钮
        提前复位，运行真正结束时必须复位。
        """
        if token is not None and self._run_loading_owner is token:
            self._run_loading_owner = None
        changes = self._release_loading_operation(token)
        # 仅在仍处于运行态时显式复位（避免 finally 兜底重复产生一帧无变化的 notify）
        if self._state.is_screening:
            changes["is_screening"] = False
        return changes

    def cancel_strategy(self) -> None:
        """Task 3.2: 取消正在运行的选股策略任务 (本页取消).

        线程安全: TaskManager.cancel_task 通过 call_soon_threadsafe 调度到事件循环,
        可在 Flet 同步 handler 中直接调用 (R16 不适用: 无 IO/CPU 阻塞).
        """
        if self._active_task_id is not None:
            self._task_manager.cancel_task(self._active_task_id)
