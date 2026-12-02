"""LLM 云端外发元数据集中审计（SEC-03）。

满足 UN-07「掌控」——「能否知道今天向外发送过什么」。本次聚焦 LLM 云端口
（数据量最大的敏感出口），统一记录外发**元数据**（时间/目的地/出口主机/类别/
载荷字节/条目数/结果状态/失败分类码），**不记录 prompt 内容本身**，避免二次泄露
（检视报告 §1.3 明确要求）。

结果语义（UIR-F23-003）：每条记录描述**一次尝试的最终结果**——成功 ``sent``、
失败/超时/内容拒绝 ``failed``（附 ``error_category``）、取消 ``cancelled``；
``destination_host`` 为实际出口主机 ``host[:port]``（不含凭据/路径），
``None`` 表示连接未声明 ``api_base``、无法确定（R21 不伪装）。

架构约定（对抗检视固化，防止双重计数 / 内存膨胀 / 并发写交错）：
- **JSONL 文件 = 今日/本月聚合的唯一事实源**。今日/本月聚合直接扫 JSONL 文件
  （经 ``ThreadPoolManager.run_async(IO)`` 归并，R16），**不叠加内存 deque**，
  从根本避免「record 内存+落盘文件被双计」。
- **会话计数为内存独立计数器**（进程内、重启归零），供状态栏指示器；不受 deque
  maxlen 截断影响。D8-07 起只有确认成功（``sent``）计入「外发次数」，未出站/
  未确证分档单列（``get_session_breakdown``），失败重试不混入成功外发。
- **聚合按出站状态分档**（sent / unsent / unconfirmed / legacy），并为文件级读取失败
  与损坏行返回显式 ``degraded``（R21：读取故障不得伪装为零外发）。
- **deque 设 maxlen 仅作 recent(N) UI 明细缓冲**，不参与聚合、不无限增长。
- **落盘用单例级写锁互斥**，避免 IO 线程池并发 open/write 同一 JSONL 造成
  Windows 文本模式行交错。
- 落盘失败仅 ``logger.debug`` 降级（审计绝不阻断 AI 主流程）；聚合相应低估，
  属已声明的可接受取舍。

设计约定（项目宪法 compliance）：
- 横切叶子层（utils），不引用任何业务层模块；纯 stdlib（dataclass/json/pathlib/
  time/threading/collections）+ ``utils`` 内部辅助。
- ``@register_singleton`` 注册 + ``_reset_singleton()`` 实现（R15/R7 单测隔离）。
- 落盘经 ``ThreadPoolManager.run_async(TaskType.IO)`` 归并（R16）。
- R2：``CancelledError`` 显式 raise，不被 ``except Exception`` 吞没（CLAUDE.md §3.1）。
- R11：跨线程共享计数器 / deque / 写锁用 ``threading.Lock`` 保护（落盘经 IO 线程池触达），
  避免在类属性上使用 ``asyncio`` 同步原语。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import config
from utils.error_classifier import log_classified
from utils.singleton_registry import register_singleton
from utils.time_utils import get_now

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# recent(N) 缓冲上限：仅 UI 明细展示，不影响聚合准确性与内存增长
_MAX_RECENT = 200


@dataclass(frozen=True)
class EgressRecord:
    """一次 LLM 云端外发的元数据（不含 prompt 内容本身）。"""

    timestamp: datetime
    destination: str  # "llm:<effective_model>"，如 "llm:deepseek/deepseek-chat" 或 "llm:qwen/qwen-max"
    category: str  # "analysis" / "news" / "verify"
    payload_size_bytes: int
    item_count: int
    status: str = "sent"  # "sent"（应答成功）/ "failed"（失败/超时/内容拒绝）/ "cancelled"（取消）
    # 出口主机 host[:port]（不含凭据/路径）；None = 连接未声明 api_base，无法确定（R21 不伪装）
    destination_host: str | None = None
    # 失败分类码（classify_error context="llm"，如 timeout/network/auth_failed/content_policy）；
    # 成功或取消时为 None（取消单独由 status="cancelled" 表达）
    error_category: str | None = None


# ---------------------------------------------------------------------------
# 出站状态分档（D8-07）
# ---------------------------------------------------------------------------
# 记录/聚合不再把 failed / cancelled 与 sent 混同累加（R21：不得把「出站未确证」
# 伪装成「已成功外发」或「未外发」）。四档语义：
# - ``sent``：确认收到成功响应；
# - ``unsent``：可确认连接前本地拦截 / 未出站（仅显式本地拦截分类码，见下）；
# - ``unconfirmed``：请求可能已发出但成功未被证实（超时/取消/未知/服务端拒绝）；
# - ``legacy``：存量记录无 ``status`` 字段，单列兼容，不臆断为未发送。
EGRESS_BUCKET_SENT = "sent"
EGRESS_BUCKET_UNSENT = "unsent"
EGRESS_BUCKET_UNCONFIRMED = "unconfirmed"
EGRESS_BUCKET_LEGACY = "legacy"

# 只有「明确在连接前被本地拦截」的分类码才归入 unsent。当前 LLM 分类器不会为
# cloud 出口产出这些码；其余 failed（timeout/network/auth_failed/content_policy/
# unknown 等）可能发生在请求已发出之后，一律保守归入 unconfirmed，绝不声称未出站。
_PRE_SEND_BLOCKED_ERROR_CATEGORIES = frozenset({"local_blocked", "config", "invalid_request"})


@dataclass(frozen=True)
class EgressAggregate:
    """单个目的地的分档聚合（今日/本月）。"""

    sent_count: int = 0
    unsent_count: int = 0
    unconfirmed_count: int = 0
    legacy_unknown_count: int = 0
    payload_size_bytes: int = 0

    @property
    def total_count(self) -> int:
        """全部档位记录数（仅用于排序/展示总计，语义不等于「外发成功次数」）。"""
        return self.sent_count + self.unsent_count + self.unconfirmed_count + self.legacy_unknown_count


@dataclass(frozen=True)
class EgressScanResult:
    """JSONL 扫描结果（含显式降级状态，供 UI 区分「零记录」与「读取不完整」）。

    - ``degraded``: 文件读取不完整（``OSError``）或存在损坏行；UI 不得渲染为「暂无外发」。
    - ``io_error``: 文件级读取失败（权限/磁盘/路径为目录等）。
    - ``corrupt_lines``: 被跳过的损坏行数（不携带行内容，R9）。
    """

    today: dict[str, EgressAggregate]
    month: dict[str, EgressAggregate]
    degraded: bool = False
    io_error: bool = False
    corrupt_lines: int = 0


@dataclass(frozen=True)
class EgressSessionBreakdown:
    """本会话外发分档计数（进程内，重启归零）。"""

    sent: int = 0
    unsent: int = 0
    unconfirmed: int = 0

    @property
    def total(self) -> int:
        return self.sent + self.unsent + self.unconfirmed


@dataclass
class _AggregateAccumulator:
    """扫描期内部可变累积器（扫描结束后冻结为 ``EgressAggregate``）。"""

    sent_count: int = 0
    unsent_count: int = 0
    unconfirmed_count: int = 0
    legacy_unknown_count: int = 0
    payload_size_bytes: int = 0

    def add(self, bucket: str, payload: int) -> None:
        if bucket == EGRESS_BUCKET_SENT:
            self.sent_count += 1
        elif bucket == EGRESS_BUCKET_UNSENT:
            self.unsent_count += 1
        elif bucket == EGRESS_BUCKET_LEGACY:
            self.legacy_unknown_count += 1
        else:
            self.unconfirmed_count += 1
        self.payload_size_bytes += payload

    def freeze(self) -> EgressAggregate:
        return EgressAggregate(
            sent_count=self.sent_count,
            unsent_count=self.unsent_count,
            unconfirmed_count=self.unconfirmed_count,
            legacy_unknown_count=self.legacy_unknown_count,
            payload_size_bytes=self.payload_size_bytes,
        )


def _bucket_for(*, has_status: bool, status: object, error_category: object) -> str:
    """把一条记录的 ``status`` / ``error_category`` 映射到出站分档（D8-07）。"""
    if not has_status:
        return EGRESS_BUCKET_LEGACY
    if status == "sent":
        return EGRESS_BUCKET_SENT
    if status == "failed":
        if isinstance(error_category, str) and error_category in _PRE_SEND_BLOCKED_ERROR_CATEGORIES:
            return EGRESS_BUCKET_UNSENT
        return EGRESS_BUCKET_UNCONFIRMED
    # cancelled / 未知状态 / null：出站是否发生无法确证，保守归入 unconfirmed
    return EGRESS_BUCKET_UNCONFIRMED


def _freeze_map(acc: dict[str, _AggregateAccumulator]) -> dict[str, EgressAggregate]:
    return {dest: item.freeze() for dest, item in acc.items()}


def destination_host_from_url(url: str | None) -> str | None:
    """从 ``api_base`` URL 提取审计用出口主机 ``host[:port]``。

    - 剔除 userinfo（``user:pass@``）与 path/query：审计只需回答「发往哪台主机」，
      自定义代理 URL 内嵌的凭据不得落入审计日志（R9）。
    - 空串 / 协议缺失可容错 / 非法端口等无法确定主机时返回 ``None``（R21：不伪装具体主机）。
    """
    raw = (url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"https://{raw}"  # 容错：用户填写的 base_url 可能不带 scheme
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        port = parts.port
    except ValueError:  # 非法端口（如 ":notaport"）等
        return None
    if not host:
        return None
    if ":" in host:  # IPv6 字面量需加方括号
        return f"[{host}]:{port}" if port else f"[{host}]"
    return f"{host}:{port}" if port else host


@register_singleton
class EgressAudit:
    """LLM 云端外发元数据集中审计单例。

    - JSONL 文件（USER_DATA_ROOT/logs/egress_audit.jsonl）为今日/本月聚合唯一事实源。
    - 内存维护：本会话外发计数（monotonic counter）+ 最近 N 条缓冲（deque maxlen）。
    """

    _instance: EgressAudit | None = None
    _initialized = False
    _lock = threading.Lock()
    # 落盘路径写锁（单例级）：防 IO 线程池并发追加交错
    _write_lock = threading.Lock()
    # 单测注入的落盘路径；None 时用默认 USER_DATA_ROOT/logs/egress_audit.jsonl
    _override_path: str | None = None

    def __new__(cls) -> EgressAudit:
        """真单例：恒返回同一实例（会话计数/监听器/recent 缓冲跨调用点共享）。

        无 ``__new__`` 时 ``EgressAudit()`` 每次创建全新实例，__init__ 依据实例级
        ``_initialized`` 判定导致每个实例都完整初始化，app_layout 注册的 listener 与
        litellm 审计点的 record 落在不同实例上，会话计数/状态栏通知全部失效。
        """
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
            return cls._instance

    @classmethod
    def _reset_singleton(cls) -> None:
        """Testing only. NEVER call in production.

        重置会话计数与 recent 缓冲；保留落盘路径 override（单测在 reset 前后设置）。
        """
        with cls._lock:
            cls._instance = None
            cls._initialized = False
        # 保留 _override_path：单测在 reset 前设置，跨 reset 保持指向测试临时目录

    @classmethod
    def _configure_for_tests(cls, path: str) -> None:
        """单测专用：注入落盘路径（须在 reset 后、首次 record 前调用）。"""
        with cls._lock:
            cls._override_path = path

    def __init__(self) -> None:
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            self._session_sent_count = 0
            self._session_unsent_count = 0
            self._session_unconfirmed_count = 0
            self._recent_records: deque[EgressRecord] = deque(maxlen=_MAX_RECENT)
            self._listeners: list[Callable[[int], None]] = []
            self._state_lock = threading.Lock()  # 保护 session counter + recent deque + listeners
            self._initialized = True

    # ------------------------------------------------------------------
    # 落盘路径
    # ------------------------------------------------------------------

    def _file_path(self) -> str:
        if self._override_path:
            return self._override_path
        return os.path.join(config.USER_DATA_ROOT, "logs", "egress_audit.jsonl")

    def _append_jsonl(self, rec: EgressRecord) -> None:
        """同步单行追加 JSONL（在 IO 线程池执行；单例写锁防交错）。"""
        path = self._file_path()
        line = json.dumps(
            {
                "timestamp": rec.timestamp.isoformat(timespec="seconds"),
                "destination": rec.destination,
                "destination_host": rec.destination_host,
                "category": rec.category,
                "payload_size_bytes": rec.payload_size_bytes,
                "item_count": rec.item_count,
                "status": rec.status,
                "error_category": rec.error_category,
            },
            ensure_ascii=False,
        )
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # 单系统调用 + O_APPEND：保证单行写原子（避免 Windows 文本模式多字节转换交错）
        data = (line + "\n").encode("utf-8")
        with self._write_lock:
            with open(path, "ab") as f:
                f.write(data)

    # ------------------------------------------------------------------
    # 记录
    # ------------------------------------------------------------------

    async def record(
        self,
        *,
        destination: str,
        category: str,
        item_count: int,
        payload_size_bytes: int,
        status: str = "sent",
        destination_host: str | None = None,
        error_category: str | None = None,
    ) -> None:
        """记录一次 LLM 云端外发元数据。审计失败不阻断 AI 主流程。"""
        rec = EgressRecord(
            timestamp=get_now(),
            destination=destination,
            category=category,
            payload_size_bytes=int(payload_size_bytes),
            item_count=int(item_count),
            status=status,
            destination_host=destination_host,
            error_category=error_category,
        )
        # 会话分档计数 + recent 缓冲（内存操作）。只有确认成功才计入「外发次数」；
        # 未出站/未确证单列，避免把失败重试混入成功外发（D8-07/R21）。
        bucket = _bucket_for(has_status=True, status=status, error_category=error_category)
        notified_count: int = 0
        listeners_snapshot: list[Callable[[int], None]] | None = None
        with self._state_lock:
            if bucket == EGRESS_BUCKET_SENT:
                self._session_sent_count += 1
            elif bucket == EGRESS_BUCKET_UNSENT:
                self._session_unsent_count += 1
            else:
                self._session_unconfirmed_count += 1
            notified_count = self._session_sent_count
            self._recent_records.append(rec)
            listeners_snapshot = list(self._listeners) if self._listeners else None

        # 通知会话计数监听（状态栏指示器等），同步轻量回调，异常隔离不破坏审计主流程
        if listeners_snapshot:
            for cb in listeners_snapshot:
                try:
                    cb(notified_count)
                except Exception:
                    logger.debug("[EgressAudit] listener callback failed", exc_info=True)

        from utils.thread_pool import TaskType, ThreadPoolManager

        try:
            # 落盘到唯一事实源（IO 线程池，不阻塞事件循环线程）
            await ThreadPoolManager().run_async(TaskType.IO, self._append_jsonl, rec)
        except asyncio.CancelledError:
            raise  # R2: 必须传播
        except Exception as exc:
            log_classified(
                logger,
                exc,
                "general",
                "[EgressAudit] JSONL append failed (%s): %s",
                exc_info=True,
            )

    # ------------------------------------------------------------------
    # 会话计数（状态栏指示器）
    # ------------------------------------------------------------------

    def get_session_egress_count(self) -> int:
        """本次进程启动以来**确认成功**的外发次数（内存计数，重启归零，不持久）。

        D8-07：failed/cancelled 不再混入本计数（未出站/未确证见 ``get_session_breakdown``）。
        """
        with self._state_lock:
            return self._session_sent_count

    def get_session_breakdown(self) -> EgressSessionBreakdown:
        """本会话外发分档计数（sent / unsent / unconfirmed）。"""
        with self._state_lock:
            return EgressSessionBreakdown(
                sent=self._session_sent_count,
                unsent=self._session_unsent_count,
                unconfirmed=self._session_unconfirmed_count,
            )

    def add_listener(self, callback: Callable[[int], None]) -> Callable[[], None]:
        """订阅会话计数变化，返回退订函数（供状态栏指示器实时刷新）。

        回调在 ``record()`` 调用线程同步触发（UI 事件循环线程），须为轻量操作（如
        递增 Flet Observable 序号），禁止在回调内做同步 IO/CPU 密集操作（R16）。
        回调异常被隔离记录，不影响审计/落盘主流程。
        """
        with self._state_lock:
            self._listeners.append(callback)

        def _unsubscribe() -> None:
            with self._state_lock:
                if callback in self._listeners:
                    self._listeners.remove(callback)

        return _unsubscribe

    # ------------------------------------------------------------------
    # 今日/本月聚合（唯一事实源 = JSONL 文件）
    # ------------------------------------------------------------------

    async def get_aggregates(self) -> EgressScanResult:
        """按目的地聚合今日/本月，并按出站状态分档（D8-07）。

        经 IO 线程池扫 JSONL 文件（唯一事实源），不叠加内存，避免双重计数。
        R16：不在事件循环线程同步扫盘。返回结构携带 ``degraded`` / ``io_error`` /
        ``corrupt_lines``，供 UI 区分「合法零记录」与「读取不完整」（R21）。
        """
        from utils.thread_pool import TaskType, ThreadPoolManager

        return await ThreadPoolManager().run_async(TaskType.IO, self._scan_aggregates)

    def _scan_aggregates(self) -> EgressScanResult:
        """同步扫描 JSONL 文件聚合今日/本月（在 IO 线程池执行）。

        容错契约（D8-07）：
        - 文件不存在（``FileNotFoundError``）= 尚未创建，合法零记录，非降级；
        - 其它 ``OSError``（权限/磁盘/路径为目录）或损坏行 → 显式 ``degraded``，
          保留已解析部分，绝不把读取故障伪装为零外发（R21）；
        - 单行损坏（JSON 语法/半行/非对象/字段非法/非 UTF-8）只跳过该行并计数，
          不中断后续有效行。
        R9：只记录损坏行数与异常类型名，不记录行内容或本地路径。
        """
        today_prefix = get_now().date().isoformat()  # "2026-09-14"
        month_prefix = get_now().strftime("%Y-%m")
        today_acc: dict[str, _AggregateAccumulator] = {}
        month_acc: dict[str, _AggregateAccumulator] = {}
        path = self._file_path()
        corrupt_lines = 0
        io_error = False
        # 需先区分 FileNotFoundError（尚未创建）与其它 OSError（读取故障），
        # 故不在 try 内直接 with；句柄随后仍由 with 关闭。
        try:
            handle = open(path, "rb")  # noqa: SIM115  # 先分流 FileNotFoundError，再由 with 关闭
        except FileNotFoundError:
            return EgressScanResult(today={}, month={})
        except OSError as exc:
            logger.warning("[EgressAudit] aggregation open failed (%s)", type(exc).__name__)
            return EgressScanResult(today={}, month={}, degraded=True, io_error=True)
        try:
            with handle:
                for raw_line in handle:
                    try:
                        line = raw_line.decode("utf-8").strip()
                    except UnicodeDecodeError:
                        # 半行/非 UTF-8 字节：跳过该行，后续行仍可解析
                        corrupt_lines += 1
                        continue
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:  # JSONDecodeError（含半行）是 ValueError 子类
                        corrupt_lines += 1
                        continue
                    if not isinstance(obj, dict):
                        # 合法 JSON 但非对象（[] / null / 数字 / 字符串）→ 损坏行，
                        # 不得触发 AttributeError 使整段聚合清空。
                        corrupt_lines += 1
                        continue
                    ts_str = obj.get("timestamp")
                    dest = obj.get("destination")
                    if not isinstance(ts_str, str) or not isinstance(dest, str) or not ts_str or not dest:
                        corrupt_lines += 1
                        continue
                    try:
                        payload = int(obj.get("payload_size_bytes", 0))
                    except (TypeError, ValueError):
                        corrupt_lines += 1
                        continue
                    bucket = _bucket_for(
                        has_status="status" in obj,
                        status=obj.get("status"),
                        error_category=obj.get("error_category"),
                    )
                    rec_date = ts_str[:10]  # ISO 日期前缀
                    rec_month = ts_str[:7]
                    if rec_date == today_prefix:
                        _accumulate(today_acc, dest, bucket, payload)
                    if rec_month == month_prefix:
                        _accumulate(month_acc, dest, bucket, payload)
        except OSError as exc:
            io_error = True
            logger.warning("[EgressAudit] aggregation read failed (%s)", type(exc).__name__)
        if corrupt_lines:
            logger.warning(
                "[EgressAudit] skipped %d corrupt JSONL line(s) during aggregation",
                corrupt_lines,
            )
        return EgressScanResult(
            today=_freeze_map(today_acc),
            month=_freeze_map(month_acc),
            degraded=io_error or corrupt_lines > 0,
            io_error=io_error,
            corrupt_lines=corrupt_lines,
        )

    def recent(self, limit: int = 20) -> list[dict]:
        """最近 N 条外发记录（内存缓冲，非持久，不回溯历史文件）。"""
        with self._state_lock:
            items = list(self._recent_records)[-limit:]
        return [asdict(r) for r in items]


def _accumulate(
    acc: dict[str, _AggregateAccumulator],
    dest: str,
    bucket: str,
    payload: int,
) -> None:
    """累积器：按目的地取/建分档累积器后累加。"""
    item = acc.get(dest)
    if item is None:
        item = _AggregateAccumulator()
        acc[dest] = item
    item.add(bucket, payload)
