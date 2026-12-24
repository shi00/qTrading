import asyncio
import datetime
import functools
import hashlib
import html
import inspect
import logging
import math
import re
import threading
import typing
from collections import OrderedDict

from utils.config_handler import ConfigHandler
from utils.config_models import NEWS_CATEGORY_MAP
from utils.error_classifier import classify_error, classify_severity
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.loop_local import del_loop_local, get_loop_local
from utils.sanitizers import DataSanitizer
from utils.singleton_registry import register_singleton
from utils.thread_pool import TaskType, ThreadPoolManager
from utils.time_utils import get_now, to_utc_for_db
from data.cache.cache_manager import CacheManager
from data.persistence.daos.base_dao import EngineDisposedError
from services.ai_service import AIService
from services.news_sentiment_scorer import NewsSentimentScorer

logger = logging.getLogger(__name__)


# B15: 超时/间隔魔数提为命名常量（报告不建议新建全局 timeout 模块，故定义于本模块顶部）。
_QUEUE_PUT_TIMEOUT_S = 1.0  # 队列满时快速失败，避免阻塞订阅回调
_QUEUE_GET_TIMEOUT_S = 1.0  # 队列空时轮询间隔，避免忙等
_QUEUE_DRAIN_DEFAULT_S = 3.0  # stop_async 默认 drain 超时（默认参数值）
_PROCESSING_SLEEP_S = 5.0  # 处理循环异常后休眠间隔，避免紧密错误循环
_FETCH_RESULT_TIMEOUT_S = 5.0  # 单次异步监听器结果等待上限
_HOT_CONCEPT_TAG_TIMEOUT_S = 3.0  # 热概念打标监听器等待上限
# D07-07：监听器连续失败（异常或超时）达到该次数即驱逐。超时同样计数——慢监听器
# 若只记 warning 不计数，会永久驻留并让每次通知都等满超时，拖慢整条通知链。
_LISTENER_MAX_CONSECUTIVE_FAILURES: typing.Final[int] = 3
# M14-F1：轮询间隔失真回退默认值。写侧 KV 直写路径（save_config）绕过
# AppConfig 的 ge=10 与 app_prefs 的 max(10) 钳制，0/负数会使 _poll_loop 的
# asyncio.sleep 立即返回形成紧密循环（外部 API 请求风暴 + CPU 空转），非数值
# 或超出 float 范围的超大整数则抛 TypeError/OverflowError 使轮询协程静默死亡
# （fire-and-forget 无重启）。消费侧统一归一化。
_NEWS_POLL_INTERVAL_DEFAULT_S: typing.Final[float] = 60.0

# UIR-F04-001：常规轮询与初始同步共用同一有界窗口。只取最新 1 条会把两次轮询
# 之间的其它消息永久跳过（水位越过未处理项），因此按有界批次消费水位之后的全部消息。
_NEWS_FETCH_BATCH_LIMIT: typing.Final[int] = 20

# D5-02：本批最旧有效条目仍晚于旧水位（窗口打满）时，向历史方向补拉的最大页数。
# 受控上限防外部源雪崩；补拉未与旧水位衔接（达上限/上游不支持翻页/失败）时
# 水位不得推进（否则缺口被永久跳过，R22 要求水位只增不减、不得越缺口）。
_NEWS_BACKFILL_MAX_PAGES: typing.Final[int] = 3

# D07-01：补拉连续 N 轮仍无法与旧水位衔接时，把缺口判为「不可恢复」：先按 R21 记录
# 缺口区间并暴露给 UI / 情绪指数，再按 R22 单调推进水位解除死锁。若不推进，一旦落后
# 条数超过 _NEWS_BACKFILL_MAX_PAGES*fetch_limit（休眠/断网后恢复），_last_news_time
# 会永久冻结且每轮固定重试补拉，UI 永久处于截断态。
_NEWS_GAP_FORCE_ADVANCE_POLLS: typing.Final[int] = 3

# D07-01：不可恢复缺口区间仅保留最近 N 条（暴露给下游，防无界增长）。
_NEWS_UNRECOVERABLE_GAP_KEEP: typing.Final[int] = 5

# N3-5：打分器中文 label → market_news.sentiment 入库 code（NewsRow._coerce_sentiment /
# news_feed._sentiment_style 按该取值契约着色）。label 未知按缺失处理（None，R21 不伪装）。
_SENTIMENT_LABEL_TO_CODE = {"利好": "Positive", "中性": "Neutral", "利空": "Negative"}

# N3-6：LLM sentiment 入库白名单（严格大小写，与取值契约一致）。
_LLM_SENTIMENT_CODES = ("Positive", "Neutral", "Negative")

# S4（s4_plan §2.3）：新链 analysis_metadata schema 版本（结构变更时递增）。
_ANALYSIS_METADATA_SCHEMA_VERSION: typing.Final[int] = 1


class _Unset:
    """``_generate_tags`` ai_result 参数哨兵：区分「尚未调用」（不传）与「已调用无结果」（显式 None）。"""


_AI_RESULT_UNSET: typing.Final[_Unset] = _Unset()

# D5-07：标签持久化格式与分类码词表（语言无关，与 news_classifier 的
# NEWS_CATEGORY_MAP L1/L2 码对齐）。服务层只落库 ``<emoji>|<code>``，
# 由 UI 渲染层按当前 locale 翻译（禁止在本层调用 I18n.get 产生持久化文本）。
_NEWS_TAG_SEPARATOR: typing.Final[str] = "|"
_NEWS_TAG_RULE_PREFIX: typing.Final[str] = "rule:"
_L2_TO_L1: typing.Final[dict[str, str]] = {
    l2_code: l1_code for l1_code, l2_codes in NEWS_CATEGORY_MAP.items() for l2_code in l2_codes
}

# 关键词规则回退：命中即产出带 ``rule:`` 前缀的语言无关分类码（明确回退标识）。
# 分类码与 AI 路径同形（``L1.L2``，取自 NEWS_CATEGORY_MAP），UI 渲染为对应 locale 文案。
_NEWS_RULE_TAGS: typing.Final[tuple[tuple[tuple[str, ...], str, str], ...]] = (
    (("央行", "证监会", "国务院", "财政部", "政策", "立案", "违规"), "finance.macro_policy", "🏛️"),
    (("美联储", "欧佩克", "纳斯达克", "汇率", "外盘", "美元"), "macro_economy.intl_macro", "🌍"),
    (("GDP", "CPI", "PPI", "PMI", "社融", "通胀"), "macro_economy.macro_data", "📈"),
)


def _coerce_ai_category_code(ai_result: dict | None) -> str | None:
    """D5-07：从 classify_news 结果提取语言无关分类码（纯函数）。

    与 :func:`_coerce_llm_sentiment` 同一守卫范式：``error`` 键或
    ``category`` 缺失/空/``unknown`` 一律视为分类未完成（旧链与新链失败出口
    返回非空字典，不能按真值判成功）。成功时优先使用原始 ``category_L1`` /
    ``category_L2`` 码（``_parse_news_result`` 只改写 ``category`` 展示文本，
    不改写码），并复用 classifier 的错位纠正/L2 反推语义。无合法码返回 ``None``。
    """
    if not isinstance(ai_result, dict) or not ai_result:
        return None
    if "error" in ai_result:
        return None
    category = ai_result.get("category")
    if not isinstance(category, str) or not category.strip() or category.strip().lower() == "unknown":
        return None

    l1_code = str(ai_result.get("category_L1") or "").strip().lower()
    l2_code = str(ai_result.get("category_L2") or "").strip().lower()
    is_valid_l1 = l1_code in NEWS_CATEGORY_MAP
    is_valid_l2 = l2_code in _L2_TO_L1
    # 错位纠正：AI 把 L2 放到 L1 位置（与 news_classifier._parse_news_result 对齐）
    if l1_code and l1_code in _L2_TO_L1 and not is_valid_l1:
        if not l2_code:
            l2_code = l1_code
        l1_code = _L2_TO_L1[l1_code]
        is_valid_l1 = True
        is_valid_l2 = l2_code in _L2_TO_L1
    # L2 推导 L1：L1 彻底错乱但 L2 合法
    if is_valid_l2 and not is_valid_l1:
        l1_code = _L2_TO_L1[l2_code]
        is_valid_l1 = True
    if not is_valid_l1:
        fallback = category.strip().lower()
        if fallback in NEWS_CATEGORY_MAP:
            l1_code, l2_code = fallback, ""
        elif fallback in _L2_TO_L1:
            l1_code, l2_code = _L2_TO_L1[fallback], fallback
        else:
            return None
    if not l2_code:
        return l1_code
    if l2_code not in NEWS_CATEGORY_MAP.get(l1_code, ()):
        l2_code = ""
    return f"{l1_code}.{l2_code}" if l2_code else l1_code


