"""夜间 AI 预测定时任务编排（review01-A2-1 下沉自 utils/scheduler_service.py）。

SchedulerService 仅保留调度与 idempotency 状态；本模块承载夜间预测的完整业务编排：
enabled/idempotency/交易日检查 → TaskManager 提交 → AI 选股 → 结果保存。

分层约束：services 禁入 strategies（R1: layered dependencies 契约），故 AI 策略执行经 ``AISelectionRunner``
协议由 app 层注入（app 层可合法 import strategies），实现依赖倒置——本模块不感知具体策略类，
消除原 ``utils/scheduler_service.py -> strategies.ai_strategy`` 的方向性违规与隐藏三角依赖。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Awaitable
from typing import TYPE_CHECKING, Protocol

import pandas as pd

from core.i18n import I18n, Message
from data.data_processor import DataProcessor
from data.domain_services.offline_calendar import OfflineCalendar
from data.persistence.daos.base_dao import DatabaseQueryError
from data.persistence.review_manager import ReviewManager
from services.task_manager import EXCLUSIVE_GROUP_MARKET_SYNC, TaskIncompleteError, TaskManager
from utils.config_handler import ConfigHandler
from utils.correlation import ensure_correlation_id
from utils.error_classifier import log_classified
from utils.time_utils import get_now

if TYPE_CHECKING:
    from utils.scheduler_service import SchedulerService

logger = logging.getLogger(__name__)


class AISelectionRunner(Protocol):
    """AI 选股执行器（依赖倒置：由 app 层注入的可调用对象）。

    经 ``__call__`` 定义，兼容 async 函数与带 ``run``/``__call__`` 的类实例。
    app 层注入 ``async def _ai_runner(context) -> pd.DataFrame | None`` 即可。
    """

    async def __call__(self, context: dict) -> pd.DataFrame | None: ...


# R.3.1 / D04-11: 夜间预测的落库策略名（i18n key，非 identifier）。落库与付费前幂等探测共用
# 同一常量，避免探测与写入两侧口径漂移导致漏检。与 AISelectionStrategy.name_key
# (= "strategy_ai_active_name") 刻意不同：夜间定时预测与用户交互式 AI 选股是两个语义场景，
# UI 上需区分显示（"夜间 AI 预测" vs "AI 主动选股"），非 DRY 违反。
_NIGHTLY_STRATEGY_NAME = "strategy_ai_nightly_name"


async def _count_existing_results(rm: ReviewManager, trade_date: str) -> int:
    """D04-11 只读幂等探测：返回当日已落库的夜间预测历史行数。

    夜间预测「先落库、后写完成水位」，进程崩在两步之间时水位未推进，重跑会再次消耗付费
    LLM 并把同批标的以新 run_id 再落一份（append-only）。落库本身是单事务
    （``ScreenerDao.save_screening_results``），故「当日已有历史行」等价于「上一轮已完整
    落库」——可补写水位后早退，不重复付费、不重复落库。

    只读且失败不阻断：探测异常按分类严重度记录（recoverable → warning）后返回 0 继续正常
    流程；不吞 ``asyncio.CancelledError``（R2）。误判方向刻意偏「多跑一次」而非「少跑」：
    宁可重复付费一次，也不把未完成伪装成已完成（R21）。
    """
    try:
        existing = await rm.cache.screener_dao.get_history_records(
            trade_date=trade_date,
            strategy_name=_NIGHTLY_STRATEGY_NAME,
        )
    except asyncio.CancelledError:
        raise  # R2: 取消原样传播
    except Exception as e:
        log_classified(
            logger,
            e,
            "general",
            "[Scheduler] Nightly prediction idempotency probe failed, treat as no existing results (%s): %s",
            exc_info=True,
        )
        return 0
    return 0 if existing is None else len(existing)


async def _prediction_logic(
    svc: SchedulerService,
    runner: AISelectionRunner,
    task_id: str,
    **kwargs,
) -> str:
    """夜间 AI 预测编排：init_data → prepare_market_data → get_strategy_data → runner.run → save_results。

    行为与原 ``SchedulerService._run_nightly_prediction`` 的 ``_prediction_logic`` 闭包一致：
    - Message 透传（E4）：``_ai_progress`` 不拼接 f"[{current}/{total}] " 前缀
    - R.3.1：存储 i18n key ``"strategy_ai_nightly_name"``（非 identifier）
    - idempotency：结果保存成功后经 svc 标记今日已完成
    """
    # D08-08: 交易日取执行期日期，而非提交时固化值——异步任务若跨日重试（次日重试
    # FAILED 任务），沿用提交日会与执行期行情交易日不匹配而误判为陈旧数据。
    today_str = get_now().strftime("%Y%m%d")
    tm = TaskManager()
    tm.update_progress(task_id, 0.1, Message("sched_pred_init"))
    processor = DataProcessor()
    await processor.init_data()

    tm.update_progress(task_id, 0.2, Message("sched_pred_prepare"))
    await processor.prepare_market_data()

    tm.update_progress(task_id, 0.3, Message("sched_pred_context"))
    try:
        context = await processor.get_strategy_data()
    except DatabaseQueryError:
        # DAT-26: get_screening_data 改 suppress_errors=False 后，真实 DB 故障抛
        # DatabaseQueryError 而非静默空表。夜间任务按既有"无上下文即失败"语义收敛为 i18n 消息。
        raise RuntimeError(I18n.get("sched_pred_no_context")) from None
    if not context:
        raise RuntimeError(I18n.get("sched_pred_no_context"))
    context["data_processor"] = processor

    tm.update_progress(task_id, 0.5, Message("sched_pred_running"))

    # Inject progress callback so strategy.filter() reports AI analysis sub-progress
    def _ai_progress(current, total, msg):
        # Map to 50%→90% range
        sub_pct = 0.5 + (current / max(total, 1)) * 0.4
        tm.update_progress(task_id, sub_pct, msg)

    context["on_progress"] = _ai_progress

    # D8-05: 付费 AI 前置日期门——上下文交易日必须是今日，否则说明本轮行情尚未同步到
    # 今日（回退到上一交易日）。此时不得运行付费 AI 选股、不得写今日完成水位（R21）：
    # 旧交易日结果落库后若仍以 today_str 标记完成，水位前移会让真数据到位后今日不再预测。
    analysis_trade_date = context.get("trade_date")
    if not analysis_trade_date:
        raise RuntimeError("Nightly prediction context missing trade_date; refusing to save results")
    if analysis_trade_date != today_str:
        logger.warning(
            "[Scheduler] Nightly prediction skipped: context trade_date %s != today %s "
            "(market data not synced to today), paid AI not run and completion watermark not written",
            analysis_trade_date,
            today_str,
        )
        raise TaskIncompleteError(
            Message(
                "sched_pred_skipped_stale_data",
                {"analysis_date": analysis_trade_date, "today": today_str},
            ),
            reason=f"context trade_date {analysis_trade_date} != today {today_str}",
        )

    # D04-11: 付费调用前的只读幂等探测——上一轮若已落库但崩在「save_results 与
    # _mark_nightly_prediction_done_db」之间，水位未推进，重跑会再次消耗付费 LLM 并重复落库。
    # 命中即补写今日完成水位（单调，R22）并早退；返回「已完成」信息，不伪造本轮新产生结果。
    rm = ReviewManager()
    existing_count = await _count_existing_results(rm, analysis_trade_date)
    if existing_count > 0:
        logger.info(
            "[Scheduler] Nightly prediction skipped: %s already has %s persisted records "
            "(previous run crashed before watermark write); paid AI not re-run, watermark completed",
            analysis_trade_date,
            existing_count,
        )
        await svc._mark_nightly_prediction_done_db(analysis_trade_date)
        return I18n.get("sched_pred_skipped_existing", count=existing_count, date=analysis_trade_date)

    result_df: pd.DataFrame | None = await runner(context)

    if result_df is not None and not result_df.empty:
        tm.update_progress(task_id, 0.9, Message("sched_pred_saving"))

        # F34/AC23：沿用批次预存的调用身份作运行身份（与模型账本费用链同源可回查）；
        # AI 未运行时无身份，仍按原方式生成（不伪造批次身份）。
        run_id = context.get("_ai_operation_id") or uuid.uuid4().hex[:16]
        # R.3.1: 落库策略名取模块常量（i18n key，非 identifier），与付费前幂等探测同源，
        # 避免「探测按 A 名、落库写 B 名」导致漏检。刻意区别于 AISelectionStrategy.name_key
        # (= "strategy_ai_active_name")：夜间定时预测与用户交互式 AI 选股是两个语义场景，
        # UI 上需区分显示（"夜间 AI 预测" vs "AI 主动选股"），非 DRY 违反。
        saved = await rm.save_results(
            _NIGHTLY_STRATEGY_NAME,
            result_df,
            trade_date=analysis_trade_date,
            run_id=run_id,
            params_snapshot={},
            # CRITICAL-02 (R21/BT-03): 夜间预测同样落库执行期 warnings，
            # 否则该路径产出的历史记录会被历史回看标为「未记录执行上下文」。
            exec_warnings=context.get("warnings"),
        )
        if saved == 0:
            # D4-C1: 落库 0 条 = 本次预测未产生可复盘结果（预算超限/政策未确认/AI 全失败），
            # 与"无候选"同等处理：不标记完成，允许重试。此前按"df 非空"判定成功，
            # 导致宣称成功、实际零落库、当日不再重试，交易日在学习闭环中永久缺失。
            # D11-F03: 明确映射 FAILED（而非返回成功文案），使用户可在任务中心重试。
            if context.get("_ai_budget_exceeded"):
                logger.warning(
                    "[Scheduler] Nightly prediction persisted 0 records (AI cost budget exceeded), NOT marking done"
                )
                raise TaskIncompleteError(
                    I18n.get("ai_budget_exceeded"),
                    reason="persisted 0 records (AI cost budget exceeded)",
                )
            if context.get("_ai_unpriced_prompt"):
                # B1（review-pr1073）：unpriced 保守拒绝须与"无候选"可区分，否则夜间任务
                # 每日静默失败+刷同款日志；返回专门消息供 UI/日志诊断（仍不标记完成，允许重试）。
                logger.warning(
                    "[Scheduler] Nightly prediction persisted 0 records (unpriced AI calls conservatively blocked), NOT marking done"
                )
                raise TaskIncompleteError(
                    I18n.get("sched_pred_done_unpriced_blocked"),
                    reason="persisted 0 records (unpriced AI calls conservatively blocked)",
                )
            logger.warning("[Scheduler] Nightly prediction persisted 0 records, NOT marking done")
            raise TaskIncompleteError(
                I18n.get("sched_pred_done_empty"),
                reason="persisted 0 records",
            )
        await svc._mark_nightly_prediction_done_db(analysis_trade_date)
        return I18n.get("sched_pred_done_found", count=saved)

    logger.info("[Scheduler] Nightly prediction found no candidates, NOT marking done to allow retry")
    return I18n.get("sched_pred_done_empty")


async def _run_nightly_prediction(svc: SchedulerService, runner: AISelectionRunner) -> str | None:
    """夜间 AI 预测 job：enabled/idempotency/交易日检查 + TaskManager 提交。

    返回 TaskManager 接纳的 task_id；None 表示未提交（开关关闭/非交易日/同步未完成/
    同名任务在途去重/准入关闭），供看门狗判定是否消耗当日补偿机会（D8-05）。
    """
    ensure_correlation_id()

    if not ConfigHandler.is_auto_update_enabled():
        return None

    # D8-05: 在途实例探测必须在任何 IO（交易日历查询）之前——cron 任务运行期间看门狗每
    # 30 秒进入本方法时直接跳过，不消耗补偿机会、也不打重复提交告警。竞态窗口（探测后
    # 才被占位）由 submit_task 的 unique_key 去重兜底（返回 None，同样不消耗标记）。
    tm = TaskManager()
    if tm.is_unique_key_active("nightly_prediction"):
        logger.info("[Scheduler] Prediction skipped (previous instance still queued/running)")
        return None

    today = get_now().date()
    today_str = today.strftime("%Y%m%d")
    if svc._last_pred_date == today_str:
        return None

    try:
        processor = DataProcessor()
        is_trading = await processor.trade_calendar.is_trading_day(today)
        if is_trading is False:
            logger.info(
                "[Scheduler] Prediction skipped (%s is not a trading day)",
                today_str,
            )
            return None
        if is_trading is None:
            logger.warning(
                "[Scheduler] Prediction skipped (%s status unknown: offline calendar beyond trusted interval, D2-7)",
                today_str,
            )
            return None
    except Exception as e:
        log_classified(
            logger,
            e,
            "general",
            "[Scheduler] Trade calendar check failed for prediction (%s): %s",
            exc_info=True,
        )
        # D7-4/MINOR-02: 与日更（SchedulerService._run_daily_update，D6-2）一致的降级链末级——
        # 日历查询失败时退回离线日历三态判定，不再退化为 weekday 判断。weekday 无法识别法定
        # 节假日（全年约 15-20 天），会在节假日照常发起付费 AI 预测：prepare_market_data 取到
        # 上一交易日数据，AI 对同一交易日重复分析却以今天日期标记完成。
        offline_result = OfflineCalendar.is_trading_day(today)
        if offline_result is False:
            logger.info(
                "[Scheduler] 离线日历判定 %s 非交易日，跳过预测",
                today,
            )
            return None
        if offline_result is None:
            # 离线日历超可信区间（D2-7）：无法判定，保守跳过；由看门狗在数据就绪后补触发。
            logger.warning(
                "[Scheduler] 预测交易日无法判定（离线日历超可信区间），跳过本次",
            )
            return None
        # offline_result is True → 继续执行

    # D7-3/MINOR-01: 前置条件从「行情表里有今天的数据」改为「当日同步完整成功」。
    # 以调度器水位线 _last_update_date 为唯一判据（日更或补偿任一完整成功后推进，
    # 见 SchedulerService._mark_daily_update_done_db），不再依赖 prepare_market_data
    # 内联同步（该路径绕过去重键，会与运行中的日更并发同步同一天）。
    # 不满足时不提交、不标记 _last_pred_date（保留后续重试能力），由 30 秒看门狗在
    # 数据就绪后补触发（SchedulerService._catch_up_nightly_prediction）。
    if svc._last_update_date != today_str:
        logger.warning(
            "[Scheduler] Prediction skipped (%s: daily sync not complete, last_update_date=%s)",
            today_str,
            svc._last_update_date or "<none>",
        )
        return None

    async def _factory(task_id: str, **kwargs) -> str:
        try:
            result = await _prediction_logic(svc, runner, task_id, **kwargs)
        except asyncio.CancelledError:
            raise  # R2: 取消原样传播，不计为失败
        except Exception as e:
            # D08-08: 异步执行体失败不经 APScheduler EVENT_JOB_ERROR，显式登记供面板展示。
            svc.record_job_failure("nightly_prediction", e)
            raise
        else:
            svc.clear_job_failure("nightly_prediction")
            return result

    # D8-05: 任务名/task_type 传 Message 结构化对象（而非 I18n.get 预翻译文本），
    # 任务中心按当前 locale 渲染，切换语言后可重译。
    task_id = tm.submit_task(
        name=Message("sched_task_prediction", {"date": today_str}),
        task_type=Message("task_type_ai_screening"),
        coroutine_factory=_factory,
        cancellable=False,
        unique_key="nightly_prediction",
        # D04-11: 与日更/补偿/回填同组串行——夜间预测要读行情表做付费 AI 分析，若与手动或
        # 定时同步并发，会读到「已提交 daily_quotes、未提交 stk_limit」的半成品快照，
        # 用不完整数据产出付费结论并落库（review_backfill 的 D08-03 同类风险）。
        exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC,
    )
    # D11-S01: 仅在被接纳时记录最近 task_id；None 表示未提交，不伪装成成功。
    if task_id is not None:
        svc.note_submitted_task("nightly_prediction", task_id)
    return task_id


def build_nightly_prediction_job(
    runner: AISelectionRunner,
) -> Callable[[SchedulerService], Awaitable[str | None]]:
    """构造夜间预测 job，供 SchedulerService.register_job("nightly_prediction") 注册。

    Args:
        runner: AI 选股执行器，由 app 层注入（services 禁入 strategies，R1: layered dependencies 契约）。

    返回值为被 TaskManager 接纳的 task_id（None = 未提交），供看门狗判定补偿机会。
    """

    async def _job(svc: SchedulerService) -> str | None:
        return await _run_nightly_prediction(svc, runner)

    return _job
