"""
Scheduler service for automatic data updates.
Runs as a background task within the Flet application using APScheduler.

C-P1-6 fix: Idempotency keys (last run dates) are stored in the database
(app_state table) as the primary source of truth. ConfigHandler (user_settings.json)
is used only as a startup cache for fast access before the DB is available.
"""

import asyncio
import datetime
import logging
import threading
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from core.i18n import I18n, Message
from utils.config_handler import ConfigHandler
from utils.error_classifier import log_classified
from utils.sanitizers import DataSanitizer
from utils.thread_pool import TaskType, ThreadPoolManager
from utils.time_utils import get_now, parse_date, to_yyyymmdd_str

logger = logging.getLogger(__name__)

_CFG_LAST_DAILY_UPDATE = "scheduler_last_daily_update"
_CFG_LAST_NIGHTLY_PREDICTION = "scheduler_last_nightly_prediction"
_CFG_LAST_CONCEPT_SYNC = "scheduler_last_concept_sync"

_DB_KEY_DAILY_UPDATE = "sched_last_daily_update"
_DB_KEY_NIGHTLY_PREDICTION = "sched_last_nightly_prediction"
_DB_KEY_CONCEPT_SYNC = "sched_last_concept_sync"

# D6-6: 依赖注入的必需 job（启动期契约）。这些 job 由 app 层装配注册，缺失即装配
# 遗漏，应在启动期立即暴露而非等触发时仅留一条 warning 静默跳过。app 层 `_register_scheduler_jobs`
# 无条件注册下列全部 job（nightly_prediction 与 AI 功能开关无关）。
_REQUIRED_JOBS: frozenset[str] = frozenset({"nightly_prediction"})

# D7-1/MAJOR-01: 补偿同步失败后的指数退避序列（秒）：30s → 5min → 30min → 2h。
# 达到末档后保持 2h 封顶，避免持续性失败（积分权限不足 / 限流 / 数据源延迟发布）下
# 30 秒看门狗无限固定频率重试——持续消耗 Tushare 配额并挤占任务面板 200 条历史。
_CATCHUP_BACKOFF_SECONDS: tuple[int, ...] = (30, 300, 1800, 7200)

# D7-6: 状态面板展示的定时任务全集（与 _schedule_jobs 注册的 id 同源，顺序即展示顺序）。
_SCHEDULED_JOB_IDS: tuple[str, ...] = (
    "daily_update",
    "review_backfill",
    "concept_sync_daily_refresh",
    "nightly_prediction",
)

# D08-02: 内部维护 job（非业务数据任务）。其 misfire 不代表业务任务丢失，
# 不得落入 _on_job_missed 的 else 分支误发行情补偿。
_INTERNAL_JOB_IDS: frozenset[str] = frozenset({"config_watchdog", "load_db_state"})

# D01-08: ``AsyncIOScheduler.shutdown(wait=False)`` 经 ``call_soon_threadsafe`` 延后执行
# ``_shutdown``，同步返回时 ``running`` 仍为 True。``stop_async`` 须先让出事件循环至排队的
# ``_shutdown`` 落位（``running`` 变 False）再 drain 补跑任务；轮数上限防止 shutdown 请求被
# 排到别的事件循环（已失效/非本循环）时无限等待。
_SHUTDOWN_APPLY_MAX_TICKS: int = 3


@dataclass(frozen=True)
class ScheduledJobStatus:
    """D7-6: 单个定时任务的只读状态快照（不可变，跨层传递到 ViewModel/View）。

    字段语义（缺失一律为 None，遵守 R21——不得用 0 / 空串 / 「正常」伪装缺失）：
    - ``last_success_at``：该 job 最近一次成功推进的幂等水位（YYYYMMDD）；无来源或未成功过为 None。
    - ``last_failure_reason``：最近一次失败原因（已经 DataSanitizer 脱敏，R9）；未记录为 None。
    - ``next_run_at``：APScheduler 计划的下次运行时刻（"%Y-%m-%d %H:%M:%S"）；未注册/未计划为 None。
    - ``consecutive_failures``：连续失败次数；仅 daily_update 有权威计数（与 D7-1 退避状态同源），
      其余 job 为 None（未记录），不得伪造成 0。
    - ``last_task_id``：最近一次由该 job 提交的 TaskManager task_id；未提交为 None，
      禁止用空串伪装。「已提交」仅表示任务被接纳，不代表业务完成。
    """

    job_id: str
    last_success_at: str | None
    last_failure_reason: str | None
    next_run_at: str | None
    consecutive_failures: int | None
    last_task_id: str | None = None


from utils.singleton_registry import register_singleton


