import asyncio
import contextlib
import datetime
import json
import logging
import threading
import time as _time
import uuid
from collections.abc import Callable
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, ClassVar, cast


from core.i18n import Message
from utils.async_utils import gather_for_shutdown_cleanup
from utils.error_classifier import classify_error, classify_severity, log_classified
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.config_handler import ConfigHandler
from utils.loop_local import del_loop_local, get_loop_local
from utils.sanitizers import DataSanitizer
from utils.singleton_registry import is_graceful_shutdown_completed, register_singleton
from utils.thread_pool import ThreadPoolManager
from utils.time_utils import from_utc_to_cst, get_now, to_utc_for_db

logger = logging.getLogger(__name__)

_NOTIFY_THROTTLE_S = 0.2

# UIR-F12-002: 清理由「内存移除 + 异步 DELETE」两段组成，若无屏障，清理瞬间仍在队列/
# 在途的旧快照会在 DELETE 之后以 ON CONFLICT 无冲突的方式重建旧行（重启后记录复活）。
# 屏障 = 按 task_id 的墓碑集合：清理时同步登记，所有迟到的持久化写入在真正写库前被拒；
# DELETE 执行前等待该 ID 的在途写归零，保证「先删后写」不会发生。墓碑保留一个容量上限，
# 仅淘汰已确认删除的项（未确认删除的墓碑不可淘汰，否则迟到写可绕过硬删）。
_MAX_DELETION_TOMBSTONES = 1000
# DELETE 前等待在途写结束的上限；超时即视为本次持久清理未完成（保留待重试项），
# 绝不在 loop 上同步等待。
_DELETION_BARRIER_WAIT_S = 5.0
_DELETION_BARRIER_POLL_S = 0.01

# Marker for serialized Message in DB string columns (Task 3.1)
_MSG_MARKER = "__i18n_msg__"

# D7-5/MINOR-03: 「写同一批行情表」任务的共享互斥分组名。日更（daily_sync）、补偿同步
# （daily_sync_catchup）与全量初始化（system_init_sync）写的是同一批行情表，可并发提交时
# 会争用同一份 Tushare 限额并重复请求。同组任务经 exclusive_group 串行（组锁为 loop-local，
# 见 _get_group_lock），提交方只需传入本常量，无需各自维护互斥状态。
EXCLUSIVE_GROUP_MARKET_SYNC = "market_sync"


@dataclass(frozen=True)
class PersistPendingStatus:
    """D11-S01: 持久化在途/待确认删除的只读快照（纯内存计数，非任务状态真相源）。

    语义边界（不得当作「已落库成功」）：
    - ``pending_writes``：已排队但尚未完成的写任务数；为 0 只表示排队写在途归零，
      不等于 SQL 已成功落库（写失败同样会使计数归零）。
    - ``pending_deletions``：本地已移除、但持久删除尚未确认（失败待重试）的 ID 数；
      > 0 表示持久清理未完成。两计数恒 >= 0，无未知值语义。
    """

    pending_writes: int
    pending_deletions: int


def _serialize_msg_field(val: Message | str) -> str:
    """Serialize ``Message | str`` for DB storage (Task 3.1).

    ``Message`` → JSON string ``{"__i18n_msg__": true, "key": ..., "params": ...}``
    ``str`` → as-is (backward compatible with legacy persisted strings).

    TaskManager persists only key+params (no ``I18n.get()`` call), View renders
    by current locale on read.
    """
    if isinstance(val, str):
        return val
    return json.dumps(
        {_MSG_MARKER: True, "key": val.key, "params": val.params},
        ensure_ascii=False,
        default=str,
    )


def _deserialize_msg_field(s: str) -> Message | str:
    """Deserialize DB string to ``Message | str`` (Task 3.1, DoD #3 backward compat).

    Returns ``Message`` if string matches the serialized format, else ``str``
    (legacy persisted translated strings display as-is).
    """
    if not s or not isinstance(s, str) or not s.startswith('{"' + _MSG_MARKER):
        return s
    try:
        data = json.loads(s)
        if isinstance(data, dict) and data.get(_MSG_MARKER) is True:
            key = data.get("key", "")
            params = data.get("params", {}) or {}
            if isinstance(key, str) and isinstance(params, dict):
                return Message(key, params)
    except (json.JSONDecodeError, TypeError):
        pass
    return s


