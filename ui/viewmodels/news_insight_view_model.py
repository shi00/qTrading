"""NewsInsightViewModel — 新闻风险解读状态机（新闻风险解读第一期 Phase D1）。

设计依据：``reviews/新闻风险解读方案.md`` §12（UI 状态机 + 默认交互）。

职责（MVVM，CLAUDE.md §3.2）：
- 持有不可变状态快照 ``state``（frozen dataclass），暴露命令方法
  ``select_stock`` / ``generate`` / ``retry`` / ``cancel``
- 打开详情只加载证据（``loading_evidence`` → ``evidence_ready``），不自动触发
  AI（§12 第 2 步）；用户点"生成风险解读"才进入 ``analyzing``
- 单飞任务保护：同一次分析只允许一个在途任务，新请求合并为一次（§12）
- ``cancel`` 传播取消并禁止已关闭视图接收迟到更新（卸载守卫）
- 不 import flet（R16 / 宪法：VM 层禁止 flet）；不呼叫 ``page.update()``

红线自检：
- R2：子任务 ``CancelledError`` 一律 ``raise`` 重新抛出，不吞没
- R11：取消事件按请求在运行中循环内构造独立 ``asyncio.Event``，用后即弃，不跨循环复用
- D09-02：单调 ``_request_generation`` + ``ts_code`` 守卫，迟到的旧请求结果不写入新标的 state
- D09-04：投影段（``_apply_outcome`` / 证据映射）纳入 ``try``，脏历史快照落 ``error``
  可重试，不逃逸成永久 ``analyzing`` 转圈
- R21：无置信度/无风险等级用 ``None`` 表示未知，不填充低风险；事件的 ``confidence`` /
  引用 ``news_id`` 缺失或非法同样为 ``None``（不填 0 冒充合法值）
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import math

from services.news_insight_models import EvidenceDocument
from services.news_insight_service import NewsInsightService, NewsInsightSourceDbError
from ui.viewmodels import Message
from ui.viewmodels.news_insight_types import (
    EvidenceItem,
    NewsInsightState,
    PHASE_ANALYZING,
    PHASE_DEGRADED,
    PHASE_ERROR,
    PHASE_EVIDENCE_READY,
    PHASE_LOADING_EVIDENCE,
    PHASE_READY,
    RiskEvent,
    RiskQuote,
    SourceCoverage,
)
from ui.viewmodels.observable_mixin import ObservableViewModelMixin
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

# 服务层成功分析态（单一数据源）
_SUCCESS = frozenset({"analyzed_with_events", "analyzed_no_event"})


def _fmt_time(dt) -> str:
    """格式化发布/完成时间为 CST 展示串；无效/缺失返回空串（不感知 locale）。"""
    if dt is None:
        return ""
    try:
        from utils.time_utils import from_utc_to_cst

        cst = from_utc_to_cst(dt)
        return cst.strftime("%Y-%m-%d %H:%M") if cst else ""
    except Exception as e:
        logger.debug("[NewsInsightVM] format time failed: %s", DataSanitizer.sanitize_error(e))
        return ""


def _result_generated_at_str(result) -> str:
    """结果快照的生成时间展示串；缺失/NaT/非 datetime 返回空串（不伪造读取时刻，R21）。"""
    value = getattr(result, "generated_at", None)
    if not isinstance(value, datetime.datetime) or value != value:
        return ""
    return _fmt_time(value)


def _execution_metadata_to_pairs(metadata) -> tuple[tuple[str, str], ...] | None:
    """执行元数据转不可变 (key, value) 对；非 dict / 无标量值 → None（未记录，R21）。

    子值为 None 的键不携带（该子字段本身未记录），避免渲染成空串冒充已知值。
    """
    if not isinstance(metadata, dict) or not metadata:
        return None
    pairs = tuple(sorted((str(k), str(v)) for k, v in metadata.items() if isinstance(v, (str, int, float, bool))))
    return pairs or None


def _coverage_to_source(coverage: dict) -> tuple[SourceCoverage, ...]:
    """把服务层 coverage dict 转不可变 SourceCoverage tuple（announcement/news/telegraph）。"""
    out: list[SourceCoverage] = []
    for src in ("announcement", "news", "telegraph"):
        item = coverage.get(src) if isinstance(coverage, dict) else {}
        out.append(
            SourceCoverage(
                source=src,
                status=str((item or {}).get("status", "fail")),
                fetched=int((item or {}).get("fetched", 0) or 0),
                adopted=int((item or {}).get("adopted", 0) or 0),
                earliest=(item or {}).get("earliest"),
                latest=(item or {}).get("latest"),
                truncated=bool((item or {}).get("truncated", False)),
            )
        )
    return tuple(out)


def _evidence_to_items(docs: list[EvidenceDocument]) -> tuple[EvidenceItem, ...]:
    """把 EvidenceDocument 列表转不可变 EvidenceItem tuple（展示原始来源，§12 必须项）。"""
    items: list[EvidenceItem] = []
    for d in docs or []:
        items.append(
            EvidenceItem(
                news_id=int(getattr(d, "news_id", 0)),
                source_kind=getattr(d, "source_kind", None),
                source=getattr(d, "source", None),
                title=getattr(d, "title", None),
                quoteable_text=getattr(d, "quoteable_text", "") or "",
                url=getattr(d, "url", None),
                publish_time=_fmt_time(getattr(d, "publish_time", None)),
            )
        )
    return tuple(items)


def _events_dropped_summary(dropped) -> tuple[int | None, tuple[str, ...]]:
    """把服务层受控剔除摘要转为 ``(count, reasons)``；无法识别 → ``(None, ())``（未知，R21）。

    只接受 ``[{"drop_reason": str, "dropped_count": int>0}]``；空列表 = 已校验无剔除
    （count=0），非列表 / 脏项 = 未记录。VM 不感知被剔除事件的 fact/quote（R9）。
    """
    if not isinstance(dropped, list):
        return None, ()
    total = 0
    reasons: list[str] = []
    for item in dropped:
        if not isinstance(item, dict):
            return None, ()
        reason = item.get("drop_reason")
        count = item.get("dropped_count")
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or count <= 0
            or not isinstance(reason, str)
            or not reason
        ):
            return None, ()
        total += count
        if reason not in reasons:
            reasons.append(reason)
    return total, tuple(reasons)


def _safe_int_or_none(value: object) -> int | None:
    """宽松解析整数值：缺失/非法/``bool`` → ``None``（未知，R21，不得填 0 冒充合法值）。

    D09-04：历史快照由 DB ``JSONB`` 回读、不经 Pydantic 复验，``confidence`` /
    ``news_id`` 可能是 ``None``、字符串数字或任意脏值；``bool`` 虽为 ``int`` 子类，
    但 ``True``/``False`` 不是有效置信度或证据编号，一律按未知处理。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _events_to_tuple(events: list) -> tuple[RiskEvent, ...]:
    """把服务层事件 dict 列表转不可变 RiskEvent tuple。

    D09-04：脏值容错——非 dict 事件项跳过、``confidence`` / 引用 ``news_id`` 缺失或
    非法还原为 ``None``（R21）。单条脏数据不得抛异常击穿整次投影（否则 UI 停在
    ``PHASE_ANALYZING`` 永久转圈）。
    """
    out: list[RiskEvent] = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        quotes = tuple(
            RiskQuote(news_id=_safe_int_or_none(q.get("news_id")), quote=str(q.get("quote", "")))
            for q in (ev.get("evidence_quotes") or [])
            if isinstance(q, dict)
        )
        out.append(
            RiskEvent(
                event_type=str(ev.get("event_type", "other")),
                severity=str(ev.get("severity", "")),
                company_role=str(ev.get("company_role", "")),
                event_status=str(ev.get("event_status", "")),
                impact_horizon=str(ev.get("impact_horizon", "")),
                fact=str(ev.get("fact", "")),
                impact_reasoning=str(ev.get("impact_reasoning", "")),
                uncertainty=str(ev.get("uncertainty", "")),
                confidence=_safe_int_or_none(ev.get("confidence")),
                evidence_quotes=quotes,
            )
        )
    return tuple(out)