def _coerce_ai_emoji(ai_result: dict) -> str:
    """提取 AI 返回的裸 emoji；缺失/非法/含分隔符时回退默认图标。"""
    emoji = ai_result.get("emoji")
    if isinstance(emoji, str):
        cleaned = emoji.strip()
        if cleaned and _NEWS_TAG_SEPARATOR not in cleaned and "," not in cleaned:
            return cleaned
    return "📰"


def _build_persisted_tag(emoji: str, category_code: str, *, rule_fallback: bool = False) -> str:
    """构造语言无关的持久化标签：``<emoji>|<code>``（规则回退加 ``rule:`` 前缀）。"""
    prefix = _NEWS_TAG_RULE_PREFIX if rule_fallback else ""
    return f"{emoji}{_NEWS_TAG_SEPARATOR}{prefix}{category_code}"


def _coerce_llm_sentiment(ai_result: dict | None) -> str | None:
    """N3-6：从 classify_news 结果提取可入库的 sentiment code（纯函数）。

    提案 §9.3：classify_news 全供应商失败路径返回 ``{"category": "unknown",
    "sentiment": "neutral", "error": ...}``（小写 neutral）——存量 _parse_news_result
    把该值回填为合法中性属伪装（R21），本新增路径不得沿用。故白名单严格大小写：
    仅接受 ``Positive`` / ``Neutral`` / ``Negative``；失败标记（error 键 /
    category=="unknown"）、空结果、未知取值一律归 ``None``（缺失不伪装）。
    """
    if not ai_result:
        return None
    if "error" in ai_result:
        return None
    if ai_result.get("category") == "unknown":
        return None
    label = ai_result.get("sentiment")
    return label if label in _LLM_SENTIMENT_CODES else None


def _is_scenario_chain_result(ai_result: object) -> typing.TypeIs[dict]:
    """S4 新链判定（s4_plan §2.2）：classify_news 返回含程序状态 execution_metadata
    即统一场景链结果（NewsClassifier 新链分支专属键）；否则为旧链结果 → False。"""
    return isinstance(ai_result, dict) and isinstance(ai_result.get("execution_metadata"), dict)


def _build_analysis_metadata(content: str, ai_result: dict, exec_meta: dict) -> dict:
    """S4（s4_plan §2.3）：新链 analysis_metadata 构造（程序状态，模型输出不可覆写）。

    - ``sentiment_applied`` 仅当情绪为校验成功白名单 code（R21：缺失/失败不伪装，
      旧成功情绪组由 save_market_news 条件分支整组保留）；
    - 输入摘要与 save_market_news 旧链 content_hash 同口径（sha256 全文 hex）；
    - 只存程序状态摘要，不存 prompt / 完整响应。
    """
    sentiment = ai_result.get("sentiment")
    applied = sentiment in _LLM_SENTIMENT_CODES
    topic_failed = bool(ai_result.get("error")) or ai_result.get("category") == "unknown"
    # to_utc_for_db 可空返回（传 None 时）；get_now() 非 None，防御性归 None 不伪装时间戳。
    analyzed_at = to_utc_for_db(get_now())
    metadata: dict = {
        "schema_version": _ANALYSIS_METADATA_SCHEMA_VERSION,
        "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "content_length": len(content),
        "analyzed_at": analyzed_at.isoformat() if analyzed_at else None,
        "invocation_id": exec_meta.get("invocation_id"),
        "route_revision": exec_meta.get("route_revision"),
        "connection_id": exec_meta.get("connection_id"),
        "connection_revision": exec_meta.get("connection_revision"),
        "actual_model": exec_meta.get("actual_model"),
        "usage_status": exec_meta.get("usage_status"),
        "sentiment_applied": applied,
        "sentiment_status": ai_result.get("sentiment_status") or ("success" if applied else "unavailable"),
        "sentiment_source": ai_result.get("sentiment_source"),
        "topic_status": "failed" if topic_failed else "succeeded",
    }
    error_text = ai_result.get("error")
    if error_text:
        metadata["error"] = error_text
    return metadata


def _has_usable_publish_time(item: dict) -> bool:
    """NI-F01：发布时间是否可用于新闻身份 / 水位（缺失或非法一律 False）。

    ``get_latest_global_news`` 契约时间参与 ``(content_hash, publish_time)`` 唯一键与
    时间水位（各源适配器负责输出可比较的时间文本）。缺失/不可解析时不得以当前时间
    兜底（否则同一正文每轮生成新身份，重复落库、入队与告警）。
    """
    raw = item.get("time")
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        datetime.datetime.fromisoformat(raw.strip())
    except ValueError:
        return False
    return True


def _normalize_news_content(content: typing.Any) -> str:
    """新闻正文归一化（去除 URL、折叠连续空白、HTML 实体解码，幂等且覆盖全部实体）。

    ``None`` 视同空串（外部源可能给出 ``content=None``）。归一化后为空（如纯链接新闻）
    回退到仅 strip 的原文，避免把所有空正文折叠成同一身份。
    """
    raw = "" if content is None else str(content)
    normalized = re.sub(r"\s+", " ", re.sub(r"https?://\S+", "", raw.strip()))
    normalized = html.unescape(normalized)
    return normalized or raw.strip()


def _news_content_hash(item: dict) -> str:
    """新闻稳定身份 hash：``(publish_time, 归一化正文)`` 的 sha256（跨轮次去重）。

    归一化见 :func:`_normalize_news_content`。
    D5-02：补拉页与首屏页共用同一身份，重叠条目去重后不重复落库/入队/告警。
    D07-01：该身份同时含时间，主源（CLS）与补拉源（新浪 7x24）对同一事件的时间/文本
    口径不同时无法命中，跨源同文异时的去重另经 :func:`_normalize_news_content` 的
    正文键兜底（见 ``_backfill_news_window``）。
    """
    time_str = item.get("time", "")
    content = _normalize_news_content(item.get("content"))
    return hashlib.sha256(f"{time_str}_{content}".encode()).hexdigest()


def _select_backfill_items(
    page_items: list[dict],
    seen: set[str],
    seen_contents: set[str],
) -> tuple[list[dict], int]:
    """D07-01：从补拉页挑出可合并的新条目（身份 hash + 跨源归一化正文双重去重）。

    命中项即时写回 ``seen`` / ``seen_contents``，供后续补拉页继续去重。
    返回 ``(新条目, 被判为跨源重复的条数)``。
    """
    fresh_items: list[dict] = []
    cross_source_duplicates = 0
    for item in page_items:
        if not isinstance(item, dict) or not _has_usable_publish_time(item):
            continue
        item_hash = _news_content_hash(item)
        if item_hash in seen:
            continue
        content_key = _normalize_news_content(item.get("content"))
        if content_key and content_key in seen_contents:
            # D07-01：跨源同文异时（补拉页由另一 feed 提供）→ 同一事件，丢弃。
            cross_source_duplicates += 1
            continue
        seen.add(item_hash)
        if content_key:
            seen_contents.add(content_key)
        fresh_items.append(item)
    return fresh_items, cross_source_duplicates


class NewsUpdateType:
    NEW_ITEM = "new_item"
    TAG_UPDATE = "tag_update"
    INITIAL = "initial"
    # D5-02：窗口覆盖状态变化（数据为 :meth:`NewsSubscriptionService.get_news_window_status`
    # 快照）。UI / 情绪指数服务据此把「截断缺口」呈现为已知不可信，不得当作完整覆盖（R21）。
    WINDOW_COVERAGE = "window_coverage"