@register_singleton
class SchedulerService:
    """
    Background scheduler for automatic data updates.
    Uses AsyncIOScheduler to manage jobs safely within the asyncio event loop.
    """

    _instance = None
    _initialized = False
    _lock = threading.Lock()  # Thread-safe singleton

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    @classmethod
    def _reset_singleton(cls):
        """Reset singleton for testing only. NEVER call in production."""
        with cls._lock:
            if cls._instance is not None and hasattr(cls._instance, "scheduler"):
                cls._safe_shutdown_scheduler(cls._instance.scheduler, context="reset")
            cls._instance = None
            cls._initialized = False

    @staticmethod
    def _create_scheduler() -> AsyncIOScheduler:
        """D01-08: 构造 ``AsyncIOScheduler``（初始化与「排队 shutdown 未落位」时重建共用）。

        'apscheduler.job_defaults.max_instances': 1 ensures we don't overlap runs
        'misfire_grace_time': 1800 (D6-1) 允许任务在重负载下最多晚 30 分钟执行；
        超过宽限期触发 _on_job_missed，由补偿机制（_catch_up_missed_updates）回补遗漏交易日。
        timezone='Asia/Shanghai' ensures consistent scheduling regardless of server location
        """
        return AsyncIOScheduler(
            job_defaults={
                "max_instances": 1,
                "misfire_grace_time": 1800,
            },
            timezone="Asia/Shanghai",
        )

    @staticmethod
    def _safe_shutdown_scheduler(scheduler, *, context: str) -> bool:
        """Safely shutdown AsyncIOScheduler, checking event loop availability.

        Args:
            scheduler: The AsyncIOScheduler instance to shutdown.
            context: Description of the calling context for logging (e.g. "reset", "atexit").

        Returns:
            True 表示已发出 ``shutdown(wait=False)`` 请求；False 表示因事件循环不可用或
            scheduler 未运行而未发出。注意 APScheduler 3.11 的 ``shutdown`` 经
            ``call_soon_threadsafe`` 延后执行 ``_shutdown``，**返回时 ``running`` 仍可能为 True**。
        """
        try:
            loop = asyncio.get_running_loop()
            if loop.is_closed():
                raise RuntimeError("Event loop already closed")
            if scheduler.running:
                scheduler.shutdown(wait=False)
                logger.info("[Scheduler] Shutdown completed during %s", context)
                return True
        except RuntimeError:
            logger.debug("[Scheduler] Event loop unavailable during %s, skipping graceful shutdown", context)
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Scheduler] Error during shutdown (%s: %s); context=%s",
                context,
                exc_info=True,
            )
        return False

    @classmethod
    def _atexit_cleanup(cls):
        """C-P2-3: Centralized atexit cleanup via singleton_registry.
        Stops APScheduler as a last-resort fallback when normal async
        shutdown is not taken.
        """
        inst = cls._instance
        if inst is not None and hasattr(inst, "scheduler"):
            cls._safe_shutdown_scheduler(inst.scheduler, context="atexit")

    def __init__(self):
        # CON-01: double-checked locking。__new__ 持锁创建实例，但 __init__ 在锁外执行会
        # 导致并发首次访问时两线程都见 _initialized=False 而重复初始化。初始化整体移入
        # 锁内并二次检查，保证恰好执行一次。
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            # Initialize AsyncIOScheduler with explicit timezone
            # 'apscheduler.job_defaults.max_instances': 1 ensures we don't overlap runs
            # 'misfire_grace_time': 1800 (D6-1) 允许任务在重负载下最多晚 30 分钟执行；
            # 超过宽限期触发 _on_job_missed，由补偿机制（_catch_up_missed_updates）回补遗漏交易日。
            # timezone='Asia/Shanghai' ensures consistent scheduling regardless of server location
            self.scheduler = self._create_scheduler()
            # D01-08: 是否已发出 shutdown(wait=False) 而排队的 _shutdown 尚未落位
            # （同步返回时 running 仍为 True）。stop() 据此幂等去重，start() 据此重建实例。
            self._shutdown_pending = False
            self._last_update_date = ConfigHandler.get_setting(_CFG_LAST_DAILY_UPDATE)
            self._last_pred_date = ConfigHandler.get_setting(_CFG_LAST_NIGHTLY_PREDICTION)
            self._last_concept_sync_date = ConfigHandler.get_setting(_CFG_LAST_CONCEPT_SYNC)
            # D7-1/MAJOR-01: 补偿失败退避状态（进程内，与 _last_update_date 同生命周期：
            # 重启即重置，不引入 DB schema 变更）。_catchup_next_retry_at 为绝对时刻
            # （= 上次失败时间 + 当前档位退避），退避窗口内看门狗不再提交补偿。
            self._catchup_consecutive_failures = 0
            self._catchup_next_retry_at: datetime.datetime | None = None
            # D7-6: 各 job 最近一次失败原因（进程内，重启即重置；写入前经 DataSanitizer 脱敏，R9），
            # 供数据源页调度状态面板展示"上次失败原因"。成功/水位推进时清除对应项。
            self._job_last_failure_reason: dict[str, str] = {}
            # D11-S01: 各 job 最近一次被 TaskManager 接纳的 task_id（进程内，重启即重置）。
            # submit_task 返回 None（未接纳/去重命中）时不记录——不把「未提交」伪装成成功。
            self._job_last_task_id: dict[str, str] = {}
            # D7-3/MINOR-01: 看门狗补触发夜间预测的"当日已补触发"标记（进程内，重启即重置）。
            # 夜间预测"零落库/无候选"时刻意不标记 _last_pred_date（允许重试），若无此标记，
            # 30 秒看门狗会在数据就绪后反复补触发付费 AI 选股。每日至多补触发一次。
            self._nightly_catchup_triggered_date: str | None = None
            # 夜间预测计划时刻 (hour, minute)，由 _schedule_jobs 解析配置后写入（与 cron 同源），
            # 供 _is_past_nightly_prediction_time 判定而无需在看门狗热路径重复读配置。
            self._nightly_hm: tuple[int, int] = (20, 30)
            # REVIEW-06 TO-01 / D7-3/MINOR-01 (复核): 补偿下界自举值（进程内，重启即重置，缓存以
            # 避免每个看门狗周期重复查 DB）。水位为空（None/空串）时以本地最新交易日作为遗漏交易日
            # 区间下界，**仅用于计算补偿范围**，绝不写入 `_last_update_date`——后者是「当日同步完整
            # 成功」的权威水位（仅由 is_complete 成功的日更/补偿经 `_mark_daily_update_done_db`
            # 推进）。把自举值写进水位会把「行情表已有今日数据」误判为「当日同步完整」，使同一轮
            # 看门狗紧随其后的 `_catch_up_nightly_prediction` 立即放行，用部分同步（关键表失败、
            # is_complete 为假）的数据出 AI 选股结论并落库（MINOR-01 在水位为空路径上的复现）。
            self._bootstrap_baseline_date: str | None = None
            self._db_state_loaded = False
            # D11-F05: 各幂等水位键的进程内「本地成功更新代际」。三个 _mark_*_done_db 在成功
            # 推进水位时递增；_load_db_state 在首个 await 前快照代际，赋值时若代际已变化，
            # 说明加载期间该键已被日更/补偿成功推进（内存与 DB 水位均已前进），此时与内存
            # 当前值做 max 单调合并，避免用启动时读到的旧 DB 值覆盖新水位导致重复补偿（R22）。
            self._watermark_generation: dict[str, int] = {
                _DB_KEY_DAILY_UPDATE: 0,
                _DB_KEY_NIGHTLY_PREDICTION: 0,
                _DB_KEY_CONCEPT_SYNC: 0,
            }
            # review01-A2-1: 业务 job 注册表（services/scheduled_jobs/ 提供 build_<job>_job），
            # SchedulerService 仅调度注册的 callable，不感知具体业务类。
            self._registered_jobs: dict[str, Callable[[object], Awaitable[object]]] = {}
            # F1 (OSS 检视): 持引用补偿任务，防止事件循环弱引用下任务被 GC 静默丢失
            # （_on_job_missed 创建的 create_task 在无强引用时可能中途被回收）。
            self._catchup_tasks: set[asyncio.Task] = set()
            # D03-001: misfire 补跑准入与运行代际。stop()/stop_async() 关闭准入并递增
            # 代际——停机后到达的 listener 回调不再投递补跑；上一代际已创建、尚未启动的
            # 补跑协程由 _run_misfire_guarded 拒绝（重启只接受新代际 callback）。
            self._accepting_misfire = True
            self._run_generation = 0
            # D08-09: APScheduler 3.11.x 的 BaseScheduler.add_listener 无条件 append，
            # 且 shutdown() 不清空 _listeners；启动期部分服务失败回滚 stop() 后用户
            # Retry 再次 start() 会重复注册，使单次 EVENT_JOB_MISSED/EVENT_JOB_ERROR
            # 触发多次回调。listener 仅在首次 start() 注册，此后复用。
            self._listeners_registered = False
            self._initialized = True
            logger.info("[Scheduler] Initialized (APScheduler, Timezone: Asia/Shanghai)")

    def register_job(self, job_name: str, job_fn: Callable[[object], Awaitable[object]]) -> None:
        """注册定时业务 job（review01-A2-1 依赖注入）。

        由 app 层启动装配调用（app 可合法 import services + utils）。job_fn 接收
        SchedulerService 实例（提供 idempotency 状态与进度上报接口），返回 None。
        """
        self._registered_jobs[job_name] = job_fn
        logger.info("[Scheduler] Registered job '%s'", job_name)

    def note_submitted_task(self, job_id: str, task_id: str | None) -> None:
        """D11-S01: 记录某 job 最近一次被 TaskManager 接纳的 task_id（纯内存，无锁外状态）。

        ``task_id`` 为 None（未接纳/去重命中）或空串时不记录，保持 None 语义（R21）；
        「已接纳」只表示任务进入 TaskManager，不代表业务执行成功。
        """
        if not task_id:
            return
        self._job_last_task_id[job_id] = task_id

    def record_job_failure(self, job_id: str, exc: BaseException) -> None:
        """D08-08: 登记经 TaskManager 异步提交的定时任务失败原因（面板可读，R9 脱敏）。

        ``nightly_prediction`` / ``review_backfill`` 等 job 仅向 ``TaskManager`` 提交协程，
        真正的业务执行发生在异步任务内，失败不经过 APScheduler 的 ``EVENT_JOB_ERROR``
        通路，调度面板因此拿不到失败原因。由其执行包装在捕获业务失败时显式调用本方法。

        取消类异常不算失败：``asyncio.CancelledError`` 由调用方原样 re-raise（R2），
        ``TaskCancelledError`` 映射 CANCELLED 终态（协作取消），二者均不写入失败状态，
        避免面板把正常取消显示成故障。异常消息经 ``DataSanitizer`` 脱敏后存储。
        """
        if isinstance(exc, asyncio.CancelledError):
            return
        from services.task_manager import TaskCancelledError  # lazy-import: R1 例外 EX-0007

        if isinstance(exc, TaskCancelledError):
            return
        self._job_last_failure_reason[job_id] = DataSanitizer.sanitize_error(exc)

    def clear_job_failure(self, job_id: str) -> None:
        """D08-08: 任务成功后清除该 job 的失败状态，避免面板残留旧失败原因。"""
        self._job_last_failure_reason.pop(job_id, None)

    @staticmethod
    def _persist_run_date(config_key: str, value: str | None):
        ConfigHandler.save_config({config_key: value or ""})

    async def _persist_run_date_db(self, db_key: str, config_key: str, value: str | None):
        from data.persistence.app_state_service import (
            set_app_state_max,
        )  # lazy-import: 同上（DB idempotency 状态写入；GREATEST 单调写，R22）
        from data.persistence.engine_provider import (
            get_engine,
            is_disposed,
        )  # lazy-import: 同上（R5 引擎状态守卫，review03-C11 中立模块）

        engine = get_engine()
        if engine is None:
            # DB 尚未就绪（正常启动窗口）：仅写配置缓存，静默（与 _load_db_state 一致）
            pass
        elif is_disposed(engine):
            # REVIEW-06 TO-04: 引擎已释放仍写 DB 会抛 EngineDisposedError 并逃逸到日更逻辑。
            # 明确告警并降级为仅写配置缓存，避免下次启动整日重跑浪费配额。
            logger.warning("[Scheduler] 引擎已释放，幂等键 %s 未持久化到 DB（仅写入配置缓存）", db_key)
        else:
            # REVIEW-06 TO-02: 幂等键为高水位语义（"已成功同步到的最大日期"，零填充 YYYYMMDD
            # 字典序与时间序一致），必须单调写（set_app_state_max，SQL GREATEST 保护），
            # 防止补偿任务与日更任务并发时 last-writer-wins 把水位写回旧日期。
            await set_app_state_max(engine, db_key, value or "")
        # A-03: 配置缓存写含跨进程文件锁（filelock）+ 磁盘写，属同步阻塞 IO 段，
        # 须经 ThreadPoolManager 提交（TaskType.IO），避免阻塞事件循环线程（R16 域，
        # 对齐 _watch_config_changes 既有模式）。await 保证写完成后本协程才返回；
        # worker 内异常经 await 传播，与原同步直调的异常路径一致。
        await ThreadPoolManager().run_async(TaskType.IO, self._persist_run_date, config_key, value)

    async def _mark_daily_update_done_db(self, today_str: str):
        # D11-F05: 先递增代际——与内存赋值同为同步段，_load_db_state 快照后可确定性判定
        # 「加载期间是否有本地成功更新」。
        self._watermark_generation[_DB_KEY_DAILY_UPDATE] += 1
        # REVIEW-06 TO-02: 内存侧同样单调（与 DB GREATEST 语义一致），防止并发下水位倒退。
        self._last_update_date = max(self._last_update_date or "", today_str)
        # D7-1/MAJOR-01: 水位推进即"数据已到最新"，补偿退避状态随之清零——避免旧的持续失败
        # 退避阻塞后续新出现的遗漏。日更成功与补偿成功两条路径均经本方法推进水位，故一处覆盖。
        self._reset_catchup_backoff()
        await self._persist_run_date_db(_DB_KEY_DAILY_UPDATE, _CFG_LAST_DAILY_UPDATE, today_str)

    async def _mark_nightly_prediction_done_db(self, today_str: str):
        # D11-F05: 同 _mark_daily_update_done_db，成功推进前递增代际。
        self._watermark_generation[_DB_KEY_NIGHTLY_PREDICTION] += 1
        # REVIEW-06 TO-02: 内存侧单调（同 _mark_daily_update_done_db）。
        self._last_pred_date = max(self._last_pred_date or "", today_str)
        await self._persist_run_date_db(_DB_KEY_NIGHTLY_PREDICTION, _CFG_LAST_NIGHTLY_PREDICTION, today_str)

    async def _mark_concept_sync_done_db(self, today_str: str):
        """UIR-F14-003: 仅在「所需来源全部完成」时推进概念同步幂等水位。

        内存侧单调（R22，同 daily/nightly 标记方法），DB 由 ``_persist_run_date_db``
        经 ``set_app_state_max`` 的 GREATEST 保护写；成功推进同时清除失败原因，
        避免状态面板残留旧失败（D7-6）。
        """
        # D11-F05: 同 daily/nightly，成功推进前递增代际。
        self._watermark_generation[_DB_KEY_CONCEPT_SYNC] += 1
        self._last_concept_sync_date = max(self._last_concept_sync_date or "", today_str)
        self._job_last_failure_reason.pop("concept_sync_daily_refresh", None)
        await self._persist_run_date_db(_DB_KEY_CONCEPT_SYNC, _CFG_LAST_CONCEPT_SYNC, today_str)

    def _replace_scheduler(self) -> None:
        """D01-08: 换用全新 ``AsyncIOScheduler`` 实例重启。

        旧实例的 ``_shutdown`` 仍排在事件循环就绪队列中、``running`` 仍为 True：既不能再
        ``start()``（会撞 ``SchedulerAlreadyRunningError``），也不能继续使用（排队
        ``_shutdown`` 落位即把它关停）。换新实例后旧实例由其排队 ``_shutdown`` 自行收尾。
        """
        logger.info("[Scheduler] Previous shutdown not applied yet, replacing scheduler instance")
        self.scheduler = self._create_scheduler()
        # D08-09 的 listener 幂等只对同一实例有效；新实例没有 listener，必须重新注册一次。
        self._listeners_registered = False
        self._shutdown_pending = False

    def start(self):
        """Start the scheduler"""
        # D01-08: shutdown(wait=False) 的 _shutdown 经 call_soon_threadsafe 延后执行，
        # 同步返回后 running 仍为 True——
        # ① 落位未完成（running 仍 True）：本实例已被排队 _shutdown 判死，直接返回会让
        #    「停机后立即重启」静默失效，故换新实例启动；
        # ② 落位已完成（running 变 False）：清掉 pending 标记，复用原实例重启（不得残留
        #    标记，否则后续 stop() 会被幂等守卫误判为已停机）。
        if self._shutdown_pending:
            if self.scheduler.running:
                self._replace_scheduler()
            else:
                self._shutdown_pending = False

        if self.scheduler.running:
            return

        missing = _REQUIRED_JOBS - self._registered_jobs.keys()
        if missing:
            # D6-6: 必需 job 未注册即装配遗漏（app 层依赖注入漏调/重构漏改）。启动期失败
            # 比每晚触发时留一条 warning 静默跳过好：装配问题在开发/测试阶段立即暴露。
            raise RuntimeError(
                f"[Scheduler] 必需的定时 job 未注册: {sorted(missing)} "
                "(call SchedulerService.register_job during app bootstrap)"
            )

        self._schedule_jobs()

        # D08-09: 幂等注册——scheduler.shutdown() 不清空 _listeners，重复 start()
        # 只注册一次，避免同一事件触发多次回调。
        if not self._listeners_registered:
            from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED

            self.scheduler.add_listener(self._on_job_missed, EVENT_JOB_MISSED)
            self.scheduler.add_listener(self._on_job_error, EVENT_JOB_ERROR)
            self._listeners_registered = True

        # D03-001: 每次启动即新一轮运行代际（重启）：递增代际并重新开放 misfire 准入，
        # 上一代际遗留的补跑 callback 在新代际下被拒绝。
        self._run_generation += 1
        self._accepting_misfire = True

        try:
            self.scheduler.start()
            logger.info("[Scheduler] Started")

            self.scheduler.add_job(
                self._watch_config_changes,
                "interval",
                seconds=30,
                id="config_watchdog",
                replace_existing=True,
            )

            self.scheduler.add_job(
                self._load_db_state,
                "date",
                id="load_db_state",
                replace_existing=True,
            )
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Scheduler] Failed to start (%s): %s",
                exc_info=True,
            )

    def _resolve_loaded_watermark(
        self,
        db_value: str,
        current_value: str | None,
        db_key: str,
        generation_at_start: dict[str, int],
    ) -> str:
        """D11-F05: 决定启动加载读到 DB 水位后写入内存的值。

        - 加载期间该键无本地成功更新（代际未变）：DB 为启动正本，直接覆盖（不用 max，
          避免错误/未来时间的配置缓存压过 DB）；
        - 加载期间该键已发生本地成功更新（代际前进）：内存值已是更新后的水位，
          与 DB 值取 max 单调合并，不得回退（R22）。
        """
        if self._watermark_generation.get(db_key, 0) != generation_at_start.get(db_key, 0):
            return max(current_value or "", db_value)
        return db_value

    async def _load_db_state(self):
        """Load idempotency state from database (primary source of truth).

        Called once after scheduler starts. Overrides ConfigHandler cache
        values with database values, ensuring consistency even if
        user_settings.json was externally modified.
        """
        if self._db_state_loaded:
            return

        from data.cache.cache_manager import CacheManager  # lazy-import: 启动性能——DB 就绪后才读取 idempotency 状态
        from data.persistence.app_state_service import get_app_state  # lazy-import: 同上（DB idempotency 状态读取）

        engine = CacheManager._instance.engine if CacheManager._instance else None
        if engine is None:
            logger.debug("[Scheduler] DB not available, using ConfigHandler cache for idempotency state")
            return

        # D11-F05: 首个 await 前快照各键本地成功更新代际；await 期间若有日更/补偿成功推进
        # 水位（内存与 DB 均已前进），赋值时按 _resolve_loaded_watermark 做单调合并。
        generation_at_start = dict(self._watermark_generation)

        try:
            db_daily = await get_app_state(engine, _DB_KEY_DAILY_UPDATE)
            db_pred = await get_app_state(engine, _DB_KEY_NIGHTLY_PREDICTION)
            db_concept_sync = await get_app_state(engine, _DB_KEY_CONCEPT_SYNC)

            if db_daily is not None:
                self._last_update_date = self._resolve_loaded_watermark(
                    db_daily, self._last_update_date, _DB_KEY_DAILY_UPDATE, generation_at_start
                )
            if db_pred is not None:
                self._last_pred_date = self._resolve_loaded_watermark(
                    db_pred, self._last_pred_date, _DB_KEY_NIGHTLY_PREDICTION, generation_at_start
                )
            if db_concept_sync is not None:
                self._last_concept_sync_date = self._resolve_loaded_watermark(
                    db_concept_sync,
                    self._last_concept_sync_date,
                    _DB_KEY_CONCEPT_SYNC,
                    generation_at_start,
                )

            self._db_state_loaded = True
            logger.info(
                "[Scheduler] DB state loaded: daily=%s, pred=%s, concept_sync=%s",
                self._last_update_date,
                self._last_pred_date,
                self._last_concept_sync_date,
            )
            # D6-1: DB 幂等状态就绪后立即检查遗漏交易日并启动补偿。
            await self._catch_up_missed_updates()
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Scheduler] Failed to load DB state, using ConfigHandler cache (%s): %s",
                exc_info=True,
            )

    def _is_today_misfire(self, run_time: object) -> bool:
        """D08-02: misfire 的计划执行时刻是否落在「今天」（调度器时区）。

        APScheduler 的 ``scheduled_run_time`` 为带时区 datetime；跨夜休眠后次日唤醒时，
        CronTrigger 只可能产出昨日时刻。无法判定（缺失/非 datetime）时按非今日处理，
        宁可少补当日（由当日正式 cron 兜底）也不在盘中请求未收盘行情。
        """
        if not isinstance(run_time, datetime.datetime):
            return False
        if run_time.tzinfo is None:
            run_time = run_time.replace(tzinfo=self.scheduler.timezone)
        return run_time.astimezone(self.scheduler.timezone).date() == get_now().date()

    def _on_job_missed(self, event):
        """Handle missed job events with clear logging + per-job recovery trigger (D6-1/D11-F04).

        misfire（超过 misfire_grace_time 仍未执行）意味着当天任务永久丢失。
        D11-F04: 按 job 分派补跑原任务——概念同步/回填/夜间预测若一律只做行情补偿，
        即使日更已完成也不会补跑原 job，misfire 被静默吞掉。未知 job 回落旧行为
        （仅行情补偿），以兼容未来新增 job。
        """
        job_id = event.job_id
        run_time = event.scheduled_run_time
        # D08-02: 内部 job（配置看门狗/DB 状态加载）没有业务数据补跑语义，
        # 其 misfire 直接忽略，避免落入下方 else 分支误发行情补偿。
        if job_id in _INTERNAL_JOB_IDS:
            logger.debug(
                "[Scheduler] Ignoring missed internal job '%s' (Scheduled: %s)",
                job_id,
                run_time,
            )
            return
        logger.warning(
            "[Scheduler] ⚠️ JOB MISSED: '%s' was skipped because the system was busy (Scheduled: %s). "
            "Triggering catch-up check.",
            job_id,
            run_time,
        )
        # D03-001: 停机准入。stop()/stop_async() 关闭后到达的 misfire 回调不得再
        # 投递补跑（否则补跑会在 TaskManager 取消快照之后 submit_task 启动新 runner）。
        if not self._accepting_misfire:
            logger.info(
                "[Scheduler] Ignoring misfire for '%s': scheduler admission closed during shutdown.",
                job_id,
            )
            return
        # _on_job_missed 为 APScheduler listener 回调；AsyncIOScheduler 的 listener
        # 在事件循环线程执行，可直接获取 running loop 调度异步补跑协程。
        # 无运行 loop 时记录 debug 后返回，不得抛到 APScheduler 线程。
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("[Scheduler] No running loop for catch-up on job missed, skipping")
            return

        is_today_misfire = self._is_today_misfire(run_time)
        # D08-02: 跨夜休眠后次日唤醒时，CronTrigger 只会产出昨日的 scheduled_run_time；
        # 业务 job 的迟到事件不得在次日盘中补跑（会与当日正式 cron 并发，且概念同步
        # 可能用盘中半成品推进「今日已同步」水位，使收盘后的正式 cron 被幂等跳过）。
        if not is_today_misfire and job_id in (
            "concept_sync_daily_refresh",
            "review_backfill",
            "nightly_prediction",
        ):
            logger.info(
                "[Scheduler] Ignoring cross-day misfire for '%s' (Scheduled: %s); today's regular cron will handle it.",
                job_id,
                run_time,
            )
            return

        if job_id == "concept_sync_daily_refresh":
            # 概念同步/回填/夜间预测沿用各自协程内部开关与幂等判定（不额外加全局开关），
            # 故日更已完成（水位为今天）时依旧补跑，同日重复 misfire 由 unique_key 去重。
            coro = self._run_concept_sync()
        elif job_id == "review_backfill":
            coro = self._run_review_backfill()
        elif job_id == "nightly_prediction":
            coro = self._run_nightly_prediction()
        else:
            if job_id != "daily_update":
                logger.warning(
                    "[Scheduler] Unknown job '%s' missed; falling back to market catch-up only",
                    job_id,
                )
            # daily_update 与未知 job：行情补偿。
            # include_today=（D08-02）仅当 misfire 属于今日时才回补今天；跨日迟到事件
            # （次日盘中唤醒）只补到昨日，未收盘的当日行情交由当日 cron。
            # bypass_backoff=True（D7-1）：misfire 为每天每 job 至多一次的一次性事件，
            # 不受 30 秒看门狗退避约束，避免当天数据永久丢失。
            coro = self._catch_up_missed_updates(include_today=is_today_misfire, bypass_backoff=True)

        try:
            # D03-001: 补跑协程交由代际守卫持有——停机在「创建任务」与「首次执行」
            # 之间关闭准入时，守卫在看到代际已推进后拒绝执行并 close 协程。
            task = loop.create_task(self._run_misfire_guarded(coro, self._run_generation))
        except RuntimeError:
            # loop 已关闭等竞态：协程未被执行，必须 close 避免 "coroutine was never awaited"。
            coro.close()
            logger.debug("[Scheduler] No running loop for catch-up on job missed, skipping")
            return
        # F1 (OSS 检视): 事件循环只持弱引用，create_task 返回值须保存强引用直至任务
        # 完成，否则补跑任务可能在执行中途被 GC 静默丢弃（漏跑且无日志）。
        self._catchup_tasks.add(task)
        task.add_done_callback(self._on_misfire_task_done)

    async def _run_misfire_guarded(self, coro: Coroutine[Any, Any, Any], generation: int) -> None:
        """D03-001: misfire 补跑代际守卫。

        停机/重启由 stop()/start() 递增 ``_run_generation``：上一代际创建、尚未启动的
        补跑协程在此被拒绝（显式 ``close`` 避免 "coroutine was never awaited"），
        重启后只接受新代际的 callback。R2：不捕获 ``CancelledError``。
        """
        if generation != self._run_generation:
            coro.close()
            logger.info(
                "[Scheduler] Discarding misfire recovery from stale generation %s (current=%s).",
                generation,
                self._run_generation,
            )
            return
        await coro

    def _on_misfire_task_done(self, task: asyncio.Task) -> None:
        """misfire 补跑任务完成回调：释放强引用并消费异常（R2/R9）。

        若不取回异常，asyncio 只能在 GC 时打印 "Task exception was never retrieved"，
        且异常信息未脱敏；此处显式取回并记录（失败原因是脱敏后的摘要）。
        """
        self._catchup_tasks.discard(task)
        if task.cancelled():
            # R2: 取消（含优雅停机）不视为失败，不吞没、不再抛出。
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "[Scheduler] Misfire recovery task failed: %s",
                DataSanitizer.sanitize_error(exc, show_traceback=True),
            )

    def _on_job_error(self, event):
        """Handle job error events, suppressing CancelledError during shutdown"""
        import asyncio

        if event.exception and isinstance(event.exception, asyncio.CancelledError):
            logger.info(
                "[Scheduler] Job '%s' cancelled during shutdown (expected)",
                event.job_id,
            )
        else:
            logger.error(
                "[Scheduler] Job '%s' raised an exception: %s",
                event.job_id,
                DataSanitizer.sanitize_error(event.exception, show_traceback=True),
                exc_info=True,
            )
            # D7-6: 记录失败原因供状态面板展示（仅业务 job，避免无界增长；脱敏后写入，R9）。
            if event.job_id in _SCHEDULED_JOB_IDS:
                self._job_last_failure_reason[event.job_id] = DataSanitizer.sanitize_error(event.exception)

    def stop(self):
        """Stop the scheduler (D01-08: 幂等——shutdown 落位期间重复调用不再排队第二次请求)"""
        logger.info("Stopping scheduler... (running=%s)", self.scheduler.running)
        # D03-001: 先关闭 misfire 准入并换代，再停触发——停机后到达的 listener 回调
        # 不再投递补跑；在途补跑任务在此取消，由 stop_async / drain_catchup_tasks
        # 等待其真正退出（本方法为同步路径，仅发出取消请求）。
        self._accepting_misfire = False
        self._run_generation += 1
        self._cancel_catchup_tasks()
        if self._shutdown_pending:
            if self.scheduler.running:
                # D01-08: shutdown(wait=False) 已发出但 _shutdown 尚未落位（running 仍为 True）。
                # 再发一次 shutdown 会排队第二个 _shutdown，落位时在回调内抛未捕获
                # SchedulerNotRunningError——重复停机必须在此短路。
                logger.info("[Scheduler] Shutdown already pending, skipping duplicate request")
                return
            # 排队的 _shutdown 已落位，清掉标记后按正常停机判定继续。
            self._shutdown_pending = False
        if self.scheduler.running:
            self._shutdown_pending = self._safe_shutdown_scheduler(self.scheduler, context="stop")
        else:
            logger.info("Scheduler was not running.")

    def _cancel_catchup_tasks(self) -> None:
        """D03-001: 对在途 misfire 补跑任务发出取消请求（不等待退出）。"""
        for task in list(self._catchup_tasks):
            if not task.done():
                task.cancel()

    async def _await_shutdown_applied(self) -> None:
        """D01-08: 有界等待排队的 ``AsyncIOScheduler._shutdown`` 落位（``running`` 变 False）。

        ``shutdown(wait=False)`` 只是把 ``_shutdown`` 排入事件循环就绪队列；排入的回调先于
        本协程下一轮恢复执行，故一次让出即可落位，多次让出用于容忍边缘调度。
        """
        for _ in range(_SHUTDOWN_APPLY_MAX_TICKS):
            if not self._shutdown_pending:
                return
            if not self.scheduler.running:
                # 已落位：pending 语义为「排队 shutdown 尚未落位」，观测到落位即复位标记。
                self._shutdown_pending = False
                return
            await asyncio.sleep(0)
        if self._shutdown_pending and self.scheduler.running:
            logger.warning(
                "[Scheduler] shutdown() not applied after %s event-loop ticks",
                _SHUTDOWN_APPLY_MAX_TICKS,
            )

    async def stop_async(self, *, drain_timeout: float = 2.0) -> None:
        """D03-001: 异步停机协议——停触发 → 等 shutdown 落位 → 取消并 drain misfire 补跑任务。

        与 ``stop()`` 的差异：除关闭准入门、停触发与发出取消外，等待
        ``_catchup_tasks`` 中已取消的补跑任务真正退出，避免其在停机后继续 await
        交易日历并 ``submit_task`` 接纳新任务。完整停机序：
        停触发 → 取消并 drain misfire（本方法）→ TaskManager 关闭准入并
        cancel/join 已接纳任务 → flush 持久化 → dispose engine（ShutdownCoordinator）。
        R2：不捕获 ``asyncio.CancelledError``，外层取消直接向上传播。
        """
        self.stop()
        # D01-08: 同步 stop() 返回时 running 仍可能为 True（shutdown 延后落位），
        # 先等落位再 drain，避免 drain 期间调度器仍处于 running 状态继续派发新 job。
        await self._await_shutdown_applied()
        await self.drain_catchup_tasks(timeout=drain_timeout)

    async def drain_catchup_tasks(self, *, timeout: float = 2.0) -> None:
        """D03-001: 取消并等待在途 misfire 补跑任务退出（有界等待）。

        已取消任务的 ``done_callback`` 会自行从集合移除；超时未退出的任务保留强引用，
        待其自然完成后由回调清理。超时只告警（不抛），由 Step 0 预算兜底。
        """
        pending = [t for t in self._catchup_tasks if not t.done()]
        if not pending:
            self._catchup_tasks.clear()
            return
        logger.info("[Scheduler] Draining %s misfire recovery task(s)...", len(pending))
        for task in pending:
            task.cancel()
        done, not_done = await asyncio.wait(pending, timeout=timeout)
        for task in done:
            self._catchup_tasks.discard(task)
        if not_done:
            logger.warning(
                "[Scheduler] %s misfire recovery task(s) did not exit within %.1fs after cancellation",
                len(not_done),
                timeout,
            )

    def _check_config_sync(self) -> dict:
        """Synchronously check config (runs in thread pool)"""
        return {
            "time": ConfigHandler.get_auto_update_time(),
            "enabled": ConfigHandler.is_auto_update_enabled(),
            "concept_time": ConfigHandler.get_concept_schedule_time(),
            "concept_enabled": ConfigHandler.is_concept_schedule_enabled(),
            # UIR-F20-001: 夜间预测时间也是 cron 来源，缺此字段时仅改该时间不会被看门狗感知，
            # 夜间预测会一直按旧 cron 执行。
            "nightly_time": ConfigHandler.get_nightly_prediction_time(),
        }

    def _is_market_sync_busy(self) -> bool:
        """D7-5/MINOR-03: 是否有写行情表的任务在运行/排队，或缓存清理在运行。

        只读 TaskManager 公开快照（内存遍历，无 IO），供看门狗路径决定是否跳过本轮补偿检查；
        misfire 路径不经过此判定（否则当天数据永久丢失），故守卫只加在看门狗调用点。
        """
        from services.task_manager import (  # lazy-import: 启动性能（R1 例外 EX-0007）
            EXCLUSIVE_GROUP_MARKET_SYNC,
            TaskManager,
            TaskStatus,
        )

        active = (TaskStatus.RUNNING, TaskStatus.QUEUED)
        return any(
            t.status in active and (t.exclusive_group == EXCLUSIVE_GROUP_MARKET_SYNC or t.unique_key == "cache_clear")
            for t in TaskManager().get_all_tasks()
        )

    async def _watch_config_changes(self):
        """Monitor config changes and reload jobs if needed"""

        # Run sync config check in thread pool to avoid blocking event loop
        try:
            current_config = await ThreadPoolManager().run_async(
                TaskType.IO,
                self._check_config_sync,
            )
        except asyncio.CancelledError:
            logger.info(
                "[Scheduler] _watch_config_changes cancelled (likely shutting down)",
            )
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Scheduler] Config check failed (%s): %s",
                exc_info=True,
            )
            return

        if not hasattr(self, "_last_known_config"):
            self._last_known_config = current_config
            return

        current_time = current_config["time"]
        current_enabled = current_config["enabled"]
        current_concept_time = current_config["concept_time"]
        current_concept_enabled = current_config["concept_enabled"]
        current_nightly_time = current_config.get("nightly_time")

        changed = False
        if current_time != self._last_known_config["time"]:
            logger.info(
                "[Scheduler] Detected schedule time change: %s -> %s",
                self._last_known_config["time"],
                current_time,
            )
            changed = True

        if current_enabled != self._last_known_config["enabled"]:
            logger.info(
                "[Scheduler] Detected enable status change: %s -> %s",
                self._last_known_config["enabled"],
                current_enabled,
            )
            changed = True

        if current_concept_time != self._last_known_config.get(
            "concept_time",
        ) or current_concept_enabled != self._last_known_config.get("concept_enabled"):
            logger.info("[Scheduler] Detected concept sync schedule config change")
            changed = True

        # UIR-F20-001: 夜间预测时间变更同样触发重排（_schedule_jobs 会先移除旧 job 再按新 cron
        # 注册，不会残留重复 job）。两侧均用 .get 以兼容缺字段的旧快照/测试替身。
        if current_nightly_time != self._last_known_config.get("nightly_time"):
            logger.info(
                "[Scheduler] Detected nightly prediction time change: %s -> %s",
                self._last_known_config.get("nightly_time"),
                current_nightly_time,
            )
            changed = True

        if changed:
            logger.info("[Scheduler] Reloading jobs...")
            self._schedule_jobs()
            self._last_known_config = current_config

        # D6-1: 复用 30 秒周期任务检查遗漏交易日并补偿（无新增定时器）。
        # 幂等由 unique_key 去重 + 同步层 check_data_exists 缓存跳过共同保证。
        # D7-3/MINOR-01: 已过夜间预测计划时刻时把"今天"纳入补偿范围——否则傍晚才启动
        # 应用的用户水位永远推不到今天，夜间预测前置检查永不放行（预测被永久跳过）。
        # 用统一谓词而非常态 include_today=True：16:30 日更及其 30 分钟 misfire 宽限窗口
        # 内不补今天，避免与运行中的日更并发同步同一天；退避约束照常生效（不传
        # bypass_backoff），同步持续失败时不出选股结论。
        # D7-5/MINOR-03: 同组（写同一批行情表）任务运行/排队中、或缓存清理运行中时跳过本轮
        # 补偿检查——此时提交也只会排在同组锁之后，徒增面板噪音；下个周期（30s）重判。
        # 仅看门狗路径加守卫：misfire 路径（bypass_backoff=True）跳过会导致当天数据永久丢失。
        if self._is_market_sync_busy():
            logger.info("[Scheduler] 行情表写入任务或清理缓存运行中，跳过本次补偿检查（D7-5/MINOR-03）")
        else:
            await self._catch_up_missed_updates(include_today=self._is_past_nightly_prediction_time())
        # D7-3/MINOR-01: 数据就绪 + 当日未预测 + 已过预测时刻时补触发一次（每日至多一次）。
        await self._catch_up_nightly_prediction()

    @staticmethod
    def _parse_schedule_hm(value: object, default: tuple[int, int]) -> tuple[int, int]:
        """解析 "HH:MM" 调度配置为 (hour, minute)，非法或越界值回落 default。

        M02a: CronTrigger 对越界值（如 "25:99" / "24:00" / "16:-5"）抛 ValueError，
        而 ``_schedule_jobs`` 在 ``start()`` 的 try 之外调用、bootstrap 捕获后回滚并
        重新抛出——用户手改 user_settings.json 的调度时间即可让应用启动失败。
        此处显式校验范围，保证调度时间配置永不阻断启动。
        """
        try:
            hour_s, minute_s = str(value).split(":")
            hour, minute = int(hour_s), int(minute_s)
        except (ValueError, TypeError, AttributeError):
            return default
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return default
        return hour, minute

    def _schedule_jobs(self):
        """Register jobs with the scheduler

        D11-F02: 四个 CronTrigger 必须显式携带 ``self.scheduler.timezone``。APScheduler 3.11.3
        的 CronTrigger 在未传 timezone 时回落到 ``get_localzone()``（主机本地时区），且
        ``BaseScheduler._create_trigger`` 对已是 BaseTrigger 的参数原样返回、不会套用
        ``AsyncIOScheduler(timezone="Asia/Shanghai")``——缺省即导致非上海主机墙钟偏移。
        """
        # Only remove business jobs, NOT the config_watchdog
        # D7-6: 以 _SCHEDULED_JOB_IDS 为业务 job 全集唯一正本（避免与状态面板的 id 清单漂移）。
        for job_id in _SCHEDULED_JOB_IDS:
            existing = self.scheduler.get_job(job_id)
            if existing:
                existing.remove()

        # 1. Daily Data Update Job
        # Get scheduled time from config or default to 16:30
        scheduled_time = ConfigHandler.get_auto_update_time() or "16:30"
        hour, minute = self._parse_schedule_hm(scheduled_time, (16, 30))

        self.scheduler.add_job(
            self._run_daily_update,
            CronTrigger(hour=hour, minute=minute, timezone=self.scheduler.timezone),
            id="daily_update",
            replace_existing=True,
        )
        logger.info("[Scheduler] Scheduled Daily Update at %02d:%02d", hour, minute)

        # 2. Nightly AI Prediction Job
        # Task 7.3: 时辰从 ConfigHandler.get_nightly_prediction_time() 读取 (原硬编码 20:30)
        nightly_time = ConfigHandler.get_nightly_prediction_time() or "20:30"
        n_hour, n_minute = self._parse_schedule_hm(nightly_time, (20, 30))
        # D7-3/MINOR-01: 与 cron 同源记录计划时刻，供看门狗谓词使用。
        self._nightly_hm = (n_hour, n_minute)

        self.scheduler.add_job(
            self._run_nightly_prediction,
            CronTrigger(hour=n_hour, minute=n_minute, timezone=self.scheduler.timezone),
            id="nightly_prediction",
            replace_existing=True,
        )
        logger.info("[Scheduler] Scheduled Nightly Prediction at %02d:%02d", n_hour, n_minute)

        # 3. Concept Sync Job (Daily)
        concept_sync_time = ConfigHandler.get_concept_schedule_time() or "18:00"
        dh, dm = self._parse_schedule_hm(concept_sync_time, (18, 0))

        self.scheduler.add_job(
            self._run_concept_sync,
            CronTrigger(hour=dh, minute=dm, timezone=self.scheduler.timezone),
            id="concept_sync_daily_refresh",
            replace_existing=True,
        )
        logger.info(
            "[Scheduler] Scheduled Concept Sync Daily Refresh at %02d:%02d",
            dh,
            dm,
        )

        # 4. T+5 Review Backfill Job (D2-4)
        # 晚于默认日跟新 16:30，确保当日行情已同步后再回填远期收益。
        self.scheduler.add_job(
            self._run_review_backfill,
            CronTrigger(hour=17, minute=0, timezone=self.scheduler.timezone),
            id="review_backfill",
            replace_existing=True,
        )
        logger.info("[Scheduler] Scheduled Review Backfill at 17:00")

        # REVIEW-06 TO-03: 后三者（回填/概念/预测）都消费日更产出的当日行情，必须晚于日更
        # 执行，否则会用 T-1 数据出选股结果且用户无感。review_backfill 硬编码 17:00 而
        # auto_update_time 用户可调，顺序不变量需显式校验（方案 B，低风险短期落地）。
        self._validate_job_ordering((hour, minute), (17, 0), (dh, dm), (n_hour, n_minute))

    @staticmethod
    def _validate_job_ordering(daily_hm: tuple[int, int], backfill_hm, concept_hm, pred_hm: tuple[int, int]) -> None:
        """REVIEW-06 TO-03: 校验依赖 job 是否晚于日更，违反时 warning（消费 T-1 数据）。

        日更（daily_update）产出当日行情，review_backfill / concept_sync_daily_refresh /
        nightly_prediction 均以其为先决条件。任一依赖 job 此刻不晚于日更即顺序违反
        （相等意味着同日同时段执行，顺序未保证，同样按违反处理）。
        """
        for name, hm in (
            ("review_backfill", backfill_hm),
            ("concept_sync_daily_refresh", concept_hm),
            ("nightly_prediction", pred_hm),
        ):
            if hm <= daily_hm:
                logger.warning(
                    "[Scheduler] %s (%02d:%02d) 早于日更 (%02d:%02d)，将消费 T-1 数据（请将日更时间调早或该任务调晚）",
                    name,
                    hm[0],
                    hm[1],
                    daily_hm[0],
                    daily_hm[1],
                )

    async def _infer_baseline_from_db(self) -> str | None:
        """REVIEW-06 TO-01: 以本地已落库的最新交易日（daily_quotes.MAX(trade_date)）作为补偿下界自举。

        这是"数据已落库到哪天"的天然真相源，**只表示数据前沿、不表示该日同步完整**：仅作为
        `_catch_up_missed_updates` 计算遗漏交易日区间的下界，由调用方缓存到
        `_bootstrap_baseline_date`（避免每个看门狗周期重复查询），不写入 `_last_update_date`。
        查询失败或本地无行情数据时返回 None，由调用方告警跳过并交由后续周期重试（幂等）。
        """
        from data.data_processor import DataProcessor  # lazy-import: 启动性能——仅自举路径加载

        try:
            processor = DataProcessor()
            latest = await processor.cache.quote_dao.get_latest_trade_date()
        except asyncio.CancelledError:
            raise  # R2: 配合优雅停机，不得吞没
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Scheduler] 补偿基准自举查询失败 (%s): %s",
                exc_info=True,
            )
            return None
        if latest is None:
            return None
        return to_yyyymmdd_str(latest)

    def _catchup_backoff_active(self) -> bool:
        """D7-1/MAJOR-01: 退避窗口内（连续失败且未到下次重试时刻）返回 True。

        进程内状态，无锁——读写在单线程事件循环内（看门狗协程与补偿任务协程），不跨线程。
        """
        return (
            self._catchup_consecutive_failures > 0
            and self._catchup_next_retry_at is not None
            and get_now() < self._catchup_next_retry_at
        )

    def _record_catchup_failure(self, reason: str | None = None) -> None:
        """D7-1/MAJOR-01: 记录一次补偿失败，并按指数退避更新下次重试时刻。

        序列 30s → 5min → 30min → 2h，达到末档后保持 2h 封顶（不再无限增长）。
        D7-6: ``reason`` 为本次失败简述，脱敏后写入 daily_update 行的失败原因（R9）。
        """
        self._catchup_consecutive_failures += 1
        index = min(self._catchup_consecutive_failures - 1, len(_CATCHUP_BACKOFF_SECONDS) - 1)
        delay_seconds = _CATCHUP_BACKOFF_SECONDS[index]
        self._catchup_next_retry_at = get_now() + datetime.timedelta(seconds=delay_seconds)
        if reason:
            self._job_last_failure_reason["daily_update"] = DataSanitizer.sanitize_error(reason)
        logger.info(
            "[Scheduler] 补偿连续失败 %d 次，退避 %d 秒后重试（下次重试：%s）",
            self._catchup_consecutive_failures,
            delay_seconds,
            self._catchup_next_retry_at,
        )

    def _reset_catchup_backoff(self) -> None:
        """D7-1/MAJOR-01: 补偿成功或水位推进后清零失败计数与退避状态。

        D7-6: 同步清除 daily_update 行的失败原因——成功之后仍残留旧失败原因会误导状态面板。
        """
        if self._catchup_consecutive_failures:
            logger.info(
                "[Scheduler] 补偿退避状态清零（此前连续失败 %d 次）",
                self._catchup_consecutive_failures,
            )
        self._catchup_consecutive_failures = 0
        self._catchup_next_retry_at = None
        self._job_last_failure_reason.pop("daily_update", None)

    def _is_past_nightly_prediction_time(self) -> bool:
        """D7-3/MINOR-01: 当前时刻是否已到/已过夜间预测计划时刻（默认 20:30）。

        统一谓词，同时服务两处判定：① 看门狗补偿是否把"今天"纳入范围（include_today）；
        ② 是否补触发一次当日夜间预测。计划时刻取 ``self._nightly_hm``（``_schedule_jobs``
        解析配置写入，与注册的 cron 同源），避免在 30 秒热路径重复读配置。
        """
        now = get_now()
        return (now.hour, now.minute) >= self._nightly_hm

    async def _catch_up_nightly_prediction(self) -> None:
        """D7-3/MINOR-01: 数据就绪 + 当日未预测 + 已过预测时刻时，补触发一次夜间预测。

        覆盖"20:30 时应用未运行（或当日同步晚于 20:30 才完成）"导致夜间预测永久跳过：
        前置检查（``_last_update_date == today``）在数据未就绪时直接跳过，数据就绪后需有
        一处再触发者；30 秒看门狗即该触发者。每日进程内至多补触发一次
        （``_nightly_catchup_triggered_date``）——预测因无候选/预算超限而"不标记完成、
        允许重试"时，避免看门狗每 30 秒重跑付费 AI 选股。

        D8-05: 该标记只在 job 返回「已被 TaskManager 接纳」的 task_id 后写入；在途实例
        （同名去重返回 None）直接跳过且不消耗标记——避免 cron 任务运行期间被看门狗误耗尽
        补偿机会。
        """
        if "nightly_prediction" not in self._registered_jobs:
            return
        if not ConfigHandler.is_auto_update_enabled():
            return
        today_str = get_now().date().strftime("%Y%m%d")
        if self._last_update_date != today_str:
            return
        if self._last_pred_date == today_str:
            return
        if self._nightly_catchup_triggered_date == today_str:
            return
        if not self._is_past_nightly_prediction_time():
            return
        # D8-05: 补偿机会必须在「任务被 TaskManager 正式接纳」后才消耗。
        # 旧实现在提交前先写 _nightly_catchup_triggered_date，若 20:30 cron 任务仍在运行，
        # 看门狗先耗尽当日补偿机会、随后命中同名去重返回 None；原 cron 任务稍后失败时
        # 当日再无补偿（付费预测永久缺失）。改为以 job 返回的 task_id 判定接纳：
        # - None（同名在途去重 / 准入关闭 / 前置检查未通过）→ 不记录，下个周期重判；
        # - 非 None（已进入 TaskManager）→ 记录，当日至多一次补偿（进程内状态，重启重置）。
        # 上界固定为「每日一次补偿」，无需额外退避：补偿任务自身失败后仍需人工重试或次日重跑，
        # 换取的是绝不出现看门狗 30 秒频率的重复付费 AI 运行。
        task_id = await self._run_nightly_prediction()
        if task_id is None:
            logger.info(
                "[Scheduler] 夜间预测补偿未被接纳（在途去重或前置检查跳过，%s），不消耗当日补偿机会",
                today_str,
            )
            return
        self._nightly_catchup_triggered_date = today_str
        logger.warning(
            "[Scheduler] 夜间预测未在计划时刻执行且当日数据已就绪（%s），补触发一次（D7-3/MINOR-01）",
            today_str,
        )

    async def _catch_up_missed_updates(self, include_today: bool = False, *, bypass_backoff: bool = False) -> None:
        """D6-1 启动/周期/misfire 补偿：检查自 _last_update_date 以来是否有遗漏交易日并回补。

        桌面应用无法保证在 cron 时刻处于运行状态，且 misfire_grace_time 在启动期/繁忙期
        极易超时。纯时间触发会导致当天永久丢失且用户无感。本方法以"上次成功日期"为权威
        状态驱动补偿。三处触发：_load_db_state 后 / _watch_config_changes 内 / _on_job_missed 内。
        include_today=True 表示把"今天"也纳入回补范围（默认只补 [last+1, 昨天]，今天由 16:30
        cron 负责）：misfire 路径（_on_job_missed，计划时间 + 1800s 宽限已过、已收盘）与
        D7-3 看门狗"已过夜间预测时刻"路径均传 True，否则"当天永久跳过"依旧存在。
        bypass_backoff=True 仅由 _on_job_missed 传入：misfire 为每天每 job 至多一次的一次性
        事件（非 30s 循环），且对应报告所述"下一个 cron 时刻"重试，施加退避可能导致当天数据
        永久丢失。范围（include_today）与退避绕过（bypass_backoff）刻意解耦——D7-3 看门狗
        需要"纳入今天"但仍必须受 D7-1 退避约束（否则 MAJOR-01 的 30 秒固定频率重试风暴复发）。
        幂等由补偿任务独立 unique_key 去重 + 同步层 check_data_exists 缓存跳过共同保证。
        水位为空（None/空串）时以 `_bootstrap_baseline_date`（首次经 `_infer_baseline_from_db`
        查询并缓存）作为区间下界，避免 REVIEW-06 TO-01 的"永久静默跳过"；该自举值仅用于区间
        计算，不写入水位（否则「行情表已有今日数据」会被冒充为「当日同步完整」而误放行夜间预测）。
        当水位为空且数据前沿恰为今日（常规区间为空）时，仍对今日提交一次**校验性补偿**，由同步层
        `check_data_exists` / `SyncResult.is_complete` 判定其完整性并据此推进水位——完整则夜间预测
        链路接通（D7-3/REVIEW-06 TO-01 不破），不完整则水位留空（MINOR-01 不复现）。
        """
        # D11-F01: 自动行情补偿仅服务自动更新路径，必须与全局开关一致——关闭自动更新后，
        # 启动 loader（_load_db_state）、30s 看门狗（_watch_config_changes）、misfire
        # （_on_job_missed）三处均不得再提交 daily_sync_catchup（否则关闭后仍消耗数据源配额、
        # 写行情表）。手动同步不经本方法，故不受此守卫影响。置于退避/自举/日历查询之前，
        # 关闭时不产生任何 IO。
        if not ConfigHandler.is_auto_update_enabled():
            logger.debug(
                "[Scheduler] 自动更新已关闭，跳过遗漏交易日补偿检查（include_today=%s, bypass_backoff=%s）",
                include_today,
                bypass_backoff,
            )
            return
        # D7-1/MAJOR-01: 退避窗口内跳过重复提交，打断"失败→30s 后重试"的固定频率风暴。
        # 此处可提前返回，亦省去退避期间的交易日历查询。
        if not bypass_backoff and self._catchup_backoff_active():
            logger.debug(
                "[Scheduler] 补偿退避中（连续失败 %d 次），本次跳过提交，下次重试：%s",
                self._catchup_consecutive_failures,
                self._catchup_next_retry_at,
            )
            return
        is_bootstrap = not self._last_update_date
        if is_bootstrap:
            # REVIEW-06 TO-01: 无基准（None 或空串，_persist_run_date 以空串表示无值）时不再静默
            # 早退——注释原称"首次运行由全量初始化路径负责"，但该路径并不写调度幂等键（唯一写入
            # 点在补偿/日更逻辑自身），形成闭环依赖：从未在 cron 时刻运行过的用户基准永远为空、
            # 补偿静默失效（自动更新永久停止）。改为以本地已落库的最新交易日作为补偿区间下界自举，
            # 该基准是"数据已落库到哪天"的天然真相源，且仅在缺失时查询一次并缓存（幂等）。
            # D7-3/MINOR-01 (复核): 自举值**只作补偿区间下界**，不写入 `_last_update_date`——水位是
            # 「当日同步完整成功」的权威判据，写入会把「行情表已有今日数据」冒充「当日同步完整」，
            # 使同一轮看门狗里 `_catch_up_nightly_prediction` 立即放行，用部分同步数据出 AI 选股结论。
            # 水位留空后，日更/补偿任一 is_complete 成功仍会经 `_mark_daily_update_done_db` 推进水位，
            # 之后看门狗照常补触发夜间预测（D7-3 链路不破）；数据前沿恰为今日时另走下方校验性补偿。
            baseline = self._bootstrap_baseline_date
            if baseline is None:
                baseline = await self._infer_baseline_from_db()
                if baseline is None:
                    logger.warning(
                        "[Scheduler] 无补偿基准且本地无行情数据（daily_quotes 为空），跳过补偿（需先完成全量初始化）"
                    )
                    return
                self._bootstrap_baseline_date = baseline
                logger.info(
                    "[Scheduler] 补偿基准缺失，以本地最新交易日 %s 作为补偿区间下界自举（不推进水位，待补偿/日更完整成功后由 is_complete 推进）",
                    baseline,
                )
            effective_last_date = baseline
        else:
            effective_last_date = self._last_update_date
        from data.data_processor import DataProcessor  # lazy-import: 启动性能——仅补偿检查时加载
        from services.task_manager import (  # lazy-import: 启动性能——仅提交补偿任务时加载
            EXCLUSIVE_GROUP_MARKET_SYNC,
            TaskManager,
        )

        last_dt = parse_date(effective_last_date).date()
        today = get_now().date()
        # 常规路径只补 [last_update_date+1, 昨天]：今天由 16:30 cron 负责，避免在盘中提前
        # 同步今日数据（数据不完整）。misfire 路径（include_today=True）已过计划时刻+宽限，
        # 今天数据已收盘，end=today 一并回补。
        end = today if include_today else today - datetime.timedelta(days=1)
        # bootstrap 路径：frontier（daily_quotes.MAX）只是"数据已落库到哪天"的**下界**，不构成
        # "该日同步完整"的证明。当水位为空、数据前沿恰为今日（include_today=True 且 last_dt==today，
        # 即已过夜间预测时刻）时常规区间 (frontier, end] 为空，补偿会静默早退 → 水位永不推进 →
        # `_catch_up_nightly_prediction` 永不放行（"数据完整但水位为空"，如全量初始化成功却不写幂等键，
        # 导致当日夜间预测永久丢失）。故把下界回退一天，将 frontier 日本身纳入补偿，交由同步层
        # `check_data_exists` / `SyncResult.is_complete` 判定完整性：
        #   完整 → 补偿 is_complete 成功 → `_mark_daily_update_done_db` 推进水位 → 下一轮看门狗补触发
        #     夜间预测（D7-3/REVIEW-06 TO-01 链路不破）；
        #   不完整（关键表失败）→ 水位留空 → 不放行（MINOR-01 不复现："行情表有今日数据" ≠ "当日同步完整"）。
        # 水位可信（非 bootstrap）路径语义不变（回退仅在 bootstrap 且 last_dt==today 时触发）。
        if is_bootstrap and include_today and last_dt == today:
            last_dt = last_dt - datetime.timedelta(days=1)
        if end <= last_dt:
            return

        processor = DataProcessor()
        missed = await processor.trade_calendar.get_trade_dates(start_date=last_dt, end_date=end)
        # 过滤：get_trade_dates 是闭区间，需排除基准日本身
        missed = [d for d in missed if d > last_dt]
        if not missed:
            return

        logger.warning(
            "[Scheduler] 检测到 %d 个遗漏交易日，提交补偿同步: %s",
            len(missed),
            [d.strftime("%Y%m%d") for d in missed[:5]],
        )
        task_id = TaskManager().submit_task(
            name=Message("sched_task_catchup", {"days": len(missed)}),
            task_type=Message("sched_task_type_daily"),
            coroutine_factory=self._catchup_logic,
            cancellable=True,
            unique_key="daily_sync_catchup",  # 独立 key，与常规同步解耦（D6-1 Q2 修订）
            # D7-5/MINOR-03: 与日更/全量初始化写同一批行情表，入同组互斥
            exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC,
            missed_dates=missed,
        )
        # D6-5: 返回值 None（去重命中/无事件循环）时，本次补偿未真正提交；不写幂等键，
        # 下个补偿周期（30s 看门狗 / misfire）会重新检查遗漏并尝试。
        if task_id is None:
            logger.warning(
                "[Scheduler] Catch-up task not submitted (dedup hit or no event loop); will re-check on next cycle"
            )

    async def _catchup_logic(self, task_id: str, missed_dates: list, **kwargs):
        """D6-1 补偿执行：对每个遗漏交易日执行单日市场快照同步。

        同步层 `HistoricalSyncStrategy.sync_daily_market_snapshot(trade_date=d)` 已有
        check_data_exists 缓存跳过，重复同步安全（天然续传）。逐日捕获异常（CancelledError
        重抛、其他异常记日志后继续），单日失败不中断整批。
        MAJOR-05: 幂等键的推进以「每一天都明确成功」为准，而非仅看共享 sync_result 的
        is_complete——单日同步的系统级异常在失败表登记段（historical.py 的 _record_not_ready）
        之前就重抛，该日「失败了却没记账」，只看 is_complete 会把未记账的失败日当成功。
        """
        from services.task_manager import TaskCancelledError, TaskIncompleteError, TaskManager  # lazy-import: 启动性能
        from data.data_processor import DataProcessor  # lazy-import: 启动性能
        from data.sync.base import SyncResult, SyncStatus  # lazy-import: 启动性能

        # D11-F01: 关闭前已排队的补偿任务，获得组锁/信号量后可能才开始执行——此时自动更新
        # 可能已被关闭，必须在业务 IO 之前二次判定，避免仍调用 sync_daily_market_snapshot。
        # 抛 CancelledError（R2：不吞没）而非伪成功：任务中心显示 CANCELLED，且此处不推进
        # 水位、不记录补偿失败，关闭后不再回补属于预期行为（用户重新开启后由下一轮补偿检查接手）。
        if not ConfigHandler.is_auto_update_enabled():
            logger.info(
                "[Scheduler] 自动更新已关闭，取消已排队的补偿任务（task=%s, days=%d）",
                task_id,
                len(missed_dates),
            )
            raise asyncio.CancelledError("catchup cancelled (auto-update disabled)")

        tm = TaskManager()
        processor = DataProcessor()
        sync_result = SyncResult()
        total = len(missed_dates)
        # MAJOR-05 逐日记账：
        # - failed_dates：抛异常的日子（该日失败未反映到 sync_result）；
        # - contiguous_success_end：最后一个「无异常且关键表全部成功」的连续日。
        # 关键表仅其一失败时单日同步不抛异常（historical.py 仅两者都失败才 raise），故
        # 不能只按「无异常」判定成功；failed_critical_tables 批内只增不减、is_complete 单调，
        # 一旦为假即冻结，保证部分推进时水位不越过任何关键表失败日（R21/R22）。
        # UIR-F14-001：关键表因权限被拒（SYNC_RESULT_SKIPPED_PERMISSION）、关键表 EMPTY 或
        # 严格短写（丢行 > 5%）现由同步层登记进 failed_critical_tables，本层经 is_complete
        # 即可区分「不可就绪」与「完整成功」，不再把这些日子判为成功；可选稀疏表的合法空日
        # 仍不影响完整性（由 sync_empty_days 登记）。
        failed_dates: list[datetime.date] = []
        contiguous_success_end: datetime.date | None = None
        cancelled = False
        try:
            for i, d in enumerate(missed_dates):
                if not tm.update_progress(
                    task_id, i / total, Message("sched_catchup_progress", {"date": d.strftime("%Y%m%d")})
                ):
                    # C14：协作取消（任务已被取消，进度上报被拒）→ 抛真实取消异常
                    # 配合优雅停机（R2 不吞没）；已连续成功批次的水位经 finally 收敛
                    # （已提交进度不回退、不越洞推进），取消由 TaskManager 记 CANCELLED。
                    cancelled = True
                    raise asyncio.CancelledError("catchup cancelled (update_progress returned False)")
                try:
                    await processor.sync_daily_market_snapshot(trade_date=d, sync_result=sync_result)
                except asyncio.CancelledError:
                    # C14/R2：真实取消异常原样传播（不吞没）；已连续成功批次的水位
                    # 经 finally 收敛——已提交进度不回退，未完成部分不越洞推进。
                    cancelled = True
                    raise
                except Exception as e:
                    failed_dates.append(d)
                    log_classified(
                        logger,
                        e,
                        "general",
                        "[Scheduler] Catch-up failed, continuing (%s: %s); date=%s",
                        d.strftime("%Y%m%d"),
                        exc_info=True,
                    )
                    continue
                if getattr(sync_result, "status", None) == SyncStatus.CANCELLED.value:
                    # C14/D02：共享结果被同步层标记 cancelled（historical.py 的合法「标记取消并
                    # 正常返回」分支）→ 立即停止，不再启动后续日期（不跨 d2），复用取消收敛
                    # 路径保留已连续成功批次的水位；不得走到整批末尾按「无失败日」误推进水位，
                    # 也不得记普通失败退避（取消 ≠ 失败）。
                    cancelled = True
                    logger.warning(
                        "[Scheduler] Catch-up aborted at %s (sync result marked cancelled); "
                        "remaining days stay in catch-up range",
                        d.strftime("%Y%m%d"),
                    )
                    break
                if not failed_dates and sync_result.is_complete:
                    contiguous_success_end = d
        finally:
            # C14：取消传播路径先收敛已连续成功批次的水位（合法 checkpoint 保留）——
            # 仅推进到最后一个「无异常且关键表全部成功」的日子（不跨未完成/失败批次，
            # R21/R22）；正常完成与失败路径的水位推进在下方统一处理，不双写。
            # 水位单调由 _mark_daily_update_done_db 的内存 max() + DB GREATEST 保证（R22）。
            if cancelled and contiguous_success_end is not None:
                watermark = contiguous_success_end.strftime("%Y%m%d")
                try:
                    await self._mark_daily_update_done_db(watermark)
                except Exception as e:
                    # R2：finally 内的水位落盘失败（DB 异常/引擎已释放）不得顶替原
                    # CancelledError 向外传播，否则取消语义被吞为普通失败。记日志后
                    # 让取消异常继续传播；水位退化为未推进，重跑按补数区间覆盖。
                    log_classified(
                        logger,
                        e,
                        "db",
                        "[Scheduler] Failed to persist catch-up watermark on cancel (%s: %s); watermark=%s",
                        watermark,
                        exc_info=True,
                    )
                else:
                    logger.warning(
                        "[Scheduler] Catch-up cancelled after partial progress; watermark kept at %s "
                        "(remaining days stay in catch-up range)",
                        watermark,
                    )
        if cancelled:
            # C14/D02：协作结果取消 → 抛取消信号，由 TaskManager 映射 CANCELLED 终态
            # （≠ FAILED）；主循环已停止，不再执行剩余日期。已连续成功批次的水位已在
            # finally 收敛（R22 单调，不越洞），取消不计普通失败退避。
            raise TaskCancelledError(Message("task_cancelled_desc"))
        # D1-2/MAJOR-05: 仅「全部日期成功且关键表全成功」才推进到最后一个遗漏交易日。
        if not failed_dates and sync_result.is_complete:
            latest = missed_dates[-1]
            await self._mark_daily_update_done_db(latest.strftime("%Y%m%d"))
            return Message("sched_catchup_done", {"days": total})
        # MAJOR-05: 存在失败日 → 不推进到末位，使失败日及其之后仍留在补偿区间内；
        # 若失败日之前有连续成功日，只推进到该日（水位单调由 _mark_daily_update_done_db
        # 的内存 max() + DB GREATEST 保证，R22），避免这些已成功日反复重试。
        # D08-04: 未完整成功不一定伴随异常——某日仅 failed_critical_tables 非空时不会进入
        # failed_dates，故不能以 failed_dates 作为推进前置条件，否则前面连续成功日的水位被整体丢弃。
        if contiguous_success_end is not None:
            await self._mark_daily_update_done_db(contiguous_success_end.strftime("%Y%m%d"))
            logger.warning(
                "[Scheduler] Catch-up partially advanced watermark to %s (failed days: %s), NOT marking last day done",
                contiguous_success_end.strftime("%Y%m%d"),
                [d.strftime("%Y%m%d") for d in failed_dates],
            )
        logger.warning(
            "[Scheduler] Catch-up NOT complete (critical=%s), NOT marking done",
            sync_result.failed_critical_tables,
        )
        # D7-1/MAJOR-01: 记录失败并退避，避免看门狗每 30 秒重复提交（消耗配额 + 刷屏任务面板）。
        # 必须置于水位推进之后——_mark_daily_update_done_db 内部会清零退避状态，顺序颠倒会
        # 使本次刚设置的退避被立刻清掉。
        # D7-6: 同时记录失败原因（关键表清单 + 未记账失败日）供状态面板展示。
        reason = f"failed_critical_tables={sync_result.failed_critical_tables}"
        if failed_dates:
            reason = f"failed_days={[d.strftime('%Y%m%d') for d in failed_dates]} {reason}"
        self._record_catchup_failure(reason=reason)
        # D11-F03: 补偿未完成必须映射 FAILED（而非伪成功），使任务中心可区分并允许重试。
        # 抛异常前已完成水位推进与失败退避记录，顺序与原逻辑一致。
        raise TaskIncompleteError(Message("sched_catchup_partial", {"days": total}), reason=reason)

    async def _run_daily_update(self):
        """Execute the data update (16:30)"""
        from utils.correlation import ensure_correlation_id

        ensure_correlation_id()

        # Global enable check
        if not ConfigHandler.is_auto_update_enabled():
            logger.info("[Scheduler] Update skipped (Auto-update disabled)")
            return

        today = get_now().date()
        today_str = today.strftime("%Y%m%d")
        if self._last_update_date == today_str:
            logger.info("[Scheduler] Update skipped (Already updated today)")
            return

        # Check Trading Day
        try:
            from data.data_processor import DataProcessor  # lazy-import: 启动性能——仅交易日检查时加载 DataProcessor

            processor = DataProcessor()
            is_trading = await processor.trade_calendar.is_trading_day(today)
            if is_trading is False:
                logger.info(
                    "[Scheduler] Update skipped (%s is not a trading day)",
                    today_str,
                )
                return
            if is_trading is None:
                logger.warning(
                    "[Scheduler] Update skipped (%s status unknown: offline calendar beyond trusted interval, D2-7)",
                    today_str,
                )
                return
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[Scheduler] Trade calendar check failed (%s): %s",
                exc_info=True,
            )
            # D6-2: 降级到离线日历（三级降级链的最后一级），而非退化为 weekday 判断。
            # weekday 无法识别法定节假日（全年约 15-20 天），会导致节假日发起无效同步、
            # 消耗 API 配额并可能污染质量分。
            from data.domain_services.offline_calendar import (
                OfflineCalendar,
            )  # lazy-import: 日历降级（"R1: utils must not import business layers" 契约例外 EX-0016）

            offline_result = OfflineCalendar.is_trading_day(today)
            if offline_result is False:
                logger.info(
                    "[Scheduler] 离线日历判定 %s 非交易日，跳过",
                    today,
                )
                return
            if offline_result is None:
                # 离线日历也无法判定（超出可信区间，D2-7）：保守跳过，交由 D6-1 补偿机制回补。
                logger.warning(
                    "[Scheduler] 交易日无法判定（离线日历超可信区间），跳过本次并交由补偿机制处理",
                )
                return
            # offline_result is True → 继续执行

        # Submit via TaskManager for visibility and persistence
        from services.task_manager import (  # lazy-import: 启动性能——仅提交任务时加载 TaskManager
            EXCLUSIVE_GROUP_MARKET_SYNC,
            TaskManager,
        )

        async def _daily_update_logic(task_id: str, **kwargs):
            tm = TaskManager()
            from services.task_manager import (
                TaskCancelledError,
                TaskIncompleteError,
            )  # lazy-import: R1 EX-0007（utils 仅编排期引用业务异常）
            from data.data_processor import DataProcessor  # lazy-import: 启动性能——编排闭包内延迟加载 DataProcessor
            from data.sync.base import SyncStatus  # lazy-import: 启动性能——仅判定取消终态

            processor = DataProcessor()

            def _progress(current, total, msg):
                tm.update_progress(task_id, current / total if total else 0, msg)

            result = await processor.run_daily_update(progress_callback=_progress)
            # C14/D02：协作结果取消（SyncResult.status=cancelled）先于完整性判定——取消不得
            # 映射 FAILED（用户取消 ≠ 失败假象），不推进水位；抛取消信号由 TaskManager 记
            # CANCELLED 终态（≠ COMPLETED）。
            status = getattr(result, "status", None)
            if status == SyncStatus.CANCELLED.value:
                raise TaskCancelledError(Message("task_cancelled_desc"))
            # D1-2: 幂等键以 SyncResult.is_complete 为准（关键表全部成功），而非 not errors/无 is_complete。
            # is_complete 缺省 False（保守）：即便收到无法判定的结果也不写入幂等键，宁可下次重跑。
            # R02: 日更终态已按阶段聚合（行情 + 财务）。聚合 status=failed 时即使行情关键表
            # 全绿也不得推进完成水位，故显式前置为不完整。
            if status == SyncStatus.FAILED.value:
                is_complete = False
            else:
                is_complete = getattr(result, "is_complete", False)
            if is_complete:
                # R02: partial 不阻断水位（既有可选表降级语义），但必须留痕，避免「残缺阶段
                # 静默算整轮成功」。
                if status == SyncStatus.PARTIAL.value:
                    logger.warning(
                        "[Scheduler] Daily update finished PARTIAL (degraded sources: %s); watermark advances",
                        getattr(result, "failed_optional_tables", []),
                    )
                await self._mark_daily_update_done_db(today_str)
            else:
                failed_critical = list(getattr(result, "failed_critical_tables", []) or [])
                logger.warning(
                    "[Scheduler] Daily update NOT complete (status=%s, critical=%s, optional=%s), NOT marking done",
                    status,
                    failed_critical,
                    getattr(result, "failed_optional_tables", []),
                )
                # D11-F03: 不完整/None/无 is_complete 一律映射 FAILED，不返回成功文案。
                # R02: 仅在结果确实暴露阶段终态时附加 status；DataFrame fallback 无 status，
                # 保持既有 reason 语义（is_complete=False 开头），避免回归 D11-F03 契约。
                reason = f"is_complete=False; failed_critical_tables={failed_critical}"
                if isinstance(status, str):
                    reason = f"status={status}; {reason}"
                raise TaskIncompleteError(
                    Message(
                        "sched_daily_incomplete",
                        {"tables": ", ".join(map(str, failed_critical)) or "-"},
                    ),
                    reason=reason,
                )
            # NOTE: Never use `if result` here.
            # Pandas DataFrame truth-value is ambiguous and raises ValueError.
            if result is None:
                return Message("sched_daily_done", {"days": 0, "rows": 0})
            days = getattr(result, "days_processed", None)
            if days is not None:
                # D1-4: SyncResult 路径——天数与条数分开展示，避免"天数被当条数"的语义错位。
                rows = getattr(result, "rows_written", 0)  # type: ignore[union-attr]
                if rows == 0 and days > 0:
                    # D1-4: 空日显式警告——处理了交易日却 0 行落库，可能是全市场停牌或权限不足，
                    # 用户无法仅凭数字区分"拉到数据"与"拉到空"，需显式暴露。
                    logger.warning(
                        "[Scheduler] Daily update produced 0 rows across %s trading day(s) "
                        "— possibly empty market or insufficient permission",
                        days,
                    )
                # MAJOR-02: 复盘不可成交（T+1 一字涨停）计数可见化——对齐 backfill
                # （review_backfill.py）与 RV-04 基准诊断的呈现原则。Message 无法承载
                # 拼接文本，故按当前 locale 渲染为 str 再拼（与 backfill 任务结果先例一致）。
                untradable = getattr(result, "review_untradable_count", 0)
                if isinstance(untradable, int) and untradable > 0:
                    return (
                        f"{I18n.get('sched_daily_done', days=days, rows=rows)} — "
                        f"{I18n.get('review_untradable_skipped', count=untradable)}"
                    )
                return Message("sched_daily_done", {"days": days, "rows": rows})
            # fallback（D1-2 后 run_daily_update 恒返回 SyncResult，以下为防御旧路径）
            if hasattr(result, "added"):
                added = getattr(result, "added", 0)  # type: ignore[union-attr]
            elif hasattr(result, "empty"):
                # DataFrame/Series fallback: treat row count as added amount
                try:
                    added = 0 if result.empty else len(result)  # type: ignore[union-attr]
                except (ValueError, TypeError, AttributeError):
                    added = 0
            else:
                added = result
            return Message("sched_daily_done", {"days": 0, "rows": added})

        # D6-5: submit_task 返回 None 有两种原因——unique_key 去重命中（正常，跳过合理）
        # 或无可用事件循环（故障，任务未提交）。TaskManager 内部已分别记 warning/error；
        # 此处仅记录调度器视角告警，本次不标记完成，交由 D6-1 补偿机制在下次检查时重试。
        task_id = TaskManager().submit_task(
            name=Message("sched_task_daily_update", {"date": today_str}),
            task_type=Message("sched_task_type_daily"),
            coroutine_factory=_daily_update_logic,
            cancellable=False,
            unique_key="daily_sync",
            # D7-5/MINOR-03: 日更与补偿同步/全量初始化写同一批行情表，入同组互斥
            exclusive_group=EXCLUSIVE_GROUP_MARKET_SYNC,
        )
        if task_id is None:
            logger.warning(
                "[Scheduler] Daily update task not submitted (dedup hit or no event loop); "
                "not marking done, catch-up will retry"
            )
        else:
            self.note_submitted_task("daily_update", task_id)

    async def _run_concept_sync(self):
        from utils.correlation import ensure_correlation_id

        ensure_correlation_id()

        if not ConfigHandler.is_concept_schedule_enabled():
            return

        today_str = get_now().strftime("%Y%m%d")
        if self._last_concept_sync_date == today_str:
            logger.debug("[Scheduler] Concept sync already done for %s, skipping", today_str)
            return

        from services.task_manager import TaskManager  # lazy-import: 启动性能——仅提交任务时加载 TaskManager

        async def _concept_sync_logic(task_id: str, **kwargs):
            tm = TaskManager()
            from services.task_manager import (
                TaskIncompleteError,
            )  # lazy-import: R1 EX-0007（utils 仅编排期引用业务异常）

            cancel_event = tm.get_cancel_event(task_id)
            from data.data_processor import DataProcessor  # lazy-import: 启动性能——编排闭包内延迟加载 DataProcessor

            processor = DataProcessor()
            # T8 fix: 若任务已被取消则 update_progress 返回 False，立即抛 CancelledError 早退
            # M3 fix: CancelledError 带消息，便于日志区分"调度取消"与"框架取消"
            if not tm.update_progress(task_id, 0.05, Message("sched_concept_sync_progress")):
                raise asyncio.CancelledError("task cancelled by scheduler (update_progress returned False)")
            # Scheduled run: 仅同步免费数据源（AKShare 东财 + Tushare 涨停）
            result = await processor.run_concept_sync(
                task_id=task_id,
                cancel_event=cancel_event,
            )
            # UIR-F14-003: 门面返回结构化来源结果，禁止「未抛异常即视为成功」。
            # 「所需源完成」判据以 result.is_complete 为准（AKShare 成分 + LIMIT_ 停写清理
            # 均完成才算当日成功）；partial/failed 不推进水位，使下次触发重试失败源。
            status = getattr(result, "status", None)
            if status == "cancelled":
                # 取消不吞（R2）：不推进水位，向 TaskManager 传播取消（任务不标 done）。
                raise asyncio.CancelledError("concept sync cancelled before completion")
            if getattr(result, "is_complete", False):
                await self._mark_concept_sync_done_db(today_str)
                return Message("sched_concept_sync_done")

            summary_fn = getattr(result, "to_summary", None)
            summary = summary_fn() if callable(summary_fn) else str(result)
            failed_sources = list(getattr(result, "failed_sources", []) or [])
            logger.warning(
                "[Scheduler] Concept sync NOT complete (status=%s, failed_sources=%s, summary=%s), "
                "NOT marking done; will retry on next trigger",
                status,
                failed_sources,
                summary,
            )
            # D7-6: 显式记录失败原因（脱敏，R9），供调度状态面板呈现；水位不推进即保留重试机会。
            self._job_last_failure_reason["concept_sync_daily_refresh"] = DataSanitizer.sanitize_error(
                f"status={status}; {summary}"
            )
            message_key = "sched_concept_sync_failed" if status == "failed" else "sched_concept_sync_partial"
            # D11-F03: 失败/部分完成映射 FAILED（水位已不推进），不返回成功文案。
            raise TaskIncompleteError(
                Message(message_key, {"sources": summary}),
                reason=self._job_last_failure_reason["concept_sync_daily_refresh"],
            )

        # D6-5: 检查返回值为 None 的两种情形（去重命中/无事件循环），日志在 TaskManager
        # 内已分别记录，此处仅从调度器视角告警，交由 D6-1 补偿机制兜底。
        task_id = TaskManager().submit_task(
            name=Message("sched_concept_sync_task_name"),
            task_type=Message("sched_concept_sync_task_type"),
            coroutine_factory=_concept_sync_logic,
            cancellable=True,
            unique_key="concept_sync",
        )
        if task_id is None:
            logger.warning("[Scheduler] Concept sync task not submitted (dedup hit or no event loop)")
        else:
            self.note_submitted_task("concept_sync_daily_refresh", task_id)

    async def _run_nightly_prediction(self):
        """Execute registered nightly prediction job (review01-A2-1 下沉).

        夜间预测完整编排（交易日检查 + TaskManager 提交 + AI 选股 + 结果保存）已迁移至
        ``services/scheduled_jobs/nightly_prediction.py``。本方法仅调度注册的 job，
        不再感知 AISelectionStrategy/DataProcessor/ReviewManager/TaskManager 等业务类，
        消除 ``utils → strategies`` 方向性违规（"R1: utils must not import business layers" 契约）与隐藏三角依赖（A6）。
        """
        job_fn = self._registered_jobs.get("nightly_prediction")
        if job_fn is None:
            logger.warning(
                "[Scheduler] nightly_prediction job not registered (call SchedulerService.register_job)",
            )
            return None
        # D8-05: 透传 job 返回的 task_id（None = 未被 TaskManager 接纳），供看门狗判定
        # 是否消耗当日补偿机会；cron 路径忽略该返回值。
        return await job_fn(self)

    async def _run_review_backfill(self):
        """D2-4: 调度 T+5 延迟回填 job（review_backfill 注册于 services/scheduled_jobs/review_backfill.py）。"""
        from utils.correlation import ensure_correlation_id

        ensure_correlation_id()

        job_fn = self._registered_jobs.get("review_backfill")
        if job_fn is None:
            logger.warning(
                "[Scheduler] review_backfill job not registered (call SchedulerService.register_job)",
            )
            return
        await job_fn(self)

    def get_status(self) -> dict:
        """Get scheduler status for UI display"""
        enabled = ConfigHandler.is_auto_update_enabled()
        scheduled_time = ConfigHandler.get_auto_update_time()

        # In APScheduler, next_run_time is available on jobs
        next_run = "N/A"
        job = self.scheduler.get_job("daily_update")
        if job and job.next_run_time:
            next_run = job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")

        return {
            "enabled": enabled,
            "scheduled_time": scheduled_time,
            "running": self.scheduler.running,
            "last_update": self._last_update_date,
            "last_prediction": self._last_pred_date,
            "next_run": next_run,
        }

    def _job_next_run_at(self, job_id: str) -> str | None:
        """D7-6: 取 APScheduler 计划的下次运行时刻；未注册/未计划时返回 None（R21，不伪造）。"""
        job = self.scheduler.get_job(job_id)
        next_run = getattr(job, "next_run_time", None)
        return next_run.strftime("%Y-%m-%d %H:%M:%S") if next_run else None

    def get_jobs_status_snapshot(self) -> tuple[ScheduledJobStatus, ...]:
        """D7-6: 全部已注册业务定时任务的只读状态快照（供数据源页调度状态面板）。

        纯内存读取（APScheduler job 表 + 进程内状态），无 IO / DB 访问，可在 UI 线程直调，
        不触发 R16。字段缺失一律为 None（R21），由 View 层渲染为占位符。

        同源口径（不另立第二份状态）：
        - ``last_success_at`` 取既有幂等水位（``_last_update_date`` / ``_last_pred_date`` /
          ``_last_concept_sync_date``）；``review_backfill`` 不推进统一水位，恒为 None。
        - ``consecutive_failures`` 仅 daily_update 取 ``_catchup_consecutive_failures``
          （与 D7-1 退避状态同源，不新增计数）；其余 job 恒为 None。
        - ``last_task_id`` 取 ``_job_last_task_id``（仅提交被接纳时写入）；未提交恒为 None。

        NOTE(lazy): 仅日更域有权威连续失败计数. ceiling: 非补偿路径（回填/概念/预测）的
        失败不累积计数，面板对其显示「—」. upgrade: 引入 per-job 失败计数并可在成功时清零时.
        """
        last_success_source = {
            "daily_update": self._last_update_date,
            "review_backfill": None,
            "concept_sync_daily_refresh": self._last_concept_sync_date,
            "nightly_prediction": self._last_pred_date,
        }
        return tuple(
            ScheduledJobStatus(
                job_id=job_id,
                last_success_at=last_success_source[job_id] or None,
                last_failure_reason=self._job_last_failure_reason.get(job_id),
                next_run_at=self._job_next_run_at(job_id),
                consecutive_failures=self._catchup_consecutive_failures if job_id == "daily_update" else None,
                last_task_id=self._job_last_task_id.get(job_id),
            )
            for job_id in _SCHEDULED_JOB_IDS
        )