class TaskStatus(Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    INTERRUPTED = "INTERRUPTED"  # Was running when the app closed unexpectedly


def _resolve_business_db_url(cache: Any) -> str | None:
    """由当前缓存引擎解析业务库连接串（非 SQLAlchemy 引擎返回 ``None``）。

    返回值只用于建立所有权锁连接，不写日志（连接串含口令，R9）。
    """

    from sqlalchemy.engine import URL

    url = getattr(getattr(cache, "engine", None), "url", None)
    if not isinstance(url, URL):
        return None
    return url.render_as_string(hide_password=False)


# Terminal statuses — used for clear/evict/UI filtering
TERMINAL_STATUSES = (
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
    TaskStatus.INTERRUPTED,
)


# Statuses eligible for retry_task (D6-3): FAILED plus INTERRUPTED.
# INTERRUPTED（应用异常退出遗留的未完成任务）在业务上与 FAILED 等价——任务未完成，
# 用户需要能重新发起；同步层已有基于已缓存日期的跳过逻辑，重新提交即自然续传。
# CANCELLED 不纳入：用户主动取消代表放弃意图，重试应由用户重新操作。
_RETRYABLE_STATUSES = (
    TaskStatus.FAILED,
    TaskStatus.INTERRUPTED,
)


class TaskIncompleteError(Exception):
    """业务编排明确判定「未完成/部分完成/未知结果」时抛出的信号异常。

    语义：协程正常返回不代表业务成功。当 factory 能明确判定本次执行未达成目标
    （关键表失败、仅部分完成、结果未知）时，应抛出本异常而非返回成功文案。
    ``_task_runner`` 将其映射为 ``FAILED``（不伪设 ``progress=1``），使任务中心
    正确区分失败与完成，并保留 ``FAILED`` 的可重试能力。

    Attributes:
        description: 面向用户的具体原因（``Message`` 按 locale 渲染，``str`` 原样展示）。
        reason: 可选脱敏诊断摘要，仅用于日志，不展示给用户。
    """

    def __init__(self, description: Message | str, reason: str | None = None) -> None:
        self.description = description
        self.reason = reason
        super().__init__(reason if reason is not None else _describe_for_log(description))


class TaskCancelledError(Exception):
    """业务编排判定「协作取消」时抛出的信号异常（C14，ADR-0018 承接）。

    与真实 ``asyncio.CancelledError`` 严格区分：本异常由 worker 在检测到协作取消
    flag（如 DataProcessor ``is_cancelled()`` 置位、``SyncResult(status=cancelled)``
    统计）后抛出，由 ``_task_runner`` 映射为 ``CANCELLED`` 终态——协作取消不得
    正常返回后被算 ``COMPLETED``，也不得伪装为 ``FAILED`` 失败假象。真实
    CancelledError 按原语义清理后 re-raise（R2 不吞没），不经本类型。

    与 :class:`TaskIncompleteError` 同为异常协议（无业务类型 if-elif 枚举），
    业务侧按语义自选其一；``CANCELLED`` 不在可重试集合（用户放弃意图）。

    Attributes:
        description: 面向用户的具体原因（``Message`` 按 locale 渲染，``str`` 原样展示）。
        reason: 可选脱敏诊断摘要，仅用于日志，不展示给用户。
    """

    def __init__(self, description: Message | str, reason: str | None = None) -> None:
        self.description = description
        self.reason = reason
        super().__init__(reason if reason is not None else _describe_for_log(description))


def _describe_for_log(description: Message | str) -> str:
    return description if isinstance(description, str) else description.key


@dataclass
class AppTask:
    """Represents a long-running asynchronous operation in the application.

    Task 3.1: ``name``/``task_type``/``description`` 字段支持 ``Message | str``:
    - VM 提交任务时传 ``Message(key, params)`` (i18n key + params, 不调 I18n.get)
    - TaskManager 内部状态转换也用 ``Message``
    - 持久化时 ``Message`` 序列化为 JSON 字符串 (``_serialize_msg_field``)
    - 从 DB 加载历史时反序列化 (``_deserialize_msg_field``), 旧 str 数据向后兼容
    - View 渲染时按当前 locale 调 ``I18n.get(msg.key, **msg.params)``
    """

    id: str = field(default_factory=lambda: str(uuid.uuid4())[:12])
    name: Message | str = field(default_factory=lambda: Message("task_name_unknown"))
    task_type: Message | str = field(default_factory=lambda: Message("task_type_system"))
    description: Message | str = field(default_factory=lambda: Message("task_status_queued"))
    status: TaskStatus = TaskStatus.QUEUED
    progress: float = 0.0  # 0.0 to 1.0
    cancellable: bool = False

    created_at: datetime.datetime = field(default_factory=get_now)
    started_at: datetime.datetime | None = None
    completed_at: datetime.datetime | None = None

    result: Any = None
    error: str = ""

    # Internal fields for execution
    _coroutine_gen: Callable = None  # Function that returns a coroutine  # type: ignore[assignment]
    _asyncio_task: asyncio.Task | None = None
    _cancel_event: threading.Event | None = None
    unique_key: str | None = None  # For deduplication
    # D7-5/MINOR-03: 同组任务串行执行的组名（None = 不分组）。仅进程内有效，不持久化
    # （无 DB 列 / 无迁移）：跨重启 retry 的组归属见 docs/patterns/task-manager.md 已知边界。
    exclusive_group: str | None = None
    factory_key: str | None = None  # LIFE-01: 崩溃重建工厂注册键（跨重启可重试的前提）
    correlation_id: str | None = None  # Inherited from caller context for full-chain tracing
    # Phase 6.2: Store original factory + kwargs for retry_task (FR-UX-006)
    _coroutine_factory: Callable = None  # type: ignore[assignment]
    _coroutine_kwargs: dict = field(default_factory=dict)

    @property
    def is_retryable(self) -> bool:
        """能否重试：状态可重试且保有重建协程所需的 factory。

        D6-7: 从 DB 加载的历史任务（AppTask 构造未设置 _coroutine_factory）即使状态为
        FAILED/INTERRUPTED 也无法重试（factory 无法序列化）。UI 以本属性控制重试按钮
        可见性，避免"按钮存在但无效"的体验问题。
        """
        return self.status in _RETRYABLE_STATUSES and self._coroutine_factory is not None


@register_singleton
class TaskManager:
    """
    Singleton service to manage, track, and execute all long-running asynchronous tasks.
    Provides a reactive pub/sub architecture for UI updates.

    Architecture:
        TaskManager is an orchestrator that tracks task lifecycle (state, progress, UI).
        Actual heavy work is executed in ThreadPoolManager's thread pools.
        The concurrency semaphore here is coordinated with ThreadPoolManager's CPU pool
        capacity to avoid over-subscription.
    """

    _instance = None
    _initialized = False
    _lock = threading.Lock()

    # LIFE-01: 可跨应用重启重建任务工厂的注册表（key → factory(task_id=..., **kwargs)）。
    # 类属性而非模块级 dict，便于 _reset_singleton 清理以满足 R7 测试隔离。
    # 模块在 import 时自注册（见 services/task_rebuild.py），确保 init_db 反序列化
    # 前 inventory 已就绪。未注册的任务维持现状（不显示重试按钮，语义不变）。
    _RETRYABLE_FACTORIES: ClassVar[dict[str, Callable]] = {}

    @classmethod
    def register_retryable_factory(cls, key: str, factory: Callable) -> None:
        """注册可跨重启重建的任务工厂 (LIFE-01, FR-UX-006)。

        只有注册过的任务类型支持崩溃后重试；未注册任务不显示重试按钮。
        可覆盖已存在的 key（最后一次注册生效，幂等重注册）。
        """
        cls._RETRYABLE_FACTORIES[key] = factory

    def __new__(cls, *args, **kwargs):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._initialized = False
        return cls._instance

    @classmethod
    def _reset_singleton(cls):
        """Reset singleton for testing only. NEVER call in production."""
        with cls._lock:
            inst = cls._instance
            if inst is not None and inst._flush_handle is not None:
                inst._flush_handle.cancel()  # D6-4: drop loop-bound timer before teardown
                inst._flush_handle = None
            if inst is not None:
                # D05-N02: 单例重置即放弃业务库唯一所有权（连接关闭 → 会话锁释放），
                # 否则残留锁会让同进程的下一次初始化误判为「另一存活实例」。
                inst._release_ownership_lock()
            cls._instance = None
            cls._initialized = False
            # R7: 清空工厂注册表，防止测试间注册泄漏（测试内显式重注册所需工厂）
            cls._RETRYABLE_FACTORIES.clear()

        del_loop_local("task_manager_semaphore")
        # D7-5: 同组互斥锁同为 loop-local，随单例重置一并清理，避免测试间泄漏持有态。
        del_loop_local("task_manager_group_locks")

    @classmethod
    def _atexit_cleanup(cls):
        """Cancel active tasks on process exit. Called by singleton_registry.

        B10 兜底语义：atexit 触发时通常无运行中事件循环，``task.cancel()`` 的取消请求
        实际不生效，任务 finally 清理块不会执行。资源释放保证仅在 ShutdownCoordinator
        正常路径（``cancel_all_running_async`` 正确 await）成立。正常关机已完成时短路，
        避免重复 cancel（日志噪音 + 无意义兜底）。
        """
        # D05-N02: 进程退出即放弃业务库唯一所有权（连接关闭 → 会话锁释放）；
        # 放在优雅关停短路之前，确保正常退出路径也显式收口独立锁引擎。
        inst = cls._instance
        if inst is not None:
            inst._release_ownership_lock()
        if is_graceful_shutdown_completed():
            return
        if inst is not None:
            with inst._tasks_lock:
                pending_tasks = list(inst._tasks.values())
            for task in pending_tasks:
                if task._asyncio_task and not task._asyncio_task.done():
                    task._asyncio_task.cancel()

    def __init__(self):
        with self._lock:
            if self.__class__._initialized:
                return

            self._tasks: dict[str, AppTask] = {}
            # D08-05: 保护 _tasks / _history 的并发访问。事件循环线程独占写入
            # （_enqueue / _clear_finished_impl / _evict_on_complete），而 Flet 工作线程会经
            # get_all_tasks / retry_task / get_task 并发读取；无锁迭代与修改并发会触发
            # "dictionary changed size during iteration"。RLock 允许同线程内组合读
            # （如 _notify_subscribers → get_all_tasks）；**严禁持锁调用** _notify_subscribers
            # 或 submit_task，固定顺序为「先释放 _tasks_lock，再取 _active_keys_lock」，
            # 避免与 _active_keys_lock 交叉死锁。
            self._tasks_lock = threading.RLock()
            # UIR-F12-001: unique_key → 持有该占位的 task_id。只判「键是否存在」会让旧任务
            # （A 取消或被清理）的迟到释放抹掉同键新任务（B）的占位，故释放前必须核对 owner。
            self._active_keys: dict[str, str] = {}
            self._active_keys_lock = threading.Lock()
            # D03-001: 业务提交准入闸门。与 unique_key 占位共用 _active_keys_lock——
            # 关闭判定与占位登记在同一临界区，不存在「检查通过后停机」的窗口。
            # 关闭后 submit_task 一律拒绝；已投递、尚未在事件循环 tick 的 _enqueue
            # 在准入边界二次检查并释放本 owner 的占位，不启动 runner。
            # 代际用于重启语义：reopen 递增代际，旧代际遗留的 _enqueue 闭包被拒绝。
            # 闸门只约束业务提交，不停用最后状态持久化通道（_persist_task* / flush_persistence）。
            self._admission_closed = False
            self._admission_generation = 0
            self._finished_order: OrderedDict[str, datetime.datetime] = OrderedDict()
            self._subscribers: list[Callable[[list[AppTask]], None]] = []
            self._subscriber_error_counts: dict[Callable[[list[AppTask]], None], int] = {}
            # D09-05: 保护上述订阅者容器（UI 线程订阅/退订、事件循环线程广播可能并发）。
            # 本锁恒为叶子锁：持锁期间不取 _tasks_lock / _active_keys_lock，也不调用订阅
            # 回调（回调可能重入 subscribe / unsubscribe / _notify_subscribers）。
            self._subscribers_lock = threading.RLock()
            # D09-05: 订阅代际。unsubscribe → subscribe 同一 callback 视为「新订阅」、计数从 0
            # 起算；广播期间迟到的失败回调须核对代际，否则旧订阅的失败会被记到新订阅上，
            # 多次后可把重订阅的 callback 误摘除。
            self._subscriber_epochs: dict[Callable[[list[AppTask]], None], int] = {}
            self._subscriber_epoch_seq = 0
            self._MAX_SUBSCRIBER_ERRORS: int = 3
            self._background_tasks = set()  # Strong references to prevent GC

            # Update-progress notification: dirty flag + single deferred flush (D6-4).
            # Replaces the old global-throttle timestamp that let high-frequency
            # tasks starve low-frequency progress updates.
            self._dirty: bool = False
            self._flush_handle: asyncio.TimerHandle | None = None
            self._NOTIFY_THROTTLE_S: float = _NOTIFY_THROTTLE_S

            # History loaded from DB (read-only, separate from active _tasks)
            self._history: list[AppTask] = []
            # D05-N02: 业务库唯一所有权锁（会话级 advisory lock，独立单连接引擎）。
            # 持有期间证明本进程是业务库唯一存活执行者；非 None 即本进程已取得所有权。
            self._ownership_lock: Any | None = None
            self._db_ready = False
            self._loop: asyncio.AbstractEventLoop | None = None  # Captured in init_db
            # D09-05: 捕获 _loop 所属线程身份，供 update_progress 判定是否需要
            # call_soon_threadsafe 封送（call_later 与订阅回调只能在 loop 线程执行）。
            # None = 尚未 init_db（单测直接注入 _loop 的路径按 loop 线程处理）。
            self._loop_thread_id: int | None = None
            self._persist_pending_count = 0
            self._persist_counter_lock = threading.Lock()
            # LIFE-02: 持久化单调序号。每次生成快照时经 _persist_counter_lock 分配并自增，
            # 保证同任务多次写入的 persist_seq 严格递增，乱序到达时可由 SQL WHERE 守卫丢弃旧值。
            self._persist_seq_counter = 0
            # UIR-F12-002: 清理屏障状态。_tombstones 拒绝迟到快照；_pending_db_deletions
            # 保存尚未确认删除的 ID（下一次清理会重试，失败不当作持久清理成功）；
            # _inflight_persist 统计已进入写库阶段的快照，DELETE 前须等其归零。
            self._tombstones: OrderedDict[str, None] = OrderedDict()
            self._pending_db_deletions: set[str] = set()
            self._inflight_persist: dict[str, int] = {}
            # D11-F06: 「已确认 DELETE」不等于「该 ID 的生产者已退出、排队写已归零」。
            # 墓碑淘汰必须按 ID 确认生产者已退出且排队/在途写为 0，否则迟到 runner 的
            # finally 持久化会在墓碑消失后以 INSERT 复活已删除行。
            self._active_producers: set[str] = set()
            self._queued_persist: dict[str, int] = {}
            self._barrier_lock = threading.Lock()
            self._semaphore_needs_reset: bool = False

            self.__class__._initialized = True
            logger.info("[TaskManager] Initialized global task manager.")

    def _get_active_task_count(self) -> int:
        """Count active tasks that are either running or queued (holding or waiting for semaphore)."""
        with self._tasks_lock:
            return sum(1 for t in self._tasks.values() if t.status in (TaskStatus.RUNNING, TaskStatus.QUEUED))

    def close_admission(self) -> None:
        """D03-001: 关闭业务提交准入（停机在取消快照之前调用）。

        与 unique_key 占位共用 ``_active_keys_lock``：关闭判定与占位登记原子化。
        关闭即递增代际——本代际已 ``call_soon_threadsafe`` 投递、尚未执行的
        ``_enqueue`` 会在二次检查处被拒绝并释放本 owner 的占位，不会在取消快照
        之后启动新 runner 与 flush / dispose / 线程池 / PG 关闭交错。
        仅关闭业务提交；最后状态持久化通道（``_persist_task*`` / ``flush_persistence``）
        不受影响。重复调用幂等。
        """
        with self._active_keys_lock:
            if self._admission_closed:
                return
            self._admission_closed = True
            self._admission_generation += 1
            generation = self._admission_generation
        logger.info(
            "[TaskManager] Admission closed (generation=%s); new business submissions rejected.",
            generation,
        )

    def reopen_admission(self) -> None:
        """D03-001: 重新开放业务提交准入（启动/重启边界，由 ``init_db`` 调用）。

        递增代际：停机窗口内已投递但尚未 tick 的旧代际 ``_enqueue`` 闭包即使随后
        被事件循环执行也不会再启动 runner——重启后只接受本代际的提交。
        """
        with self._active_keys_lock:
            self._admission_closed = False
            self._admission_generation += 1
            generation = self._admission_generation
        logger.info("[TaskManager] Admission reopened (generation=%s).", generation)

    def _admission_open_for(self, generation: int) -> bool:
        """D03-001: 准入边界二次检查（在事件循环线程执行）。"""
        with self._active_keys_lock:
            return not self._admission_closed and generation == self._admission_generation

    def _release_active_key(self, unique_key: str | None, task_id: str) -> None:
        """UIR-F12-001: 仅当 unique_key 的持有者仍是 task_id 时释放占位。

        占位读取与删除在同一线程锁内完成：旧任务 A 取消/清理/runner 收尾时，同键新任务 B
        可能已接管占位，无条件 discard 会把 B 的占位抹掉，使第三次同键提交被接纳。owner
        不匹配即说明该占位不属于当前任务，保持不动。
        """
        if not unique_key:
            return
        with self._active_keys_lock:
            if self._active_keys.get(unique_key) == task_id:
                del self._active_keys[unique_key]

    @contextlib.asynccontextmanager
    async def _acquire_task_slot(self, task: AppTask):
        """D7-5/MINOR-03: 任务执行槽 = 同组互斥锁（可选）+ 并发信号量。

        顺序刻意如此：**组锁在外层**。同组任务排队期间不占用并发许可，否则多个同组任务会
        先各占一个信号量再阻塞等待组锁，白白挤占其它任务的可运行名额（甚至饿死非组任务）。
        组锁释放由 ``async with`` 保证——正常返回、抛异常、被取消（含停机
        ``cancel_all_running_async``）四条路径均经 ``__aexit__`` 释放，不会永久阻塞后续同组
        任务；等待组锁期间被取消时未进入上下文体，故不会误释放未持有的锁。
        未分组任务（``exclusive_group is None``）行为与改动前完全一致。
        """
        group = task.exclusive_group
        if group is None:
            async with self._get_semaphore():
                yield
            return
        async with self._get_group_lock(group):
            async with self._get_semaphore():
                yield

    def _get_group_lock(self, group: str) -> asyncio.Lock:
        """按组名取绑定当前事件循环的组锁（R11：loop-local，不得作为类属性跨循环复用）。"""
        locks: dict[str, asyncio.Lock] = get_loop_local("task_manager_group_locks", dict)
        lock = locks.get(group)
        if lock is None:
            lock = asyncio.Lock()
            locks[group] = lock
        return lock

    def _get_semaphore(self) -> asyncio.Semaphore:
        """Lazily create semaphore bound to the current event loop.
        Concurrency limit follows ThreadPoolManager's CPU pool capacity,
        since most tasks offload heavy work there via run_async."""
        if self._semaphore_needs_reset:
            if self._get_active_task_count() == 0:
                self._semaphore_needs_reset = False
                del_loop_local("task_manager_semaphore")
                logger.info("[TaskManager] Deferred concurrency reload applied in _get_semaphore")

        limit = ConfigHandler.get_max_concurrent_tasks()
        if limit <= 0:
            try:
                # ASYNC-010: use the public property instead of the private _max_workers.
                limit = ThreadPoolManager().cpu_pool_max_workers
                if limit <= 0:
                    limit = 5
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "general",
                    "[TaskManager] Failed to read cpu_pool max_workers, using default (%s): %s",
                    exc_info=True,
                )
                limit = 5

        def _factory():
            sem = asyncio.Semaphore(limit)
            logger.info("[TaskManager] Concurrency semaphore initialized: max=%s", limit)
            return sem

        return get_loop_local("task_manager_semaphore", _factory)

    def subscribe(self, callback: Callable[[list[AppTask]], None]):
        """Register a UI callback to be notified when any task updates.

        D09-05: 登记（含「是否已订阅」判定）在 _subscribers_lock 内原子完成；初始推送
        放到锁外执行，因为回调可能重入 subscribe / unsubscribe / _notify_subscribers。
        """
        with self._subscribers_lock:
            if callback in self._subscribers:
                return
            self._subscribers.append(callback)
            self._subscriber_error_counts[callback] = 0
            self._subscriber_epoch_seq += 1
            self._subscriber_epochs[callback] = self._subscriber_epoch_seq
        # Instantly push current state (锁外：不得持锁调用订阅回调)
        try:
            callback(self.get_all_tasks())
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TaskManager] Error in subscriber initial push (%s): %s",
                exc_info=True,
            )

    def unsubscribe(self, callback: Callable[[list[AppTask]], None]):
        """D09-05: 摘除订阅并与错误计数 / 代际同锁更新（判定与 list.remove 必须原子）。"""
        with self._subscribers_lock:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)
            self._subscriber_error_counts.pop(callback, None)
            self._subscriber_epochs.pop(callback, None)

    def reload_config(self):
        """CON-05: 优雅热更新并发配置。

        若当前有任务正在运行或排队（持有或等待信号量许可），直接删除信号量会导致新任务在新信号量中立即执行，
        在途旧任务 + 新任务并发数突破配置上限。因此若存在活动任务（RUNNING / QUEUED），推迟至所有任务退出后再重置；
        若当前无活动任务，则立即重置生效。
        """
        active_count = self._get_active_task_count()
        if active_count > 0:
            self._semaphore_needs_reset = True
            logger.info(
                "[TaskManager] Concurrency reload deferred: %d task(s) currently active (running/queued). "
                "Will reset semaphore once all active tasks complete.",
                active_count,
            )
        else:
            self._semaphore_needs_reset = False
            self._reset_semaphore_immediate()
            logger.info("[TaskManager] Semaphore reset immediately (no active tasks)")

    def _reset_semaphore_immediate(self):
        """立即重置 loop-local 信号量。"""
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(lambda: del_loop_local("task_manager_semaphore"))
        else:
            del_loop_local("task_manager_semaphore")

    def _check_and_reset_semaphore_if_needed(self):
        """CON-05: 检查并执行推迟的信号量重置。"""
        if not self._semaphore_needs_reset:
            return
        if self._get_active_task_count() == 0:
            self._semaphore_needs_reset = False
            self._reset_semaphore_immediate()
            logger.info("[TaskManager] Deferred concurrency reload applied after all active tasks finished")

    def _notify_subscribers(self):
        """Broadcast current tasks snapshot to all listeners. Safe to call from UI tread if using page.run_task.

        D09-05: 先取任务快照（内部的 _tasks_lock 只在该调用内持有即释放，调用方严禁持
        _tasks_lock 进入本方法），再在 _subscribers_lock 内取订阅者快照，最后在锁外逐个
        回调——回调不得在持锁状态下执行，否则回调内 unsubscribe / subscribe 会与广播互锁。
        """
        tasks_snapshot = self.get_all_tasks()
        with self._subscribers_lock:
            subscribers = [(cb, self._subscriber_epochs.get(cb)) for cb in self._subscribers]
        for cb, epoch in subscribers:
            try:
                cb(tasks_snapshot)
            except Exception as e:
                self._record_subscriber_error(cb, epoch, e)
                continue
            with self._subscribers_lock:
                # 写回前复检成员：回调执行期间可能已被 unsubscribe，不得为其重建计数
                if cb in self._subscriber_error_counts:
                    self._subscriber_error_counts[cb] = 0

    def _record_subscriber_error(
        self,
        callback: Callable[[list[AppTask]], None],
        epoch: int | None,
        error: Exception,
    ) -> None:
        """D09-05: 累计订阅回调的连续失败次数，达上限即摘除该订阅。

        写回前在 _subscribers_lock 内复检「仍是当前订阅者 + 同一订阅代际」：广播期间发生的
        unsubscribe（或退订后重订阅）使旧订阅的迟到失败失去意义，既不得为其重建计数条目，
        也不得把旧订阅的失败记到新订阅上而误摘除。日志在锁外输出，避免持锁执行 logging。
        """
        removed = False
        with self._subscribers_lock:
            if callback not in self._subscribers:
                # 广播期间已被 unsubscribe：不得为其重建计数条目
                return
            current_epoch = self._subscriber_epochs.get(callback)
            if epoch is not None and current_epoch is not None and current_epoch != epoch:
                # 退订后重订阅：旧订阅的迟到失败不计入新订阅，避免误摘除
                return
            consecutive_errors = self._subscriber_error_counts.get(callback, 0) + 1
            if consecutive_errors >= self._MAX_SUBSCRIBER_ERRORS:
                with contextlib.suppress(ValueError):
                    self._subscribers.remove(callback)
                self._subscriber_error_counts.pop(callback, None)
                self._subscriber_epochs.pop(callback, None)
                removed = True
            else:
                self._subscriber_error_counts[callback] = consecutive_errors
        log_classified(
            logger,
            error,
            "general",
            "[TaskManager] Subscriber callback failed (%s): %s (consecutive=%s, max=%s)",
            consecutive_errors,
            self._MAX_SUBSCRIBER_ERRORS,
            exc_info=True,
        )
        if removed:
            logger.warning("[TaskManager] Subscriber disabled after consecutive callback failures")

    def get_all_tasks(self) -> list[AppTask]:
        """Return a snapshot of all tracked tasks + loaded history, ordered by creation."""
        # D08-05: 与事件循环线程的 _tasks/_history 修改互斥，避免跨线程迭代时
        # "dictionary changed size during iteration"。
        with self._tasks_lock:
            active = list(self._tasks.values())
            active_ids = {t.id for t in active}
            # Append history items not already in active set
            combined = active + [h for h in self._history if h.id not in active_ids]
        return sorted(combined, key=lambda t: t.created_at, reverse=True)

    def get_task(self, task_id: str) -> AppTask | None:
        with self._tasks_lock:
            return self._tasks.get(task_id)

    def is_unique_key_active(self, unique_key: str) -> bool:
        """D8-05: 查询某个 ``unique_key`` 当前是否被排队/运行中的任务占位。

        供调度器在提交补偿任务前探测在途实例（如在途则直接跳过、不消耗补偿机会），
        避免每个看门狗周期打一条「Duplicate task skipped」告警。仅表示占位存在，
        不代表业务成功；空键恒返回 False。与 ``submit_task`` 共用同一把锁，读取原子。
        """
        if not unique_key:
            return False
        with self._active_keys_lock:
            return unique_key in self._active_keys

    def submit_task(
        self,
        name: Message | str,
        task_type: Message | str,
        coroutine_factory: Callable,
        cancellable: bool = False,
        unique_key: str | None = None,
        factory_key: str | None = None,
        exclusive_group: str | None = None,
        **kwargs,
    ) -> str | None:
        """
        Submit a new background task.  Thread-safe: may be called from either
        the event-loop thread or a worker thread (Flet dispatches sync on_click
        handlers to a ThreadPoolExecutor).

        Deduplication via unique_key is checked synchronously using _active_keys
        (thread-safe, O(1)), so callers still receive None on duplicate hits.
        All _tasks mutations are deferred to the event loop thread via
        call_soon_threadsafe, eliminating cross-thread dict access.

        D7-5: ``exclusive_group`` 指定共享互斥分组（如 ``EXCLUSIVE_GROUP_MARKET_SYNC``），
        同组任务串行执行、跨组与未分组任务不受影响；仅进程内有效，不持久化。

        UIR-F12-001: ``_active_keys`` 记录持有占位的 task_id；提交时登记本任务为 owner，
        释放时由 ``_release_active_key`` 核对 owner，避免旧任务的迟到清理释放新任务占位。
        """
        task = AppTask(name=name, task_type=task_type, cancellable=cancellable)
        task.unique_key = unique_key
        task.factory_key = factory_key
        task.exclusive_group = exclusive_group
        task._coroutine_gen = lambda t=task: coroutine_factory(task_id=t.id, **kwargs)
        # Phase 6.2: Store original factory + kwargs for retry_task (FR-UX-006)
        task._coroutine_factory = coroutine_factory
        task._coroutine_kwargs = dict(kwargs)

        # D03-001: 准入闸门与 unique_key 占位在同一临界区（同一准入/占位边界）——
        # 关闭判定与占位登记原子化，不存在「检查通过后停机」的窗口。关闭后一律返回
        # None（调用方按既有契约判空），且不登记占位，避免键残留。
        with self._active_keys_lock:
            if self._admission_closed:
                logger.warning(
                    "[TaskManager] Task '%s' rejected: shutdown admission closed (generation=%s).",
                    name,
                    self._admission_generation,
                )
                return None
            generation = self._admission_generation
            if unique_key:
                if unique_key in self._active_keys:
                    logger.warning(
                        "[TaskManager] Duplicate task skipped: '%s' (key=%s)",
                        name,
                        unique_key,
                    )
                    return None
                self._active_keys[unique_key] = task.id

        from utils.correlation import get_correlation_id as _get_cid

        task.correlation_id = _get_cid()

        if not (self._loop and self._loop.is_running()):
            # Rollback dedup key (only if this task still owns it)
            self._release_active_key(unique_key, task.id)
            logger.error(
                "[TaskManager] Cannot submit task '%s': no event loop captured.",
                name,
            )
            return None

        # All _tasks mutations (register + launch) on loop thread only
        def _enqueue():
            # D03-001: 准入边界二次检查。停机在取消快照前关闭准入，本闭包可能在
            # 关闭之后才被执行；此时不得登记任务或启动 runner（否则新 runner 会与
            # flush / dispose / 线程池 / PG 关闭交错），仅释放本 owner 的占位。
            if not self._admission_open_for(generation):
                self._release_active_key(unique_key, task.id)
                logger.warning(
                    "[TaskManager] Task '%s' dropped at enqueue: admission closed or generation changed.",
                    name,
                )
                return
            with self._tasks_lock:
                self._tasks[task.id] = task
            self._register_and_run(task)

        try:
            self._loop.call_soon_threadsafe(_enqueue)
        except RuntimeError as e:
            # CON-06 同类：is_running() 与投递之间 loop 被关闭（与 _schedule_coro 已覆盖的窗口相同）。
            # submit_task 契约为返回 str | None（见 docs/patterns/task-manager.md），不得把
            # 「loop 已关闭」的投递异常抛给调用方；同时释放本任务同步登记的 unique_key 占位，
            # 避免后续同键提交被永久判为重复。此处尚未创建协程，无需额外回收。
            self._release_active_key(unique_key, task.id)
            logger.error(
                "[TaskManager] Cannot submit task '%s': event loop closed before scheduling (%s).",
                name,
                DataSanitizer.sanitize_error(e),
            )
            return None
        return task.id

    def _register_and_run(self, task: AppTask):
        """Finalize task registration and launch runner.
        Task is already in self._tasks (set by _enqueue on loop thread).
        Always runs on the event loop thread (guaranteed by call_soon_threadsafe)."""
        if task.status == TaskStatus.CANCELLED:
            logger.debug("[TaskManager] Task [%s] already cancelled, skipping launch", task.id)
            # Release dedup key since _task_runner won't run for this task
            self._release_active_key(task.unique_key, task.id)
            return

        # Note: _cancel_event will be created lazily in _task_runner.
        # Using threading.Event (not asyncio.Event) per project memory hard
        # constraint to avoid loop binding issues (R11).
        self._persist_task(task)
        self._notify_subscribers()
        logger.info("[TaskManager] Queued task: [%s] %s", task.id, task.name)

        # Keep a strong reference to the task to prevent garbage collection
        coro_task = asyncio.create_task(self._task_runner(task.id))
        task._asyncio_task = coro_task
        self._background_tasks.add(coro_task)
        coro_task.add_done_callback(self._background_tasks.discard)
        # D08-07: 统一完成回调。runner 在进入 try 之前早退、或在协程尚未首步即被
        # 取消时，_task_runner 的 finally 不会执行；仅靠 finally 清理会让任务永久
        # 残留在 _tasks（_asyncio_task 悬挂、未记入 _finished_order），并使
        # _get_active_task_count() 永不归零，推迟的信号量重置（CON-05）恒不生效。
        coro_task.add_done_callback(lambda _done, task_id=task.id: self._on_runner_done(task_id, _done))

    def _on_runner_done(self, task_id: str, coro_task: asyncio.Task) -> None:
        """D08-07: runner 结束后的统一收敛点（正常结束、早退、未启动即取消）。

        事件循环线程执行（asyncio done callback）。与 _task_runner 的 finally 保持幂等：
        正常结束时 finally 已完成清理，此处仅重复登记（无副作用）；异常终止路径
        （finally 未执行）补齐终态、去重键释放、持久化与通知，最后收敛推迟的信号量重置。
        """
        with self._tasks_lock:
            task = self._tasks.get(task_id)
            if task is not None and task._asyncio_task is coro_task:
                task._asyncio_task = None

        if task is None:
            # 已被 clear_finished 移除；仍需让推迟的信号量重置有机会生效。
            self._check_and_reset_semaphore_if_needed()
            return

        # 终态未落定 = runner 未进入 try 或首步前被取消，finally 未执行。
        # 此时 runner 已结束，不会与 finally 并发；按取消语义收敛。
        if task.status in (TaskStatus.QUEUED, TaskStatus.RUNNING):
            task.status = TaskStatus.CANCELLED
            task.description = Message("task_cancelled_desc")
            if task.completed_at is None:
                task.completed_at = get_now()
            self._release_active_key(task.unique_key, task.id)
            self._unregister_active_producer(task.id)
            self._persist_task(task)
            self._notify_subscribers()

        # 幂等：正常路径 finally 已登记，重复登记仅刷新完成顺序。
        self._evict_on_complete(task.id)
        self._check_and_reset_semaphore_if_needed()

    def update_progress(self, task_id: str, progress: float, description: Message | str | None = None) -> bool:
        """Allow the executing coroutine to report its progress (0.0 - 1.0).
        Throttled to avoid flooding subscribers with high-frequency updates.

        Returns True if the progress was accepted (task is RUNNING),
        False if the task is not RUNNING (e.g. CANCELLED, COMPLETED)
        or does not exist. Workers should check the return value and
        exit early when False to avoid wasting resources on a cancelled task.

        Task 3.1: ``description`` 接受 ``Message | str``, 调用方 (VM) 传 Message
        (i18n key + params), TaskManager 不调 ``I18n.get()``.

        D09-05: 「状态校验 + 写入 progress/description」在同一 ``_tasks_lock`` 临界区内完成
        ——工作线程（如 CPU 池中的同步策略回调）与事件循环线程可能并发上报，锁外写入会让
        已终态任务被回退进度。推送调度在锁外进行（严禁持 ``_tasks_lock`` 调
        ``_notify_subscribers``），且工作线程经 ``_schedule_flush`` 封送回事件循环线程。
        """
        accepted = False
        cancelled = False
        with self._tasks_lock:
            task = self._tasks.get(task_id)
            if task is not None and task.status == TaskStatus.RUNNING:
                task.progress = max(0.0, min(1.0, progress))
                if description is not None:
                    task.description = description
                accepted = True
            else:
                cancelled = task is not None and task.status == TaskStatus.CANCELLED
        if not accepted:
            if cancelled:
                logger.debug(
                    "[TaskManager] update_progress ignored for cancelled task %s. "
                    "Worker should check is_cancelled() or update_progress return value.",
                    task_id[:8],
                )
            return False

        # D6-4: dirty flag + single deferred flush. Every accepted update is
        # guaranteed to be pushed eventually (at most _NOTIFY_THROTTLE_S later),
        # regardless of how many other tasks update concurrently — a low-frequency
        # task can no longer be starved by a high-frequency one hogging a shared
        # throttle window. progress >= 1.0 still flushes immediately (completion
        # must not be delayed).
        self._schedule_flush(immediate=progress >= 1.0)
        return True

    def _schedule_flush(self, *, immediate: bool) -> None:
        """D09-05: 从任意线程安全地请求一次推送。

        定时器（``call_later``）与订阅回调只能在事件循环线程执行；工作线程直接操作既不
        线程安全，也会跨线程改 ``_dirty`` / ``_flush_handle``。因此非 loop 线程一律经
        ``call_soon_threadsafe`` 封送。同一线程的多次封送按投递顺序执行，且 ``_dirty``
        在封送回调内无条件置位，最后一次更新不会丢失；定时器去重保证不会重复刷新。
        """
        loop = self._loop
        if loop is None or not loop.is_running():
            # 无运行 loop（测试 / 停机后）：无 loop 可封送。保留既有语义——progress>=1.0
            # 立即推送、否则仅记录脏标记（此后不会再安排定时刷新）。
            if immediate:
                self._flush_now()
            else:
                self._dirty = True
            return
        if self._loop_thread_id is None or threading.get_ident() == self._loop_thread_id:
            # 已在 loop 线程（或未捕获线程身份的测试路径）：直接落定
            self._mark_dirty_and_schedule(immediate)
            return
        try:
            loop.call_soon_threadsafe(self._mark_dirty_and_schedule, immediate)
        except RuntimeError as e:
            # is_running() 与投递之间 loop 被关闭（与 submit_task 已覆盖的窗口同型）：
            # 无 loop 可推送，仅保留脏标记，不向调用方抛错（update_progress 契约不变）。
            self._dirty = True
            logger.debug(
                "[TaskManager] Flush scheduling skipped: event loop closed (%s)",
                DataSanitizer.sanitize_error(e),
            )

    def _mark_dirty_and_schedule(self, immediate: bool) -> None:
        """在事件循环线程内落定脏标记，并安排（或立即执行）一次推送。"""
        self._dirty = True
        if immediate:
            self._flush_now()
        else:
            self._ensure_flush_scheduled()

    def _ensure_flush_scheduled(self):
        """Ensure one pending flush is scheduled; never stack duplicates.

        Must run on the event-loop thread (``call_later`` is loop-thread only);
        ``_schedule_flush`` performs the thread hand-off. No-op when a flush is
        already pending or when no running loop exists (e.g. tests / shutdown).
        """
        if self._flush_handle is not None or not (self._loop and self._loop.is_running()):
            return
        self._flush_handle = self._loop.call_later(self._NOTIFY_THROTTLE_S, self._flush_pending)

    def _flush_pending(self):
        """Deferred flush: push the latest state snapshot if anything changed."""
        self._flush_handle = None
        if self._dirty:
            self._dirty = False
            self._notify_subscribers()

    def _flush_now(self):
        """Immediate flush: cancel the pending timer (if any) and push now."""
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None
        self._dirty = False
        self._notify_subscribers()

    def is_cancelled(self, task_id: str) -> bool:
        """B-P1-5: Check if a task has been cancelled. Workers should call this
        periodically to detect cancellation and exit early."""
        with self._tasks_lock:
            task = self._tasks.get(task_id)
        return task is not None and task.status == TaskStatus.CANCELLED

    def get_cancel_event(self, task_id: str) -> threading.Event | None:
        """返回任务的取消信号 threading.Event，task 不存在或未启动时返回 None。

        使用 threading.Event 而非 asyncio.Event 以避免跨循环绑定问题（R11，
        项目内存硬约束）。Event 在 _task_runner 中懒初始化。
        调用方应优先使用此访问器，而非穿透 task._cancel_event 私有字段。
        """
        with self._tasks_lock:
            task = self._tasks.get(task_id)
        return task._cancel_event if task else None

    def cancel_task(self, task_id: str):
        """User requested cancellation.  Thread-safe."""
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._cancel_task_impl, task_id)

    def _cancel_task_impl(self, task_id: str):
        """Actual cancellation logic. Runs on event loop thread."""
        with self._tasks_lock:
            task = self._tasks.get(task_id)
        if not task:
            return

        if task.status not in (TaskStatus.QUEUED, TaskStatus.RUNNING):
            return  # Already finished

        if not task.cancellable:
            logger.warning(
                "[TaskManager] Attempted to cancel non-cancellable task: %s",
                task.id,
            )
            return

        logger.info("[TaskManager] Cancelling task: [%s] %s", task.id, task.name)
        task.status = TaskStatus.CANCELLED
        task.description = Message("task_cancelled_desc")

        # Release dedup key so same unique_key can be resubmitted (owner 校验防止误释放新任务占位)
        self._release_active_key(task.unique_key, task.id)

        if task._cancel_event:
            task._cancel_event.set()

        if task._asyncio_task and not task._asyncio_task.done():
            task._asyncio_task.cancel()

        task.completed_at = get_now()
        self._persist_task(task)
        self._notify_subscribers()

    def clear_finished(self):
        """Remove completed, failed, or cancelled tasks from the queue and DB.  Thread-safe."""
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._clear_finished_impl)

    def retry_task(self, task_id: str) -> str | None:
        """Retry a failed or interrupted task by re-submitting with stored factory + kwargs.

        D6-3: ``INTERRUPTED`` 纳入可重试范围——应用异常退出遗留的未完成任务在业务上
        与 ``FAILED`` 等价，都需要用户能重新发起。同步层已有基于已缓存日期的跳过
        逻辑，重新提交即可自然续传。``CANCELLED`` 不纳入：用户主动取消代表放弃
        意图，重试应由用户重新操作。

        LIFE-01: 查找范围从 `_tasks` 扩展到 `_history`（崩溃恢复任务在 `_history`），
        并复用原 ``unique_key`` 防止并发重推——重推任务与数据源页等其它提交路径共享
        同一唯一键，先提交者持有键、后提交者被去重，避免两个并发同步写入同一批数据。

        The new task gets a fresh task_id and inherits the original ``unique_key``;
        when the source has no ``unique_key`` (e.g. backtest), a derived key
        ``retry:<source_task_id>`` is used so repeated retries cannot run concurrently.

        Returns:
            New task_id if retry was submitted, None if task not found, not retryable,
            or missing stored factory.
        """
        # D08-05: _tasks/_history 读取与事件循环线程的修改互斥；仅在锁内取快照，
        # 出锁后再调用 submit_task（避免与 _active_keys_lock 交叉死锁）。
        with self._tasks_lock:
            task = self._tasks.get(task_id) or next((h for h in self._history if h.id == task_id), None)
        if task is None or task.status not in _RETRYABLE_STATUSES:
            logger.warning("[TaskManager] Retry skipped: task %s not found or not retryable", task_id)
            return None
        if task._coroutine_factory is None:
            logger.warning("[TaskManager] Retry skipped: task %s has no stored factory", task_id)
            return None
        # Reuse original unique_key (LIFE-01): blocks a concurrent re-push from another
        # submission path that shares the same key (e.g. data-source page "开始同步").
        # UIR-F12-001: 原任务的键只在其为 owner 时才被释放，若同键已被其它活动任务持有，
        # submit_task 会判为重复并返回 None（去重契约不被旧任务的迟到清理破坏）。
        # D08-05: 源任务无 unique_key（如回测）时派生 ``retry:<source_id>``——同一源失败
        # 任务的重试在途期间不可并发重入（双击重试会复用同一 run_token，后完成的终态
        # 会覆盖先完成的结果）。重试任务到达终态后经 _release_active_key 释放该键。
        effective_key = task.unique_key or f"retry:{task.id}"
        return self.submit_task(
            name=task.name,
            task_type=task.task_type,
            coroutine_factory=task._coroutine_factory,
            cancellable=task.cancellable,
            unique_key=effective_key,
            # LIFE-01: 透传 factory_key，使重试后的任务本身仍可再崩溃恢复（重试链不断裂）。
            factory_key=task.factory_key,
            # D7-5: 透传组归属（内存中的 task 仍持有），维持同组互斥语义。
            exclusive_group=task.exclusive_group,
            **task._coroutine_kwargs,
        )

    def _clear_finished_impl(self):
        """Actual clearing logic. Runs on event loop thread."""
        # D08-05: 迭代与分析/删除在 _tasks_lock 内完成，避免与工作线程的 get_all_tasks
        # / retry_task 并发迭代冲突。释放锁后再做 _release_active_key / 墓碑 / 通知
        # （_active_keys_lock 与 _notify_subscribers 不得在持锁期间调用）。
        with self._tasks_lock:
            to_delete = [tid for tid, t in self._tasks.items() if t.status in TERMINAL_STATUSES]
            deleted_tasks: list[AppTask] = []
            for tid in to_delete:
                task = self._tasks.pop(tid)
                deleted_tasks.append(task)
                # Release finished-order slot if still tracked (stale keys would
                # otherwise falsely occupy the _MAX_FINISHED_HISTORY cap)
                self._finished_order.pop(tid, None)
            # Also clear matching items from history
            history_to_clear = [h.id for h in self._history if h.status in TERMINAL_STATUSES]
            self._history = [h for h in self._history if h.status not in TERMINAL_STATUSES]
        for task in deleted_tasks:
            # Safety-net: release dedup key if this task still owns it (UIR-F12-001)
            self._release_active_key(task.unique_key, task.id)
        all_clear_ids = list(set(to_delete) | set(history_to_clear))
        # UIR-F12-002: 先同步立墓碑（含历史未确认删除项），阻断该 ID 的迟到/在途旧快照，
        # 再由独立协程等待在途写归零后执行 DELETE；DELETE 失败保留待重试项，不报成功。
        delete_ids = self._register_deletion_barrier(all_clear_ids)
        if delete_ids:
            self._schedule_clear_finished_db(delete_ids)
        self._notify_subscribers()

    def _schedule_clear_finished_db(self, task_ids: list[str]) -> None:
        """D08-01: 调度持久 DELETE，并把在途删除纳入 ``_persist_pending_count``。

        复用 ``_queue_persist_snapshot`` 的 reservation + ``on_drop`` 单一释放点模式：
        调度前先 +1，``_tracked_clear`` 的 ``finally``（已调度并执行完）或 ``on_drop``
        （loop 关闭/启动失败被丢弃）二者之一负责 -1。这样停机 Step 2 的
        ``flush_persistence`` 会等待在途 DELETE 完成后才放行，避免其被 Step 3b 的
        ``engine.dispose()`` 中断。调用方不得再按 ``_schedule_coro`` 返回值补偿。
        """
        with self._persist_counter_lock:
            self._persist_pending_count += 1

        def _release() -> None:
            with self._persist_counter_lock:
                self._persist_pending_count = max(0, self._persist_pending_count - 1)

        async def _tracked_clear() -> None:
            try:
                await self._clear_finished_db(task_ids)
            finally:
                _release()

        self._schedule_coro(_tracked_clear(), on_drop=_release)

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def cancel_all_running_async(self, join_timeout: float = 2.5, persist_timeout: float = 1.0):
        """Async version: cancel all running tasks with guaranteed DB writes.
        Called from main.py cleanup to ensure persistence before loop closes.

        Args:
            join_timeout: Max seconds to wait for cancelled tasks to finish
                their finally blocks (CON-03: 2.5s to fit Step 0 budget with 1.0s margin).
                Prevents Step 3 (DB close) from racing against still-running task runners.
            persist_timeout: Max seconds to wait for task persistence writes
                (CON-03). Prevents unbounded blocking if DB pool is congested.
        """
        with self._tasks_lock:
            active_tasks = [t for t in self._tasks.values() if t.status in (TaskStatus.RUNNING, TaskStatus.QUEUED)]
        active_ids = [t.id for t in active_tasks]
        persist_coros = []
        tasks_to_join: list[asyncio.Task] = []
        for task in active_tasks:
            task.status = TaskStatus.CANCELLED
            task.description = Message("task_cancelled_desc")
            task.completed_at = get_now()
            # Release dedup key so same unique_key can be resubmitted (owner 校验)
            self._release_active_key(task.unique_key, task.id)
            if task._cancel_event:
                task._cancel_event.set()
            if task._asyncio_task and not task._asyncio_task.done():
                task._asyncio_task.cancel()
                tasks_to_join.append(task._asyncio_task)
            persist_coros.append(self._persist_task_async(task))
        if persist_coros:
            try:
                await asyncio.wait_for(
                    gather_for_shutdown_cleanup(*persist_coros),
                    timeout=persist_timeout,
                )
            except TimeoutError:
                logger.warning(
                    "[TaskManager] Task status persistence timed out after %.1fs during cancellation (%s writes in-flight)",
                    persist_timeout,
                    len(persist_coros),
                )
        # Wait for cancelled task runners to exit their finally blocks,
        # ensuring they don't access DAOs after DB engine is disposed.
        if tasks_to_join:
            try:
                await asyncio.wait_for(
                    gather_for_shutdown_cleanup(*tasks_to_join),
                    timeout=join_timeout,
                )
            except TimeoutError:
                logger.warning(
                    "[TaskManager] %s task(s) did not exit within %ss after cancellation",
                    len(tasks_to_join),
                    join_timeout,
                )
        if active_ids:
            logger.info(
                "[TaskManager] Shutdown: cancelled %s active task(s).",
                len(active_ids),
            )
            self._notify_subscribers()

        # D6-4: drop the pending deferred-flush timer before teardown so it
        # cannot fire after the loop is closed. The final notify above (if any)
        # already pushed the last snapshot; clearing the dirty flag keeps a
        # stale flush from being rescheduled later.
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None
        self._dirty = False

        # Clear any keys from tasks submitted via call_soon_threadsafe but not
        # yet enqueued (shutdown race window). Safe since no new submissions
        # can arrive after this point. UIR-F12-001: 这是唯一的无条件清空点（停机屏障），
        # 其余释放路径均经 _release_active_key 的 owner 校验。
        with self._active_keys_lock:
            self._active_keys.clear()

    _MAX_FINISHED_HISTORY = 200

    def _evict_on_complete(self, task_id: str):
        """Evict oldest finished task if history exceeds limit, O(1) amortized.

        Uses _finished_order OrderedDict to track completion order,
        avoiding O(n) scan of all tasks on each completion.
        """
        with self._tasks_lock:
            task = self._tasks.get(task_id)
            if task is None or task.status not in TERMINAL_STATUSES:
                return
            completed_time = task.completed_at or datetime.datetime.min  # noqa: DTZ901  # 哨兵边界（None 用 min），仅作有序历史排序键，未参与 tz-aware 算术
            self._finished_order[task_id] = completed_time
            self._finished_order.move_to_end(task_id)
            while len(self._finished_order) > self._MAX_FINISHED_HISTORY:
                oldest_tid, _ = self._finished_order.popitem(last=False)
                if oldest_tid in self._tasks:
                    task = self._tasks.pop(oldest_tid)
                    # LIFE-05: 移入 _history 而非直接丢弃，避免"本会话消失、重启再现"
                    self._history.append(task)
                    # 有界：超限时移除 _history 中最旧的一条（按 id 过滤，避免 dataclass 同值误删）
                    if len(self._history) > self._MAX_FINISHED_HISTORY:
                        oldest_h = min(self._history, key=lambda h: h.created_at)
                        self._history = [h for h in self._history if h.id != oldest_h.id]

    # --- Internal Runner ---

    async def _task_runner(self, task_id: str):
        """The actual wrapper that executes the user coroutine and handles state transitions."""
        with self._tasks_lock:
            task = self._tasks.get(task_id)
        if not task:
            return

        if task.status == TaskStatus.CANCELLED:
            return

        # S5-3 fix: Set correlation_id for cross-module log tracing
        from utils.correlation import set_correlation_id, clear_correlation_id

        cid = task.correlation_id or task.id[:8]
        set_correlation_id(cid)

        # CON-04: 进入信号量前尽早捕获当前 asyncio Task 与 cancel_event，
        # 确保任务在排队等待信号量期间即可响应取消信号，避免排队期取消失效
        task._asyncio_task = asyncio.current_task()
        if task._cancel_event is None:
            task._cancel_event = threading.Event()

        # D11-F06: 登记生产者；墓碑淘汰须等 finally 中最后一次持久化完成后才放行。
        self._register_active_producer(task.id)

        try:
            # Rehydrate the coroutine inside the execution slot (group lock + semaphore)
            async with self._acquire_task_slot(task):
                # CON-04: 拿到信号量后防御性检查排队期间是否被取消
                if task.status == TaskStatus.CANCELLED or (task._cancel_event and task._cancel_event.is_set()):
                    if task.status != TaskStatus.CANCELLED:
                        task.status = TaskStatus.CANCELLED
                    task.description = Message("task_cancelled_desc")
                    logger.info("[TaskManager] Task [%s] cancelled while queued, skipping execution", task.id)
                    raise asyncio.CancelledError()

                # CON-04: 真正获取信号量许可后才转换为 RUNNING 状态，修正排队期状态语义
                task.status = TaskStatus.RUNNING
                task.started_at = get_now()
                task.description = Message("task_starting_desc")
                self._persist_task(task)
                self._notify_subscribers()
                logger.info("[TaskManager] Running: [%s] %s", task.id, task.name)

                # Execute user logic
                coro = task._coroutine_gen()
                task.result = await coro

                # If we made it here without CancelledError, it's a success.
                # T1 fix: 守卫已被 _cancel_task_impl / cancel_all_running_async 设为 CANCELLED 的状态，
                # 避免 coro 返回后被覆盖为 COMPLETED（与下面 CancelledError 分支的守卫对称）。
                # D09-05: 终态与 progress=1.0 的定稿在 _tasks_lock 内完成，与工作线程
                # update_progress 的写入互斥——否则持锁读到 RUNNING 的工作线程可能在
                # COMPLETED 之后把进度回退到 <1.0（已完成任务显示未满进度并被持久化）。
                with self._tasks_lock:
                    completed = task.status != TaskStatus.CANCELLED
                    if completed:
                        task.status = TaskStatus.COMPLETED
                        task.progress = 1.0
                        # Task 3.1: 若 result 是 Message, 直接作为 description (View 渲染时翻译);
                        # 否则按旧路径 str() 转换 (向后兼容 str/None result).
                        if isinstance(task.result, Message):
                            task.description = task.result
                        elif task.result:
                            task.description = str(task.result)
                        else:
                            task.description = Message("task_status_completed")
                if completed:
                    logger.info("[TaskManager] Completed: [%s]", task.id)
                else:
                    logger.info("[TaskManager] Skipping COMPLETED: [%s] already CANCELLED", task.id)

        except asyncio.CancelledError:
            if task.status != TaskStatus.CANCELLED:
                task.status = TaskStatus.CANCELLED
            task.description = Message("task_cancelled_desc")
            logger.info("[TaskManager] Cancelled processing for: [%s]", task.id)
            raise  # Important to re-raise CancelledError for proper asyncio teardown
        except TaskCancelledError as e:
            # C14（ADR-0018 承接）：业务编排判定的协作取消 → 映射取消终态。
            # 协作取消不得正常返回后被算 COMPLETED（C14/AC12），也不得伪装为
            # FAILED；与真实 CancelledError（上方分支，清理后 re-raise）严格区分。
            # T3 守卫对称：已被 _cancel_task_impl 等置 CANCELLED 的任务不覆盖。
            if task.status != TaskStatus.CANCELLED:
                task.status = TaskStatus.CANCELLED
            task.description = Message("task_cancelled_desc")
            logger.info(
                "[TaskManager] Task %s cooperatively cancelled: %s",
                task.id,
                DataSanitizer.sanitize_error(e),
            )
        except TaskIncompleteError as e:
            # 业务明确判定未完成/部分完成/未知：映射 FAILED，绝不伪设 progress=1。
            # 与 T3 守卫对称：已被取消的任务保持 CANCELLED，不覆盖为 FAILED。
            if task.status == TaskStatus.CANCELLED:
                task.description = Message("task_cancelled_desc")
                logger.info(
                    "[TaskManager] Suppressed FAILED (already CANCELLED): [%s] %s",
                    task.id,
                    DataSanitizer.sanitize_error(e),
                )
            else:
                task.status = TaskStatus.FAILED
                task.error = "task_incomplete"
                task.description = e.description
                logger.warning(
                    "[TaskManager] Task %s incomplete: %s",
                    task.id,
                    DataSanitizer.sanitize_error(e),
                )
        except Exception as e:
            # T3 fix: 守卫已被取消的状态，避免用户协程在 except CancelledError 内抛非取消异常时覆盖 CANCELLED。
            if task.status == TaskStatus.CANCELLED:
                # M1 fix: 保留 traceback 便于诊断取消过程中伴随的异常（如 DB 断连）
                # L1 fix: 重置 description 与 CancelledError 分支保持一致
                task.description = Message("task_cancelled_desc")
                logger.info(
                    "[TaskManager] Suppressed FAILED (already CANCELLED): [%s] %s",
                    task.id,
                    DataSanitizer.sanitize_error(e),
                    exc_info=True,
                )
            else:
                task.status = TaskStatus.FAILED
                error_info = classify_error(e, context="general")
                severity = classify_severity(e, context="general")
                task.error = error_info["message_key"]
                task.description = Message("task_failed_desc")
                if severity == "system":
                    logger.critical(
                        "[TaskManager] Task %s SYSTEM-LEVEL failure: %s",
                        task.id,
                        DataSanitizer.sanitize_error(e),
                        exc_info=True,
                    )
                else:
                    logger.error(
                        "[TaskManager] Task %s Failed (%s): %s",
                        task.id,
                        severity,
                        DataSanitizer.sanitize_error(e),
                        exc_info=True,
                    )
        finally:
            # T2 fix: 此处 status 已被 T1/T3 守卫或 CancelledError 分支正确设置为终态，
            # 即使 cancel_all_running_async 已先行写入 CANCELLED 也不会被覆盖。
            task._asyncio_task = None
            if task.completed_at is None:
                task.completed_at = get_now()
            # Release dedup key so same unique_key can be resubmitted (owner 校验，UIR-F12-001)
            self._release_active_key(task.unique_key, task.id)
            self._persist_task(task)
            # D11-F06: 最后一次持久化完成后再注销生产者，墓碑方可进入淘汰候选。
            self._unregister_active_producer(task.id)
            self._notify_subscribers()
            self._evict_on_complete(task.id)
            clear_correlation_id()
            self._check_and_reset_semaphore_if_needed()

    # --- Persistence ---

    @staticmethod
    def _safe_dt(val) -> datetime.datetime | None:
        """
        Parse a datetime value from DB. S1-6 fix: Assumes UTC storage, converts to CST.
        consistency with get_now() which returns timezone-aware datetimes.
        """
        if val is None:
            return None
        if isinstance(val, float) and val != val:  # NaN check (faster than pd.isna)
            return None
        try:
            dt = datetime.datetime.fromisoformat(str(val))
            return from_utc_to_cst(dt)
        except (ValueError, TypeError) as e:
            logger.debug("[TaskManager] _safe_dt parse failed for value=%r: %s", val, e, exc_info=True)
            return None

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def init_db(self, *, ownership_lock: Any | None = None):
        """Initialize persistence layer. Called once from main.py after CacheManager.init_db().

        Args:
            ownership_lock: 业务库唯一所有权锁端口（``InstanceOwnershipLock`` 形状，
                测试可注入替身）。缺省时按当前引擎连接目标自建；无法解析
                SQLAlchemy 引擎（测试替身）时按既有行为放行。

        切库重配（D1-03）：当前引擎目标与已持锁目标不一致时，先收敛在途持久化并释放
        旧锁，再对新目标取证；取锁后任何初始化失败（含取消）先释放锁再原样传播。
        """
        logger.info("[TaskManager] init_db started")
        from data.cache.cache_manager import CacheManager

        cache = CacheManager()

        # Capture the running loop so thread-pool callers can schedule back
        self._loop = asyncio.get_running_loop()
        # D09-05: 同时捕获 loop 所属线程，供 update_progress 判定是否需要封送
        self._loop_thread_id = threading.get_ident()

        # D05-N02：stale 回填只在「本进程是业务库唯一存活执行者」时成立。第二个进程
        # 连到同一已就绪外置库时，首进程仍在跑的任务行仍是活的；无 owner 条件的回填
        # 会把它们显示成「已中断」，却停不掉首进程的实际执行。故先取 PG 会话级唯一
        # 所有权锁，取不到即在本函数任何业务写库（UPDATE/DELETE）之前停止，也不开放
        # 业务提交准入（零副作用）。
        if not await self._acquire_ownership(cache, ownership_lock):
            from data.persistence.instance_lock import InstanceOwnershipConflictError

            raise InstanceOwnershipConflictError()

        try:
            # Wait for database schema to be ready (handled safely by CacheManager)

            # 2. Mark stale RUNNING/QUEUED from last session as INTERRUPTED
            # LIFE-01: 反序列化前确保内置崩溃重建工厂已注册（幂等），否则 INTERRUPTED 任务
            # 无法回填 factory，崩溃后重试能力缺失。
            from services import task_rebuild  # noqa: F401  # (LIFE-01) side-effect: register built-in retryable factories

            await cache.write_db(
                "UPDATE task_history SET status = $1, description = $2, "
                "completed_at = COALESCE(completed_at, $3) WHERE status IN ('RUNNING', 'QUEUED')",
                (
                    TaskStatus.INTERRUPTED.value,
                    _serialize_msg_field(Message("task_interrupted_desc")),
                    to_utc_for_db(get_now()),
                ),
            )

            # 3. Load recent history (read_db returns pd.DataFrame)
            df = await cache.read_db(
                "SELECT * FROM task_history ORDER BY created_at DESC LIMIT 200",
            )
            # D08-06：先局部构造本次加载结果，再在同一把 _tasks_lock 内整体替换
            # _history。重复 init_db 不得追加重复记录，切库后不得残留旧库历史；
            # 读取为空同样替换为空列表，确保旧库内容不混显。
            loaded_history: list[AppTask] = []
            if df is not None and not df.empty:
                for _, row in df.iterrows():
                    try:
                        t = AppTask(
                            id=row.get("id", ""),  # type: ignore[union-attr]
                            name=_deserialize_msg_field(str(row.get("name", "") or "")),
                            task_type=_deserialize_msg_field(str(row.get("task_type", "System") or "System")),
                            status=TaskStatus(row.get("status", "COMPLETED")),
                            progress=float(row.get("progress", 0) or 0),
                            description=_deserialize_msg_field(str(row.get("description", "") or "")),
                            error=str(row.get("error", "") or ""),
                            result=row.get("result"),
                            created_at=self._safe_dt(row.get("created_at")) or get_now(),
                            started_at=self._safe_dt(row.get("started_at")),
                            completed_at=self._safe_dt(row.get("completed_at")),
                        )
                        self._rehydrate_retry_info(t, row)
                        loaded_history.append(t)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        log_classified(
                            logger,
                            e,
                            "general",
                            "[TaskManager] Skipping malformed history row (%s): %s",
                            exc_info=True,
                        )
            with self._tasks_lock:
                self._history = loaded_history
            if loaded_history:
                logger.info(
                    "[TaskManager] Loaded %s historical task(s) from DB.",
                    len(loaded_history),
                )

            # 4. Purge old records (>30 days)
            # H1 举一反三 fix: 与 completed_at (UTC tz-naive) 时区一致，避免 8 小时偏差
            cutoff_date = cast(datetime.datetime, to_utc_for_db(get_now() - datetime.timedelta(days=30)))
            # review03-C12: 清理失败可容忍（不阻断 init_db）——显式打开吞错，_write_db 内部有 warning 日志
            # D08-10: completed_at 为 NULL 的历史行永不命中，按 created_at 兜底。
            await cache.write_db(
                "DELETE FROM task_history WHERE COALESCE(completed_at, created_at) < $1",
                (cutoff_date,),
                suppress_errors=True,
            )

            self._db_ready = True
            # D03-001：持久层（历史原子替换 + 清理）完全就绪后才开放业务提交准入；
            # D08-06：闸门不再提前打开，避免“准入已开但持久层未就绪”的窗口。
            self.reopen_admission()
            logger.info("[TaskManager] Persistence layer initialized.")
        except BaseException:
            # D1-03：取锁后任何初始化失败（含取消，R2）都必须先放弃所有权再原样传播——
            # 否则残留锁会让本进程在库实际不可用时继续冒充「唯一存活执行者」。
            # D08-06：同时复位持久层就绪标志并关闭准入，失败后不得继续接受业务提交。
            self._db_ready = False
            self.close_admission()
            await self.release_ownership_async()
            raise

    async def _acquire_ownership(self, cache: Any, ownership_lock: Any | None) -> bool:
        """取得业务库唯一所有权（已持有则幂等）；无 SQLAlchemy 引擎目标时按无锁放行。

        生产 ``CacheManager.engine`` 恒为 ``AsyncEngine``（带 ``url``），故正常路径必然
        建立跨进程证据；非 SQLAlchemy 引擎只出现在测试替身，此时保持既有回填行为。

        D1-03 切库重配：锁的会话级所有权只对**锁连接指向的那个库**成立。目标 URL 变化时
        必须先在旧目标上收敛落账、释放旧锁，再对新目标取证；复用旧锁会让 ``acquire()``
        幂等返回真，从而在**新库未获锁**的情况下执行 stale 回填等写库（无锁越权写）。
        """

        if ownership_lock is not None:
            return bool(await ownership_lock.acquire())

        existing = self._ownership_lock
        url = _resolve_business_db_url(cache)
        if url is None:
            # 测试替身/无法解析引擎：沿用既有「无锁放行」行为（已有锁则继续幂等使用）
            if existing is not None:
                return bool(await existing.acquire())
            logger.debug(
                "[TaskManager] Business database URL unresolvable on the current engine; "
                "task ownership lock not enforced"
            )
            return True
        # 无 ``database_url`` 的注入替身按「同一目标」处理，保持既有契约不变。
        if existing is not None and getattr(existing, "database_url", url) == url:
            return bool(await existing.acquire())

        if existing is not None:
            # 切库：先等本进程已排队的最后状态写在途归零（有界），再放弃旧库所有权。
            # ``flush`` 只保证 tracked 写在途归零，不代表 SQL 已成功（D11-S01），故超时只告警。
            try:
                await self.flush_persistence(timeout_s=1.5)
            except TimeoutError:
                logger.warning(
                    "[TaskManager] Pending persistence writes did not settle before switching ownership lock; "
                    "releasing previous lock anyway."
                )
            await self.release_ownership_async()
            logger.info("[TaskManager] Business database target changed; previous ownership lock released.")

        from data.persistence.instance_lock import InstanceOwnershipLock

        lock = InstanceOwnershipLock(url)
        if not await lock.acquire():
            return False
        self._ownership_lock = lock
        return True

    async def release_ownership_async(self) -> None:
        """异步放弃业务库唯一所有权（关机 Step 3a / 切库重配）。

        优先走锁端口新增的 ``release_async``（关闭持锁连接 + dispose 独立引擎）；
        仅实现同步 ``force_release`` 的注入替身走同步兜底。重复调用幂等。
        """

        lock, self._ownership_lock = self._ownership_lock, None
        if lock is None:
            return
        release_async = getattr(lock, "release_async", None)
        if release_async is None:
            lock.force_release()
            return
        await release_async()

    def _release_ownership_lock(self) -> None:
        """放弃业务库唯一所有权（单例重置/进程退出；连接关闭即释放会话锁）。"""

        lock, self._ownership_lock = self._ownership_lock, None
        if lock is not None:
            lock.force_release()

    def _rehydrate_retry_info(self, t: "AppTask", row) -> None:
        """从 DB 行回填崩溃重试所需信息 (LIFE-01)。

        ``factory_key`` 命中注册表才回填 ``_coroutine_factory``（无 factory 的任务保持
        ``is_retryable=False``，UI 不显示重试按钮）；``retry_kwargs`` JSON 反序列化回填
        单源 ``_coroutine_kwargs``。缺失/非法数据一律降级为非可重试，不抛异常。
        """

        def _nullable(v) -> str | None:
            if v is None:
                return None
            try:
                if v != v:  # NaN（pd 缺失列/空值）
                    return None
            except (TypeError, ValueError):
                pass
            s = str(v).strip()
            return s or None

        t.factory_key = _nullable(row.get("factory_key"))
        t.unique_key = _nullable(row.get("unique_key"))
        raw_kwargs = _nullable(row.get("retry_kwargs"))
        if t.factory_key and raw_kwargs:
            factory = self._RETRYABLE_FACTORIES.get(t.factory_key)
            if factory is not None:
                try:
                    parsed = json.loads(raw_kwargs)
                    t._coroutine_kwargs = parsed if isinstance(parsed, dict) else {}
                    t._coroutine_factory = factory
                except (json.JSONDecodeError, TypeError):
                    t._coroutine_factory = None  # type: ignore[assignment]  # (LIFE-01) 非法重试参数降级为不可重试
                    t._coroutine_kwargs = {}
                    log_classified(
                        logger,
                        ValueError("malformed retry_kwargs"),
                        "general",
                        "[TaskManager] Malformed retry_kwargs for task %s, retry disabled (%s): %s",
                        t.id,
                        exc_info=True,
                    )

    def _next_persist_seq(self) -> int:
        """Allocate the next monotonically-increasing persist sequence (LIFE-02).

        Called while capturing a snapshot inside ``_persist_task``/``_persist_task_async``.
        Thread-safe via ``_persist_counter_lock``.  Guarantees strictly increasing
        ``persist_seq`` per task so a stale out-of-order snapshot can never overwrite a
        newer terminal write (guarded by SQL ``WHERE persist_seq < EXCLUDED.persist_seq``).
        """
        with self._persist_counter_lock:
            self._persist_seq_counter += 1
            return self._persist_seq_counter

    def _register_deletion_barrier(self, task_ids: list[str]) -> list[str]:
        """UIR-F12-002: 登记清理墓碑，并返回本次应执行的 DELETE 全量 ID。

        在 ``_clear_finished_impl`` 中同步调用（loop 线程、无 await），因此从「内存移除」
        到「墓碑生效」之间不存在让新快照漏过的窗口。返回值包含历史遗留的未确认删除项，
        使 DELETE 失败后可在下一次清理重试（失败不当作持久清理成功）。

        D11-F06: 淘汰条件收紧——仅当某墓碑「删除已确认（不在 _pending_db_deletions）、
        生产者已退出、排队写与在途写均为 0」时才可淘汰。否则迟到 runner 的 finally 写会
        在墓碑消失后 INSERT 复活已删除行。无满足条件的墓碑时保留超额（正确性优先），仅记
        warning 说明容量暂时超限；待相关生产者退出/写归零后，后续清理会自然回收。
        """
        with self._barrier_lock:
            # 先登记待删项再淘汰，避免本次新增的墓碑被当作「已确认删除」提前淘汰。
            self._pending_db_deletions.update(task_ids)
            for tid in task_ids:
                self._tombstones[tid] = None
                self._tombstones.move_to_end(tid)
            if len(self._tombstones) > _MAX_DELETION_TOMBSTONES:
                excess = len(self._tombstones) - _MAX_DELETION_TOMBSTONES
                removable = [
                    tid
                    for tid in self._tombstones
                    if tid not in self._pending_db_deletions
                    and tid not in self._active_producers
                    and self._queued_persist.get(tid, 0) == 0
                    and self._inflight_persist.get(tid, 0) == 0
                ]
                for tid in removable[:excess]:
                    del self._tombstones[tid]
                if len(self._tombstones) > _MAX_DELETION_TOMBSTONES:
                    logger.warning(
                        "[TaskManager] Deletion tombstone capacity temporarily exceeded: %s > %s; "
                        "unfinished producers/queued writes still hold their tombstones (not retained forever: "
                        "later clears reclaim them once producers exit and writes drain).",
                        len(self._tombstones),
                        _MAX_DELETION_TOMBSTONES,
                    )
            return sorted(self._pending_db_deletions)

    def _register_active_producer(self, task_id: str) -> None:
        """D11-F06: 登记正在执行的 runner；墓碑淘汰须等其 finally 最后一次写完成后才放行。"""
        with self._barrier_lock:
            self._active_producers.add(task_id)

    def _unregister_active_producer(self, task_id: str) -> None:
        with self._barrier_lock:
            self._active_producers.discard(task_id)

    def _begin_inflight_persist(self, task_id: str) -> bool:
        """UIR-F12-002: 写库准入闸门；已立墓碑的 ID 拒绝旧快照（返回 False）。"""
        with self._barrier_lock:
            if task_id in self._tombstones:
                return False
            self._inflight_persist[task_id] = self._inflight_persist.get(task_id, 0) + 1
            return True

    def _end_inflight_persist(self, task_id: str) -> None:
        with self._barrier_lock:
            remaining = self._inflight_persist.get(task_id, 0) - 1
            if remaining > 0:
                self._inflight_persist[task_id] = remaining
            else:
                self._inflight_persist.pop(task_id, None)

    def _has_inflight_persist(self, task_ids: list[str]) -> bool:
        with self._barrier_lock:
            return any(self._inflight_persist.get(tid, 0) > 0 for tid in task_ids)

    async def _wait_inflight_persist(self, task_ids: list[str]) -> bool:
        """等待目标 ID 的在途快照写库结束；超时返回 False（不阻塞事件循环）。"""
        deadline = _time.monotonic() + _DELETION_BARRIER_WAIT_S
        while self._has_inflight_persist(task_ids):
            if _time.monotonic() >= deadline:
                return False
            await asyncio.sleep(_DELETION_BARRIER_POLL_S)
        return True

    def _mark_db_deleted(self, task_ids: list[str]) -> None:
        """DELETE 已提交后才把 ID 从未确认集合移除（墓碑保留以拒绝迟到写）。"""
        with self._barrier_lock:
            for tid in task_ids:
                self._pending_db_deletions.discard(tid)

    def _is_task_tracked_in_memory(self, task_id: str) -> bool:
        """D11-F06: 该 ID 是否仍受内存跟踪（活动队列或已完成历史）。

        清理先同步从 ``_tasks``/``_history`` 移除，再登记墓碑（墓碑有容量上限）。因此
        「两处都不存在」等价于该任务已在本会话被撤销：任何迟到持久化都不得写库，否则
        墓碑最终被淘汰后，INSERT 会复活已删除记录（DELETE 之后已无旧行可被 persist_seq
        的 WHERE 守卫保护）。正常完成任务先进入 ``_finished_order``/``_history``，不会误判。
        """
        with self._tasks_lock:
            return task_id in self._tasks or any(h.id == task_id for h in self._history)

    def _persist_task(self, task: AppTask):
        """Fire-and-forget async write to DB. Snapshots values at call time
        to prevent race conditions with later state mutations."""
        if not self._db_ready:
            return
        if not self._is_task_tracked_in_memory(task.id):
            # D11-F06: 迟到写兜底——任务已被撤销，即使墓碑已被容量淘汰也不得重建行。
            logger.debug(
                "[TaskManager] Persist skipped: task %s is no longer tracked in memory (revoked)",
                task.id,
            )
            return
        snapshot = (
            task.id,
            _serialize_msg_field(task.name),
            _serialize_msg_field(task.task_type),
            task.status.value,
            task.progress,
            _serialize_msg_field(task.description),
            task.error,
            self._truncate_result_for_db(task.result),
            to_utc_for_db(task.created_at),
            to_utc_for_db(task.started_at),
            to_utc_for_db(task.completed_at),
            task.unique_key,
            task.factory_key,
            self._serialize_retry_kwargs(task),
            self._next_persist_seq(),
        )
        self._queue_persist_snapshot(snapshot)

    @staticmethod
    def _serialize_retry_kwargs(task: "AppTask") -> str | None:
        """序列化重试参数为 JSON (LIFE-01)。

        仅当任务登记了 ``factory_key`` 才持久化；**单源** = ``_coroutine_kwargs``——
        与 DB ``retry_kwargs`` 列之间不做第二份副本，init_db 读回时反序列化回填同一字段，
        避免双源失步。注册工厂必须使用 JSON 可序列化的 kwargs；否则返回 None（该任务
        崩溃后不显示重试按钮，语义由 is_retryable 的 factory 存在性自然决定）。
        """
        if task.factory_key is None:
            return None
        try:
            return json.dumps(task._coroutine_kwargs, ensure_ascii=False)
        except (TypeError, ValueError):
            logger.warning(
                "[TaskManager] Retry kwargs for task %s are not JSON-serializable; crash retry disabled for this task",
                task.id,
            )
            return None

    @staticmethod
    def _truncate_result_for_db(result: Any, max_len: int = 500) -> str | None:
        """Truncate task.result safely for DB storage."""
        if result is None:
            return None
        text = str(result)
        if len(text) <= max_len:
            clipped = text
        else:
            clipped = text[:max_len]
        try:
            return clipped.encode("utf-8", "replace").decode("utf-8", "ignore")
        except (
            UnicodeDecodeError,
            UnicodeEncodeError,
        ) as e:  # pragma: no cover - UTF-8 replace/ignore 策略下 encode/decode 几乎不可能抛出
            logger.debug(
                "[TaskManager] UTF-8 sanitize failed, using raw clipped: %s",
                DataSanitizer.sanitize_error(e),
                exc_info=True,
            )
            return clipped

    def _queue_persist_snapshot(self, snapshot: tuple):
        """Schedule a tracked persistence write so shutdown can flush deterministically.

        Reservation ownership (D11-F07): this method only reserves (+1). The single
        owner that releases the reservation is either ``on_drop`` (rejected/launch
        failure) or ``_tracked_persist``'s ``finally`` (successful schedule). The
        caller must NOT compensate again based on the return value.

        D11-F06: 同时按 ID 记录排队写（``_queued_persist``），与 reservation 在同一
        唯一释放点递减，供墓碑淘汰判断「该 ID 已无待写快照」。
        """
        task_id = snapshot[0]
        with self._persist_counter_lock:
            self._persist_pending_count += 1
        with self._barrier_lock:
            self._queued_persist[task_id] = self._queued_persist.get(task_id, 0) + 1

        def _release():
            with self._persist_counter_lock:
                self._persist_pending_count = max(0, self._persist_pending_count - 1)
            with self._barrier_lock:
                remaining = self._queued_persist.get(task_id, 0) - 1
                if remaining > 0:
                    self._queued_persist[task_id] = remaining
                else:
                    self._queued_persist.pop(task_id, None)

        async def _tracked_persist():
            try:
                await self._persist_snapshot(snapshot)
            finally:
                _release()

        self._schedule_coro(_tracked_persist(), on_drop=_release)

    def _schedule_coro(self, coro, on_drop: Callable[[], None] | None = None):
        """Schedule a coroutine on the main event loop.  Thread-safe.

        Returns ``True`` when the coroutine was handed to the loop (``_launch`` may
        still drop it later) and ``False`` when it could not be scheduled at all.
        The return value is informational only: callers must not use it to
        compensate, because ``on_drop`` (if provided) is invoked at most once on
        every drop path to safely release any reserved counters or resources.
        """
        dropped = False

        def _handle_drop(msg: str):
            nonlocal dropped
            if dropped:
                return
            dropped = True
            coro.close()
            if on_drop is not None:
                try:
                    on_drop()
                except Exception:
                    logger.exception("[TaskManager] on_drop callback failed: %s", msg)
            logger.debug(msg)

        loop = self._loop
        if loop and loop.is_running():

            def _launch():
                try:
                    task = loop.create_task(coro)
                except (RuntimeError, TypeError, ValueError):
                    # CON-06: loop 在 is_running() 与 create_task 之间关闭或非合法 coro 时，
                    # 触发 _handle_drop 执行补偿回调，防止持久化计数器泄漏导致停机 Step 2 恒超时
                    _handle_drop("[TaskManager] Loop closed or invalid coro in _launch, dropped.")
                    return
                # Keep a strong reference to the task to prevent garbage collection
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)

            try:
                loop.call_soon_threadsafe(_launch)
            except RuntimeError:
                # Loop closed between is_running() check and call_soon_threadsafe
                _handle_drop("[TaskManager] Loop closed before call_soon_threadsafe, coroutine dropped.")
                return False
            return True
        _handle_drop("[TaskManager] No event loop available, coroutine dropped.")
        return False

    def get_persistence_pending_snapshot(self) -> PersistPendingStatus:
        """D11-S01: 返回持久化在途与待确认删除的只读快照（纯内存读取，R16 不阻塞 loop）。

        ``pending_writes`` 为 0 只表示已排队写在途归零，**不等于 SQL 已成功落库**
        （写库异常/丢弃同样会回落计数）；``pending_deletions`` > 0 表示本地已移除但
        持久删除待重试。计数恒 >= 0，不引入「未知」之外的伪成功语义。
        两次加锁分别读取，快照为近似一致（仅用于展示，不影响任务状态）。
        """
        with self._persist_counter_lock:
            pending_writes = max(0, self._persist_pending_count)
        with self._barrier_lock:
            pending_deletions = max(0, len(self._pending_db_deletions))
        return PersistPendingStatus(pending_writes=pending_writes, pending_deletions=pending_deletions)

    async def flush_persistence(self, timeout_s: float = 1.5):
        """Wait until all queued persistence writes are completed.

        仅表示 tracked pending 写在途归零：``flush`` 返回后仍可能已发生写库失败，
        「归零」不等于 SQL 已成功落库（D11-S01）。
        """
        if not self._db_ready:
            return

        deadline = _time.monotonic() + timeout_s
        while True:
            with self._persist_counter_lock:
                pending = self._persist_pending_count
            if pending <= 0:
                return
            if _time.monotonic() >= deadline:
                raise TimeoutError(f"Task persistence flush timed out with {pending} pending write(s)")
            await asyncio.sleep(0.02)

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _persist_snapshot(self, params: tuple):
        """Write a pre-captured snapshot tuple to DB."""
        task_id = params[0]
        # UIR-F12-002: 写库准入闸门。已清理（墓碑）的 ID 拒绝旧快照，避免 ON CONFLICT
        # 在 DELETE 之后重建旧行；计入在途计数供 DELETE 等待，保证删除晚于已开始的写。
        if not self._begin_inflight_persist(task_id):
            logger.debug("[TaskManager] Persist dropped: task %s has been cleared (deletion barrier)", task_id)
            return
        try:
            try:
                from data.cache.cache_manager import CacheManager

                cache = CacheManager._instance
                if cache is None:
                    logger.debug("[TaskManager] Persist skipped: CacheManager not initialized.")
                    return
                sql = (
                    "INSERT INTO task_history "
                    "(id, name, task_type, status, progress, description, error, result, "
                    "created_at, started_at, completed_at, unique_key, factory_key, retry_kwargs, "
                    "persist_seq) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15) "
                    "ON CONFLICT (id) DO UPDATE SET "
                    "name=EXCLUDED.name, task_type=EXCLUDED.task_type, status=EXCLUDED.status, "
                    "progress=EXCLUDED.progress, description=EXCLUDED.description, error=EXCLUDED.error, "
                    "result=EXCLUDED.result, started_at=EXCLUDED.started_at, completed_at=EXCLUDED.completed_at, "
                    "unique_key=EXCLUDED.unique_key, factory_key=EXCLUDED.factory_key, "
                    "retry_kwargs=EXCLUDED.retry_kwargs, persist_seq=EXCLUDED.persist_seq "
                    "WHERE task_history.persist_seq < EXCLUDED.persist_seq"
                )
                await cache.write_db(sql, params)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "general",
                    "[TaskManager] Persist failed, non-critical (%s): %s",
                    exc_info=True,
                )
        finally:
            self._end_inflight_persist(task_id)

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _persist_task_async(self, task: AppTask):
        """Upsert task record (reads current state — use for await-based callers only).

        D11-F06: 本方法只用于停机路径（``cancel_all_running_async``），调用时任务仍在
        ``_tasks`` 中，不属于「清理后迟到写」，故不做内存撤销判定；迟到写的兜底在
        ``_persist_task`` 内。
        """
        params = (
            task.id,
            _serialize_msg_field(task.name),
            _serialize_msg_field(task.task_type),
            task.status.value,
            task.progress,
            _serialize_msg_field(task.description),
            task.error,
            self._truncate_result_for_db(task.result),
            to_utc_for_db(task.created_at),
            to_utc_for_db(task.started_at),
            to_utc_for_db(task.completed_at),
            task.unique_key,
            task.factory_key,
            self._serialize_retry_kwargs(task),
            self._next_persist_seq(),
        )
        await self._persist_snapshot(params)

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _clear_finished_db(self, task_ids: list) -> bool:
        """Delete specific tasks from DB using SQLAlchemy Core.

        UIR-F12-002: 返回 True 仅当 DELETE 已提交（持久清理成功）。引擎不可用、等待在途
        写过超时或写库异常均返回 False，并保留 ID 在 ``_pending_db_deletions`` 供下一次
        清理重试——失败不得被当作持久清理成功。墓碑在 DELETE 前已生效，故等待期间不会
        有新写入进入；等待用异步 sleep，不阻塞事件循环。
        """
        if not task_ids:
            return True
        # 幂等登记：直接调用路径（非 _clear_finished_impl）同样受屏障保护
        targets = self._register_deletion_barrier(list(task_ids))
        if not await self._wait_inflight_persist(targets):
            logger.warning(
                "[TaskManager] DB clear postponed: %s task(s) still have in-flight persistence writes; will retry on next clear",
                len(targets),
            )
            return False
        try:
            from data.cache.cache_manager import CacheManager
            from data.persistence import engine_provider
            from data.persistence.models import TaskHistory

            cm = CacheManager()
            # R5 守卫：引擎未初始化或已释放时跳过清理（best-effort 语义，避免在
            # 僵尸引擎上操作或以 AttributeError 失真代替 EngineDisposedError 语义）。
            # 显式传入 engine 引用查询（与 BaseDao._check_engine 的判活口径对齐），
            # 不依赖 provider 全局受管引擎状态。
            engine = cm.engine
            if engine is None or engine_provider.is_disposed(engine):
                logger.warning(
                    "[TaskManager] DB clear skipped: engine not initialized or disposed; %s task(s) remain in DB and will retry on next clear",
                    len(targets),
                )
                return False
            stmt = TaskHistory.__table__.delete().where(TaskHistory.__table__.c.id.in_(targets))
            async with engine.begin() as conn:
                await conn.execute(stmt)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TaskManager] DB clear failed, non-critical (%s): %s",
                exc_info=True,
            )
            logger.warning(
                "[TaskManager] DB clear failed: %s task(s) remain in DB and will retry on next clear",
                len(targets),
            )
            return False
        self._mark_db_deleted(targets)
        # D08-01: DELETE 成功后重新广播快照。否则任务中心只在「登记待删」时收到一次
        # pending_deletions > 0 的快照，黄色告警横幅会滞留到下一次无关任务事件才消失。
        self._notify_subscribers()
        return True