class NewsInsightViewModel(ObservableViewModelMixin[NewsInsightState]):
    """新闻风险解读 ViewModel（可注入普通服务，非单例）。

    构造注入 ``service``（NewsInsightService）便于测试隔离（R7/§16）。
    """

    def __init__(self, service: NewsInsightService | None = None) -> None:
        self._service = service if service is not None else NewsInsightService()
        self._state: NewsInsightState = NewsInsightState()
        self._init_mixin_fields()

        self._active_task: asyncio.Task | None = None
        self._selected_ts_code: str = ""
        # D09-02：请求代次（单调递增）。取消/切股即推进，迟到的旧请求据此丢弃结果。
        self._request_generation: int = 0
        # D09-02：当前在途请求的取消事件（按请求独立构造，不跨请求共享）。
        self._active_cancel_event: asyncio.Event | None = None

    # ------------------------------------------------------------------
    # state 只读访问（契约）
    # ------------------------------------------------------------------

    @property
    def state(self) -> NewsInsightState:
        return self._state

    # ------------------------------------------------------------------
    # 命令：select_stock / generate / retry / cancel（同步入口）
    # ------------------------------------------------------------------

    def select_stock(self, ts_code: str | None, stock_name: str | None = None) -> None:
        """选中股票：取消上一任务并加载证据；不触发 AI（§12 第 2 步）。"""
        if not ts_code:
            return
        self._selected_ts_code = ts_code
        self._cancel_active()
        self._begin_load(
            ts_code=ts_code,
            stock_name=stock_name or "",
        )

    def generate(self) -> None:
        """生成风险解读：单飞检查后启动分析（缓存命中直接转 ready）。"""
        if not self._selected_ts_code:
            return
        if self._active_task is not None and not self._active_task.done():
            return  # 单飞：合并为一次请求
        self._set_state(phase=PHASE_ANALYZING, message=None)
        loop = self._get_loop_or_none()
        if loop is None:
            self._set_state(phase=PHASE_ERROR, message=Message("news_insight_err_no_loop"))
            return
        ts_code = self._selected_ts_code
        generation = self._request_generation
        task = loop.create_task(self._analyze_task(ts_code, generation))
        self._active_task = task
        task.add_done_callback(self._on_task_done)

    def retry(self) -> None:
        """重试：重新生成风险解读。"""
        self.generate()

    def cancel(self) -> None:
        """同步取消：取消在途任务并传播取消（§12 第 6 步，不在 handler 中 await）。"""
        self._cancel_active()

    def dispose(self) -> None:
        """卸载资源：取消在途任务并清理（MVVM 生命周期）。"""
        self._cancel_active()
        self._selected_ts_code = ""
        self._state = NewsInsightState()
        super().dispose()

    # ------------------------------------------------------------------
    # 内部异步任务（子任务，R2：CancelledError 一律 raise）
    # ------------------------------------------------------------------

    def _begin_load(self, *, ts_code: str, stock_name: str) -> None:
        """起证据加载任务（loading_evidence → evidence_ready/degraded）。"""
        self._set_state(
            ts_code=ts_code,
            stock_name=stock_name,
            phase=PHASE_LOADING_EVIDENCE,
            risk_level=None,
            risk_level_text="",
            confidence=None,
            summary=None,
            events=(),
            events_dropped_count=None,
            events_dropped_reasons=(),
            reused=False,
            reuse_type="none",
            message=None,
            evidence=(),
            analysis_time=None,
            cache_read_time=None,
            # 换股票即清空上一只股票的执行身份，避免陈旧元数据跨标串用（UIR-F05-002）
            execution_metadata=None,
        )
        loop = self._get_loop_or_none()
        if loop is None:
            self._set_state(phase=PHASE_ERROR, message=Message("news_insight_err_no_loop"))
            return
        generation = self._request_generation
        task = loop.create_task(self._load_evidence_task(ts_code, stock_name, generation))
        self._active_task = task
        task.add_done_callback(self._on_task_done)

    async def _load_evidence_task(self, ts_code: str, stock_name: str, generation: int) -> None:
        """证据加载子任务（不触发 AI）；写 state 前校验代次与标的。"""
        if self._request_is_stale(generation, ts_code):
            return
        # D09-02：按请求独立构造取消事件（运行中循环内创建，符合 R11），不与其他请求共享。
        cancel_event = asyncio.Event()
        self._active_cancel_event = cancel_event
        try:
            evidence, coverage = await self._service.load_evidence_preview(
                ts_code, stock_name or None, cancel_event=cancel_event
            )
            if self._request_is_stale(generation, ts_code):
                return
            has_evidence = bool(evidence)
            # D09-04：投影（证据/覆盖映射）必须在 try 内——脏值异常要落 error，不得逃逸后
            # 让 UI 永久停在 loading_evidence。
            self._set_state(
                phase=PHASE_EVIDENCE_READY if has_evidence else PHASE_DEGRADED,
                evidence=_evidence_to_items(evidence),
                coverage=_coverage_to_source(coverage),
                message=Message("news_insight_no_evidence") if not has_evidence else None,
            )
        except asyncio.CancelledError:
            raise
        except NewsInsightSourceDbError as e:
            # 对抗性检视 Major①：DB 读取故障 → error 可重试，不得降级为 no_evidence 文案
            logger.error("[NewsInsightVM] evidence DB read failed (%s): %s", ts_code, DataSanitizer.sanitize_error(e))
            if self._request_is_stale(generation, ts_code):
                return
            self._set_state(
                phase=PHASE_ERROR,
                message=Message("news_insight_db_error", params={"ts_code": ts_code}),
            )
        except Exception as e:
            logger.error(
                "[NewsInsightVM] load evidence or projection failed (%s): %s",
                ts_code,
                DataSanitizer.sanitize_error(e),
            )
            if self._request_is_stale(generation, ts_code):
                return
            self._set_state(
                phase=PHASE_ERROR,
                message=Message("news_insight_err_evidence", params={"ts_code": ts_code}),
            )

    async def _analyze_task(self, ts_code: str, generation: int) -> None:
        """分析子任务（ready/error；缓存命中直接 ready 并标注复用）；写 state 前校验代次与标的。"""
        if self._request_is_stale(generation, ts_code):
            return
        # D09-02：按请求独立构造取消事件，避免新请求 clear 旧请求的取消信号。
        cancel_event = asyncio.Event()
        self._active_cancel_event = cancel_event
        stock_name = self._state.stock_name
        try:
            outcome = await self._service.analyze(ts_code, stock_name or None, cancel_event=cancel_event)
            if self._request_is_stale(generation, ts_code):
                return
            # D09-04：投影（_apply_outcome → _events_to_tuple）必须在 try 内——脏历史快照
            # 导致的投影异常要落 error（可重试），不得逃逸后让 UI 永久停在 analyzing。
            self._apply_outcome(outcome)
        except asyncio.CancelledError:
            raise
        except NewsInsightSourceDbError as e:
            # 对抗性检视 Major①：DB 读取故障 → error 可重试，不得伪装 no_evidence
            logger.error("[NewsInsightVM] analyze DB read failed (%s): %s", ts_code, DataSanitizer.sanitize_error(e))
            if self._request_is_stale(generation, ts_code):
                return
            self._set_state(
                phase=PHASE_ERROR,
                message=Message("news_insight_db_error", params={"ts_code": ts_code}),
            )
        except Exception as e:
            logger.error(
                "[NewsInsightVM] analyze or outcome projection failed (%s): %s",
                ts_code,
                DataSanitizer.sanitize_error(e),
            )
            if self._request_is_stale(generation, ts_code):
                return
            self._set_state(
                phase=PHASE_ERROR,
                message=Message("news_insight_err_analyze", params={"ts_code": ts_code}),
            )

    def _apply_outcome(self, outcome) -> None:
        """把 NewsInsightOutcome 映射到 state（success → ready；失败/degraded → 对应态）。"""
        result = outcome.result
        status = result.analysis_status
        reused = bool(getattr(outcome, "reused", False))
        reuse_type = getattr(outcome, "reuse_type", "none")
        if status in _SUCCESS:
            phase = PHASE_READY
            message = None
        elif status == "failed":
            phase = PHASE_ERROR
            message = Message("news_insight_analysis_failed", params={"status": status})
        else:  # evidence_only / no_evidence → degraded
            phase = PHASE_DEGRADED
            message = Message("news_insight_degraded", params={"status": status})
        # UIR-F05-003：复用必须展示快照的真实生成时点（缺失=未记录），读取时刻独立呈现；
        # 仅新生成才允许以当前时刻作为生成时点。
        generated_at_text = _result_generated_at_str(result)
        if reused:
            analysis_time = generated_at_text or None
            cache_read_time = self._now_str()
        else:
            analysis_time = generated_at_text or self._now_str()
            cache_read_time = None
        # D14-002：首次展示与缓存/子集复用走同一受控摘要（复用结果由服务层从快照回读）。
        dropped_count, dropped_reasons = _events_dropped_summary(getattr(result, "events_dropped", None))
        self._set_state(
            phase=phase,
            risk_level=result.risk_level,
            risk_level_text="",
            confidence=result.confidence,
            summary=result.summary,
            events=_events_to_tuple(result.events or []),
            events_dropped_count=dropped_count,
            events_dropped_reasons=dropped_reasons,
            reused=reused,
            reuse_type=reuse_type,
            coverage=_coverage_to_source(result.coverage or {}),
            message=message,
            window_label=self._window_label(),
            analysis_time=analysis_time,
            cache_read_time=cache_read_time,
            execution_metadata=_execution_metadata_to_pairs(getattr(result, "execution_metadata", None)),
        )

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _window_label(self) -> str:
        """分析窗口标签（CST 自然日）。"""
        try:
            return self._service.analysis_window_label()
        except Exception as e:
            logger.debug("[NewsInsightVM] window label failed: %s", DataSanitizer.sanitize_error(e))
            return "unknown"

    def _now_str(self) -> str:
        """当前时间 CST 展示串。"""
        try:
            from utils.time_utils import get_now

            return _fmt_time(get_now())
        except Exception as e:
            logger.debug("[NewsInsightVM] now failed: %s", DataSanitizer.sanitize_error(e))
            return ""

    def _request_is_stale(self, generation: int, ts_code: str) -> bool:
        """写 state 前的代次/标的校验（D09-02）。

        取消、切股或启动新请求都会推进 ``_request_generation``；旧请求在 ``await``
        返回边界（正常/异常分支）据此丢弃结果，避免 A 股结论错写到 B 股。
        """
        return generation != self._request_generation or ts_code != self._selected_ts_code

    def _cancel_active(self) -> None:
        """取消在途请求（幂等）：推进代次、置位该请求的取消事件并取消任务（§12 第 6 步）。

        D09-02：取消事件按请求独立持有，置位后即丢弃（``_active_cancel_event = None``），
        新请求不会 ``clear`` 旧事件，旧请求的协同取消信号不会被新请求抹掉。
        循环外（同步上下文 dispose 等）仅靠 ``task.cancel()`` 传播取消。
        """
        self._request_generation += 1
        event = self._active_cancel_event
        self._active_cancel_event = None
        task = self._active_task
        self._active_task = None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            if event is not None:
                event.set()
        if task is not None and not task.done():
            task.cancel()

    def _on_task_done(self, task: asyncio.Task) -> None:
        """任务完成回调：清除引用并读取异常避免 'Task exception was never retrieved'（R2/DoD）。"""
        if self._active_task is task:
            self._active_task = None
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "[NewsInsightVM] background task failed: %s",
                DataSanitizer.sanitize_error(exc) if isinstance(exc, Exception) else str(exc),
            )

    def _set_state(self, **changes) -> None:
        """更新 state 并通知订阅者（disposed guard）。"""
        super()._set_state(**changes)