@register_singleton
class NewsSubscriptionService:
    """
    Background service to poll real-time news.
    """

    _instance = None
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
            inst = cls._instance
            cls._instance = None
            cls._initialized = False
        del_loop_local("news_processing_queue")
        del_loop_local("news_queue_put_lock")
        if inst is not None:
            inst._listeners.clear()
            inst._alert_listeners.clear()
            # M9-001: 用 setattr 替代 .clear()，兼容测试用 __new__ 绕过 __init__ 时属性未初始化场景
            inst._listener_errors = {}
            inst._custom_queue = None
            inst._queue_active = False
            inst._news_window_truncated = None
            inst._news_window_oldest_covered = None
            inst._news_window_missing_before = None
            inst._unlinked_gap_polls = 0
            inst._news_window_unrecoverable_gaps = []

    @classmethod
    def _atexit_cleanup(cls):
        """Cleanup background tasks on process exit."""
        if cls._instance is None:
            return
        if not hasattr(cls._instance, "_background_tasks"):
            return
        tasks = cls._instance._background_tasks
        if not isinstance(tasks, set):
            return
        for task in list(tasks):
            if not task.done():
                task.cancel()

    def __init__(self):
        # CON-01: double-checked locking。__new__ 持锁创建实例，但 __init__ 在锁外执行会
        # 导致并发首次访问时两线程都见 _initialized=False 而重复初始化（CacheManager/
        # AIService 被重复构造）。初始化整体移入锁内并二次检查，保证恰好执行一次。
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            self.cache = CacheManager()
            self.ai_client = AIService()
            self._running = False
            self._last_news_time = None
            self._last_news_content = None

            # D5-02：最近一次轮询的窗口覆盖状态（R21）。
            # None = 尚未轮询 / 已停止（未知，不得当作完整覆盖）；
            # False = 已确认与旧水位衔接；True = 存在无法补拉的截断缺口。
            self._news_window_truncated: bool | None = None
            self._news_window_oldest_covered: str | None = None
            self._news_window_missing_before: str | None = None
            # D07-01：连续「缺口未衔接」轮次计数（用于判定缺口不可恢复）与已判定的
            # 不可恢复缺口区间（R21：已知不可信信号不得因水位推进而丢失）。
            self._unlinked_gap_polls: int = 0
            self._news_window_unrecoverable_gaps: list[dict[str, str]] = []

            # CON-07: loop-local Queue state
            self._custom_queue: asyncio.Queue | None = None
            self._queue_active: bool = False

            # Strong references to prevent GC from killing background tasks
            self._background_tasks = set()

            # Observer Pattern: List of callbacks
            # Format: set of callables
            self._listeners = set()
            self._alert_listeners = set()  # Special listeners for popups (controlled by config)
            self._listener_errors: dict = {}  # M9-001: 显式初始化，消除延迟创建异味

            # M-SVC-04：poll 任务显式引用（stop() 快照旧会话任务以供延迟清理回收，
            # 防止 stop() → start() 序列中旧 poll_loop 因 _running 复位失效而复活）
            self._current_fetch_task = None
            self._processing_task = None
            self._poll_task = None

            # P2-R4: Content hash dedup (LRU-style) to catch duplicates across restarts
            self._seen_hashes: OrderedDict[str, None] = OrderedDict()
            self._MAX_SEEN = 200

            self._initialized = True

    def add_listener(self, callback: typing.Callable | None, is_alert: typing.Any = False):
        """
        Add a listener for news updates.
        Args:
            callback: Callable to be executed on update.
            Signature: () for normal, (msg) for alert.
            is_alert: If True, this is an alert listener (e.g. snackbar)
        """
        # D07-07：拒绝 None。set.add(None) 会让 _notify_listeners 每次通知都在
        # inspect.signature(None) 处抛 TypeError，连续 3 次才被驱逐——期间每条
        # 新闻都白付一次通知开销与错误日志。入口即拒绝，不留污染状态。
        if callback is None:
            logger.warning("[NewsService] Ignored add_listener(None): callback must be callable")
            return
        if is_alert:
            self._alert_listeners.add(callback)
            logger.debug("[NewsService] Added alert listener: %s", callback)
        else:
            self._listeners.add(callback)
            logger.info("[NewsService] Added news listener: %s", callback)

    def remove_listener(self, callback: typing.Callable | None, is_alert: typing.Any = False):
        """Remove a listener."""
        if is_alert:
            self._alert_listeners.discard(callback)
        else:
            try:
                self._listeners.remove(callback)
                logger.info("[NewsService] Removed news listener: %s", callback)
            except KeyError:
                pass

    @staticmethod
    def _queue_factory() -> asyncio.Queue:
        return asyncio.Queue(maxsize=500)

    def get_news_window_status(self) -> dict[str, object]:
        """D5-02/R21：最近一次轮询的全球快讯窗口覆盖状态（供 UI / 情绪指数服务读取）。

        - ``window_truncated``：None = 尚未轮询或服务已停止（未知，不得当作完整覆盖）；
          False = 最近一次轮询已与旧水位衔接；True = 存在无法补拉的截断缺口；
        - ``oldest_covered`` / ``missing_before``：缺口上沿（本批最旧已覆盖条目时间）
          与下沿（旧水位），仅 True 时有值；CST 文本，与 market_news 水位同口径。
        - ``unrecoverable_gaps``（D07-01）：连续 ``_NEWS_GAP_FORCE_ADVANCE_POLLS`` 轮补拉
          仍无法衔接、已按 R22 越过并推进水位的缺口区间（最近 ``_NEWS_UNRECOVERABLE_GAP_KEEP``
          条，``missing_before`` / ``oldest_covered`` / ``detected_at``）。该区间内的消息
          从未被拉取，水位已越过它们——下游必须把该区间视为「已知缺失」而非「无事件」。
        """
        return {
            "window_truncated": self._news_window_truncated,
            "watermark": self._last_news_time,
            "oldest_covered": self._news_window_oldest_covered,
            "missing_before": self._news_window_missing_before,
            "unrecoverable_gaps": [dict(gap) for gap in self._news_window_unrecoverable_gaps],
        }

    @property
    def processing_queue(self) -> asyncio.Queue | None:
        """CON-07: loop-local Queue property.

        Dynamically resolves from get_loop_local() when active, preventing
        cross-loop reuse when the singleton is accessed across different event loops.
        Supports explicit assignment (e.g. in tests) via setter.
        """
        if self._custom_queue is not None:
            return self._custom_queue
        if not self._queue_active:
            return None
        return get_loop_local("news_processing_queue", self._queue_factory)

    @processing_queue.setter
    def processing_queue(self, queue: asyncio.Queue | None) -> None:
        self._custom_queue = queue
        self._queue_active = queue is not None

    async def _safe_queue_put(self, item: dict):
        """
        Safely put item to processing_queue with timeout and overflow handling.
        S1-2 fix: Prevent unbounded queue growth.
        """
        if self.processing_queue is None:
            return
        try:
            await asyncio.wait_for(self.processing_queue.put(item), timeout=_QUEUE_PUT_TIMEOUT_S)
        except TimeoutError:
            # Serialize drop-then-put to avoid race window between multiple producers.
            def _lock_factory():
                return asyncio.Lock()

            lock = get_loop_local("news_queue_put_lock", _lock_factory)

            async with lock:
                if self.processing_queue.full():
                    try:
                        self.processing_queue.get_nowait()
                        # UIR-F21-001：被丢弃的条目已出队，必须配对 task_done，
                        # 否则 unfinished_tasks 残留使 stop_async 的 join 永挂。
                        self.processing_queue.task_done()
                        logger.warning("[NewsService] Queue full, dropped oldest item")
                    except asyncio.QueueEmpty:
                        pass
                try:
                    self.processing_queue.put_nowait(item)
                except asyncio.QueueFull:
                    logger.warning("[NewsService] Queue still full after drop, skipping item")

    async def stop_async(self, drain_timeout: float = _QUEUE_DRAIN_DEFAULT_S):
        """Stop service gracefully: stop production, drain with live consumer, then stop consumer.

        UIR-F21-001：顺序必须是「停止生产 → 由仍在运行的 consumer 排空积压 → 停止
        consumer」。若先置 ``_running=False`` 而 consumer 的退出条件只看 ``_running``，
        consumer 会在积压尚未处理时先退出，随后 ``join()`` 永远等不到 ``task_done``，
        停机悬挂或只能等到超时。
        """
        # 1. 先停止生产：置 _running=False 使轮询循环不再创建新的 fetch 任务，
        #    并取消/等待轮询协程与进行中的 fetch，确保不再有新条目入队。
        #    轮询协程必须显式取消：它仅在 sleep 结束后才复查 _running，若 stop_async
        #    后立即 start()，旧 _poll_loop 会看到 _running 重新为 True 而复活，
        #    与新会话并发形成双轮询（重复抓取/重复入队/重复 AI 打分）。
        self._running = False

        # getattr 兼容测试用 object.__new__ 绕过 __init__ 的裸实例（属性未初始化）。
        poll_task = getattr(self, "_poll_task", None)
        self._poll_task = None
        if poll_task is not None:
            await self._cancel_and_wait(poll_task, drain_timeout)

        if self._current_fetch_task and not self._current_fetch_task.done():
            self._current_fetch_task.cancel()
            try:
                await asyncio.wait_for(self._current_fetch_task, timeout=drain_timeout)
            except asyncio.CancelledError:
                # R2: stop_async 被外部取消时必须传播；_task 被主动取消时吞没合理
                current = asyncio.current_task()
                if current is not None and current.cancelling() > 0:
                    raise
            except TimeoutError:
                pass
            self._current_fetch_task = None

        # 2. _processing_loop 以「_running 或队列非空」为退出条件，故 consumer 会继续
        #    消费已入队的剩余积压，直到排空才退出。
        # 3. 积压排空（consumer 仍在运行）
        if self.processing_queue is not None:
            try:
                await asyncio.wait_for(self.processing_queue.join(), timeout=drain_timeout)
            except TimeoutError:
                qsize = self.processing_queue.qsize()
                logger.warning("[NewsService] stop_async drain timeout, remaining queue size=%s", qsize)

        if self._processing_task:
            if not self._processing_task.done():
                self._processing_task.cancel()
                try:
                    await asyncio.wait_for(self._processing_task, timeout=drain_timeout)
                except asyncio.CancelledError:
                    # R2: stop_async 被外部取消时必须传播；_task 被主动取消时吞没合理
                    current = asyncio.current_task()
                    if current is not None and current.cancelling() > 0:
                        raise
                except TimeoutError:
                    pass
            self._processing_task = None

        # 清理状态，确保下次 start() 时能正确执行首次同步
        self._last_news_time = None
        self._last_news_content = None
        self._queue_active = False
        self._custom_queue = None
        self._news_window_truncated = None
        self._news_window_oldest_covered = None
        self._news_window_missing_before = None
        self._unlinked_gap_polls = 0
        self._news_window_unrecoverable_gaps = []

        # D06-04/R11：解绑 loop-local 队列与写锁。drain 超时后旧队列可能残留
        # unfinished_tasks，若不复用隔离，下次 start() 会拿到同一脏队列并使后续
        # stop_async() 的 join() 等不到 task_done。
        del_loop_local("news_processing_queue")
        del_loop_local("news_queue_put_lock")

        logger.info("[NewsService] Stopped news polling service (async graceful)")

    async def _cancel_and_wait(self, task: typing.Any, timeout: float) -> None:
        """取消任务并限时等待其退出。

        仅当本协程被外部取消时传播 CancelledError（R2）；任务自身的主动取消
        合理吞没（与 :meth:`stop_async` 的既有语义一致）。
        """
        if task.done():
            return
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except asyncio.CancelledError:
            # R2: 延迟清理被外部取消时必须传播；task 被主动取消时吞没合理
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
        except TimeoutError:
            pass

    async def _finalize_stop(
        self,
        poll_task: asyncio.Task | None,
        fetch_task: asyncio.Task | None,
        processing_task: asyncio.Task | None,
        queue: asyncio.Queue | None,
        drain_timeout: float = _QUEUE_DRAIN_DEFAULT_S,
    ) -> None:
        """stop() 的延迟清理协程：仅处理快照传入的旧会话状态，不重读实例属性。

        M-SVC-04 竞态修复：stop() 为 fire-and-forget（同步返回后调度本协程）。
        若延迟清理恢复执行时重读 ``self._processing_task`` / ``self._running``
        等实例属性，``stop()`` 后立即 ``start()`` 的合法序列会被误杀——取消新
        会话任务、复位 ``_running`` 与水位线，后台任务全灭。故本协程只操作入参
        快照；实例状态复位仅在无新会话运行（``not self._running``）时执行。

        EX-0017 豁免语义不变：本协程仍是应用服务层轮询的优雅停止路径（drain
        队列 + 限时等待），不涉及 disposed 引擎上的数据库操作（R5）。
        """
        if poll_task is not None:
            await self._cancel_and_wait(poll_task, drain_timeout)
        if fetch_task is not None:
            await self._cancel_and_wait(fetch_task, drain_timeout)
        if queue is not None:
            try:
                await asyncio.wait_for(queue.join(), timeout=drain_timeout)
            except TimeoutError:
                logger.warning("[NewsService] stop_async drain timeout, remaining queue size=%s", queue.qsize())
        if processing_task is not None:
            await self._cancel_and_wait(processing_task, drain_timeout)
        # 状态复位仅在无新会话运行时执行，防止复位 stop() → start() 序列中新
        # 会话的首次同步水位线（R22：水位线不因延迟清理倒退）
        if not self._running:
            self._last_news_time = None
            self._last_news_content = None
            self._queue_active = False
            self._custom_queue = None
            self._news_window_truncated = None
            self._news_window_oldest_covered = None
            self._news_window_missing_before = None
            self._unlinked_gap_polls = 0
            self._news_window_unrecoverable_gaps = []

    async def start(self):
        """
        Start the subscription service.

        Must be called within a running event loop (e.g. from async context).
        """
        if self._running:
            return

        self._running = True

        # CON-07: 激活 loop-local Queue property，动态绑定当前事件循环
        self._queue_active = True
        self._custom_queue = None

        poll_task = asyncio.create_task(self._poll_loop())
        self._poll_task = poll_task
        self._background_tasks.add(poll_task)
        poll_task.add_done_callback(self._background_tasks.discard)

        self._processing_task = asyncio.create_task(self._processing_loop())
        self._background_tasks.add(self._processing_task)
        self._processing_task.add_done_callback(self._background_tasks.discard)

        logger.info("[NewsService] Started news polling service [STARTED]")

    def stop(self):
        """Stop the news subscription service.

        Schedules the delayed finalize coroutine and returns immediately. The
        scheduled task is tracked in _background_tasks to prevent GC.

        Note: For guaranteed cleanup (e.g. during shutdown), use
        ``await stop_async()`` instead.

        M-SVC-04 竞态修复：本方法在同步段快照当前会话的全部异步状态（poll /
        fetch / processing 任务与队列）并立即让出实例引用，延迟清理协程
        (:meth:`_finalize_stop`) 只操作快照、不重读实例属性——否则 ``stop()``
        后立即 ``start()`` 的合法序列会被延迟清理误杀（取消新会话任务、复位
        ``_running``，后台任务全灭）。

        D07-07：poll 任务与 fetch 任务一样在同步段立即取消（不等延迟清理），
        否则 stop() → start() 序列中旧 poll 协程会因 ``_running`` 复原而复活，
        与新会话形成双轮询。
        """
        if not self._running:
            return
        self._running = False

        # 快照旧会话异步状态并让出实例引用（此后 start() 可安全重建新会话）
        poll_task = self._poll_task
        fetch_task = self._current_fetch_task
        processing_task = self._processing_task
        queue = self.processing_queue
        self._poll_task = None
        self._current_fetch_task = None
        self._processing_task = None

        # D06-04/R11：快照后立即解绑 loop-local 队列与写锁。延迟清理只持有旧
        # queue 快照（旧 _processing_loop 也在启动时快照了队列），故解绑不破坏
        # 其 drain 隔离语义；stop() → start() 时 start() 经 get_loop_local 获得
        # 全新队列，避免新旧 _processing_loop 并发消费同一队列。
        del_loop_local("news_processing_queue")
        del_loop_local("news_queue_put_lock")

        # fetch 立即取消（止损）；其余交给延迟清理
        if fetch_task is not None and not fetch_task.done():
            fetch_task.cancel()

        # D07-07 双轮询竞态修复：poll 协程仅在 ``asyncio.sleep`` 结束后才复查
        # ``_running``。若只把它交给延迟清理，``stop()`` 后紧接 ``start()``
        # （``_running`` 重新为 True）时旧 poll 协程会复活并与新会话并发轮询
        # （重复抓取/重复入队/重复 AI 计费）。故同步段立即取消；延迟清理仍持
        # 快照等待其退出（drain 语义不变），且只操作快照，不误杀 stop() →
        # start() 的新会话任务（M-SVC-04）。
        if poll_task is not None and not poll_task.done():
            poll_task.cancel()

        try:
            loop = asyncio.get_running_loop()
            if loop.is_running():
                task = loop.create_task(self._finalize_stop(poll_task, fetch_task, processing_task, queue))
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
                logger.debug("[NewsService] stop() scheduled delayed finalize for graceful drain")
        except RuntimeError:
            # 无运行事件循环（同步上下文）：无延迟清理可调度，就地取消处理任务
            if processing_task is not None and not processing_task.done():
                processing_task.cancel()
            self._last_news_time = None
            self._last_news_content = None

        logger.info("[NewsService] Stopped news polling service")

    @log_async_operation(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
    async def _poll_loop(self):
        """Main polling loop"""

        while self._running:
            # Read config dynamically（M14-F1：失真配置归一化——非数值/NaN/±Inf/≤0
            # 回退默认，防紧密循环风暴、sleep 永不唤醒致轮询停滞与 TypeError/
            # OverflowError（超大整数）致轮询协程静默死亡）
            raw_interval = ConfigHandler.get_config("news_poll_interval", 60)
            try:
                base_interval = float(raw_interval)  # type: ignore[arg-type]
            except (TypeError, ValueError, OverflowError):
                base_interval = _NEWS_POLL_INTERVAL_DEFAULT_S
            if not math.isfinite(base_interval) or base_interval <= 0:
                base_interval = _NEWS_POLL_INTERVAL_DEFAULT_S

            # 上一次 fetch 未结束则跳过本轮：抓取耗时可能超过轮询间隔（间隔下限 10s，
            # 而抓取含 CLS 5s 超时 + 新浪回退 + 逐条告警监听 3s 上限），并发重入
            # _fetch_and_notify 会重复落库/重复入队/重复 AI 计费。
            if self._current_fetch_task is None or self._current_fetch_task.done():
                # Fire and forget but track for cleanup and GC prevention.
                self._current_fetch_task = asyncio.create_task(self._safe_fetch_task())
                self._background_tasks.add(self._current_fetch_task)
                self._current_fetch_task.add_done_callback(self._background_tasks.discard)
            else:
                logger.debug("[NewsService] Previous fetch still running; skip this poll tick.")

            # Simple error handling for the loop itself (unlikely to fail here)
            try:
                await asyncio.sleep(base_interval)
            except asyncio.CancelledError:
                raise

    @log_async_operation(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
    async def _safe_fetch_task(self):
        """Wrapper to handle errors within the independent task"""
        if not self._running:
            return

        try:
            await self._fetch_and_notify()
        except EngineDisposedError:
            logger.warning("[NewsService] Engine disposed during fetch, stopping.")
            self._running = False
        except Exception as e:
            error_info = classify_error(e, context="general")
            severity = classify_severity(e)
            if severity == "system":
                logger.error(
                    "[NewsService] System-level error in background fetch task: %s",
                    DataSanitizer.sanitize_error(e),
                    exc_info=True,
                )
                raise
            logger.error(
                "[NewsService] Error in background fetch task (code=%s): %s",
                error_info["code"],
                DataSanitizer.sanitize_error(e),
            )
            logger.debug("[NewsService] Error in background fetch task traceback:", exc_info=True)
            # Optional: Implement retry logic here if needed, but for periodic polling,
            # just failing and waiting for next interval is often cleaner.

    async def _classify_news_safe(self, content: str) -> dict | None:
        """N3-6：classify_news 安全包装（从 _generate_tags 提取，tags/sentiment 共用单次调用）。

        异常语义与原 _generate_tags 内联处理完全一致（Q1 语义不漂移）：
        system 级异常记 error 后 raise（向 _processing_loop 传播）；其余异常记
        warning 后返回 ``None``（调用方走规则回退）。``CancelledError`` 为
        BaseException 子类，不被 ``except Exception`` 捕获，天然向上传播（R2）。
        """
        try:
            return await self.ai_client.classify_news(content)
        except Exception as e:
            error_info = classify_error(e, context="general")
            severity = classify_severity(e)
            if severity == "system":
                logger.error(
                    "[NewsService] System-level error in AI Tagging: %s",
                    DataSanitizer.sanitize_error(e),
                    exc_info=True,
                )
                raise
            logger.warning(
                "[NewsService] AI Tagging failed (code=%s): %s",
                error_info["code"],
                DataSanitizer.sanitize_error(e),
            )
            return None

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE)
    async def _generate_tags(self, content: typing.Any, ai_result: dict | _Unset | None = _AI_RESULT_UNSET):
        """Generate tags for news content using AI or Rule-based fallback.

        N3-6：``ai_result`` 非 None 时复用调用方已获取的 classify_news 结果
        （_processing_loop 单次调用，tags 与 sentiment 降级回退共用）。

        S4（s4_plan §2.2）：入参三态区分「尚未调用」与「已调用无结果」——
        不传（哨兵）→ 内部单次调用 classify_news；显式 ``None`` → 已调用无
        结果，直接规则回退（规则 tags 不是模型成功证据，不重复请求）。

        D5-07：分类失败字典（``error`` 键 / ``category`` 缺失或 ``unknown``）不得按
        真值判成功；本方法只产出语言无关标签 ``<emoji>|<code>``（规则回退加
        ``rule:`` 前缀），由 UI 按 locale 渲染。规则均未命中返回空串（R21：不落
        伪标签 ``unknown``）；本层禁止调用 ``I18n.get`` 产生持久化文本。
        """
        clean_content = content.strip()

        # Try AI Classification first (caller-provided result wins; else fetch once)
        if isinstance(ai_result, _Unset):
            fetched = await self._classify_news_safe(clean_content)
        else:
            fetched = ai_result

        if isinstance(fetched, dict):
            category_code = _coerce_ai_category_code(fetched)
            if category_code is not None:
                return _build_persisted_tag(_coerce_ai_emoji(fetched), category_code)

        for keywords, rule_code, rule_emoji in _NEWS_RULE_TAGS:
            if any(keyword in clean_content for keyword in keywords):
                return _build_persisted_tag(rule_emoji, rule_code, rule_fallback=True)
        return ""

    @log_async_operation(threshold_ms=PerfThreshold.AI_INFERENCE)
    async def _score_sentiment_result(self, content: str, llm_fallback: str | None = None) -> dict:
        """N5-2：打分 → 完整落库载荷（sentiment code + score/conf/model 三数值列）。

        降级面与 _score_sentiment 一致（N3-5/N3-6）：
        - 服务整体不可用（未启用/未配置/加载失败/超时/worker 错误）→ sentiment 取
          ``llm_fallback``（白名单过滤后的 classify_news 结果），三数值列 None（R21）；
        - 条目无效（NaN/Inf/未知 label）→ sentiment None 且不回退；score/conf 为
          模型数值输出，有效则保留（label 与 score 语义独立）；
        - ``sentiment_model`` 取打分器已加载模型标识（未加载/未配置 None，R21）。
        除 ``CancelledError``（R2 向上传播）外不抛异常。
        """
        scorer = await NewsSentimentScorer.get_instance()
        results = await scorer.score_texts([content])
        if not results:
            return {
                "sentiment": llm_fallback,
                "sentiment_score": None,
                "sentiment_conf": None,
                "sentiment_model": None,
            }
        first = results[0]
        if first is None:
            return {
                "sentiment": None,
                "sentiment_score": None,
                "sentiment_conf": None,
                "sentiment_model": None,
            }
        label = first.get("label")
        return {
            "sentiment": _SENTIMENT_LABEL_TO_CODE.get(label) if isinstance(label, str) else None,
            "sentiment_score": first.get("score"),
            "sentiment_conf": first.get("confidence"),
            "sentiment_model": scorer.model_tag,
        }

    async def _score_sentiment(self, content: str, llm_fallback: str | None = None) -> str | None:
        """N3-5：单条新闻情感打分 → 入库 code；N3-6：服务不可用时回退 LLM 结果。

        契约细节见 :meth:`_score_sentiment_result`（N5-2 起 sentiment 为其载荷的
        sentiment 键；score/conf/model 三列由处理循环经同一载荷落库）。
        """
        payload = await self._score_sentiment_result(content, llm_fallback=llm_fallback)
        return payload["sentiment"]

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _processing_loop(self):
        """
        Background loop to process news items from queue.
        Consumes items one by one, applies AI tagging, and updates DB.

        UIR-F21-001：退出条件为「服务运行中或队列仍有积压」，停止时 consumer 必须
        先把积压消费完再退出，否则 stop_async 的 join() 等不到 task_done。每个成功
        出队的条目在 finally 中恰好配对一次 task_done（含异常/取消路径）。
        """
        from utils.correlation import correlation_scope

        queue = self.processing_queue
        if queue is None:
            return

        logger.info("[NewsService] Background processing queue started.")
        while self._running or not queue.empty():
            try:
                # Wait for item with timeout to allow checking self._running
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=_QUEUE_GET_TIMEOUT_S)
                except TimeoutError:
                    continue

                try:
                    # Process Item
                    content = item.get("content", "")
                    if not content:
                        continue

                    content_hash = item.get(
                        "content_hash", hashlib.md5(content.encode(), usedforsecurity=False).hexdigest()[:12]
                    )  # 内容去重，非安全用途
                    with correlation_scope(f"news-{content_hash}"):
                        # N3-6：单次 classify_news，tags 与 sentiment 降级回退共用同一结果
                        # （system 级异常经 _classify_news_safe raise → 循环既有 system 分支处理）。
                        ai_result = await self._classify_news_safe(content)
                        tags = await self._generate_tags(content, ai_result=ai_result)
                        item["tags"] = tags

                        if _is_scenario_chain_result(ai_result):
                            # S4 新链（§8.1 只调一次）：sentiment 直取统一结果（校验成功才非
                            # None，R21），执行器之后不再打分（NewsSentimentScorer 直调移除，
                            # GGUF 情绪走 dedicated 路由经 Executor 调度）；LLM 未校准置信度
                            # 不填数值列（§2.4），成功组整组原子语义由 save_market_news 承载。
                            # F24 断裂 4：GGUF dedicated 成功链 ai_result 携带编码器真实
                            # 数值与产物身份（sentiment_score/conf/model），透传落库不再
                            # 无条件清空；LLM/bundled/reuse 链无这些键 → 归 None（R21）。
                            exec_meta = ai_result["execution_metadata"]
                            normalized = CacheManager.normalize_news_item(
                                {
                                    **item,
                                    "sentiment": ai_result.get("sentiment"),
                                    "sentiment_score": ai_result.get("sentiment_score"),
                                    "sentiment_conf": ai_result.get("sentiment_conf"),
                                    "sentiment_model": ai_result.get("sentiment_model"),
                                },
                                default_source="CLS",
                            )
                            # category 透传（s4_plan §2.3）：L2 空串归一化为缺失（COALESCE 不清空既有分类）。
                            normalized["category_l1"] = ai_result.get("category_L1")
                            normalized["category_l2"] = ai_result.get("category_L2") or None
                            normalized["analysis_metadata"] = _build_analysis_metadata(content, ai_result, exec_meta)
                        else:
                            # 旧链（pending 生产语义逐字节保留）：打分 → 载荷 → normalize。
                            # N3-5：情感打分接线（打分 → normalize 透传 → 落库 sentiment 列）。
                            # N3-6：打分服务整体不可用时回退 LLM sentiment（白名单过滤，提案 §9.2）；
                            # 服务可用但输出 NaN/未知 label 归 None 不回退（R21 缺失不伪装）。
                            # N5-2：完整载荷（sentiment + 三打分列）随 normalize 透传落库。
                            payload = await self._score_sentiment_result(
                                content,
                                llm_fallback=_coerce_llm_sentiment(ai_result),
                            )
                            item.update(payload)
                            normalized = CacheManager.normalize_news_item(item, default_source="CLS")

                        await self.cache.market_dao.save_market_news(normalized, wait=True)

                        # UIR-F04-002：落库成功后事件携带稳定身份 + 本次落库的规范化情绪/标签。
                        # 身份 = (content, publish_time)，与 market_news 唯一键 (content_hash,
                        # publish_time) 等价（content_hash 为 content 的 sha256）；情绪缺失保持
                        # None（R21），由 VM 保留 DB 已保留的旧成功值，不得据此清空。
                        event_publish_time = normalized.get("publish_time")
                        await self._notify_listeners(
                            update_type=NewsUpdateType.TAG_UPDATE,
                            data={
                                "content": str(normalized.get("content") or content).strip(),
                                "publish_time": str(event_publish_time) if event_publish_time else "",
                                "tags": tags,
                                "sentiment": normalized.get("sentiment"),
                            },
                        )
                finally:
                    queue.task_done()

                # 4. Cooperative yield: let event loop handle pending UI
                # events (Flet WebSocket dispatch) before next item.
                await asyncio.sleep(0)

            except asyncio.CancelledError:
                raise
            except EngineDisposedError:
                logger.warning("[NewsService] Engine disposed during processing, stopping loop.")
                break
            except Exception as e:
                error_info = classify_error(e, context="general")
                severity = classify_severity(e)
                if severity == "system":
                    logger.error(
                        "[NewsService] System-level error in processing loop: %s",
                        DataSanitizer.sanitize_error(e),
                        exc_info=True,
                    )
                    raise
                logger.error(
                    "[NewsService] Error in processing loop (code=%s): %s",
                    error_info["code"],
                    DataSanitizer.sanitize_error(e),
                )
                logger.debug("[NewsService] Error in processing loop traceback:", exc_info=True)
                # Prevent tight error loop logging
                await asyncio.sleep(_PROCESSING_SLEEP_S)

    async def _notify_listeners(
        self,
        listeners: typing.Any = None,
        update_type: typing.Any = None,
        data: typing.Any = None,
    ):
        target = listeners if listeners else self._listeners
        if not target:
            return

        for listener in list(target):
            try:
                sig = inspect.signature(listener)
                param_count = len(sig.parameters)
                # Unwrap functools.partial so coroutine classification is accurate
                # (partial-wrapped callables otherwise misdetected by iscoroutinefunction).
                raw = listener
                while isinstance(raw, functools.partial):
                    raw = raw.func
                is_async = inspect.iscoroutinefunction(raw) or getattr(raw, "is_async", False)
                if is_async:
                    if param_count >= 2:
                        result = listener(update_type, data)
                    elif param_count == 1:
                        result = listener(update_type)
                    else:
                        result = listener()
                    if inspect.isawaitable(result):
                        await asyncio.wait_for(result, timeout=_FETCH_RESULT_TIMEOUT_S)
                    else:
                        # Defensive: marked async but returned non-awaitable (e.g. sync fn
                        # with is_async attr). Log and skip -- do NOT re-run to avoid double
                        # side-effects; never pass non-awaitable to wait_for.
                        logger.error(
                            "[NewsService] Listener %s marked async but returned non-awaitable; skipping.",
                            listener,
                        )
                else:
                    if param_count >= 2:
                        _l, _ut, _d = listener, update_type, data
                        await asyncio.wait_for(
                            ThreadPoolManager().run_async(TaskType.IO, _l, _ut, _d),
                            timeout=_FETCH_RESULT_TIMEOUT_S,
                        )
                    elif param_count == 1:
                        _l, _ut = listener, update_type
                        await asyncio.wait_for(
                            ThreadPoolManager().run_async(TaskType.IO, _l, _ut),
                            timeout=_FETCH_RESULT_TIMEOUT_S,
                        )
                    else:
                        _l = listener
                        await asyncio.wait_for(
                            ThreadPoolManager().run_async(TaskType.IO, _l),
                            timeout=_FETCH_RESULT_TIMEOUT_S,
                        )
                if listener in self._listener_errors:
                    del self._listener_errors[listener]
            except TimeoutError:
                # D07-07：超时计入连续失败（此前只记 warning 不计数，慢监听器永久
                # 驻留，每次通知都要等满超时）。达阈值同样驱逐。
                self._record_listener_failure(listener, f"timed out after {_FETCH_RESULT_TIMEOUT_S}s")
            except Exception as e:
                error_info = classify_error(e, context="general")
                severity = classify_severity(e)
                if severity == "system":
                    logger.error(
                        "[NewsService] System-level error in listener %s: %s",
                        listener,
                        DataSanitizer.sanitize_error(e),
                        exc_info=True,
                    )
                    raise
                self._record_listener_failure(
                    listener,
                    f"code={error_info['code']} {DataSanitizer.sanitize_error(e)}",
                )

    def _record_listener_failure(self, listener: typing.Any, detail: str) -> None:
        """累计监听器连续失败次数，达到阈值即从两路监听器集合驱逐并复位计数。

        D07-07：异常与超时共用同一计数（超时同样是「该监听器拖慢通知链」的病灶）；
        成功一次即由 :meth:`_notify_listeners` 复位计数，故为「连续」失败语义。
        """
        count = self._listener_errors.get(listener, 0) + 1
        if count < _LISTENER_MAX_CONSECUTIVE_FAILURES:
            self._listener_errors[listener] = count
            logger.warning(
                "[NewsService] Listener failure (%s/%s): %s",
                count,
                _LISTENER_MAX_CONSECUTIVE_FAILURES,
                detail,
            )
            return
        logger.error(
            "[NewsService] Listener %s failed %s times consecutively (%s). Removing.",
            listener,
            count,
            detail,
        )
        self._listeners.discard(listener)
        self._alert_listeners.discard(listener)
        self._listener_errors.pop(listener, None)

    async def _resolve_news_id(self, content: str, publish_time: typing.Any) -> int | None:
        """N07：落库后按 ``(content_hash, publish_time)`` 反查准确 ``market_news.id``。

        身份核对失败（无 ``publish_time`` / 查询异常 / 无匹配）一律返回 ``None``，
        前端卡片据此保持研究入口禁用。``CancelledError`` 原样传播（R2）；
        ``EngineDisposedError`` 原样传播以保留优雅停机语义（R5）。
        """
        if publish_time is None:
            return None
        try:
            return await self.cache.market_dao.get_market_news_id(content, publish_time)
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            error_info = classify_error(e, context="general")
            logger.warning(
                "[NewsService] News id lookup failed (code=%s): %s",
                error_info["code"],
                DataSanitizer.sanitize_error(e),
            )
            return None

    async def _update_news_window_coverage(
        self,
        *,
        truncated: bool,
        oldest_covered: str | None = None,
        missing_before: str | None = None,
    ) -> None:
        """D5-02/R21：更新快讯窗口覆盖状态。

        仅在状态真正翻转时广播（``changed``）：进入截断缺口、从截断恢复连续，
        以及**首次确认连续**（``None`` → ``False``）。首次确认必须广播，否则消费方
        只能看到「未知」而永远等不到「已确认连续」信号（R21：``None`` 不得被默认
        当作完整覆盖）；稳态连续（``False`` → ``False``）不刷事件，避免每轮轮询
        产生无谓通知。
        """
        changed = truncated != self._news_window_truncated
        self._news_window_truncated = truncated
        self._news_window_oldest_covered = oldest_covered if truncated else None
        self._news_window_missing_before = missing_before if truncated else None
        if changed:
            await self._notify_listeners(
                update_type=NewsUpdateType.WINDOW_COVERAGE,
                data=self.get_news_window_status(),
            )

    async def _resolve_news_window_gap(
        self,
        *,
        gap_detected: bool,
        linked: bool,
        old_watermark: str | None,
        oldest_covered: str,
    ) -> bool:
        """D07-01：结算本轮窗口缺口状态，返回「是否允许推进水位」。

        - 无缺口 / 补拉已与旧水位衔接 → 清除截断状态、重置连续未衔接计数，返回 True；
        - 缺口未衔接且未达 ``_NEWS_GAP_FORCE_ADVANCE_POLLS`` → 保持水位（返回 False），
          并把截断缺口边界暴露给 UI / 情绪指数（R21）；
        - 连续未衔接达上限 → 缺口判为不可恢复：先登记缺口区间（R21，水位越过之后该区间
          消息永久不可得），再返回 True 由调用方单调推进水位（R22），解除死锁。
        """
        if not (gap_detected and not linked) or old_watermark is None:
            self._unlinked_gap_polls = 0
            await self._update_news_window_coverage(truncated=False)
            return True

        self._unlinked_gap_polls += 1
        if self._unlinked_gap_polls < _NEWS_GAP_FORCE_ADVANCE_POLLS:
            logger.warning(
                "[NewsService] News window gap not backfilled within %d page(s): oldest covered "
                "item %s is newer than watermark %s; watermark stays until backfill links up "
                "(unlinked attempt %d/%d).",
                _NEWS_BACKFILL_MAX_PAGES,
                oldest_covered,
                old_watermark,
                self._unlinked_gap_polls,
                _NEWS_GAP_FORCE_ADVANCE_POLLS,
            )
            # R21：把「已知截断缺口」暴露给 UI / 情绪指数服务，禁止当作完整覆盖。
            await self._update_news_window_coverage(
                truncated=True,
                oldest_covered=oldest_covered,
                missing_before=old_watermark,
            )
            return False

        self._unlinked_gap_polls = 0
        gap = self._record_unrecoverable_gap(missing_before=old_watermark, oldest_covered=oldest_covered)
        logger.warning(
            "[NewsService] News window gap declared unrecoverable after %d unlinked poll(s): items older "
            "than %s and newer than %s were never fetched; advancing watermark "
            "(recorded missing_before=%s, oldest_covered=%s).",
            _NEWS_GAP_FORCE_ADVANCE_POLLS,
            oldest_covered,
            old_watermark,
            gap["missing_before"],
            gap["oldest_covered"],
        )
        await self._update_news_window_coverage(truncated=False)
        return True

    def _record_unrecoverable_gap(self, *, missing_before: str, oldest_covered: str) -> dict[str, str]:
        """D07-01/R21：登记一个「已越过但从未拉取」的缺口区间并返回该记录。

        水位一旦越过该区间，缺口内的消息不会再被拉取；记录必须独立于
        ``_news_window_truncated``（后者只描述最近一轮的连续性）保留下来，
        经 :meth:`get_news_window_status` 暴露给 UI / 情绪指数，禁止渲染为「无事件」。
        仅保留最近 ``_NEWS_UNRECOVERABLE_GAP_KEEP`` 条，避免无界增长。
        """
        gap = {
            "missing_before": missing_before,
            "oldest_covered": oldest_covered,
            "detected_at": get_now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._news_window_unrecoverable_gaps.append(gap)
        del self._news_window_unrecoverable_gaps[:-_NEWS_UNRECOVERABLE_GAP_KEEP]
        return gap

    async def _backfill_news_window(
        self,
        news_list: list[dict],
        old_watermark: str,
        fetch_limit: int,
    ) -> tuple[list[dict], bool]:
        """D5-02：向历史方向分页补拉，直到本批最旧条目与旧水位衔接或达到页数上限。

        返回 ``(合并后的条目列表, 是否已衔接旧水位)``：

        - 仅在确认存在缺口时调用（窗口打满/存在被剔除的脏时间条目且首屏最旧条目晚于旧水位）；
        - 每页复用 ``get_latest_global_news(page=N)``（page>1 走支持分页的新浪 7x24 feed），
          与首屏条目共用同一内容 hash 去重；上游重复返回已见数据即判定无法继续推进；
        - 单页失败 / 空页 / 无进展 / 达到 ``_NEWS_BACKFILL_MAX_PAGES`` 均视为未衔接，
          调用方决定是维持水位（默认）还是按 ``_NEWS_GAP_FORCE_ADVANCE_POLLS`` 判定缺口
          不可恢复后单调推进（R22）；
        - ``CancelledError`` / ``EngineDisposedError`` 向上传播（R2 / 优雅停机）。

        D07-01（跨源去重）：page=1 走 CLS、page>=2 走新浪 7x24，两个源对同一事件的
        文本与时间戳口径不一致，(time, content) 身份无法命中。补拉页条目额外按
        **归一化正文** 与已合并集合比对，正文完全相同者按同文异时的跨源重复丢弃
        （避免重复落库/重复入队与告警）。两者文本本身不同时无法可靠判定，
        该残留局限于「首屏与补拉页交界」，以告警计数显式暴露、不伪装成去重成功。
        """
        from data.external.news_fetcher import NewsFetcher

        merged = list(news_list)
        seen = {_news_content_hash(item) for item in merged}
        seen_contents: set[str] = set()
        for merged_item in merged:
            merged_content_key = _normalize_news_content(merged_item.get("content"))
            if merged_content_key:
                seen_contents.add(merged_content_key)
        oldest = min(str(item.get("time", "")) for item in merged)
        linked = oldest <= old_watermark
        cross_source_duplicates = 0

        for page in range(2, _NEWS_BACKFILL_MAX_PAGES + 2):
            if linked:
                break
            try:
                page_items = await NewsFetcher.get_latest_global_news(limit=fetch_limit, page=page)
            except asyncio.CancelledError:
                raise
            except EngineDisposedError:
                raise
            except Exception as e:
                error_info = classify_error(e, context="general")
                logger.warning(
                    "[NewsService] Backfill page %d failed (code=%s): %s; retrying on next poll.",
                    page,
                    error_info["code"],
                    DataSanitizer.sanitize_error(e),
                )
                break

            fresh_items, page_duplicates = _select_backfill_items(page_items, seen, seen_contents)
            cross_source_duplicates += page_duplicates

            if not fresh_items:
                # 上游重复返回同一窗口（或已见数据）：无法继续向历史推进。
                logger.warning(
                    "[NewsService] Backfill page %d returned no new items; provider pagination "
                    "cannot extend coverage (page_size=%d, cross_source_duplicates=%d).",
                    page,
                    fetch_limit,
                    cross_source_duplicates,
                )
                break

            page_oldest = min(str(item.get("time", "")) for item in fresh_items)
            if page_oldest >= oldest:
                # 本页未使最旧边界向历史推进 → 上游不再提供更旧数据，停止以免空转。
                logger.warning(
                    "[NewsService] Backfill page %d did not extend coverage older than %s; stopping.",
                    page,
                    oldest,
                )
                break
            merged.extend(fresh_items)
            oldest = page_oldest
            linked = oldest <= old_watermark

        if cross_source_duplicates:
            logger.warning(
                "[NewsService] Backfill dropped %d cross-source duplicate item(s) "
                "(identical normalized content, different time/source).",
                cross_source_duplicates,
            )

        return merged, linked

    @log_async_operation(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
    async def _fetch_and_notify(self):
        """Fetch latest news and trigger alert if new"""
        from utils.correlation import correlation_scope

        logger.debug("[NewsService] Polling for latest news...")
        try:
            with correlation_scope("news-fetch"):
                from data.external.news_fetcher import NewsFetcher

                is_initial_sync = self._last_news_time is None
                fetch_limit = _NEWS_FETCH_BATCH_LIMIT

                news_list = await NewsFetcher.get_latest_global_news(limit=fetch_limit)
                # D07-01：窗口「是否可能打满」必须用**过滤前**条数判定——脏时间条目被剔除后
                # len 会偏小，若用过滤后长度，一条脏数据就会把「上游已给满窗」误判为窗口连续，
                # 水位随之跨过未覆盖缺口（R21/R22）。
                raw_count = len(news_list)

                # NI-F01：发布时间参与 hash 身份、时间水位与 DB 唯一键。缺失/非法条目
                # 一律排除（不落库、不入队、不告警、不记已见、不推进水位），并显式告警，
                # 防止同一正文每轮被伪造成新事件重复处理。
                usable_news = [item for item in news_list if isinstance(item, dict) and _has_usable_publish_time(item)]
                excluded_count = len(news_list) - len(usable_news)
                if excluded_count:
                    logger.warning(
                        "[NewsService] Excluded %d news item(s) with missing or invalid publish time; "
                        "excluded items are not persisted, queued, alerted, marked seen, or counted as coverage.",
                        excluded_count,
                    )
                news_list = usable_news

                if not news_list:
                    return

                if is_initial_sync:
                    logger.info(
                        "[NewsService] Initial sync: saving %s news items",
                        len(news_list),
                    )
                    for item in reversed(news_list):
                        current_time = item.get("time", "")
                        if self._last_news_time and current_time <= self._last_news_time:
                            continue
                        h = _news_content_hash(item)
                        if h in self._seen_hashes:
                            # M14-F2: 已见条目刷新 LRU 位置——长期重复推送的活跃条目
                            # 不因未刷新而被误逐出，逐出后会重复入 AI 打分队列浪费配额
                            # （DB 层 (content_hash, publish_time) UPSERT 幂等，仅耗资源）。
                            self._seen_hashes.move_to_end(h)
                            continue

                        normalized = CacheManager.normalize_news_item(
                            item,
                            default_source="CLS",
                        )
                        await self.cache.market_dao.save_market_news(normalized)

                        # UIR-F04-001：仅在持久化成功后标记已见；保存失败项不得被去重
                        # 表吞掉，否则下一次轮询会跳过它而水位继续前进。
                        self._seen_hashes[h] = None
                        if len(self._seen_hashes) > self._MAX_SEEN:
                            self._seen_hashes.popitem(last=False)

                        await self._safe_queue_put(item)  # type: ignore[misc]

                    # D07-01：不得依赖上游「降序返回」的隐式约定取 news_list[0] 当最新条目
                    # （多源/分页混排时首元素未必最新，会把水位钉在中间值并重复消费较新条目）。
                    latest_item = max(news_list, key=lambda entry: str(entry.get("time", "")))
                    new_time = latest_item.get("time", self._last_news_time)
                    # 水位线单调性保护：CLS 偶发返回旧数据时不应倒退水位线
                    if not self._last_news_time or (new_time and new_time > self._last_news_time):
                        self._last_news_time = new_time
                    self._last_news_content = latest_item.get("content", "")

                    logger.info(
                        "[NewsService] Initial sync complete, queued for AI processing...",
                    )

                    await self._notify_listeners(update_type=NewsUpdateType.INITIAL)
                    return

                old_watermark = self._last_news_time
                new_items_found = False
                new_items = []

                # D5-02：窗口打满且本批最旧有效条目仍晚于旧水位，说明两次轮询之间
                # 至少还有未拉取的消息（滑出供应商窗口）。向历史方向补拉，直到与旧水位
                # 衔接或达到受控页数上限；补拉失败/未衔接时不得把残缺窗口当作完整覆盖。
                # D07-01：判据用过滤前 raw_count；只要本轮有脏时间条目被剔除（excluded_count>0），
                # 首屏边界覆盖即不可确认，同样按疑似缺口处理。
                first_page_oldest = min(str(item.get("time", "")) for item in news_list)
                gap_detected = (
                    old_watermark is not None
                    and bool(first_page_oldest)
                    and first_page_oldest > old_watermark
                    and (raw_count >= fetch_limit or excluded_count > 0)
                )
                linked = True
                if gap_detected and old_watermark is not None:
                    news_list, linked = await self._backfill_news_window(news_list, old_watermark, fetch_limit)

                # 统一按发布时间降序，保证下方 reversed() 严格按「最旧 → 最新」处理。
                news_list.sort(key=lambda entry: str(entry.get("time", "")), reverse=True)

                # D07-01：缺口结算（是否允许越过未衔接缺口推进水位，见 _resolve_news_window_gap）。
                allow_watermark_advance = await self._resolve_news_window_gap(
                    gap_detected=gap_detected,
                    linked=linked,
                    old_watermark=old_watermark,
                    oldest_covered=min(str(item.get("time", "")) for item in news_list),
                )

                for item in reversed(news_list):
                    current_time = item.get("time", "")
                    # UIR-F04-001：同秒条目不能仅凭时间字符串比较丢弃。严格晚于水位
                    # 的条目直接处理；等秒条目放行后由 hash 去重判定是否已持久化。
                    if old_watermark and current_time < old_watermark:
                        continue
                    h = _news_content_hash(item)
                    if h in self._seen_hashes:
                        # M14-F2: 同 initial sync——刷新 LRU 位置防活跃条目误逐出
                        self._seen_hashes.move_to_end(h)
                        continue
                    new_items_found = True

                    current_news_content = item.get("content", "")
                    current_news_time = item.get("time", "")
                    logger.info(
                        "[NewsService] Found NEW update! Time: %s",
                        current_news_time,
                    )

                    clean_content = current_news_content.strip()
                    # NI-F02：增量首写必须保留源适配器给出的 source（新浪 7x24 回退为
                    # sina_7x24），仅缺失时沿用既有 CLS 缺省。首写先于入队，队列满时
                    # _safe_queue_put 允许丢旧项，后续处理循环的回写补偿并非必达，
                    # 故不得在此统一改写成 CLS（否则回退源条目被误标为主源）。
                    item_source = item.get("source")
                    if not isinstance(item_source, str) or not item_source.strip():
                        item_source = "CLS"
                    normalized = CacheManager.normalize_news_item(
                        {
                            "content": clean_content,
                            "tags": "",
                            "publish_time": current_news_time,
                            "source": item_source,
                        },
                    )
                    await self.cache.market_dao.save_market_news(normalized, wait=True)

                    # N07：落库成功后回查准确 DB ID 并随 NEW_ITEM 下发，前端原卡才能
                    # 用该身份准备研究草稿（无需手刷）；身份未核（查询失败/无匹配）时
                    # 不带 id，卡片保持禁用（R21：不伪造对象身份）。
                    news_id = await self._resolve_news_id(clean_content, normalized.get("publish_time"))
                    new_items.append({**item, "id": news_id} if news_id is not None else item)

                    # UIR-F04-001：持久化成功后才标记已见，保存失败项可由下次轮询重试；
                    # 水位仅在整批循环无异常结束后推进，不会被失败项越过。
                    self._seen_hashes[h] = None
                    if len(self._seen_hashes) > self._MAX_SEEN:
                        self._seen_hashes.popitem(last=False)

                    await self._safe_queue_put(item)  # type: ignore[misc]

                    display_msg = clean_content
                    enable_alerts = ConfigHandler.get_config("enable_news_alerts", True)
                    if enable_alerts:
                        for listener in list(self._alert_listeners):
                            try:
                                raw = listener
                                while isinstance(raw, functools.partial):
                                    raw = raw.func
                                if inspect.iscoroutinefunction(raw) or getattr(raw, "is_async", False):
                                    result = listener(display_msg)
                                    if inspect.isawaitable(result):
                                        await asyncio.wait_for(result, timeout=_HOT_CONCEPT_TAG_TIMEOUT_S)
                                    else:
                                        logger.error(
                                            "[NewsService] Alert listener %s marked async but returned non-awaitable; skipping.",
                                            listener,
                                        )
                                else:
                                    _l, _msg = listener, display_msg
                                    await asyncio.wait_for(
                                        ThreadPoolManager().run_async(TaskType.IO, _l, _msg),
                                        timeout=_HOT_CONCEPT_TAG_TIMEOUT_S,
                                    )
                            except TimeoutError:
                                logger.warning("[NewsService] Alert listener %s timed out (3s)", listener)
                            except Exception as e:
                                error_info = classify_error(e, context="general")
                                severity = classify_severity(e)
                                if severity == "system":
                                    logger.error(
                                        "[NewsService] System-level error in alert listener: %s",
                                        DataSanitizer.sanitize_error(e),
                                        exc_info=True,
                                    )
                                    raise
                                logger.error(
                                    "[NewsService] Alert listener error (code=%s): %s",
                                    error_info["code"],
                                    DataSanitizer.sanitize_error(e),
                                )

                # 水位线单调性保护：CLS 偶发返回旧数据时不应倒退水位线。
                # 此处仅在整批处理无异常结束后执行（失败项已中止上方循环）。
                # D5-02：补拉未衔接（截断缺口仍在）时不得推进水位，否则缺口被永久跳过；
                # 保持旧水位让下一轮继续尝试补拉（hash 去重保证重复窗口不重复落库/入队）。
                # D07-01：连续 _NEWS_GAP_FORCE_ADVANCE_POLLS 轮仍未衔接时缺口已登记为
                # 不可恢复（见 _record_unrecoverable_gap），此时才允许越过它推进水位。
                if allow_watermark_advance:
                    new_time = max(str(item.get("time", "")) for item in news_list)
                    if new_time and (self._last_news_time is None or new_time > self._last_news_time):
                        self._last_news_time = new_time

                if new_items_found:
                    await self._notify_listeners(
                        update_type=NewsUpdateType.NEW_ITEM,
                        data=new_items,
                    )

        except EngineDisposedError:
            logger.warning("[NewsService] Engine disposed during poll, stopping.")
            self._running = False
        except Exception as e:
            error_info = classify_error(e, context="general")
            severity = classify_severity(e)
            if severity == "system":
                logger.error(
                    "[NewsService] System-level error in poll: %s",
                    DataSanitizer.sanitize_error(e),
                    exc_info=True,
                )
                raise
            logger.warning(
                "[NewsService] Poll failed (code=%s): %s", error_info["code"], DataSanitizer.sanitize_error(e)
            )
            logger.debug("[NewsService] Poll failed traceback:", exc_info=True)
